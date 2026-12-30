"""Search an explicitly selected directory without opening or hashing its media files."""
import base64
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
import uuid

import controller

EXTENSIONS = frozenset("""
    .png .jpg .jpeg .gif .webp .tif .tiff .bmp .heic .heif .avif .svg .exr
    .mp4 .m4v .mov .webm .mkv .avi .mxf .mts .m2ts .mpg .mpeg
    .wav .mp3 .aac .m4a .flac .ogg .opus .aif .aiff
    .md .txt .pdf .doc .docx .srt .vtt .ass
""".split())


def records(root, max_entries, deadline):
    visited = 0
    pending = [(root, "")]
    while pending:
        folder, prefix = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                visited += 1
                if visited > max_entries or time.monotonic() >= deadline:
                    raise ValueError(f"Asset scan stopped after {visited - 1} entries. Choose a narrower root or "
                                     "increase max_entries and scan_timeout_seconds. The scan was not committed.")
                try:
                    if entry.is_symlink() or entry.name in {".hilo", ".git"}:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        pending.append((entry.path, prefix + entry.name + os.sep))
                    elif Path(entry.name).suffix.casefold() in EXTENSIONS and entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        yield (entry.name.casefold(), prefix + entry.name,
                               info.st_size, info.st_mtime_ns)
                except FileNotFoundError:
                    continue
    if time.monotonic() >= deadline:
        raise ValueError("Asset scan exceeded scan_timeout_seconds; the scan was not committed.")


def rebuild(db, root, max_entries, deadline):
    # Readers see the previous complete inventory until the replacement commits.
    db.execute("DELETE FROM files")
    db.executemany("INSERT INTO files VALUES (?,?,?,?)", records(root, max_entries, deadline))
    revision = uuid.uuid4().hex
    db.execute("INSERT OR REPLACE INTO snapshot VALUES (1, ?)", (revision,))
    scanned_at = int(time.time())
    db.execute("CREATE TABLE IF NOT EXISTS scan_info (revision TEXT PRIMARY KEY, scanned_at INTEGER)")
    db.execute("DELETE FROM scan_info")
    db.execute("INSERT INTO scan_info VALUES (?,?)", (revision, scanned_at))
    return revision, scanned_at


def index_location(root):
    if not isinstance(root, str) or not root.strip():
        raise ValueError("Provide the directory containing the local assets")
    folder = Path(root).expanduser().resolve()
    root_id = hashlib.sha256(os.fsencode(os.path.normcase(str(folder)))).hexdigest()
    return folder, controller.ROOT / "local-asset-index" / (root_id + ".sqlite3")


def clear_index(root):
    folder, index = index_location(root)
    if not index.is_file():
        return {"root": str(folder), "cleared": False, "reclaimed_bytes": 0}
    before = index.stat().st_size
    with closing(sqlite3.connect(index, timeout=30)) as db:
        # Keep the database inode and its locks intact across concurrent plugin hosts.
        with db:
            db.execute("BEGIN IMMEDIATE")
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("files", "snapshot", "scan_info"):
                if table in tables:
                    db.execute(f"DELETE FROM {table}")
        db.execute("VACUUM")
    return {"root": str(folder), "cleared": True, "reclaimed_bytes": max(0, before - index.stat().st_size)}


def search(root, prefix="", refresh=False, limit=20, cursor=None, max_entries=200_000, scan_timeout_seconds=60):
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer from 1 to 50")
    if type(max_entries) is not int or max_entries < 1:
        raise ValueError("max_entries must be a positive integer")
    if type(scan_timeout_seconds) is not int or scan_timeout_seconds < 1:
        raise ValueError("scan_timeout_seconds must be a positive integer")
    folder, index = index_location(root)
    if not folder.is_dir():
        raise ValueError("root must be a directory")
    if refresh and cursor is not None:
        raise ValueError("Start a new search without a cursor when refreshing")
    index.parent.mkdir(parents=True, exist_ok=True)
    key = prefix.casefold()
    with closing(sqlite3.connect(index, timeout=30)) as db, db:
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
        if not row and cursor is not None:
            raise ValueError("The local asset index was cleared; start again without the cursor")
        if refresh or not row:
            revision, scanned_at = rebuild(db, folder, max_entries, time.monotonic() + scan_timeout_seconds)
        else:
            revision = row[0]
            scanned_at = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_info'").fetchone():
                stamp = db.execute("SELECT scanned_at FROM scan_info WHERE revision=?", (revision,)).fetchone()
                if stamp:
                    scanned_at = stamp[0]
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
    return {"root": str(folder), "items": items, "nextCursor": more,
            "scanned_at": datetime.fromtimestamp(scanned_at, timezone.utc).isoformat() if scanned_at is not None else None,
            "refresh_recommended": scanned_at is None or time.time() - scanned_at >= 86400}
