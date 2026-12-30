"""Organize local audio references without changing the media files."""

import hashlib
import math
import stat
import unicodedata
from pathlib import Path

from controller import exclusive_file_lock, read_json, save
from media_tools import run_media_tool


FILENAME = "edit-audio-library.json"
KINDS = ("bgm", "sfx")
FIELDS = {"path", "kind", "stream", "title", "artist", "tags", "origin"}


def _library_path(index):
    path = Path(index)
    if path.is_dir():
        path /= FILENAME
    if not path.is_absolute() or path.name != FILENAME or path.is_symlink():
        raise ValueError(
            f"Use an absolute path to {FILENAME} or its existing directory"
        )
    return path.resolve()


def _load(path):
    try:
        data = read_json(path)
    except FileNotFoundError:
        return {}
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("assets"), list)
    ):
        raise ValueError(f"{path} must contain a version 1 audio library")
    entries = {}
    for asset in data["assets"]:
        if (
            not isinstance(asset, dict)
            or not isinstance(asset.get("id"), str)
            or asset["id"] in entries
        ):
            raise ValueError(f"{path} has a malformed or duplicate asset ID")
        entries[asset["id"]] = asset
    return entries


def _label(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _key(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _tags(values):
    if not isinstance(values, list):
        raise ValueError("tags must be a list of strings")
    tags = {}
    for value in values:
        label = _label(value, "tag")
        tags.setdefault(_key(label), label)
    return list(tags.values())


def _kind(value):
    if value not in KINDS:
        raise ValueError("Choose bgm or sfx")
    return value


def _signature(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Choose a local file: {path}")
    return {"bytes": info.st_size, "mtime_ns": info.st_mtime_ns}


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _duration(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _prepare(library, entry):
    if not isinstance(entry, dict) or entry.keys() - FIELDS:
        raise ValueError(
            "Each audio asset needs path and kind, with optional title, artist, tags, origin and stream"
        )
    path = Path(_label(entry.get("path"), "path"))
    if not path.is_absolute():
        raise ValueError("Use an absolute local audio file path")
    path = path.resolve(strict=True)
    kind = _kind(entry.get("kind"))
    stream = entry.get("stream")
    if "stream" in entry and (type(stream) is not int or stream < 0):
        raise ValueError("stream must be the nonnegative absolute audio stream index")
    updates = {}
    for field in ("title", "artist", "origin"):
        if field in entry:
            value = entry[field]
            updates[field] = _label(value, field) if value is not None else None
    if "tags" in entry:
        updates["tags"] = _tags(entry["tags"])
    signature = _signature(path)
    info = run_media_tool("fast_media.py", ["metadata", str(path)])
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    selected = next((s for s in audio if stream is None or s["index"] == stream), None)
    if selected is None:
        raise ValueError(f"No matching audio stream in {path.name}")
    digest = _digest(path)
    if _signature(path) != signature:
        raise ValueError(f"Audio changed during registration: {path}")
    metadata = info.get("format", {})
    embedded = {**metadata.get("tags", {}), **selected.get("tags", {})}
    tags = {
        key.casefold(): value
        for key, value in embedded.items()
        if isinstance(value, str)
    }
    duration = _duration(selected.get("duration"))
    if duration is None and len(audio) == 1:
        duration = _duration(metadata.get("duration"))
    stored_path = (
        path.relative_to(library.parent)
        if path.is_relative_to(library.parent)
        else path
    )
    asset = {
        "id": f"audio-{digest[:24]}-{selected['index']}",
        "kind": kind,
        "path": stored_path.as_posix(),
        "sha256": digest,
        "stream": selected["index"],
        "duration": duration,
        **signature,
    }
    defaults = {
        "title": tags.get("title", "").strip() or path.stem,
        "artist": tags.get("artist", "").strip() or None,
        "tags": [],
        "origin": None,
    }
    return path, asset, updates, defaults


def _view(library, row, verify=False):
    file = library.parent / row["path"]
    state = "available"
    try:
        signature = _signature(file)
        if verify:
            if (
                signature["bytes"] != row["bytes"]
                or _digest(file) != row["sha256"]
                or _signature(file) != signature
            ):
                state = "changed"
        elif signature != {key: row[key] for key in ("bytes", "mtime_ns")}:
            state = "changed"
    except FileNotFoundError:
        state = "missing"
    except (ValueError, OSError):
        state = "unavailable"
    source = (
        None if state != "available" else {"path": str(file), "sha256": row["sha256"]}
    )
    return {
        **row,
        "path": str(file),
        "status": state,
        "project_source": source,
        "verified": verify and source is not None,
    }


def upsert_audio_assets(index, assets):
    """Probe and register a batch atomically. Re-registration preserves omitted metadata."""
    path = _library_path(index)
    if not isinstance(assets, list) or not assets:
        raise ValueError("Provide at least one audio asset")
    prepared = [_prepare(path, entry) for entry in assets]
    lock = path.with_suffix(".lock")
    with exclusive_file_lock(lock, "Another operation is updating this audio library"):
        existing = _load(path)
        updated = dict(existing)
        ids = []
        for file, asset, updates, defaults in prepared:
            if _signature(file) != {key: asset[key] for key in ("bytes", "mtime_ns")}:
                raise ValueError(f"Audio changed during registration: {file}")
            asset_id = asset["id"]
            previous = updated.get(asset_id, {})
            if previous and previous.get("sha256") != asset["sha256"]:
                raise ValueError(f"Audio asset fingerprint collision: {asset_id}")
            if "title" in updates and updates["title"] is None:
                updates["title"] = defaults["title"]
            updated[asset_id] = {**defaults, **previous, **asset, **updates}
            ids.append(asset_id)
        if updated != existing:
            save(path, {"version": 1, "assets": list(updated.values())})
    # Best-effort mirror sync into Studio Vault's open editing audio library
    try:
        import studio_audio

        for asset_id in dict.fromkeys(ids):
            row = updated[asset_id]
            full_path = (path.parent / row["path"]).resolve()
            if full_path.is_file():
                studio_audio.register_audio(
                    full_path,
                    audio_role=row["kind"],
                    title=row.get("title"),
                    artist=row.get("artist"),
                    tags=row.get("tags") or [],
                    notes=row.get("origin"),
                )
    except Exception:
        pass
    return {
        "index": str(path),
        "assets": [_view(path, updated[asset_id]) for asset_id in dict.fromkeys(ids)],
    }


def find_audio_assets(
    index, kind=None, query=None, tags=None, asset_id=None, limit=50, offset=0
):
    """Search stored metadata. A lookup by stable ID also verifies its source bytes."""
    path = _library_path(index)
    if kind is not None:
        _kind(kind)
    if (
        type(limit) is not int
        or not 1 <= limit <= 200
        or type(offset) is not int
        or offset < 0
    ):
        raise ValueError("limit must be 1–200 and offset must be nonnegative")
    filters = {_key(x) for x in _tags(tags)} if tags is not None else set()
    terms = _key(query).split() if query is not None else []
    entries = _load(path)
    scoped = (
        entries.values()
        if asset_id is None
        else [entries[asset_id]]
        if asset_id in entries
        else []
    )
    matches = []
    for row in scoped:
        if kind is not None and row["kind"] != kind:
            continue
        searchable = _key(
            " ".join(
                filter(
                    None,
                    [
                        row["title"],
                        row["artist"],
                        row["origin"],
                        row["path"],
                        *row["tags"],
                    ],
                )
            )
        )
        if filters.issubset(map(_key, row["tags"])) and all(
            term in searchable for term in terms
        ):
            matches.append(row)
    matches.sort(key=lambda row: (_key(row["title"]), row["id"]))
    end = offset + limit
    return {
        "index": str(path),
        "total": len(matches),
        "next_offset": end if end < len(matches) else None,
        "assets": [
            _view(path, row, verify=asset_id is not None) for row in matches[offset:end]
        ],
    }
