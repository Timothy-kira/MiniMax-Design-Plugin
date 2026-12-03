"""Search an explicitly selected directory without opening or hashing its media files."""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import uuid

import controller

EXTENSIONS = frozenset("""
    .png .jpg .jpeg .gif .webp .tif .tiff .bmp .heic .heif .avif .svg .exr
    .mp4 .m4v .mov .webm .mkv .avi .mxf .mts .m2ts .mpg .mpeg
    .wav .mp3 .aac .m4a .flac .ogg .opus .aif .aiff
    .md .txt .pdf .doc .docx .srt .vtt .ass
""".split())


def records(root):
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or entry.name in {".hilo", ".git"}:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        pending.append(entry.path)
                    elif Path(entry.name).suffix.casefold() in EXTENSIONS and entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        yield (entry.name.casefold(), os.path.relpath(entry.path, root),
                               info.st_size, info.st_mtime_ns)
                except FileNotFoundError:
                    continue


def rebuild(db, root):
    # Readers see the previous complete inventory until the replacement commits.
    db.execute("DELETE FROM files")
    db.executemany("INSERT INTO files VALUES (?,?,?,?)", records(root))
    revision = uuid.uuid4().hex
    db.execute("INSERT OR REPLACE INTO snapshot VALUES (1, ?)", (revision,))
    return revision


def search(root, prefix="", refresh=False, limit=20, cursor=None):
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer from 1 to 50")
    if not isinstance(root, str) or not root.strip():
        raise ValueError("Provide the directory containing the local assets")
    folder = Path(root).expanduser().resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("root must be a directory")
    if refresh and cursor is not None:
        raise ValueError("Start a new search without a cursor when refreshing")
    cache = controller.ROOT / "local-asset-index"
    cache.mkdir(parents=True, exist_ok=True)
    root_id = hashlib.sha256(os.fsencode(os.path.normcase(str(folder)))).hexdigest()
    key = prefix.casefold()
    with closing(sqlite3.connect(cache / (root_id + ".sqlite3"), timeout=30)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS files (name TEXT COLLATE NOCASE, path TEXT, size INTEGER, "
                   "mtime INTEGER, PRIMARY KEY(name,path)) WITHOUT ROWID")
        db.execute("CREATE TABLE IF NOT EXISTS snapshot (id INTEGER PRIMARY KEY, revision TEXT)")
        # Read the revision and its rows within a consistent snapshot.
        db.execute("BEGIN IMMEDIATE" if refresh else "BEGIN")
        row = db.execute("SELECT revision FROM snapshot WHERE id=1").fetchone()
        if not row and not refresh:
            # Multiple clients may encounter an empty index at once. Serialize the first scan.
            db.rollback()
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision FROM snapshot WHERE id=1").fetchone()
        revision = rebuild(db, folder) if refresh or not row else row[0]
        where = []
        args = []
        if key:
            where.append("name LIKE ? ESCAPE '!'")
            args.append(key.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%")
        if cursor is not None:
            try:
                version, selected, last_name, last_path = json.loads(base64.urlsafe_b64decode(cursor))
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid local asset cursor") from error
            if version != revision or selected != key or not all(isinstance(v, str) for v in (last_name, last_path)):
                raise ValueError("The local asset index or search changed; start again without the cursor")
            where.append("(name,path) > (?,?)")
            args.extend([last_name, last_path])
        sql = "SELECT name,path,size,mtime FROM files"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = db.execute(sql + " ORDER BY name,path LIMIT ?", [*args, limit + 1]).fetchall()
    items = [{"path": str(folder / path), "size_bytes": size, "mtime_ns": mtime}
             for _, path, size, mtime in rows[:limit]]
    more = None
    if len(rows) > limit:
        payload = json.dumps([revision, key, *rows[limit-1][:2]]).encode()
        more = base64.urlsafe_b64encode(payload).decode()
    return {"root": str(folder), "items": items, "nextCursor": more}
