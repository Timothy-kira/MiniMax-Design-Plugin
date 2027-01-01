# -*- coding: utf-8 -*-
"""Studio Vault: native local knowledge graph for projects, scripts, entities, relations and assets.

Pure Python stdlib (sqlite3 WAL + FTS5 trigram). Shared by ``studio_server.py`` (asset/relation/ledger
service) and ``server.py`` (compute service) across every host; no daemon, no ports, no Electron.

Model
-----
- Three reuse layers: projects (universes / shared pools) -> scripts (series / episodes / specials / AUs,
  nested through ``parent_id``) -> many-to-many zero-copy bindings (``script_entities`` / ``script_assets``).
- Four orthogonal asset dimensions: ``asset_tier`` (origin / variant / working / output) x ``kind``
  (image / video / audio / document / other) x free ``category`` x ``reuse_scope`` (global / universe /
  script_only). ``origin`` master assets are protected from discard / cleanup unless explicitly confirmed.
- Immutable versions (v1..vN) with lineage edges; files stay in place (``reference``) by default and can be
  snapshotted on demand with copy-on-write / hard link (APFS clonefile, Linux FICLONE, NTFS hard link).
- Multi-entity relation graph with asymmetric attitudes, secrets, tension tags and a per-script phase axis.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import sys
import threading
import unicodedata
import uuid
from typing import Any, Iterable

SCHEMA_VERSION = 1
ASSET_TIERS = ("origin", "variant", "working", "output")
ASSET_KINDS = ("image", "video", "audio", "document", "other")
REUSE_SCOPES = ("global", "universe", "script_only")
LIFECYCLES = ("active", "archived", "discarded")
ENTITY_KINDS = ("character", "scene", "prop", "voice", "style", "theme", "group", "other")
SCRIPT_KINDS = ("series", "season", "episode", "special", "au", "draft", "other")
PROJECT_KINDS = ("universe", "workspace", "shared_pool")
SEARCH_SCOPES = ("all", "current_script", "universe", "reusable")
FTS_REF_KINDS = ("asset", "entity", "script", "relation", "collection", "project", "prompt")
PROMPT_REF_PREFIX = "prm:"
_PROMPT_INDEX_MAX_CHARS = 262144
SELECTION_STATES = ("candidate", "selected", "rejected", "final")

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".avif"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mts", ".m2ts"}
AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".aif", ".aiff", ".wma"}
DOCUMENT_SUFFIXES = {".md", ".txt", ".json", ".pdf", ".docx", ".doc", ".ass", ".srt", ".csv", ".xlsx"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".edit-ledger", ".doc-revisions", ".minimax-design-index",
             ".pytest_cache", ".venv", "venv"}

_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()


# --------------------------------------------------------------------------------------------------
# Basics
# --------------------------------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def norm(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold().strip()


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else None, ensure_ascii=False, sort_keys=True)


def _loads(text: Any, default: Any = None) -> Any:
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _text(value: Any, field: str, *, required: bool = True) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _choice(value: Any, choices: Iterable[str], field: str, default: str | None = None) -> str:
    if value is None and default is not None:
        return default
    if value not in tuple(choices):
        raise ValueError(f"{field} must be one of {tuple(choices)}, got {value!r}")
    return value


def _str_list(values: Any, field: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        raise ValueError(f"{field} must be a list of strings")
    out: dict[str, str] = {}
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} entries must be nonempty strings")
        out.setdefault(norm(value), value.strip())
    return list(out.values())


def _limit(limit: Any, offset: Any = 0, *, maximum: int = 500) -> tuple[int, int]:
    limit = 50 if limit is None else limit
    offset = 0 if offset is None else offset
    if type(limit) is not int or not 1 <= limit <= maximum or type(offset) is not int or offset < 0:
        raise ValueError(f"limit must be 1-{maximum} and offset nonnegative")
    return limit, offset


def vault_path() -> Path:
    raw = os.environ.get("MINIMAX_STUDIO_VAULT")
    if raw:
        p = Path(raw).expanduser()
        return p / "studio.sqlite3" if (p.is_dir() or not p.suffix) else p
    return Path.home() / ".minimax-design" / "vault" / "studio.sqlite3"


def vault_root() -> Path:
    return vault_path().parent


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, name_norm TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'workspace',
  root_path TEXT, description TEXT, tags_json TEXT NOT NULL DEFAULT '[]', archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_projects_name ON projects(name_norm);
CREATE TABLE IF NOT EXISTS scripts (
  id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
  parent_id TEXT REFERENCES scripts(id) ON DELETE SET NULL, title TEXT NOT NULL, title_norm TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'episode', season INTEGER, number INTEGER, doc_path TEXT, project_path TEXT,
  external_key TEXT, status TEXT NOT NULL DEFAULT 'active', tags_json TEXT NOT NULL DEFAULT '[]', notes TEXT,
  archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_scripts_project ON scripts(project_id);
CREATE INDEX IF NOT EXISTS ix_scripts_parent ON scripts(parent_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_scripts_external ON scripts(external_key) WHERE external_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS entities (
  id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(id) ON DELETE SET NULL, kind TEXT NOT NULL,
  canonical_name TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]', description TEXT,
  attributes_json TEXT NOT NULL DEFAULT '{}', default_portrait_asset_id TEXT, default_turnaround_asset_id TEXT,
  default_voice_asset_id TEXT, default_ambience_asset_id TEXT, theme_asset_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entity_aliases (
  alias_norm TEXT NOT NULL, entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, alias TEXT NOT NULL,
  PRIMARY KEY (alias_norm, entity_id));
CREATE TABLE IF NOT EXISTS entity_relations (
  id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  target_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, relation_type TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'mutual', source_attitude TEXT, target_attitude TEXT,
  secrets_json TEXT NOT NULL DEFAULT '[]', tension_tags_json TEXT NOT NULL DEFAULT '[]', notes TEXT,
  universe_id TEXT, script_id TEXT REFERENCES scripts(id) ON DELETE CASCADE, scene_label TEXT,
  phase_order REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_rel_source ON entity_relations(source_id);
CREATE INDEX IF NOT EXISTS ix_rel_target ON entity_relations(target_id);
CREATE TABLE IF NOT EXISTS script_entities (
  script_id TEXT NOT NULL REFERENCES scripts(id) ON DELETE CASCADE,
  entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, role TEXT, default_asset_id TEXT,
  default_version_id TEXT, override_persona TEXT, notes TEXT, created_at TEXT NOT NULL,
  PRIMARY KEY (script_id, entity_id));
CREATE INDEX IF NOT EXISTS ix_se_entity ON script_entities(entity_id);
CREATE TABLE IF NOT EXISTS assets (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, asset_tier TEXT NOT NULL, kind TEXT NOT NULL, category TEXT,
  reuse_scope TEXT NOT NULL, project_id TEXT REFERENCES projects(id) ON DELETE SET NULL, origin_script_id TEXT,
  entity_id TEXT REFERENCES entities(id) ON DELETE SET NULL, tags_json TEXT NOT NULL DEFAULT '[]',
  description TEXT, current_version_id TEXT, lifecycle TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_assets_entity ON assets(entity_id);
CREATE INDEX IF NOT EXISTS ix_assets_facets ON assets(kind, asset_tier, reuse_scope, lifecycle);
CREATE TABLE IF NOT EXISTS asset_versions (
  id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE, version_no INTEGER NOT NULL,
  path TEXT NOT NULL, path_norm TEXT NOT NULL, blob_path TEXT, storage TEXT NOT NULL DEFAULT 'reference',
  sha256 TEXT, size_bytes INTEGER, mtime_ns INTEGER, suffix TEXT, media_json TEXT NOT NULL DEFAULT '{}',
  provenance_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'active', note TEXT,
  created_at TEXT NOT NULL, UNIQUE (asset_id, version_no));
CREATE INDEX IF NOT EXISTS ix_versions_path ON asset_versions(path_norm);
CREATE INDEX IF NOT EXISTS ix_versions_sha ON asset_versions(sha256);
CREATE TABLE IF NOT EXISTS lineage_edges (
  parent_version_id TEXT NOT NULL REFERENCES asset_versions(id) ON DELETE CASCADE,
  child_version_id TEXT NOT NULL REFERENCES asset_versions(id) ON DELETE CASCADE, relation TEXT NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY (parent_version_id, child_version_id, relation));
CREATE INDEX IF NOT EXISTS ix_lineage_child ON lineage_edges(child_version_id);
CREATE TABLE IF NOT EXISTS script_assets (
  script_id TEXT NOT NULL REFERENCES scripts(id) ON DELETE CASCADE,
  asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE, usage_role TEXT NOT NULL DEFAULT 'reference',
  scene_label TEXT, pinned_version_id TEXT, selection_state TEXT NOT NULL DEFAULT 'selected', notes TEXT,
  created_at TEXT NOT NULL, PRIMARY KEY (script_id, asset_id, usage_role));
CREATE INDEX IF NOT EXISTS ix_sa_asset ON script_assets(asset_id);
CREATE TABLE IF NOT EXISTS collections (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, project_id TEXT, script_id TEXT, description TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection_items (
  collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE, version_id TEXT, position INTEGER NOT NULL,
  note TEXT, PRIMARY KEY (collection_id, asset_id));
CREATE TABLE IF NOT EXISTS prompt_links (
  prompt_path TEXT NOT NULL, slot_tag TEXT NOT NULL, asset_id TEXT, version_id TEXT, file_sha256 TEXT,
  updated_at TEXT NOT NULL, PRIMARY KEY (prompt_path, slot_tag));
CREATE INDEX IF NOT EXISTS ix_prompt_links_asset ON prompt_links(asset_id);
CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(ref_kind UNINDEXED, ref_id UNINDEXED, body, tokenize='trigram');
"""


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=67108864")


def _init(conn: sqlite3.Connection, key: str) -> None:
    if key in _INITIALIZED:
        return
    with _INIT_LOCK:
        if key in _INITIALIZED:
            return
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA_SQL)
        for extra in _EXTENSION_SCHEMAS:
            conn.executescript(extra)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.commit()
        _INITIALIZED.add(key)


_EXTENSION_SCHEMAS: list[str] = []


def register_schema(sql: str) -> None:
    """Sibling modules (studio_audio, studio_deliverables) register their tables in the same vault."""
    if sql not in _EXTENSION_SCHEMAS:
        _EXTENSION_SCHEMAS.append(sql)
        _INITIALIZED.clear()


@contextmanager
def connect(write: bool = False):
    path = vault_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        _apply_pragmas(conn)
        _init(conn, str(path))
        if write:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        else:
            yield conn
    finally:
        conn.close()


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for key in list(out):
        if key.endswith("_json"):
            out[key[:-5]] = _loads(out.pop(key), [] if key in {"tags_json", "aliases_json", "secrets_json",
                                                              "tension_tags_json"} else {})
    out.pop("name_norm", None)
    out.pop("title_norm", None)
    out.pop("path_norm", None)
    return out


def _reindex(conn: sqlite3.Connection, ref_kind: str, ref_id: str, parts: Iterable[Any]) -> None:
    conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (ref_id,))
    body = " ".join(str(p) for p in parts if p)
    if body.strip():
        conn.execute("INSERT INTO vault_fts(ref_kind, ref_id, body) VALUES (?, ?, ?)",
                     (ref_kind, ref_id, unicodedata.normalize("NFKC", body)))


def fts_ids(conn: sqlite3.Connection, query: str, ref_kinds: Iterable[str] | None = None, limit: int = 2000) -> list[str]:
    """Return ref ids matching ``query`` (every whitespace term must match, trigram or LIKE for short terms)."""
    terms = [t for t in unicodedata.normalize("NFKC", query).split() if t]
    if not terms:
        return []
    clauses, params = [], []
    long_terms = [t for t in terms if len(t) >= 3]
    short_terms = [t for t in terms if len(t) < 3]
    if long_terms:
        clauses.append("vault_fts MATCH ?")
        params.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in long_terms))
    for term in short_terms:
        clauses.append("body LIKE ? ESCAPE '\\'")
        params.append("%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    kinds = list(ref_kinds or [])
    if kinds:
        clauses.append(f"ref_kind IN ({','.join('?' * len(kinds))})")
        params.extend(kinds)
    sql = f"SELECT ref_id FROM vault_fts WHERE {' AND '.join(clauses)} LIMIT ?"
    params.append(limit)
    return [r[0] for r in conn.execute(sql, params)]


# --------------------------------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------------------------------

def path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def detect_kind(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in VIDEO_SUFFIXES:
        return "video"
    if suffix in AUDIO_SUFFIXES:
        return "audio"
    if suffix in DOCUMENT_SUFFIXES:
        return "document"
    return "other"


def image_dimensions(path: str | Path) -> tuple[int, int] | None:
    """Zero-dependency PNG / JPEG / WebP / GIF header probe."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(32)
            if len(head) < 24:
                return None
            if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
                w, h = struct.unpack(">II", head[16:24])
                return (w, h) if w and h else None
            if head[:6] in (b"GIF87a", b"GIF89a"):
                w, h = struct.unpack("<HH", head[6:10])
                return (w, h)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                chunk = head[12:16]
                if chunk == b"VP8X" and len(head) >= 30:
                    return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
                if chunk == b"VP8 " and len(head) >= 30 and head[23:26] == b"\x9d\x01\x2a":
                    w, h = struct.unpack("<HH", head[26:30])
                    return w & 0x3FFF, h & 0x3FFF
                if chunk == b"VP8L" and len(head) >= 25:
                    b0, b1, b2, b3 = head[21:25]
                    return 1 + (((b1 & 0x3F) << 8) | b0), 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            if head[:2] == b"\xff\xd8":
                fh.seek(2)
                while True:
                    byte = fh.read(1)
                    while byte and byte != b"\xff":
                        byte = fh.read(1)
                    while byte == b"\xff":
                        byte = fh.read(1)
                    if not byte:
                        return None
                    marker = byte[0]
                    if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                        continue
                    if marker == 0xD9:
                        return None
                    seg = fh.read(2)
                    if len(seg) < 2:
                        return None
                    length = struct.unpack(">H", seg)[0]
                    if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        sof = fh.read(5)
                        if len(sof) < 5:
                            return None
                        h, w = struct.unpack(">HH", sof[1:5])
                        return (w, h) if w and h else None
                    if length < 2:
                        return None
                    fh.seek(length - 2, os.SEEK_CUR)
    except OSError:
        return None
    return None


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def media_info(path: Path, kind: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    if kind == "image":
        dims = image_dimensions(path)
        if dims:
            info["width"], info["height"] = dims
    return info


def clone_or_link(src: Path, dst: Path) -> str:
    """Zero-copy snapshot: APFS clonefile / Linux FICLONE reflink / NTFS hard link, copy2 fallback."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return "exists"
    if sys.platform == "darwin":
        try:
            import ctypes

            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            if libc.clonefile(os.fsencode(str(src)), os.fsencode(str(dst)), 0) == 0:
                return "clonefile"
        except (OSError, AttributeError):
            pass
    elif sys.platform.startswith("linux"):
        try:
            import fcntl

            with open(src, "rb") as fin, open(dst, "wb") as fout:
                fcntl.ioctl(fout.fileno(), 0x40049409, fin.fileno())  # FICLONE
            return "reflink"
        except (OSError, ImportError):
            try:
                dst.unlink()
            except OSError:
                pass
    try:
        os.link(src, dst)
        return "hardlink"
    except OSError:
        pass
    shutil.copy2(src, dst)
    return "copy"


# --------------------------------------------------------------------------------------------------
# Lookups
# --------------------------------------------------------------------------------------------------

def _get(conn, table: str, ident: str) -> dict[str, Any]:
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (ident,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown {table[:-1]} id: {ident}")
    return _row(row)


def resolve_project(conn, ref: str | None, *, required: bool = False) -> str | None:
    if ref is None:
        if required:
            raise ValueError("project_id is required")
        return None
    row = conn.execute("SELECT id FROM projects WHERE id = ?", (ref,)).fetchone()
    if row:
        return row[0]
    rows = conn.execute("SELECT id FROM projects WHERE name_norm = ?", (norm(ref),)).fetchall()
    if len(rows) == 1:
        return rows[0][0]
    raise ValueError(f"{'Ambiguous' if rows else 'Unknown'} project: {ref}")


def resolve_script(conn, ref: str | None, *, required: bool = False) -> str | None:
    if ref is None:
        if required:
            raise ValueError("script_id is required")
        return None
    row = conn.execute("SELECT id FROM scripts WHERE id = ? OR external_key = ?", (ref, ref)).fetchone()
    if row:
        return row[0]
    rows = conn.execute("SELECT id FROM scripts WHERE title_norm = ? AND archived = 0", (norm(ref),)).fetchall()
    if len(rows) == 1:
        return rows[0][0]
    raise ValueError(f"{'Ambiguous' if rows else 'Unknown'} script: {ref}")


def resolve_entity_id(conn, ref: str) -> str:
    row = conn.execute("SELECT id FROM entities WHERE id = ?", (ref,)).fetchone()
    if row:
        return row[0]
    rows = conn.execute("SELECT DISTINCT entity_id FROM entity_aliases WHERE alias_norm = ?", (norm(ref),)).fetchall()
    if len(rows) == 1:
        return rows[0][0]
    if rows:
        raise ValueError(f"Ambiguous entity name {ref!r}: {[r[0] for r in rows]}")
    raise ValueError(f"Unknown entity: {ref}")


def resolve_asset_id(conn, ref: str) -> str:
    row = conn.execute("SELECT id FROM assets WHERE id = ?", (ref,)).fetchone()
    if row:
        return row[0]
    row = conn.execute("SELECT asset_id FROM asset_versions WHERE id = ?", (ref,)).fetchone()
    if row:
        return row[0]
    if os.path.isabs(ref):
        row = conn.execute("SELECT asset_id FROM asset_versions WHERE path_norm = ? ORDER BY created_at DESC",
                           (path_key(ref),)).fetchone()
        if row:
            return row[0]
    raise ValueError(f"Unknown asset: {ref}")


def resolve_asset_file_path(asset_id: str | None = None, version_id: str | None = None) -> str | None:
    """Used by prompt bindings and controller: return the live file path for an asset / version id."""
    with connect() as conn:
        if version_id:
            row = conn.execute("SELECT path, blob_path FROM asset_versions WHERE id = ?", (version_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT v.path, v.blob_path FROM assets a JOIN asset_versions v ON v.id = a.current_version_id "
                "WHERE a.id = ?", (resolve_asset_id(conn, asset_id),)).fetchone()
    if row is None:
        return None
    for candidate in (row["path"], row["blob_path"]):
        if candidate and os.path.isfile(candidate):
            return candidate
    return row["path"]


def _asset_view(conn, asset_id: str, *, with_versions: bool = False) -> dict[str, Any]:
    asset = _get(conn, "assets", asset_id)
    cur = conn.execute("SELECT * FROM asset_versions WHERE id = ?", (asset.get("current_version_id"),)).fetchone()
    asset["current_version"] = _version_view(_row(cur)) if cur else None
    if asset.get("entity_id"):
        ent = conn.execute("SELECT canonical_name, kind FROM entities WHERE id = ?", (asset["entity_id"],)).fetchone()
        if ent:
            asset["entity"] = {"id": asset["entity_id"], "name": ent[0], "kind": ent[1]}
    asset["script_ids"] = [r[0] for r in conn.execute(
        "SELECT DISTINCT script_id FROM script_assets WHERE asset_id = ?", (asset_id,))]
    asset["reuse_count"] = len(asset["script_ids"])
    if with_versions:
        asset["versions"] = [_version_view(_row(r)) for r in conn.execute(
            "SELECT * FROM asset_versions WHERE asset_id = ? ORDER BY version_no", (asset_id,))]
    return asset


def _version_view(v: dict[str, Any] | None) -> dict[str, Any] | None:
    if v is None:
        return None
    path = v.get("path")
    live = v.get("blob_path") if v.get("blob_path") and not (path and os.path.isfile(path)) else path
    v["exists"] = bool(live and os.path.isfile(live))
    v["live_path"] = live
    v["label"] = f"v{v.get('version_no')}"
    return v


# --------------------------------------------------------------------------------------------------
# Runtime Environment & Canonical Workspace Guard (prevents Cloud-VM split-brain & folder scatter)
# --------------------------------------------------------------------------------------------------

def detect_runtime_host(conn=None) -> dict[str, Any]:
    """Identify whether this process is running in an ephemeral cloud container vs persistent local host."""
    explicit_vault = bool(os.environ.get("MINIMAX_STUDIO_VAULT"))
    home_str = str(Path.home()).replace("\\", "/")
    cwd_str = ""
    try:
        cwd_str = str(Path.cwd()).replace("\\", "/")
    except OSError:
        pass
    is_linux_sandbox = (
        not explicit_vault
        and os.name == "posix"
        and (home_str == "/home/user" or cwd_str.startswith("/home/user/"))
        and (
            Path("/home/user/Doubao").exists()
            or Path("/.dockerenv").exists()
            or bool(os.environ.get("SANDBOX_RUNTIME"))
        )
    )
    proj_count = None
    if conn is not None:
        try:
            proj_count = int(conn.execute("SELECT COUNT(*) FROM projects WHERE archived = 0").fetchone()[0])
        except Exception:
            proj_count = None

    info: dict[str, Any] = {
        "os": os.name,
        "platform": sys.platform,
        "is_ephemeral_container": bool(is_linux_sandbox),
        "vault_db": str(vault_path()),
    }
    if is_linux_sandbox:
        info["warning"] = (
            "当前运行在云端临时沙箱容器（/home/user），无法访问用户本机 Studio Vault 与本地项目目录。"
            "若当前宿主绑定了在线的本机电脑环境，请先切回本机环境并执行一次 tool_search 刷新 MCP 连接器工具目录，"
            "切勿在云端沙箱另建空库或把正式提示词/素材/成片留在 /home/user/。"
        )
    elif proj_count is not None:
        info["registered_projects"] = proj_count
    return info


def is_transient_scratch_path(path_str: str | Path, canonical_root: str | Path | None = None) -> bool:
    """Return True when path sits inside a per-chat scratch/temp/Downloads dir outside canonical_root."""
    try:
        p = Path(path_str).expanduser().resolve()
    except OSError:
        p = Path(str(path_str))
    p_norm = os.path.normcase(str(p)).replace("\\", "/")
    if canonical_root:
        try:
            root_norm = os.path.normcase(str(Path(canonical_root).expanduser().resolve())).replace("\\", "/").rstrip("/")
            if p_norm == root_norm or p_norm.startswith(root_norm + "/"):
                return False
        except OSError:
            pass
    transient_markers = (
        "/doubao/chats/",
        "/.doubao/agent_mode/workspace/",
        "/appdata/local/temp/",
        "/tmp/",
        "/home/user/doubao/",
    )
    if any(m in p_norm for m in transient_markers):
        return True
    if "/downloads/" in p_norm and canonical_root:
        return True
    return False


def infer_project_for_paths(
    conn,
    *,
    project_ref: str | None = None,
    candidate_paths: Iterable[str | Path | None] = (),
) -> dict[str, Any] | None:
    """Resolve explicit project_ref or infer the owning Studio Vault project from referenced asset/clip paths."""
    if project_ref:
        pid = resolve_project(conn, project_ref, required=False)
        if pid:
            return _get(conn, "projects", pid)
    rows = conn.execute(
        "SELECT * FROM projects WHERE archived = 0 AND root_path IS NOT NULL AND TRIM(root_path) != '' ORDER BY LENGTH(root_path) DESC"
    ).fetchall()
    if not rows:
        return None
    normalized_roots: list[tuple[str, dict[str, Any]]] = []
    for r in rows:
        proj = _row(r)
        rp = proj.get("root_path")
        if rp:
            try:
                rn = os.path.normcase(str(Path(rp).expanduser().resolve())).replace("\\", "/").rstrip("/")
                normalized_roots.append((rn, proj))
            except OSError:
                continue
    hits: dict[str, tuple[int, dict[str, Any]]] = {}
    for cp in candidate_paths:
        if not cp:
            continue
        try:
            cn = os.path.normcase(str(Path(str(cp)).expanduser().resolve())).replace("\\", "/")
        except OSError:
            continue
        for rn, proj in normalized_roots:
            if cn == rn or cn.startswith(rn + "/"):
                prev_cnt, _ = hits.get(proj["id"], (0, proj))
                hits[proj["id"]] = (prev_cnt + 1, proj)
                break
    if not hits:
        return None
    return max(hits.values(), key=lambda item: item[0])[1]


def check_deliverable_workspace(
    target_path: str | Path,
    *,
    project_ref: str | None = None,
    reference_paths: Iterable[str | Path | None] = (),
    target_kind: str = "deliverable",
) -> dict[str, Any]:
    """Non-blocking workspace check returning canonical project root_path and warning if target is scattered."""
    with connect() as conn:
        host_info = detect_runtime_host(conn)
        proj = infer_project_for_paths(conn, project_ref=project_ref, candidate_paths=[target_path, *reference_paths])
    out: dict[str, Any] = {"runtime_host": host_info}
    if host_info.get("warning"):
        out["workspace_warning"] = host_info["warning"]
    if proj and proj.get("root_path"):
        root_p = Path(proj["root_path"]).expanduser().resolve()
        assets_p = root_p / "assets"
        out["canonical_project"] = {
            "project_id": proj["id"],
            "name": proj["name"],
            "root_path": str(root_p),
            "assets_dir": str(assets_p),
        }
        if is_transient_scratch_path(target_path, root_p):
            fname = Path(str(target_path)).name
            suggested = (assets_p / fname) if target_kind == "asset" else (root_p / fname)
            out["workspace_warning"] = (
                f"文件 {str(target_path)!r} 落在了宿主临时/聊天目录中，而关联项目「{proj['name']}」的固定根目录为 "
                f"{str(root_p)!r}。建议将正式产出统一存放在 {str(suggested)!r}，避免同一项目文件散落多处。"
            )
            out["suggested_canonical_path"] = str(suggested)
    return out


# --------------------------------------------------------------------------------------------------
# Projects
# --------------------------------------------------------------------------------------------------

def studio_project(action: str, **kw) -> dict[str, Any]:
    if action == "resolve_workspace":
        ref = kw.get("project_id") or kw.get("name")
        target_kind = kw.get("target_kind") or "deliverable"
        fname = kw.get("filename")
        check_p = kw.get("check_path")
        with connect() as conn:
            host_info = detect_runtime_host(conn)
            proj = infer_project_for_paths(conn, project_ref=ref, candidate_paths=[check_p] if check_p else ())
            all_projects = [
                {"id": r["id"], "name": r["name"], "root_path": r["root_path"]}
                for r in conn.execute("SELECT id, name, root_path FROM projects WHERE archived = 0 ORDER BY updated_at DESC")
            ]
        res: dict[str, Any] = {"runtime_host": host_info, "available_projects": all_projects}
        if proj:
            rp = Path(proj["root_path"]).expanduser().resolve() if proj.get("root_path") else None
            assets_dir = (rp / "assets") if rp else None
            res["project"] = proj
            res["root_path"] = str(rp) if rp else None
            res["assets_dir"] = str(assets_dir) if assets_dir else None
            if rp and fname:
                clean_name = Path(str(fname)).name
                res["recommended_path"] = str((assets_dir if target_kind == "asset" else rp) / clean_name)
            if rp and check_p and is_transient_scratch_path(check_p, rp):
                res["is_transient_scratch_path"] = True
                res["workspace_warning"] = (
                    f"{check_p!r} 属于聊天临时目录；请统一落盘到项目根目录 {str(rp)!r}。"
                )
        return res
    if action == "create":
        name = _text(kw.get("name"), "name")
        kind = _choice(kw.get("kind"), PROJECT_KINDS, "kind", "workspace")
        pid = new_id("prj")
        ts = now_iso()
        with connect(True) as conn:
            if conn.execute("SELECT 1 FROM projects WHERE name_norm = ? AND archived = 0", (norm(name),)).fetchone():
                raise ValueError(f"Project already exists: {name}")
            conn.execute("INSERT INTO projects VALUES (?,?,?,?,?,?,?,0,?,?)",
                         (pid, name, norm(name), kind, kw.get("root_path"), kw.get("description"),
                          _json(_str_list(kw.get("tags"), "tags")), ts, ts))
            _reindex(conn, "project", pid, [name, kw.get("description"), *_str_list(kw.get("tags"), "tags")])
            return {"project": _get(conn, "projects", pid)}
    if action == "list":
        limit, offset = _limit(kw.get("limit"), kw.get("offset"))
        with connect() as conn:
            rows = conn.execute("SELECT * FROM projects WHERE archived = ? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                                (1 if kw.get("archived") else 0, limit, offset)).fetchall()
            return {"projects": [_row(r) for r in rows]}
    if action in ("get", "stats"):
        with connect() as conn:
            pid = resolve_project(conn, kw.get("project_id"), required=action == "get")
            out: dict[str, Any] = {}
            if pid:
                out["project"] = _get(conn, "projects", pid)
            where, params = ("WHERE project_id = ?", (pid,)) if pid else ("", ())
            out["counts"] = {
                "scripts": conn.execute(f"SELECT COUNT(*) FROM scripts {where}", params).fetchone()[0],
                "entities": conn.execute(f"SELECT COUNT(*) FROM entities {where}", params).fetchone()[0],
                "assets": conn.execute(f"SELECT COUNT(*) FROM assets {where}", params).fetchone()[0],
                "relations": conn.execute("SELECT COUNT(*) FROM entity_relations").fetchone()[0],
            }
            out["assets_by_tier"] = {r[0]: r[1] for r in conn.execute(
                f"SELECT asset_tier, COUNT(*) FROM assets {where} GROUP BY asset_tier", params)}
            out["runtime_host"] = detect_runtime_host(conn)
            out["active_workspaces"] = [
                {"id": r["id"], "name": r["name"], "root_path": r["root_path"]}
                for r in conn.execute("SELECT id, name, root_path FROM projects WHERE archived = 0 AND root_path IS NOT NULL ORDER BY updated_at DESC")
            ]
        out["pending_final_sessions"] = _pending_sessions(kw.get("window_id"))
        return out
    if action == "update":
        with connect(True) as conn:
            pid = resolve_project(conn, kw.get("project_id"), required=True)
            cur = _get(conn, "projects", pid)
            name = kw.get("name") or cur["name"]
            tags = _str_list(kw["tags"], "tags") if "tags" in kw and kw["tags"] is not None else cur["tags"]
            conn.execute("UPDATE projects SET name=?, name_norm=?, kind=?, root_path=?, description=?, tags_json=?, "
                         "updated_at=? WHERE id=?",
                         (name, norm(name), _choice(kw.get("kind"), PROJECT_KINDS, "kind", cur["kind"]),
                          kw.get("root_path", cur["root_path"]), kw.get("description", cur["description"]),
                          _json(tags), now_iso(), pid))
            _reindex(conn, "project", pid, [name, kw.get("description", cur["description"]), *tags])
            return {"project": _get(conn, "projects", pid)}
    if action == "archive":
        with connect(True) as conn:
            pid = resolve_project(conn, kw.get("project_id"), required=True)
            conn.execute("UPDATE projects SET archived = 1, updated_at = ? WHERE id = ?", (now_iso(), pid))
            return {"project": _get(conn, "projects", pid)}
    if action == "scan":
        return scan_folder(kw.get("root_path"), project_id=kw.get("project_id"),
                           register_media=bool(kw.get("register_media", False)),
                           max_files=kw.get("max_files") or 20000)
    if action == "import_design_folder":
        return import_design_folder(kw.get("folder_path"), project_id=kw.get("project_id"))
    raise ValueError(f"Unsupported studio_project action: {action}")


def _pending_sessions(window_id: str | None) -> list[dict[str, Any]]:
    try:
        import studio_deliverables

        return studio_deliverables.pending_sessions(window_id=window_id, compact=True)
    except Exception:
        return []


# --------------------------------------------------------------------------------------------------
# Scripts
# --------------------------------------------------------------------------------------------------

def _upsert_script(conn, *, title: str, project_id: str | None, kind: str = "episode", parent_id: str | None = None,
                   season: int | None = None, number: int | None = None, doc_path: str | None = None,
                   project_path: str | None = None, external_key: str | None = None, tags: list[str] | None = None,
                   notes: str | None = None) -> tuple[str, bool]:
    ts = now_iso()
    existing = None
    if external_key:
        existing = conn.execute("SELECT id FROM scripts WHERE external_key = ?", (external_key,)).fetchone()
    if existing:
        sid = existing[0]
        conn.execute("UPDATE scripts SET title=?, title_norm=?, project_id=COALESCE(?, project_id), kind=?, "
                     "parent_id=COALESCE(?, parent_id), season=COALESCE(?, season), number=COALESCE(?, number), "
                     "doc_path=COALESCE(?, doc_path), project_path=COALESCE(?, project_path), "
                     "notes=COALESCE(?, notes), updated_at=? WHERE id=?",
                     (title, norm(title), project_id, kind, parent_id, season, number, doc_path, project_path,
                      notes, ts, sid))
        created = False
    else:
        sid = new_id("scr")
        conn.execute("INSERT INTO scripts (id, project_id, parent_id, title, title_norm, kind, season, number, doc_path, "
                     "project_path, external_key, status, tags_json, notes, archived, created_at, updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'active', ?, ?, 0, ?, ?)",
                     (sid, project_id, parent_id, title, norm(title), kind, season, number, doc_path, project_path,
                      external_key, _json(tags or []), notes, ts, ts))
        created = True
    _reindex(conn, "script", sid, [title, notes, *(tags or []), doc_path])
    return sid, created


def studio_script(action: str, **kw) -> dict[str, Any]:
    if action == "create":
        title = _text(kw.get("title"), "title")
        with connect(True) as conn:
            pid = resolve_project(conn, kw.get("project_id"))
            parent = resolve_script(conn, kw.get("parent_id"))
            sid, _ = _upsert_script(conn, title=title, project_id=pid,
                                    kind=_choice(kw.get("kind"), SCRIPT_KINDS, "kind", "episode"),
                                    parent_id=parent, season=kw.get("season"), number=kw.get("number"),
                                    doc_path=kw.get("doc_path"), project_path=kw.get("project_path"),
                                    external_key=kw.get("external_key"), tags=_str_list(kw.get("tags"), "tags"),
                                    notes=kw.get("notes"))
            out = {"script": _get(conn, "scripts", sid)}
        out["pending_final_sessions"] = _pending_sessions(kw.get("window_id"))
        return out
    if action == "get":
        with connect() as conn:
            return {"script": _get(conn, "scripts", resolve_script(conn, kw.get("script_id"), required=True))}
    if action == "list":
        limit, offset = _limit(kw.get("limit"), kw.get("offset"))
        clauses, params = ["archived = ?"], [1 if kw.get("archived") else 0]
        with connect() as conn:
            if kw.get("project_id"):
                clauses.append("project_id = ?")
                params.append(resolve_project(conn, kw["project_id"]))
            if kw.get("parent_id"):
                clauses.append("parent_id = ?")
                params.append(resolve_script(conn, kw["parent_id"]))
            if kw.get("kind"):
                clauses.append("kind = ?")
                params.append(kw["kind"])
            rows = conn.execute(f"SELECT * FROM scripts WHERE {' AND '.join(clauses)} "
                                "ORDER BY COALESCE(season, 0), COALESCE(number, 0), created_at LIMIT ? OFFSET ?",
                                [*params, limit, offset]).fetchall()
            out = {"scripts": [_row(r) for r in rows]}
        out["pending_final_sessions"] = _pending_sessions(kw.get("window_id"))
        return out
    if action == "update":
        with connect(True) as conn:
            sid = resolve_script(conn, kw.get("script_id"), required=True)
            cur = _get(conn, "scripts", sid)
            title = kw.get("title") or cur["title"]
            tags = _str_list(kw["tags"], "tags") if kw.get("tags") is not None else cur["tags"]
            conn.execute("UPDATE scripts SET title=?, title_norm=?, kind=?, season=?, number=?, doc_path=?, project_path=?, "
                         "status=?, tags_json=?, notes=?, parent_id=?, project_id=?, updated_at=? WHERE id=?",
                         (title, norm(title), _choice(kw.get("kind"), SCRIPT_KINDS, "kind", cur["kind"]),
                          kw.get("season", cur["season"]), kw.get("number", cur["number"]),
                          kw.get("doc_path", cur["doc_path"]), kw.get("project_path", cur["project_path"]),
                          kw.get("status", cur["status"]), _json(tags), kw.get("notes", cur["notes"]),
                          resolve_script(conn, kw["parent_id"]) if kw.get("parent_id") else cur["parent_id"],
                          resolve_project(conn, kw["project_id"]) if kw.get("project_id") else cur["project_id"],
                          now_iso(), sid))
            _reindex(conn, "script", sid, [title, kw.get("notes", cur["notes"]), *tags])
            return {"script": _get(conn, "scripts", sid)}
    if action == "archive":
        with connect(True) as conn:
            sid = resolve_script(conn, kw.get("script_id"), required=True)
            conn.execute("UPDATE scripts SET archived = 1, updated_at = ? WHERE id = ?", (now_iso(), sid))
            return {"script": _get(conn, "scripts", sid)}
    if action == "bind_entity":
        with connect(True) as conn:
            sid = resolve_script(conn, kw.get("script_id"), required=True)
            eid = resolve_entity_id(conn, _text(kw.get("entity"), "entity"))
            default_asset = resolve_asset_id(conn, kw["default_asset"]) if kw.get("default_asset") else None
            conn.execute("INSERT INTO script_entities VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(script_id, entity_id) DO UPDATE "
                         "SET role=COALESCE(excluded.role, role), default_asset_id=COALESCE(excluded.default_asset_id, "
                         "default_asset_id), default_version_id=COALESCE(excluded.default_version_id, default_version_id), "
                         "override_persona=COALESCE(excluded.override_persona, override_persona), "
                         "notes=COALESCE(excluded.notes, notes)",
                         (sid, eid, kw.get("role"), default_asset, kw.get("default_version_id"),
                          kw.get("override_persona"), kw.get("notes"), now_iso()))
            return {"script_id": sid, "entity_id": eid, "bound": True}
    if action == "unbind_entity":
        with connect(True) as conn:
            sid = resolve_script(conn, kw.get("script_id"), required=True)
            eid = resolve_entity_id(conn, _text(kw.get("entity"), "entity"))
            n = conn.execute("DELETE FROM script_entities WHERE script_id = ? AND entity_id = ?", (sid, eid)).rowcount
            return {"script_id": sid, "entity_id": eid, "removed": n}
    if action == "bind_asset":
        with connect(True) as conn:
            sid = resolve_script(conn, kw.get("script_id"), required=True)
            aid = resolve_asset_id(conn, _text(kw.get("asset"), "asset"))
            bind_asset(conn, sid, aid, usage_role=kw.get("usage_role") or "reference", scene_label=kw.get("scene_label"),
                       pinned_version_id=kw.get("pinned_version_id"),
                       selection_state=kw.get("selection_state") or "selected", notes=kw.get("notes"))
            return {"script_id": sid, "asset": _asset_view(conn, aid)}
    if action == "unbind_asset":
        with connect(True) as conn:
            sid = resolve_script(conn, kw.get("script_id"), required=True)
            aid = resolve_asset_id(conn, _text(kw.get("asset"), "asset"))
            sql, params = "DELETE FROM script_assets WHERE script_id = ? AND asset_id = ?", [sid, aid]
            if kw.get("usage_role"):
                sql += " AND usage_role = ?"
                params.append(kw["usage_role"])
            return {"script_id": sid, "asset_id": aid, "removed": conn.execute(sql, params).rowcount}
    if action == "overview":
        return script_overview(kw.get("script_id"), window_id=kw.get("window_id"))
    raise ValueError(f"Unsupported studio_script action: {action}")


def bind_asset(conn, script_id: str, asset_id: str, *, usage_role: str = "reference", scene_label: str | None = None,
               pinned_version_id: str | None = None, selection_state: str = "selected", notes: str | None = None) -> None:
    _choice(selection_state, SELECTION_STATES, "selection_state")
    conn.execute("INSERT INTO script_assets VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(script_id, asset_id, usage_role) "
                 "DO UPDATE SET scene_label=COALESCE(excluded.scene_label, scene_label), "
                 "pinned_version_id=COALESCE(excluded.pinned_version_id, pinned_version_id), "
                 "selection_state=excluded.selection_state, notes=COALESCE(excluded.notes, notes)",
                 (script_id, asset_id, usage_role, scene_label, pinned_version_id, selection_state, notes, now_iso()))


def script_overview(script_ref: str | None, *, window_id: str | None = None) -> dict[str, Any]:
    with connect() as conn:
        sid = resolve_script(conn, script_ref, required=True)
        script = _get(conn, "scripts", sid)
        children = [_row(r) for r in conn.execute("SELECT * FROM scripts WHERE parent_id = ? AND archived = 0 "
                                                  "ORDER BY COALESCE(number, 0)", (sid,))]
        cast = []
        for r in conn.execute("SELECT se.*, e.canonical_name, e.kind, e.aliases_json, e.default_portrait_asset_id, "
                              "e.default_voice_asset_id FROM script_entities se JOIN entities e ON e.id = se.entity_id "
                              "WHERE se.script_id = ?", (sid,)):
            row = dict(r)
            row["aliases"] = _loads(row.pop("aliases_json"), [])
            row["origins"] = [dict(o) for o in conn.execute(
                "SELECT id, title, category FROM assets WHERE entity_id = ? AND asset_tier = 'origin' "
                "AND lifecycle = 'active'", (row["entity_id"],))]
            cast.append(row)
        entity_ids = [c["entity_id"] for c in cast]
        relations = _relations_among(conn, entity_ids, sid) if len(entity_ids) > 1 else []
        assets = []
        for r in conn.execute("SELECT sa.usage_role, sa.scene_label, sa.selection_state, sa.pinned_version_id, a.id "
                              "FROM script_assets sa JOIN assets a ON a.id = sa.asset_id WHERE sa.script_id = ?", (sid,)):
            view = _asset_view(conn, r["id"])
            view.update(usage_role=r["usage_role"], scene_label=r["scene_label"], selection_state=r["selection_state"],
                        pinned_version_id=r["pinned_version_id"],
                        borrowed_from=view["origin_script_id"] if view["origin_script_id"] not in (None, sid) else None)
            assets.append(view)
    out = {
        "script": script,
        "children": children,
        "cast": cast,
        "relations": relations,
        "scenes": [a for a in assets if a.get("category") in ("scene", "场景") or a.get("usage_role") == "scene"],
        "audio": [a for a in assets if a["kind"] == "audio"],
        "assets": assets,
    }
    try:
        import studio_deliverables

        out["finals"] = studio_deliverables.list_finals(script_id=sid)["finals"]
    except Exception:
        out["finals"] = []
    out["pending_final_sessions"] = _pending_sessions(window_id)
    return out


# --------------------------------------------------------------------------------------------------
# Entities
# --------------------------------------------------------------------------------------------------

def _set_aliases(conn, eid: str, names: list[str]) -> None:
    conn.execute("DELETE FROM entity_aliases WHERE entity_id = ?", (eid,))
    for name in names:
        conn.execute("INSERT OR IGNORE INTO entity_aliases VALUES (?,?,?)", (norm(name), eid, name))


def studio_entity(action: str, **kw) -> dict[str, Any]:
    if action == "upsert":
        with connect(True) as conn:
            ts = now_iso()
            eid = None
            if kw.get("entity_id"):
                eid = resolve_entity_id(conn, kw["entity_id"])
            name = kw.get("canonical_name") or kw.get("name")
            aliases = _str_list(kw.get("aliases"), "aliases")
            if eid is None:
                name = _text(name, "canonical_name")
                for candidate in [name, *aliases]:
                    hit = conn.execute("SELECT DISTINCT entity_id FROM entity_aliases WHERE alias_norm = ?",
                                       (norm(candidate),)).fetchall()
                    if len(hit) == 1:
                        eid = hit[0][0]
                        break
            refs = {k: (resolve_asset_id(conn, kw[k]) if kw.get(k) else None)
                    for k in ("default_portrait_asset_id", "default_turnaround_asset_id", "default_voice_asset_id",
                              "default_ambience_asset_id", "theme_asset_id")}
            if eid is None:
                eid = new_id("ent")
                kind = _choice(kw.get("kind"), ENTITY_KINDS, "kind", "character")
                conn.execute("INSERT INTO entities VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (eid, resolve_project(conn, kw.get("project_id")), kind, name,
                              _json(aliases), kw.get("description"), _json(kw.get("attributes") or {}),
                              refs["default_portrait_asset_id"], refs["default_turnaround_asset_id"],
                              refs["default_voice_asset_id"], refs["default_ambience_asset_id"], refs["theme_asset_id"],
                              ts, ts))
                created = True
            else:
                cur = _get(conn, "entities", eid)
                name = name or cur["canonical_name"]
                merged_aliases = _str_list([*cur["aliases"], *aliases], "aliases")
                attrs = {**(cur.get("attributes") or {}), **(kw.get("attributes") or {})}
                conn.execute("UPDATE entities SET canonical_name=?, kind=?, aliases_json=?, description=?, attributes_json=?, "
                             "project_id=COALESCE(?, project_id), "
                             "default_portrait_asset_id=COALESCE(?, default_portrait_asset_id), "
                             "default_turnaround_asset_id=COALESCE(?, default_turnaround_asset_id), "
                             "default_voice_asset_id=COALESCE(?, default_voice_asset_id), "
                             "default_ambience_asset_id=COALESCE(?, default_ambience_asset_id), "
                             "theme_asset_id=COALESCE(?, theme_asset_id), updated_at=? WHERE id=?",
                             (name, _choice(kw.get("kind"), ENTITY_KINDS, "kind", cur["kind"]), _json(merged_aliases),
                              kw.get("description", cur["description"]), _json(attrs),
                              resolve_project(conn, kw.get("project_id")), refs["default_portrait_asset_id"],
                              refs["default_turnaround_asset_id"], refs["default_voice_asset_id"],
                              refs["default_ambience_asset_id"], refs["theme_asset_id"], ts, eid))
                aliases = merged_aliases
                created = False
            _set_aliases(conn, eid, [name, *aliases])
            ent = _get(conn, "entities", eid)
            _reindex(conn, "entity", eid, [ent["canonical_name"], *ent["aliases"], ent["kind"], ent.get("description")])
            return {"entity": ent, "created": created}
    if action == "get":
        with connect() as conn:
            return {"entity": _get(conn, "entities", resolve_entity_id(conn, _text(kw.get("entity"), "entity")))}
    if action == "list":
        limit, offset = _limit(kw.get("limit"), kw.get("offset"))
        clauses, params = ["1=1"], []
        with connect() as conn:
            if kw.get("kind"):
                clauses.append("kind = ?")
                params.append(kw["kind"])
            if kw.get("project_id"):
                clauses.append("(project_id = ? OR project_id IS NULL)")
                params.append(resolve_project(conn, kw["project_id"]))
            if kw.get("script_id"):
                clauses.append("id IN (SELECT entity_id FROM script_entities WHERE script_id = ?)")
                params.append(resolve_script(conn, kw["script_id"]))
            rows = conn.execute(f"SELECT * FROM entities WHERE {' AND '.join(clauses)} ORDER BY canonical_name "
                                "LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
            return {"entities": [_row(r) for r in rows]}
    if action == "resolve":
        name = _text(kw.get("name"), "name")
        with connect() as conn:
            exact = [r[0] for r in conn.execute("SELECT DISTINCT entity_id FROM entity_aliases WHERE alias_norm = ?",
                                                (norm(name),))]
            fuzzy = []
            if not exact:
                like = "%" + norm(name).replace("%", "") + "%"
                fuzzy = [r[0] for r in conn.execute("SELECT DISTINCT entity_id FROM entity_aliases WHERE alias_norm LIKE ? "
                                                    "LIMIT 20", (like,))]
            ids = exact or fuzzy
            return {"query": name, "match": "exact" if exact else ("fuzzy" if fuzzy else "none"),
                    "entities": [_get(conn, "entities", i) for i in ids]}
    if action == "profile":
        with connect() as conn:
            eid = resolve_entity_id(conn, _text(kw.get("entity"), "entity"))
            ent = _get(conn, "entities", eid)
            ent["assets"] = [_asset_view(conn, r[0]) for r in conn.execute(
                "SELECT id FROM assets WHERE entity_id = ? AND lifecycle != 'discarded' ORDER BY asset_tier, created_at",
                (eid,))]
            ent["origins"] = [a for a in ent["assets"] if a["asset_tier"] == "origin"]
            ent["scripts"] = [dict(r) for r in conn.execute(
                "SELECT s.id, s.title, s.kind, se.role, se.default_asset_id, se.override_persona FROM script_entities se "
                "JOIN scripts s ON s.id = se.script_id WHERE se.entity_id = ? ORDER BY s.created_at", (eid,))]
            ent["relations"] = _relations_of(conn, eid)
            return {"entity": ent}
    if action == "delete":
        with connect(True) as conn:
            eid = resolve_entity_id(conn, _text(kw.get("entity"), "entity"))
            if not kw.get("confirm"):
                raise ValueError("Deleting an entity removes its relations and castings; pass confirm=true")
            conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (eid,))
            conn.execute("UPDATE assets SET entity_id = NULL WHERE entity_id = ?", (eid,))
            conn.execute("DELETE FROM entities WHERE id = ?", (eid,))
            return {"deleted": eid}
    raise ValueError(f"Unsupported studio_entity action: {action}")


# --------------------------------------------------------------------------------------------------
# Relations
# --------------------------------------------------------------------------------------------------

def _rel_view(conn, row) -> dict[str, Any]:
    rel = _row(row)
    names = dict(conn.execute("SELECT id, canonical_name FROM entities WHERE id IN (?, ?)",
                              (rel["source_id"], rel["target_id"])).fetchall())
    rel["source_name"] = names.get(rel["source_id"])
    rel["target_name"] = names.get(rel["target_id"])
    rel["secrets_misunderstandings"] = rel.pop("secrets", [])
    return rel


def _effective(rows: list[sqlite3.Row], script_id: str | None) -> list[sqlite3.Row]:
    """Prefer script-specific rows (latest phase) over global baselines, per relation_type."""
    best: dict[str, sqlite3.Row] = {}
    for r in rows:
        if r["status"] != "active":
            continue
        if r["script_id"] not in (None, script_id):
            continue
        key = r["relation_type"]
        cur = best.get(key)
        rank = (1 if r["script_id"] == script_id and script_id else 0, r["phase_order"], r["updated_at"])
        if cur is None or rank > (1 if cur["script_id"] == script_id and script_id else 0, cur["phase_order"],
                                  cur["updated_at"]):
            best[key] = r
    return list(best.values())


def _relations_among(conn, entity_ids: list[str], script_id: str | None) -> list[dict[str, Any]]:
    out = []
    for i, a in enumerate(entity_ids):
        for b in entity_ids[i + 1:]:
            rows = conn.execute("SELECT * FROM entity_relations WHERE (source_id = ? AND target_id = ?) OR "
                                "(source_id = ? AND target_id = ?)", (a, b, b, a)).fetchall()
            for r in _effective(rows, script_id):
                out.append(_rel_view(conn, r))
    return out


def _relations_of(conn, eid: str) -> list[dict[str, Any]]:
    return [_rel_view(conn, r) for r in conn.execute(
        "SELECT * FROM entity_relations WHERE source_id = ? OR target_id = ? ORDER BY phase_order, updated_at",
        (eid, eid))]


def studio_relation(action: str, **kw) -> dict[str, Any]:
    if action == "upsert":
        with connect(True) as conn:
            src = resolve_entity_id(conn, _text(kw.get("source"), "source"))
            tgt = resolve_entity_id(conn, _text(kw.get("target"), "target"))
            if src == tgt:
                raise ValueError("A relation needs two different entities")
            rtype = _text(kw.get("relation_type"), "relation_type")
            sid = resolve_script(conn, kw.get("script_id"))
            ts = now_iso()
            rid = kw.get("relation_id")
            if not rid:
                hit = conn.execute("SELECT id FROM entity_relations WHERE source_id=? AND target_id=? AND relation_type=? "
                                   "AND script_id IS ? AND scene_label IS ? AND phase_order = ?",
                                   (src, tgt, rtype, sid, kw.get("scene_label"), float(kw.get("phase_order") or 0))
                                   ).fetchone()
                rid = hit[0] if hit else None
            values = (kw.get("direction") or "mutual", kw.get("source_attitude"), kw.get("target_attitude"),
                      _json(_str_list(kw.get("secrets_misunderstandings"), "secrets_misunderstandings")),
                      _json(_str_list(kw.get("tension_tags"), "tension_tags")), kw.get("notes"),
                      resolve_project(conn, kw.get("universe_id")), sid, kw.get("scene_label"),
                      float(kw.get("phase_order") or 0), kw.get("status") or "active")
            if rid:
                conn.execute("UPDATE entity_relations SET source_id=?, target_id=?, relation_type=?, direction=?, "
                             "source_attitude=?, target_attitude=?, secrets_json=?, tension_tags_json=?, notes=?, "
                             "universe_id=?, script_id=?, scene_label=?, phase_order=?, status=?, updated_at=? WHERE id=?",
                             (src, tgt, rtype, *values, ts, rid))
            else:
                rid = new_id("rel")
                conn.execute("INSERT INTO entity_relations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (rid, src, tgt, rtype, *values, ts, ts))
            row = conn.execute("SELECT * FROM entity_relations WHERE id = ?", (rid,)).fetchone()
            rel = _rel_view(conn, row)
            _reindex(conn, "relation", rid, [rel["source_name"], rel["target_name"], rtype, rel.get("source_attitude"),
                                             rel.get("target_attitude"), rel.get("notes"), *rel["tension_tags"]])
            return {"relation": rel}
    if action == "get":
        with connect() as conn:
            row = conn.execute("SELECT * FROM entity_relations WHERE id = ?", (kw.get("relation_id"),)).fetchone()
            if row is None:
                raise ValueError("Unknown relation_id")
            return {"relation": _rel_view(conn, row)}
    if action == "list":
        limit, offset = _limit(kw.get("limit"), kw.get("offset"))
        with connect() as conn:
            clauses, params = ["1=1"], []
            if kw.get("entity"):
                eid = resolve_entity_id(conn, kw["entity"])
                clauses.append("(source_id = ? OR target_id = ?)")
                params += [eid, eid]
            if kw.get("script_id"):
                clauses.append("(script_id = ? OR script_id IS NULL)")
                params.append(resolve_script(conn, kw["script_id"]))
            if kw.get("relation_type"):
                clauses.append("relation_type = ?")
                params.append(kw["relation_type"])
            rows = conn.execute(f"SELECT * FROM entity_relations WHERE {' AND '.join(clauses)} "
                                "ORDER BY phase_order, updated_at LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
            return {"relations": [_rel_view(conn, r) for r in rows]}
    if action == "between":
        names = kw.get("entities")
        if not isinstance(names, list) or len(names) < 2:
            raise ValueError("between needs entities: a list of at least two names or ids")
        with connect() as conn:
            ids = [resolve_entity_id(conn, n) for n in names]
            sid = resolve_script(conn, kw.get("script_id"))
            pairs = _relations_among(conn, ids, sid)
            sets = [{r[0] for r in conn.execute("SELECT script_id FROM script_entities WHERE entity_id = ?", (e,))}
                    for e in ids]
            shared = set.intersection(*sets) if sets else set()
            shared_scripts = [dict(r) for r in conn.execute(
                f"SELECT id, title, kind FROM scripts WHERE id IN ({','.join('?' * len(shared))})", list(shared))] \
                if shared else []
            scene_sets = []
            for e in ids:
                scene_sets.append({r[0] for r in conn.execute(
                    "SELECT CASE WHEN source_id = ? THEN target_id ELSE source_id END FROM entity_relations r "
                    "JOIN entities x ON x.id = CASE WHEN r.source_id = ? THEN r.target_id ELSE r.source_id END "
                    "WHERE (source_id = ? OR target_id = ?) AND x.kind = 'scene'", (e, e, e, e))})
            common_scenes = set.intersection(*scene_sets) if scene_sets else set()
            return {
                "entities": [{"id": e, "name": conn.execute("SELECT canonical_name FROM entities WHERE id = ?",
                                                            (e,)).fetchone()[0]} for e in ids],
                "script_id": sid,
                "pairs": pairs,
                "missing_pairs": [[a, b] for i, a in enumerate(ids) for b in ids[i + 1:]
                                  if not any({p["source_id"], p["target_id"]} == {a, b} for p in pairs)],
                "shared_scripts": shared_scripts,
                "shared_scenes": [_get(conn, "entities", s) for s in common_scenes],
            }
    if action == "network":
        depth = kw.get("depth") or 1
        if depth not in (1, 2):
            raise ValueError("depth must be 1 or 2")
        with connect() as conn:
            root = resolve_entity_id(conn, _text(kw.get("entity"), "entity"))
            sid = resolve_script(conn, kw.get("script_id"))
            seen, frontier, edges = {root}, [root], {}
            for _ in range(depth):
                nxt = []
                for e in frontier:
                    rows = conn.execute("SELECT * FROM entity_relations WHERE source_id = ? OR target_id = ?", (e, e)).fetchall()
                    groups: dict[str, list] = {}
                    for r in rows:
                        other = r["target_id"] if r["source_id"] == e else r["source_id"]
                        groups.setdefault(other, []).append(r)
                    for other, rs in groups.items():
                        for r in _effective(rs, sid):
                            edges[r["id"]] = _rel_view(conn, r)
                        if other not in seen:
                            seen.add(other)
                            nxt.append(other)
                frontier = nxt
            nodes = [dict(r) for r in conn.execute(
                f"SELECT id, canonical_name, kind FROM entities WHERE id IN ({','.join('?' * len(seen))})", list(seen))]
            return {"root": root, "depth": depth, "nodes": nodes, "edges": list(edges.values())}
    if action == "timeline":
        with connect() as conn:
            a = resolve_entity_id(conn, _text(kw.get("source"), "source"))
            b = resolve_entity_id(conn, _text(kw.get("target"), "target"))
            rows = conn.execute("SELECT r.* FROM entity_relations r LEFT JOIN scripts s ON s.id = r.script_id "
                                "WHERE (source_id = ? AND target_id = ?) OR (source_id = ? AND target_id = ?) "
                                "ORDER BY r.script_id IS NOT NULL, COALESCE(s.season, 0), COALESCE(s.number, 0), "
                                "r.phase_order, r.updated_at", (a, b, b, a)).fetchall()
            return {"timeline": [_rel_view(conn, r) for r in rows]}
    if action == "delete":
        with connect(True) as conn:
            n = conn.execute("DELETE FROM entity_relations WHERE id = ?", (kw.get("relation_id"),)).rowcount
            conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (kw.get("relation_id"),))
            return {"deleted": n}
    raise ValueError(f"Unsupported studio_relation action: {action}")


# --------------------------------------------------------------------------------------------------
# Assets
# --------------------------------------------------------------------------------------------------

def _fingerprint(conn, path: Path, *, compute_sha: bool = True) -> dict[str, Any]:
    st = path.stat()
    hit = conn.execute("SELECT sha256 FROM asset_versions WHERE path_norm = ? AND size_bytes = ? AND mtime_ns = ? "
                       "AND sha256 IS NOT NULL LIMIT 1", (path_key(path), st.st_size, st.st_mtime_ns)).fetchone()
    sha = hit[0] if hit else (file_sha256(path) if compute_sha else None)
    return {"sha256": sha, "size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns}


def _add_version(conn, asset_id: str, path: Path, *, storage: str = "reference", provenance: dict | None = None,
                 note: str | None = None, parents: list[tuple[str, str]] | None = None, make_current: bool = True,
                 media: dict | None = None) -> str:
    if not path.is_file():
        raise ValueError(f"Asset file does not exist: {path}")
    fp = _fingerprint(conn, path)
    latest = conn.execute("SELECT * FROM asset_versions WHERE asset_id = ? ORDER BY version_no DESC LIMIT 1",
                          (asset_id,)).fetchone()
    if latest is not None and latest["sha256"] == fp["sha256"] and latest["path_norm"] == path_key(path):
        if make_current:
            conn.execute("UPDATE assets SET current_version_id = ?, updated_at = ? WHERE id = ?",
                         (latest["id"], now_iso(), asset_id))
        return latest["id"]
    vno = (latest["version_no"] + 1) if latest is not None else 1
    vid = new_id("ver")
    kind = detect_kind(path)
    blob = None
    method = None
    if storage == "snapshot":
        blob_path = vault_root() / "blobs" / fp["sha256"][:2] / (fp["sha256"] + path.suffix.lower())
        method = clone_or_link(path, blob_path)
        blob = str(blob_path)
    prov = dict(provenance or {})
    if method:
        prov["snapshot_method"] = method
    conn.execute("INSERT INTO asset_versions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?)",
                 (vid, asset_id, vno, str(path), path_key(path), blob, storage, fp["sha256"], fp["size_bytes"],
                  fp["mtime_ns"], path.suffix.lower(), _json({**media_info(path, kind), **(media or {})}),
                  _json(prov), note, now_iso()))
    for parent_vid, relation in parents or []:
        conn.execute("INSERT OR IGNORE INTO lineage_edges VALUES (?,?,?,?)", (parent_vid, vid, relation, now_iso()))
    if latest is not None:
        conn.execute("INSERT OR IGNORE INTO lineage_edges VALUES (?,?,?,?)", (latest["id"], vid, "next_version", now_iso()))
    if make_current:
        conn.execute("UPDATE assets SET current_version_id = ?, updated_at = ? WHERE id = ?", (vid, now_iso(), asset_id))
    return vid


def register_asset(conn, path: str | Path, *, title: str | None = None, asset_tier: str = "working",
                   kind: str | None = None, category: str | None = None, reuse_scope: str | None = None,
                   project_id: str | None = None, script_id: str | None = None, entity: str | None = None,
                   tags: list[str] | None = None, description: str | None = None, storage: str = "reference",
                   provenance: dict | None = None, parents: list[str] | None = None, usage_role: str | None = None,
                   scene_label: str | None = None, media: dict | None = None, dedupe: bool = True) -> tuple[str, str, bool]:
    p = Path(path)
    if not p.is_absolute():
        raise ValueError("Asset path must be absolute")
    p = p.resolve()
    if not p.is_file():
        raise ValueError(f"Asset file does not exist: {p}")
    _choice(asset_tier, ASSET_TIERS, "asset_tier")
    _choice(storage, ("reference", "snapshot"), "storage")
    kind = _choice(kind, ASSET_KINDS, "kind", detect_kind(p))
    if reuse_scope is None:
        reuse_scope = "universe" if asset_tier in ("origin", "variant") else "script_only"
    _choice(reuse_scope, REUSE_SCOPES, "reuse_scope")
    eid = resolve_entity_id(conn, entity) if entity else None
    pid = resolve_project(conn, project_id)
    sid = resolve_script(conn, script_id)
    if sid and not pid:
        pid = conn.execute("SELECT project_id FROM scripts WHERE id = ?", (sid,)).fetchone()[0]
    existing = conn.execute("SELECT asset_id, id FROM asset_versions WHERE path_norm = ? ORDER BY created_at DESC LIMIT 1",
                            (path_key(p),)).fetchone() if dedupe else None
    parent_edges = []
    for ref in parents or []:
        if ref.startswith("ver-"):
            parent_edges.append((ref, "derived_from"))
        else:
            pa = resolve_asset_id(conn, ref)
            cv = conn.execute("SELECT current_version_id FROM assets WHERE id = ?", (pa,)).fetchone()[0]
            if cv:
                parent_edges.append((cv, "derived_from"))
    created = False
    if existing:
        aid = existing[0]
        vid = _add_version(conn, aid, p, storage=storage, provenance=provenance, parents=parent_edges, media=media)
        cur = _get(conn, "assets", aid)
        conn.execute("UPDATE assets SET title=?, category=COALESCE(?, category), entity_id=COALESCE(?, entity_id), "
                     "tags_json=?, description=COALESCE(?, description), updated_at=? WHERE id=?",
                     (title or cur["title"], category, eid, _json(_str_list([*cur["tags"], *(tags or [])], "tags")),
                      description, now_iso(), aid))
    else:
        aid = new_id("ast")
        ts = now_iso()
        conn.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,'active',?,?)",
                     (aid, title or p.stem, asset_tier, kind, category, reuse_scope, pid, sid, eid,
                      _json(_str_list(tags, "tags")), description, ts, ts))
        vid = _add_version(conn, aid, p, storage=storage, provenance=provenance, parents=parent_edges, media=media)
        created = True
    if sid:
        bind_asset(conn, sid, aid, usage_role=usage_role or "reference", scene_label=scene_label)
    a = _get(conn, "assets", aid)
    ent_name = None
    if a.get("entity_id"):
        ent = conn.execute("SELECT canonical_name, aliases_json FROM entities WHERE id = ?", (a["entity_id"],)).fetchone()
        if ent:
            ent_name = " ".join([ent[0], *_loads(ent[1], [])])
    _reindex(conn, "asset", aid, [a["title"], a["category"], a["kind"], a["asset_tier"], *a["tags"], a.get("description"),
                                  ent_name, p.name])
    return aid, vid, created


def studio_asset(action: str, **kw) -> dict[str, Any]:
    if action == "register":
        items = kw.get("items")
        single = items is None
        items = [kw] if single else items
        if not isinstance(items, list) or not items:
            raise ValueError("Provide path (or items: [...]) to register")
        results = []
        with connect(True) as conn:
            for it in items:
                raw_path = _text(it.get("path"), "path")
                if raw_path.lower().startswith(("http://", "https://")):
                    edit_scripts = Path(__file__).resolve().parent / "skills" / "edit-from-source" / "scripts"
                    if str(edit_scripts) not in sys.path:
                        sys.path.insert(0, str(edit_scripts))
                    from media_input import resolve_media_input

                    cached_dl = resolve_media_input(raw_path, label="path")
                    pid_resolved = resolve_project(conn, it.get("project_id"))
                    dest_folder = None
                    if it.get("dest_dir"):
                        dest_folder = Path(str(it["dest_dir"])).expanduser().resolve()
                    elif pid_resolved:
                        prow = _get(conn, "projects", pid_resolved)
                        if prow.get("root_path"):
                            dest_folder = Path(prow["root_path"]).expanduser().resolve() / "assets"
                    if dest_folder is not None:
                        dest_folder.mkdir(parents=True, exist_ok=True)
                        base_name = Path(str(it.get("filename") or it.get("title") or cached_dl.stem)).name
                        if not Path(base_name).suffix:
                            base_name += cached_dl.suffix
                        final_local = dest_folder / base_name
                        if not final_local.exists() or final_local.resolve() != cached_dl.resolve():
                            shutil.copy2(cached_dl, final_local)
                        raw_path = str(final_local)
                    else:
                        raw_path = str(cached_dl)
                aid, vid, created = register_asset(
                    conn, raw_path, title=it.get("title"),
                    asset_tier=it.get("asset_tier") or "working", kind=it.get("kind"), category=it.get("category"),
                    reuse_scope=it.get("reuse_scope"), project_id=it.get("project_id"), script_id=it.get("script_id"),
                    entity=it.get("entity"), tags=it.get("tags"), description=it.get("description"),
                    storage=it.get("storage") or "reference", provenance=it.get("provenance"),
                    parents=it.get("parents"), usage_role=it.get("usage_role"), scene_label=it.get("scene_label"))
                results.append({**_asset_view(conn, aid), "created": created, "version_id": vid})
        return results[0] if single else {"assets": results}
    if action == "add_version":
        with connect(True) as conn:
            aid = resolve_asset_id(conn, _text(kw.get("asset"), "asset"))
            p = Path(_text(kw.get("path"), "path")).resolve()
            parents = [(resolve_version(conn, r), "derived_from") for r in kw.get("parents") or []]
            vid = _add_version(conn, aid, p, storage=kw.get("storage") or "reference", provenance=kw.get("provenance"),
                               note=kw.get("note"), parents=parents, make_current=kw.get("make_current", True))
            return {**_asset_view(conn, aid, with_versions=True), "version_id": vid}
    if action == "get":
        with connect() as conn:
            return {"asset": _asset_view(conn, resolve_asset_id(conn, _text(kw.get("asset"), "asset")), with_versions=True)}
    if action == "versions":
        with connect() as conn:
            aid = resolve_asset_id(conn, _text(kw.get("asset"), "asset"))
            return {"asset_id": aid, "versions": _asset_view(conn, aid, with_versions=True)["versions"]}
    if action == "update":
        with connect(True) as conn:
            aid = resolve_asset_id(conn, _text(kw.get("asset"), "asset"))
            cur = _get(conn, "assets", aid)
            tier = _choice(kw.get("asset_tier"), ASSET_TIERS, "asset_tier", cur["asset_tier"])
            if cur["asset_tier"] == "origin" and tier != "origin" and not kw.get("confirm_origin"):
                raise ValueError("This asset is a protected origin master; pass confirm_origin=true to demote it")
            tags = _str_list(kw["tags"], "tags") if kw.get("tags") is not None else cur["tags"]
            eid = resolve_entity_id(conn, kw["entity"]) if kw.get("entity") else cur["entity_id"]
            conn.execute("UPDATE assets SET title=?, asset_tier=?, kind=?, category=?, reuse_scope=?, entity_id=?, tags_json=?, "
                         "description=?, updated_at=? WHERE id=?",
                         (kw.get("title") or cur["title"], tier, _choice(kw.get("kind"), ASSET_KINDS, "kind", cur["kind"]),
                          kw.get("category", cur["category"]),
                          _choice(kw.get("reuse_scope"), REUSE_SCOPES, "reuse_scope", cur["reuse_scope"]),
                          eid, _json(tags), kw.get("description", cur["description"]), now_iso(), aid))
            a = _get(conn, "assets", aid)
            _reindex(conn, "asset", aid, [a["title"], a["category"], a["kind"], a["asset_tier"], *a["tags"],
                                          a.get("description")])
            return {"asset": _asset_view(conn, aid)}
    if action == "set_current":
        with connect(True) as conn:
            vid = resolve_version(conn, _text(kw.get("version_id"), "version_id"))
            aid = conn.execute("SELECT asset_id FROM asset_versions WHERE id = ?", (vid,)).fetchone()[0]
            conn.execute("UPDATE assets SET current_version_id = ?, updated_at = ? WHERE id = ?", (vid, now_iso(), aid))
            return {"asset": _asset_view(conn, aid)}
    if action == "mark":
        lifecycle = _choice(kw.get("lifecycle"), LIFECYCLES, "lifecycle")
        with connect(True) as conn:
            aid = resolve_asset_id(conn, _text(kw.get("asset"), "asset"))
            cur = _get(conn, "assets", aid)
            if cur["asset_tier"] == "origin" and lifecycle != "active" and not kw.get("confirm_origin"):
                raise ValueError("Protected origin master: pass confirm_origin=true to archive or discard it")
            usage = _usage(conn, aid)
            if lifecycle == "discarded" and usage["total_references"] and not kw.get("force"):
                raise ValueError(f"Asset is still referenced {usage['total_references']} time(s); pass force=true")
            conn.execute("UPDATE assets SET lifecycle = ?, updated_at = ? WHERE id = ?", (lifecycle, now_iso(), aid))
            return {"asset": _asset_view(conn, aid)}
    if action == "lineage":
        raw_ref = _text(kw.get("asset") or kw.get("version_id") or kw.get("path"), "asset")
        depth = int(kw.get("depth") or 6)
        with connect() as conn:
            vid = None
            target_path: Path | None = None
            p_cand = Path(raw_ref).expanduser()
            if p_cand.is_absolute():
                target_path = p_cand.resolve() if p_cand.exists() else p_cand
                row_p = conn.execute(
                    "SELECT id FROM asset_versions WHERE path_norm = ? ORDER BY version_no DESC LIMIT 1",
                    (path_key(target_path),),
                ).fetchone()
                if row_p:
                    vid = row_p[0]
            else:
                try:
                    vid = resolve_version(conn, raw_ref)
                    vrow = conn.execute("SELECT path FROM asset_versions WHERE id = ?", (vid,)).fetchone()
                    if vrow and vrow[0]:
                        target_path = Path(vrow[0])
                except ValueError:
                    vid = None

            out_lin: dict[str, Any] = (
                lineage(conn, vid, depth=depth)
                if vid is not None
                else {"version_id": None, "ancestors": [], "descendants": []}
            )
            if vid is not None:
                p_row = conn.execute("SELECT provenance_json FROM asset_versions WHERE id = ?", (vid,)).fetchone()
                if p_row and p_row[0]:
                    saved_prov = _loads(p_row[0], {})
                    if isinstance(saved_prov, dict) and saved_prov.get("source_lineage"):
                        out_lin["source_lineage"] = saved_prov["source_lineage"]

            if target_path is not None and "source_lineage" not in out_lin:
                try:
                    import studio_deliverables

                    traced = studio_deliverables.resolve_deliverable_ancestry(conn, [target_path])
                    if traced.get("tracked"):
                        out_lin["source_lineage"] = traced
                except Exception:
                    pass
            return out_lin
    if action == "origins":
        with connect() as conn:
            clauses, params = ["a.asset_tier = 'origin'", "a.lifecycle = 'active'"], []
            if kw.get("entity"):
                clauses.append("a.entity_id = ?")
                params.append(resolve_entity_id(conn, kw["entity"]))
            if kw.get("category"):
                clauses.append("a.category = ?")
                params.append(kw["category"])
            if kw.get("kind"):
                clauses.append("a.kind = ?")
                params.append(kw["kind"])
            rows = conn.execute(f"SELECT a.id FROM assets a WHERE {' AND '.join(clauses)} ORDER BY a.updated_at DESC",
                                params).fetchall()
            return {"origins": [_asset_view(conn, r[0]) for r in rows]}
    if action == "usage":
        with connect() as conn:
            return _usage(conn, resolve_asset_id(conn, _text(kw.get("asset"), "asset")))
    if action == "verify":
        with connect(True) as conn:
            return verify_assets(conn, [resolve_asset_id(conn, a) for a in (kw.get("assets") or [])] or None,
                                 deep=bool(kw.get("deep")))
    if action == "pack":
        return pack_assets(kw.get("assets") or [], kw.get("output"), columns=kw.get("columns") or 4,
                           thumb_width=kw.get("thumb_width") or 320)
    raise ValueError(f"Unsupported studio_asset action: {action}")


def resolve_version(conn, ref: str) -> str:
    row = conn.execute("SELECT id FROM asset_versions WHERE id = ?", (ref,)).fetchone()
    if row:
        return row[0]
    aid = resolve_asset_id(conn, ref)
    cv = conn.execute("SELECT current_version_id FROM assets WHERE id = ?", (aid,)).fetchone()[0]
    if not cv:
        raise ValueError(f"Asset has no current version: {ref}")
    return cv


def lineage(conn, vid: str, depth: int = 6) -> dict[str, Any]:
    def walk(start: str, up: bool) -> list[dict[str, Any]]:
        out, frontier, seen = [], [start], {start}
        for level in range(1, depth + 1):
            nxt = []
            for v in frontier:
                q = ("SELECT parent_version_id AS other, relation FROM lineage_edges WHERE child_version_id = ?" if up else
                     "SELECT child_version_id AS other, relation FROM lineage_edges WHERE parent_version_id = ?")
                for r in conn.execute(q, (v,)):
                    if r["other"] in seen:
                        continue
                    seen.add(r["other"])
                    nxt.append(r["other"])
                    ver = conn.execute("SELECT v.id, v.asset_id, v.version_no, v.path, a.title, a.asset_tier FROM "
                                       "asset_versions v JOIN assets a ON a.id = v.asset_id WHERE v.id = ?",
                                       (r["other"],)).fetchone()
                    if ver:
                        out.append({**dict(ver), "relation": r["relation"], "level": level, "via": v})
            frontier = nxt
        return out

    return {"version_id": vid, "ancestors": walk(vid, True), "descendants": walk(vid, False)}


def _usage(conn, aid: str) -> dict[str, Any]:
    scripts = [dict(r) for r in conn.execute(
        "SELECT sa.script_id, s.title, sa.usage_role, sa.scene_label, sa.selection_state FROM script_assets sa "
        "JOIN scripts s ON s.id = sa.script_id WHERE sa.asset_id = ?", (aid,))]
    collections = [dict(r) for r in conn.execute(
        "SELECT c.id, c.name FROM collection_items ci JOIN collections c ON c.id = ci.collection_id WHERE ci.asset_id = ?",
        (aid,))]
    prompts = [dict(r) for r in conn.execute("SELECT prompt_path, slot_tag, version_id FROM prompt_links WHERE asset_id = ?",
                                             (aid,))]
    defaults = [dict(r) for r in conn.execute(
        "SELECT id, canonical_name FROM entities WHERE ? IN (default_portrait_asset_id, default_turnaround_asset_id, "
        "default_voice_asset_id, default_ambience_asset_id, theme_asset_id)", (aid,))]
    children = conn.execute("SELECT COUNT(*) FROM lineage_edges e JOIN asset_versions v ON v.id = e.parent_version_id "
                            "WHERE v.asset_id = ? AND e.relation != 'next_version'", (aid,)).fetchone()[0]
    extra: dict[str, Any] = {}
    for hook in _USAGE_HOOKS:
        try:
            extra.update(hook(conn, aid) or {})
        except sqlite3.Error:
            pass
    total = len(scripts) + len(collections) + len(prompts) + len(defaults) + sum(
        len(v) for v in extra.values() if isinstance(v, list))
    tier = conn.execute("SELECT asset_tier, reuse_scope FROM assets WHERE id = ?", (aid,)).fetchone()
    return {"asset_id": aid, "scripts": scripts, "collections": collections, "prompt_links": prompts,
            "entity_defaults": defaults, "derived_children": children, **extra, "total_references": total,
            "script_count": len({s["script_id"] for s in scripts}),
            "protected": bool(tier and (tier[0] == "origin" or tier[1] in ("global", "universe")) or
                              len({s["script_id"] for s in scripts}) > 1)}


_USAGE_HOOKS: list = []


def register_usage_hook(fn) -> None:
    if fn not in _USAGE_HOOKS:
        _USAGE_HOOKS.append(fn)


def usage_for_path(path: str | Path) -> dict[str, Any] | None:
    """Return usage + protection for the asset owning ``path`` (used by cleanup gates)."""
    with connect() as conn:
        row = conn.execute("SELECT asset_id FROM asset_versions WHERE path_norm = ? OR blob_path = ? LIMIT 1",
                           (path_key(path), str(path))).fetchone()
        if not row:
            return None
        return _usage(conn, row[0])


def verify_assets(conn, asset_ids: list[str] | None, *, deep: bool = False) -> dict[str, Any]:
    if asset_ids is None:
        rows = conn.execute("SELECT v.* FROM assets a JOIN asset_versions v ON v.id = a.current_version_id "
                            "WHERE a.lifecycle = 'active'").fetchall()
    else:
        rows = conn.execute(f"SELECT v.* FROM assets a JOIN asset_versions v ON v.id = a.current_version_id "
                            f"WHERE a.id IN ({','.join('?' * len(asset_ids))})", asset_ids).fetchall()
    report = {"ok": 0, "missing": [], "changed": [], "relinked_from_blob": []}
    for v in rows:
        path = Path(v["path"])
        if not path.is_file():
            if v["blob_path"] and os.path.isfile(v["blob_path"]):
                report["relinked_from_blob"].append({"version_id": v["id"], "blob_path": v["blob_path"]})
                continue
            report["missing"].append({"asset_id": v["asset_id"], "version_id": v["id"], "path": v["path"]})
            continue
        st = path.stat()
        changed = st.st_size != v["size_bytes"] or (deep and file_sha256(path) != v["sha256"]) or (
            not deep and st.st_mtime_ns != v["mtime_ns"] and file_sha256(path) != v["sha256"])
        if changed:
            report["changed"].append({"asset_id": v["asset_id"], "version_id": v["id"], "path": v["path"]})
        else:
            report["ok"] += 1
            if st.st_mtime_ns != v["mtime_ns"]:
                conn.execute("UPDATE asset_versions SET mtime_ns = ? WHERE id = ?", (st.st_mtime_ns, v["id"]))
    return report


def pack_assets(refs: list[str], output: str | None, *, columns: int = 4, thumb_width: int = 320) -> dict[str, Any]:
    """Build an ordered reference pack and, for images, a contact sheet PNG with FFmpeg tile."""
    if not refs:
        raise ValueError("assets must list at least one asset")
    with connect() as conn:
        items = []
        for i, ref in enumerate(refs, 1):
            aid = resolve_asset_id(conn, ref)
            a = _asset_view(conn, aid)
            items.append({"slot": i, "asset_id": aid, "title": a["title"], "kind": a["kind"],
                          "path": (a["current_version"] or {}).get("live_path"),
                          "version_id": (a["current_version"] or {}).get("id")})
    result: dict[str, Any] = {"items": items}
    images = [it["path"] for it in items if it["kind"] == "image" and it["path"]]
    if output and images:
        out = Path(output)
        if not out.is_absolute() or out.suffix.lower() not in (".webp", ".png", ".jpg", ".jpeg"):
            raise ValueError("output must be an absolute .webp/.jpg/.png path")
        if out.exists():
            raise ValueError("output already exists")
        try:
            import imageio_ffmpeg

            ffmpeg = os.environ.get("FFMPEG_BINARY") or imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
        if not ffmpeg:
            result["contact_sheet_error"] = "FFmpeg unavailable"
            return result
        import subprocess

        cols = max(1, min(columns, len(images)))
        rows = (len(images) + cols - 1) // cols
        h = int(thumb_width * 9 / 16) // 2 * 2
        inputs, chains = [], []
        for i, img in enumerate(images):
            inputs += ["-i", img]
            chains.append(f"[{i}:v]scale={thumb_width}:{h}:force_original_aspect_ratio=decrease,"
                          f"pad={thumb_width}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=rgb24[t{i}]")
        layout = "|".join(f"{(i % cols) * thumb_width}_{(i // cols) * h}" for i in range(len(images)))
        if len(images) == 1:
            graph = ";".join(chains) + ";[t0]null[out]"
        else:
            graph = ";".join(chains) + ";" + "".join(f"[t{i}]" for i in range(len(images))) + \
                f"xstack=inputs={len(images)}:layout={layout}:fill=black[out]"
        codec_args: list[str] = []
        ext = out.suffix.lower()
        if ext == ".webp":
            codec_args = ["-quality", "92"]
        elif ext in (".jpg", ".jpeg"):
            codec_args = ["-q:v", "2"]
        proc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *inputs,
                               "-filter_complex", graph, "-map", "[out]", "-frames:v", "1", *codec_args, str(out)],
                              capture_output=True, timeout=60)
        if proc.returncode == 0:
            result.update(contact_sheet=str(out), columns=cols, rows=rows)
        else:
            result["contact_sheet_error"] = proc.stderr.decode("utf-8", "replace")[-400:]
    return result


# --------------------------------------------------------------------------------------------------
# Collections
# --------------------------------------------------------------------------------------------------

def studio_collection(action: str, **kw) -> dict[str, Any]:
    def view(conn, cid):
        c = _get(conn, "collections", cid)
        c["items"] = [{**dict(r), "asset": _asset_view(conn, r["asset_id"])} for r in conn.execute(
            "SELECT * FROM collection_items WHERE collection_id = ? ORDER BY position", (cid,))]
        return c

    if action == "create":
        with connect(True) as conn:
            cid = new_id("col")
            ts = now_iso()
            conn.execute("INSERT INTO collections VALUES (?,?,?,?,?,?,?)",
                         (cid, _text(kw.get("name"), "name"), resolve_project(conn, kw.get("project_id")),
                          resolve_script(conn, kw.get("script_id")), kw.get("description"), ts, ts))
            _reindex(conn, "collection", cid, [kw.get("name"), kw.get("description")])
            if kw.get("assets"):
                _add_items(conn, cid, kw["assets"])
            return {"collection": view(conn, cid)}
    if action == "get":
        with connect() as conn:
            return {"collection": view(conn, _text(kw.get("collection_id"), "collection_id"))}
    if action == "list":
        with connect() as conn:
            clauses, params = ["1=1"], []
            if kw.get("script_id"):
                clauses.append("script_id = ?")
                params.append(resolve_script(conn, kw["script_id"]))
            rows = conn.execute(f"SELECT c.*, (SELECT COUNT(*) FROM collection_items i WHERE i.collection_id = c.id) AS "
                                f"item_count FROM collections c WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC",
                                params).fetchall()
            return {"collections": [dict(r) for r in rows]}
    if action == "add_items":
        with connect(True) as conn:
            cid = _text(kw.get("collection_id"), "collection_id")
            _get(conn, "collections", cid)
            _add_items(conn, cid, kw.get("assets") or [])
            return {"collection": view(conn, cid)}
    if action == "remove_items":
        with connect(True) as conn:
            cid = _text(kw.get("collection_id"), "collection_id")
            for ref in kw.get("assets") or []:
                conn.execute("DELETE FROM collection_items WHERE collection_id = ? AND asset_id = ?",
                             (cid, resolve_asset_id(conn, ref)))
            return {"collection": view(conn, cid)}
    if action == "reorder":
        with connect(True) as conn:
            cid = _text(kw.get("collection_id"), "collection_id")
            for pos, ref in enumerate(kw.get("assets") or [], 1):
                conn.execute("UPDATE collection_items SET position = ? WHERE collection_id = ? AND asset_id = ?",
                             (pos, cid, resolve_asset_id(conn, ref)))
            return {"collection": view(conn, cid)}
    if action == "update":
        with connect(True) as conn:
            cid = _text(kw.get("collection_id"), "collection_id")
            cur = _get(conn, "collections", cid)
            conn.execute("UPDATE collections SET name=?, description=?, updated_at=? WHERE id=?",
                         (kw.get("name") or cur["name"], kw.get("description", cur["description"]), now_iso(), cid))
            return {"collection": view(conn, cid)}
    if action == "delete":
        with connect(True) as conn:
            cid = _text(kw.get("collection_id"), "collection_id")
            conn.execute("DELETE FROM collections WHERE id = ?", (cid,))
            conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (cid,))
            return {"deleted": cid}
    raise ValueError(f"Unsupported studio_collection action: {action}")


def _add_items(conn, cid: str, refs: list) -> None:
    pos = conn.execute("SELECT COALESCE(MAX(position), 0) FROM collection_items WHERE collection_id = ?", (cid,)).fetchone()[0]
    for ref in refs:
        note = None
        if isinstance(ref, dict):
            note, ref = ref.get("note"), ref.get("asset")
        aid = resolve_asset_id(conn, ref)
        pos += 1
        conn.execute("INSERT OR IGNORE INTO collection_items VALUES (?,?,NULL,?,?)", (cid, aid, pos, note))
    conn.execute("UPDATE collections SET updated_at = ? WHERE id = ?", (now_iso(), cid))


# --------------------------------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------------------------------

def _prompt_search_view(conn: sqlite3.Connection, prompt_path: str) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM prompt_links WHERE prompt_path = ? ORDER BY slot_tag", (prompt_path,)).fetchall()
    return {
        "ref_id": prompt_ref_id(prompt_path),
        "prompt_path": prompt_path,
        "title": Path(prompt_path).stem,
        "slot_tags": [r["slot_tag"] for r in rows],
        "asset_ids": sorted({r["asset_id"] for r in rows if r["asset_id"]}),
        "updated_at": max((r["updated_at"] for r in rows), default=None),
    }


def studio_search(query: str | None = None, *, types: list[str] | None = None, asset_tier: str | None = None,
                  kind: str | None = None, category: str | None = None, reuse_scope: str | None = None,
                  entity: str | None = None, script_id: str | None = None, scope: str | None = None,
                  exclude_script_id: str | None = None, co_appears_with: list[str] | None = None,
                  project_id: str | None = None, tags: list[str] | None = None, include_inactive: bool = False,
                  limit: int = 30, offset: int = 0) -> dict[str, Any]:
    """Search the vault. ``scope=None`` keeps the historical behavior (equivalent to ``scope="all"``).

    Additional ``scope`` values: ``"prompts"`` searches only indexed prompt Markdown documents and returns them
    under ``out["prompts"]``; an FTS ref_kind (asset/entity/script/relation/collection/project) restricts the
    full-text matches to that kind.
    """
    limit, offset = _limit(limit, offset, maximum=200)
    scope = "all" if scope is None else scope
    prompt_scope = scope in ("prompts", "prompt")
    ref_kind_scope = scope if (not prompt_scope and scope in FTS_REF_KINDS) else None
    if not prompt_scope and ref_kind_scope is None:
        _choice(scope, SEARCH_SCOPES, "scope")
    types = types or ["asset", "entity", "script"]
    out: dict[str, Any] = {"query": query, "scope": scope}
    with connect() as conn:
        sid = resolve_script(conn, script_id)
        if scope in ("current_script", "universe") and not sid:
            raise ValueError(f"scope={scope} needs script_id")
        if prompt_scope:
            matched = set(fts_ids(conn, query, ["prompt"], limit=5000)) if query else None
            if matched is None:
                rows = conn.execute("SELECT prompt_path, MAX(updated_at) AS ts FROM prompt_links GROUP BY prompt_path "
                                    "ORDER BY ts DESC, prompt_path LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            else:
                keys = [rid[len(PROMPT_REF_PREFIX):] for rid in matched if rid.startswith(PROMPT_REF_PREFIX)]
                rows = [] if not keys else conn.execute(
                    "SELECT prompt_path, MAX(updated_at) AS ts FROM prompt_links "
                    "WHERE prompt_path IN (SELECT value FROM json_each(?)) GROUP BY prompt_path "
                    "ORDER BY ts DESC, prompt_path LIMIT ? OFFSET ?",
                    (json.dumps(keys), limit, offset)).fetchall()
            out["prompts"] = [_prompt_search_view(conn, r["prompt_path"]) for r in rows]
            return out
        matched = set(fts_ids(conn, query, [ref_kind_scope] if ref_kind_scope else None, limit=5000)) if query else None
        if "asset" in types:
            clauses, params = [], []
            if not include_inactive:
                clauses.append("a.lifecycle = 'active'")
            for col, val in (("asset_tier", asset_tier), ("kind", kind), ("category", category),
                             ("reuse_scope", reuse_scope)):
                if val:
                    clauses.append(f"a.{col} = ?")
                    params.append(val)
            if entity:
                clauses.append("a.entity_id = ?")
                params.append(resolve_entity_id(conn, entity))
            if project_id:
                clauses.append("(a.project_id = ? OR a.reuse_scope = 'global')")
                params.append(resolve_project(conn, project_id))
            if scope == "current_script":
                clauses.append("a.id IN (SELECT asset_id FROM script_assets WHERE script_id = ?)")
                params.append(sid)
            elif scope == "universe":
                pid = conn.execute("SELECT project_id FROM scripts WHERE id = ?", (sid,)).fetchone()[0]
                clauses.append("(a.reuse_scope = 'global' OR a.project_id IS ? OR a.id IN (SELECT sa.asset_id FROM "
                               "script_assets sa JOIN scripts s ON s.id = sa.script_id WHERE s.project_id IS ?))")
                params += [pid, pid]
            elif scope == "reusable":
                clauses.append("a.reuse_scope IN ('global', 'universe') AND a.asset_tier != 'working'")
            if exclude_script_id:
                clauses.append("a.id NOT IN (SELECT asset_id FROM script_assets WHERE script_id = ?)")
                params.append(resolve_script(conn, exclude_script_id))
            if co_appears_with:
                ids = [resolve_entity_id(conn, n) for n in co_appears_with]
                sub = " INTERSECT ".join(["SELECT script_id FROM script_entities WHERE entity_id = ?"] * len(ids))
                clauses.append(f"(a.entity_id IN ({','.join('?' * len(ids))}) OR a.id IN (SELECT asset_id FROM "
                               f"script_assets WHERE script_id IN ({sub})))")
                params += ids + ids
            for tag in _str_list(tags, "tags"):
                clauses.append("a.tags_json LIKE ?")
                params.append('%"' + tag + '"%')
            where = " AND ".join(clauses) or "1=1"
            if matched is not None:
                ids = [i for i in matched if i.startswith("ast-")]
                if not ids:
                    rows = []
                else:
                    rows = conn.execute(f"SELECT a.id FROM assets a WHERE {where} AND a.id IN "
                                        f"(SELECT value FROM json_each(?)) ORDER BY a.updated_at DESC LIMIT ? OFFSET ?",
                                        [*params, json.dumps(ids), limit, offset]).fetchall()
            else:
                rows = conn.execute(f"SELECT a.id FROM assets a WHERE {where} ORDER BY a.updated_at DESC LIMIT ? OFFSET ?",
                                    [*params, limit, offset]).fetchall()
            assets = []
            for r in rows:
                v = _asset_view(conn, r[0])
                titles = dict(conn.execute("SELECT id, title FROM scripts WHERE id IN (SELECT value FROM json_each(?))",
                                           (json.dumps(v["script_ids"]),)).fetchall())
                v["used_in"] = [{"script_id": s, "title": titles.get(s)} for s in v["script_ids"]]
                if v.get("origin_script_id"):
                    v["origin_script_title"] = conn.execute("SELECT title FROM scripts WHERE id = ?",
                                                            (v["origin_script_id"],)).fetchone()
                    v["origin_script_title"] = v["origin_script_title"][0] if v["origin_script_title"] else None
                assets.append(v)
            out["assets"] = assets
        if "entity" in types:
            if matched is not None:
                ids = [i for i in matched if i.startswith("ent-")]
                out["entities"] = [_get(conn, "entities", i) for i in ids[:limit]]
            elif entity is None:
                out["entities"] = []
        if "script" in types:
            if matched is not None:
                ids = [i for i in matched if i.startswith("scr-")]
                out["scripts"] = [_get(conn, "scripts", i) for i in ids[:limit]]
        if "relation" in types and matched is not None:
            out["relations"] = [_rel_view(conn, conn.execute("SELECT * FROM entity_relations WHERE id = ?", (i,)).fetchone())
                                for i in matched if i.startswith("rel-")][:limit]
        if ref_kind_scope in ("collection", "project") and matched is not None:
            prefix, table = (("col-", "collections") if ref_kind_scope == "collection"
                             else ("prj-", "projects"))
            ids = [i for i in matched if i.startswith(prefix)]
            out[table] = [dict(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE id IN ({','.join('?' * len(ids))})", ids)] if ids else []
        for hook in _SEARCH_HOOKS:
            try:
                out.update(hook(conn, matched, types, limit) or {})
            except sqlite3.Error:
                pass
    return out


_SEARCH_HOOKS: list = []


def register_search_hook(fn) -> None:
    if fn not in _SEARCH_HOOKS:
        _SEARCH_HOOKS.append(fn)


# --------------------------------------------------------------------------------------------------
# Prompt links (bidirectional with <prompt>.assets.json)
# --------------------------------------------------------------------------------------------------

def prompt_ref_id(prompt_path: str | Path) -> str:
    """Stable vault_fts ref_id for a prompt Markdown document (never collides with ast-/ent-/scr-/rel- ids)."""
    return PROMPT_REF_PREFIX + path_key(prompt_path)


def _drop_prompt_doc(conn: sqlite3.Connection, prompt_path: str | Path) -> None:
    conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (prompt_ref_id(prompt_path),))


def _index_prompt_doc(conn: sqlite3.Connection, prompt_path: str | Path) -> str | None:
    """(Re)index one prompt Markdown document under ref_kind='prompt'; drop the entry when the file is unreadable."""
    rid = prompt_ref_id(prompt_path)
    doc_path = Path(prompt_path)
    try:
        body = doc_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (rid,))
        return None
    _reindex(conn, "prompt", rid, [doc_path.stem, body[:_PROMPT_INDEX_MAX_CHARS]])
    return rid


def refresh_prompt_index(prompt_path: str | Path | None = None) -> dict[str, Any]:
    """Backfill/reconcile vault_fts rows for prompt_links prompt documents.

    With ``prompt_path`` only that document is refreshed; otherwise every prompt referenced by prompt_links is
    re-indexed and orphan ``ref_kind='prompt'`` rows (unlinked or deleted Markdown) are pruned.
    """
    with connect(True) as conn:
        if prompt_path is not None:
            keys = [path_key(prompt_path)]
        else:
            keys = [r[0] for r in conn.execute("SELECT DISTINCT prompt_path FROM prompt_links")]
        indexed, unlinked, missing = [], [], []
        for key in keys:
            linked = conn.execute("SELECT 1 FROM prompt_links WHERE prompt_path = ? LIMIT 1", (key,)).fetchone()
            if not linked:
                _drop_prompt_doc(conn, key)
                unlinked.append(key)
                continue
            if _index_prompt_doc(conn, key):
                indexed.append(key)
            else:
                missing.append(key)
        orphans: list[str] = []
        if prompt_path is None:
            known = {prompt_ref_id(k) for k in keys}
            orphans = [r[0] for r in conn.execute("SELECT ref_id FROM vault_fts WHERE ref_kind = 'prompt'")
                       if r[0] not in known]
            for rid in orphans:
                conn.execute("DELETE FROM vault_fts WHERE ref_id = ?", (rid,))
        return {"indexed": indexed, "unlinked": unlinked, "missing_files": missing, "orphans_removed": orphans}


def sync_prompt_links(prompt_path: str, slots: list[dict[str, Any]], *, script_id: str | None = None,
                      register_missing: bool = True) -> dict[str, Any]:
    """Mirror a prompt binding manifest into the vault and report slots whose asset has a newer version."""
    outdated, linked = [], []
    with connect(True) as conn:
        sid = None
        try:
            sid = resolve_script(conn, script_id)
        except ValueError:
            sid = None
        keep = set()
        for slot in slots:
            tag = slot.get("tag")
            path = slot.get("path")
            if not tag:
                continue
            keep.add(tag)
            aid, vid = slot.get("vault_asset_id"), slot.get("vault_version_id")
            if not aid and path and os.path.isabs(path) and os.path.isfile(path):
                row = conn.execute("SELECT asset_id, id FROM asset_versions WHERE path_norm = ? ORDER BY version_no DESC "
                                   "LIMIT 1", (path_key(path),)).fetchone()
                if row:
                    aid, vid = row[0], row[1]
                elif register_missing:
                    aid, vid, _ = register_asset(conn, path, asset_tier="working", script_id=sid,
                                                 entity=None, usage_role="prompt_reference",
                                                 category=slot.get("category"))
            if aid and not vid:
                vid = conn.execute("SELECT current_version_id FROM assets WHERE id = ?", (aid,)).fetchone()[0]
            conn.execute("INSERT INTO prompt_links VALUES (?,?,?,?,?,?) ON CONFLICT(prompt_path, slot_tag) DO UPDATE SET "
                         "asset_id=excluded.asset_id, version_id=excluded.version_id, file_sha256=excluded.file_sha256, "
                         "updated_at=excluded.updated_at",
                         (path_key(prompt_path), tag, aid, vid, slot.get("sha256"), now_iso()))
            if aid:
                linked.append({"tag": tag, "asset_id": aid, "version_id": vid})
                cur = conn.execute("SELECT a.current_version_id, v.version_no, v.path FROM assets a JOIN asset_versions v "
                                   "ON v.id = a.current_version_id WHERE a.id = ?", (aid,)).fetchone()
                if cur and vid and cur[0] != vid:
                    old = conn.execute("SELECT version_no FROM asset_versions WHERE id = ?", (vid,)).fetchone()
                    outdated.append({"tag": tag, "asset_id": aid, "bound_version": f"v{old[0]}" if old else vid,
                                     "current_version": f"v{cur[1]}", "current_path": cur[2]})
        prompt_key = path_key(prompt_path)
        stale = [r[0] for r in conn.execute("SELECT slot_tag FROM prompt_links WHERE prompt_path = ?",
                                            (prompt_key,)) if r[0] not in keep]
        for tag in stale:
            conn.execute("DELETE FROM prompt_links WHERE prompt_path = ? AND slot_tag = ?", (prompt_key, tag))
        # Keep the prompt Markdown document indexed alongside its prompt_links rows (drop it once fully unlinked).
        if conn.execute("SELECT 1 FROM prompt_links WHERE prompt_path = ? LIMIT 1", (prompt_key,)).fetchone():
            _index_prompt_doc(conn, prompt_key)
        else:
            _drop_prompt_doc(conn, prompt_key)
    return {"linked": linked, "outdated_assets": outdated}


# --------------------------------------------------------------------------------------------------
# Scanning existing folders
# --------------------------------------------------------------------------------------------------

def scan_folder(root_path: str | None, *, project_id: str | None = None, register_media: bool = False,
                max_files: int = 20000) -> dict[str, Any]:
    root = Path(_text(root_path, "root_path"))
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("root_path must be an existing absolute directory")
    found = {"series": [], "projects": [], "audio_libraries": [], "prompt_bindings": [], "media": 0}
    seen = 0
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in files:
            seen += 1
            if seen > max_files:
                break
            full = Path(cur) / name
            if name == "edit-series.json":
                found["series"].append(str(full))
            elif name == "edit-project.json":
                found["projects"].append(str(full))
            elif name == "edit-audio-library.json":
                found["audio_libraries"].append(str(full))
            elif name.endswith(".assets.json"):
                found["prompt_bindings"].append(str(full))
            elif register_media and detect_kind(full) in ("image", "video", "audio"):
                found["media"] += 1
    with connect(True) as conn:
        pid = resolve_project(conn, project_id)
        if pid is None:
            hit = conn.execute("SELECT id FROM projects WHERE root_path = ? AND archived = 0", (str(root),)).fetchone()
            if hit:
                pid = hit[0]
            else:
                pid = new_id("prj")
                ts = now_iso()
                conn.execute("INSERT INTO projects VALUES (?,?,?,?,?,NULL,'[]',0,?,?)",
                             (pid, root.name, norm(root.name), "workspace", str(root), ts, ts))
                _reindex(conn, "project", pid, [root.name])
        series_scripts = 0
        for series in found["series"]:
            series_scripts += _import_series(conn, Path(series), pid)
        prompt_links = 0
        prompt_docs: set[str] = set()
        for binding in found["prompt_bindings"]:
            try:
                doc = json.loads(Path(binding).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for slot in doc.get("assets") or []:
                path = slot.get("path")
                if isinstance(path, str) and os.path.isabs(path) and os.path.isfile(path):
                    aid, vid, _ = register_asset(conn, path, asset_tier="working", project_id=pid,
                                                 title=slot.get("role") or Path(path).stem)
                    prompt_md = binding[: -len(".assets.json")] + ".md"
                    conn.execute("INSERT OR REPLACE INTO prompt_links VALUES (?,?,?,?,?,?)",
                                 (path_key(prompt_md), slot.get("tag") or "", aid, vid, slot.get("sha256"), now_iso()))
                    prompt_docs.add(path_key(prompt_md))
                    prompt_links += 1
        for prompt_md in sorted(prompt_docs):
            _index_prompt_doc(conn, prompt_md)
        media = 0
        if register_media:
            for cur, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
                for name in files:
                    full = Path(cur) / name
                    if detect_kind(full) in ("image", "video", "audio") and media < max_files:
                        register_asset(conn, full, asset_tier="working", project_id=pid,
                                       category=Path(cur).name if Path(cur) != root else None)
                        media += 1
    result = {"project_id": pid, "found": {k: (len(v) if isinstance(v, list) else v) for k, v in found.items()},
              "scripts_from_series": series_scripts, "prompt_links": prompt_links, "registered_media": media}
    try:
        import studio_audio

        result["audio"] = [studio_audio.import_legacy(lib, project_id=pid) for lib in found["audio_libraries"]]
    except Exception as exc:  # audio module optional at scan time
        result["audio_error"] = str(exc)
    try:
        import studio_deliverables

        result["edit_projects"] = [studio_deliverables.import_edit_project(p) for p in found["projects"]]
    except Exception as exc:
        result["edit_projects_error"] = str(exc)
    return result


def _import_series(conn, series_path: Path, pid: str) -> int:
    try:
        doc = json.loads(series_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return 0
    base = series_path.parent
    series_title = doc.get("title") or base.name
    parent, _ = _upsert_script(conn, title=series_title, project_id=pid, kind="series",
                               external_key=f"series:{path_key(series_path)}")
    count = 0
    for ep in doc.get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        title = ep.get("title") or ep.get("episode")
        if not title:
            continue
        ident = ep.get("id") or title

        def absolute(value):
            if not isinstance(value, str) or not value:
                return None
            return str((base / value.replace("\\", "/")).resolve()) if not os.path.isabs(value) else value

        _upsert_script(conn, title=title, project_id=pid, kind="special" if ep.get("kind") == "special" else "episode",
                       parent_id=parent, season=ep.get("season") if type(ep.get("season")) is int else None,
                       number=ep.get("number") if type(ep.get("number")) is int else None,
                       doc_path=absolute(ep.get("script")), project_path=absolute(ep.get("project")),
                       external_key=f"episode:{path_key(series_path)}:{ident}",
                       tags=[t for t in ep.get("tags") or [] if isinstance(t, str)], notes=ep.get("notes"))
        count += 1
    return count


def import_design_folder(folder_path: str | None, *, project_id: str | None = None) -> dict[str, Any]:
    """Offline, read-only migration of a legacy MiniMax Design ``<folderPath>/store/`` directory."""
    folder = Path(_text(folder_path, "folder_path"))
    store = folder / "store" if (folder / "store").is_dir() else folder
    if not store.is_dir():
        raise ValueError(f"No Design store directory under {folder}")
    meta_by_file: dict[str, dict[str, Any]] = {}
    for js in store.rglob("*.json"):
        try:
            doc = json.loads(js.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        stack = [doc]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for key in ("path", "localPath", "filePath", "file_path", "src"):
                    val = node.get(key)
                    if isinstance(val, str) and val:
                        cand = Path(val) if os.path.isabs(val) else (js.parent / val)
                        if cand.is_file():
                            meta_by_file[path_key(cand)] = {
                                "title": node.get("name") or node.get("title"),
                                "tags": [t for t in node.get("tags") or [] if isinstance(t, str)],
                                "description": node.get("description") or node.get("prompt"),
                                "design_id": node.get("id") or node.get("resourceId"),
                            }
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    registered = 0
    with connect(True) as conn:
        pid = resolve_project(conn, project_id)
        for f in store.rglob("*"):
            if not f.is_file() or detect_kind(f) not in ("image", "video", "audio"):
                continue
            meta = meta_by_file.get(path_key(f), {})
            register_asset(conn, f, title=meta.get("title"), asset_tier="working", project_id=pid,
                           category="design_import", tags=["design_import", *meta.get("tags", [])],
                           description=meta.get("description"),
                           provenance={"source": "minimax_design_store", "design_id": meta.get("design_id")})
            registered += 1
    return {"store": str(store), "registered": registered, "with_metadata": len(meta_by_file)}
