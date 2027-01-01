"""Read-only cache inventory and conservative, explicit-apply pruning for the managed edit cache.

Hard agreements (see the approved plan):
- Every public function except ``apply_prune`` is strictly read-only.
- Nothing in this module deletes implicitly. Only an explicit ``apply_prune(plan)`` call
  (or the CLI ``--apply`` flag) removes files, and only the files listed in
  ``plan["candidates"]`` that still live directly inside ``<cache_root>/segments``, still
  match the planned size/mtime, and are regular non-link files.
- ``<cache_root>/shot_index`` is never scanned, proposed, or touched by pruning.
- Pruning must never cause a second re-encode or quality loss. A cache entry is only a
  candidate when both its mtime and atime are older than ``days``, it is not referenced by
  the current project, and no known project root could be referencing it. Reference
  determination is all-or-nothing: if ANY known project root cannot be fully resolved
  (missing edit-project.json, missing/unreadable ledger, incomplete render parameters,
  unsupported key scheme, failed fast_media import, ...), ``plan_prune`` returns zero
  candidates and explains why in ``notes``. With no known project roots at all it also
  returns zero candidates ("宁可什么都不删").

Reference determination
-----------------------
Segment cache keys are recomputed (never guessed) from an explicit per-project ledger named
``segment-cache-refs.json`` next to ``edit-project.json``:

    {
      "version": 1,
      "assemble_segment_cache": false,
      "renders": [
        {
          "source": "clip.mp4",              // absolute or relative to the project root
          "start": 0.0,                       // CLI float --start
          "duration": 12.5,                   // CLI float --duration, or null
          "fps": "24000/1001",               // exact CLI --fps string, or null
          "assets": [],                       // overlay PNG cue assets, in order
          "cues": null,                       // cues JSON path, or null
          "ass": null,                        // ASS/SSA path, or null (disables cache)
          "quality_mode": "high",
          "faststart": true,
          "fingerprint": "strict",
          "encoder": "auto",                  // informational only
          "codec": "hevc",                    // informational only
          "routes": [
            {"name": "libx265", "output_args": ["-c:v", "libx265"],
             "input_args": [], "video_filter": ""}
          ]
        }
      ]
    }

Each render record must carry every input that ``fast_media.segment_cache_paths`` hashes
(source/assets/cues with their SHA-256 digests, start/duration/fps, quality_mode, faststart,
ffmpeg binary path + size + mtime, and each route's input_args/video_filter). Any missing or
unreadable input makes the whole project unresolved. The per-clip assemble segment cache
(32-hex "seg-v1" keys) cannot be recomputed outside the full assemble pipeline without
risking a false "unreferenced" verdict, so the ledger must explicitly declare
``"assemble_segment_cache": false`` (otherwise the project is unresolved and nothing is
proposed).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
from types import SimpleNamespace

SHOT_INDEX_DIRNAME = "shot_index"
SEGMENTS_DIRNAME = "segments"
PROJECT_MANIFEST = "edit-project.json"
EDIT_LEDGER_DIRNAME = ".edit-ledger"
EDIT_LEDGER_FILENAME = "ledger.json"
SEGMENT_LEDGER = "segment-cache-refs.json"
SEGMENT_LEDGER_VERSION = 1

_SCRIPTS_RELATIVE = Path("skills") / "edit-from-source" / "scripts"
_KEY_STEM_RE = re.compile(r"^[0-9a-f]{32}$|^[0-9a-f]{64}$")
_FAST_MEDIA = None


class CacheMaintenanceError(Exception):
    """Raised only for invalid caller input to apply_prune / plan_prune."""


class _ReferenceError(Exception):
    def __init__(self, reason, detail=None):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class LedgerRoute:
    """Hashable route descriptor matching fast_media.media_acceleration.EncoderRoute fields."""

    name: str
    input_args: tuple
    output_args: tuple
    video_filter: str = ""


def default_cache_root() -> Path:
    """Return the managed cache root without creating it."""
    override = os.environ.get("MINIMAX_EDIT_CACHE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".minimax-design" / "cache"


def _scripts_dir() -> Path:
    return Path(__file__).resolve().parent / _SCRIPTS_RELATIVE


def _load_fast_media():
    global _FAST_MEDIA
    if _FAST_MEDIA is not None:
        return _FAST_MEDIA
    scripts = _scripts_dir()
    if not (scripts / "fast_media.py").is_file():
        raise CacheMaintenanceError(f"fast_media.py not found under {scripts}")
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import fast_media  # noqa: PLC0415 - lazy import keeps this module stdlib-only at import time

    _FAST_MEDIA = fast_media
    return fast_media


def _load_scripts():
    fast_media = _load_fast_media()
    import media_index  # noqa: PLC0415 - same scripts directory, already imported by fast_media

    return fast_media, media_index


def _is_link_or_reparse(st) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _regular_file_stat(path: Path):
    try:
        st = path.lstat()
    except OSError:
        return None
    if _is_link_or_reparse(st) or not stat.S_ISREG(st.st_mode):
        return None
    return st


def _iso_time(timestamp):
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).astimezone().isoformat(
            timespec="seconds"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _tree_totals(folder: Path):
    """Count regular files and bytes under folder without following links."""
    files = 0
    total = 0
    errors = []
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as scan:
                entries = list(scan)
        except OSError as exc:
            errors.append(f"{current}: {exc}")
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors.append(f"{entry.path}: {exc}")
                continue
            if _is_link_or_reparse(st):
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(Path(entry.path))
            elif stat.S_ISREG(st.st_mode):
                files += 1
                total += st.st_size
    return files, total, errors


def inventory(cache_root):
    """Read-only file/byte inventory grouped by immediate subdirectory of cache_root."""
    root = Path(cache_root).expanduser()
    try:
        root = root.resolve()
    except OSError:
        root = root.absolute()
    result = {
        "cache_root": str(root),
        "exists": root.is_dir(),
        "subdirectories": [],
        "top_level_files": {"files": 0, "bytes": 0},
        "total_files": 0,
        "total_bytes": 0,
        "errors": [],
    }
    if not result["exists"]:
        return result
    try:
        with os.scandir(root) as scan:
            entries = sorted(scan, key=lambda item: item.name.lower())
    except OSError as exc:
        result["errors"].append(f"cannot list cache root: {exc}")
        return result
    top_files = 0
    top_bytes = 0
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError as exc:
            result["errors"].append(f"{entry.name}: {exc}")
            continue
        if _is_link_or_reparse(st):
            result["errors"].append(f"{entry.name}: link or reparse point skipped")
            continue
        if stat.S_ISDIR(st.st_mode):
            files, size, errors = _tree_totals(Path(entry.path))
            result["errors"].extend(errors)
            result["subdirectories"].append(
                {"name": entry.name, "path": str(Path(entry.path).resolve()), "files": files, "bytes": size}
            )
            result["total_files"] += files
            result["total_bytes"] += size
        elif stat.S_ISREG(st.st_mode):
            top_files += 1
            top_bytes += st.st_size
        else:
            result["errors"].append(f"{entry.name}: unsupported entry type skipped")
    result["top_level_files"] = {"files": top_files, "bytes": top_bytes}
    result["total_files"] += top_files
    result["total_bytes"] += top_bytes
    return result


def _project_root_path(value) -> Path:
    path = Path(str(value)).expanduser()
    if path.name.lower() == PROJECT_MANIFEST.lower():
        path = path.parent
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _normalize_fps(value):
    if value is None or isinstance(value, str):
        return value
    return str(value)


def _derive_record_keys(record, project_root, cache_root, fast_media, media_index, index):
    def incomplete(detail):
        raise _ReferenceError("incomplete_params", f"render #{index}: {detail}")

    if not isinstance(record, dict):
        incomplete("render record must be a JSON object")
    fingerprint = record.get("fingerprint", "strict")
    if fingerprint != "strict":
        raise _ReferenceError(
            "unsupported_fingerprint",
            f"render #{index}: fingerprint must be 'strict' (got {fingerprint!r})",
        )
    source_raw = record.get("source")
    if not isinstance(source_raw, str) or not source_raw.strip():
        incomplete("requires a source path")
    if "start" not in record:
        incomplete("requires start")
    start = record.get("start")
    if isinstance(start, bool) or not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0:
        incomplete("start must be a finite nonnegative number")
    duration = record.get("duration")
    if duration is not None and (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
    ):
        incomplete("duration must be a finite positive number or null")
    fps = record.get("fps")
    if isinstance(fps, bool) or not (fps is None or isinstance(fps, (str, int, float))):
        incomplete("fps must be a rational string, number, or null")
    if "quality_mode" not in record:
        incomplete("requires quality_mode")
    try:
        quality_mode = fast_media.validate_quality_mode(record.get("quality_mode"))
    except (AttributeError, ValueError) as exc:
        incomplete(f"invalid quality_mode ({exc})")
    faststart = record.get("faststart", True)
    if not isinstance(faststart, bool):
        incomplete("faststart must be true or false")
    assets_raw = record.get("assets", [])
    if assets_raw is None:
        assets_raw = []
    if not isinstance(assets_raw, list) or any(not isinstance(item, str) or not item.strip() for item in assets_raw):
        incomplete("assets must be a list of paths")
    cues_raw = record.get("cues")
    ass_raw = record.get("ass")
    if cues_raw is not None and not isinstance(cues_raw, str):
        incomplete("cues must be a path or null")
    if ass_raw is not None and not isinstance(ass_raw, str):
        incomplete("ass must be a path or null")
    if cues_raw and not fps:
        incomplete("cues require fps (same rule as fast_media segment)")
    routes_raw = record.get("routes")
    if not isinstance(routes_raw, list) or not routes_raw:
        incomplete("requires a nonempty routes list")
    routes = []
    for route_index, route_doc in enumerate(routes_raw, 1):
        if not isinstance(route_doc, dict):
            incomplete(f"route #{route_index} must be an object")
        output_args = route_doc.get("output_args")
        if (
            not isinstance(output_args, list)
            or not output_args
            or any(not isinstance(token, str) for token in output_args)
        ):
            incomplete(f"route #{route_index} requires output_args as a nonempty string list")
        input_args = route_doc.get("input_args", [])
        if input_args is None:
            input_args = []
        if not isinstance(input_args, list) or any(not isinstance(token, str) for token in input_args):
            incomplete(f"route #{route_index} input_args must be a string list")
        video_filter = route_doc.get("video_filter", "")
        if video_filter is None:
            video_filter = ""
        if not isinstance(video_filter, str):
            incomplete(f"route #{route_index} video_filter must be a string")
        name = route_doc.get("name")
        if not isinstance(name, str) or not name:
            name = f"route-{route_index}"
        routes.append(
            LedgerRoute(
                name=name,
                input_args=tuple(input_args),
                output_args=tuple(output_args),
                video_filter=video_filter,
            )
        )

    def resolve_input(raw):
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = project_root / candidate
        try:
            return candidate.resolve(strict=True)
        except OSError as exc:
            raise _ReferenceError(
                "incomplete_params",
                f"render #{index}: missing referenced input {raw!r} ({exc})",
            ) from exc

    source_path = resolve_input(source_raw)
    asset_paths = [resolve_input(item) for item in assets_raw]
    cues_path = resolve_input(cues_raw) if cues_raw else None
    ass_path = resolve_input(ass_raw) if ass_raw else None
    if ass_path is not None:
        # fast_media.segment() disables its segment cache whenever --ass is used.
        return set()
    dependencies_paths = [source_path, *asset_paths]
    if cues_path is not None:
        dependencies_paths.append(cues_path)
    dependencies = []
    for path in dependencies_paths:
        try:
            # cache=None keeps strict digests pure (full-content SHA-256, no cache writes).
            value = media_index.digest(path, None, "strict")
        except (OSError, ValueError, RuntimeError) as exc:
            raise _ReferenceError(
                "key_derivation_failed", f"render #{index}: cannot digest {path}: {exc}"
            ) from exc
        dependencies.append((str(path), value))
    cache_dir = (
        Path(cache_root).expanduser() / SEGMENTS_DIRNAME
        if cache_root is not None
        else project_root / SEGMENTS_DIRNAME
    )
    args = SimpleNamespace(
        start=float(start),
        duration=None if duration is None else float(duration),
        fps=_normalize_fps(fps),
        cache=cache_dir,
    )
    target = project_root / ".cache-maintenance-probe.mp4"
    try:
        cache_paths = fast_media.segment_cache_paths(
            args, routes, dependencies, target, faststart, quality_mode
        )
    except OSError as exc:
        raise _ReferenceError("ffmpeg_unavailable", f"render #{index}: {exc}") from exc
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise _ReferenceError("key_derivation_failed", f"render #{index}: {exc}") from exc
    keys = set()
    for path in cache_paths.values():
        name = Path(path).name
        keys.add((name[:-4] if name.lower().endswith(".mp4") else name).lower())
    return keys


def derive_project_references(project_root, cache_root=None):
    """Fully recompute every cache key a known project root references.

    Returns a JSON-serializable dict with status "resolved" or "unresolved" plus a reason.
    Never raises for project/ledger problems and never writes or deletes files.
    """
    root = _project_root_path(project_root)
    result = {
        "project_root": str(root),
        "manifest": None,
        "manifest_mtime": None,
        "manifest_mtime_ns": None,
        "status": "unresolved",
        "reason": "unknown",
        "detail": None,
        "renders": 0,
        "keys": [],
    }

    def fail(reason, detail=None):
        result["reason"] = reason
        result["detail"] = detail
        return result

    if not root.is_dir():
        return fail("project_root_missing", f"Project root does not exist: {root}")
    manifest = root / PROJECT_MANIFEST
    manifest_stat = _regular_file_stat(manifest)
    if manifest_stat is None:
        return fail("missing_edit_project", f"Missing edit-project.json: {manifest}")
    result["manifest"] = str(manifest)
    result["manifest_mtime"] = manifest_stat.st_mtime
    result["manifest_mtime_ns"] = manifest_stat.st_mtime_ns
    try:
        with manifest.open(encoding="utf-8-sig") as stream:
            manifest_doc = json.load(stream)
    except (OSError, ValueError) as exc:
        return fail("edit_project_unreadable", str(exc))
    if not isinstance(manifest_doc, dict):
        return fail("edit_project_unreadable", "edit-project.json must contain a JSON object")
    edit_ledger = root / EDIT_LEDGER_DIRNAME / EDIT_LEDGER_FILENAME
    if edit_ledger.exists():
        try:
            with edit_ledger.open(encoding="utf-8-sig") as stream:
                json.load(stream)
        except (OSError, ValueError) as exc:
            return fail("edit_ledger_unreadable", f"{edit_ledger}: {exc}")
    ledger = root / SEGMENT_LEDGER
    if _regular_file_stat(ledger) is None:
        return fail(
            "missing_ledger",
            f"Missing segment reference ledger: {ledger}",
        )
    try:
        with ledger.open(encoding="utf-8-sig") as stream:
            ledger_doc = json.load(stream)
    except (OSError, ValueError) as exc:
        return fail("ledger_unreadable", f"{ledger}: {exc}")
    if not isinstance(ledger_doc, dict) or ledger_doc.get("version") != SEGMENT_LEDGER_VERSION:
        return fail(
            "ledger_unreadable",
            f"{ledger} must be a version {SEGMENT_LEDGER_VERSION} JSON object",
        )
    if ledger_doc.get("assemble_segment_cache") is not False:
        return fail(
            "assemble_cache_unverifiable",
            "assemble per-clip segment cache keys (seg-v1) cannot be recomputed outside the "
            "assemble pipeline; the ledger must declare \"assemble_segment_cache\": false",
        )
    renders = ledger_doc.get("renders")
    if not isinstance(renders, list):
        return fail("incomplete_params", f"{SEGMENT_LEDGER} requires a renders list")
    try:
        fast_media, media_index = _load_scripts()
    except Exception as exc:  # noqa: BLE001 - any import failure must degrade conservatively
        return fail("fast_media_import_failed", f"{type(exc).__name__}: {exc}")
    keys = set()
    try:
        for index, record in enumerate(renders, 1):
            keys.update(
                _derive_record_keys(record, root, cache_root, fast_media, media_index, index)
            )
    except _ReferenceError as exc:
        return fail(exc.reason, exc.detail)
    result["renders"] = len(renders)
    result["keys"] = sorted(keys)
    result["status"] = "resolved"
    result["reason"] = None
    return result


def _project_summary(result):
    return {
        "project_root": result["project_root"],
        "manifest": result["manifest"],
        "manifest_mtime": result["manifest_mtime"],
        "status": result["status"],
        "reason": result["reason"],
        "detail": result["detail"],
        "renders": result["renders"],
        "key_count": len(result["keys"]),
    }


def plan_prune(cache_root, days=14, project_roots=(), now=None):
    """Plan a conservative prune. Never deletes, never writes; returns JSON-serializable dict."""
    if isinstance(days, bool) or not isinstance(days, (int, float)) or not math.isfinite(days) or days < 0:
        raise ValueError("days must be a finite nonnegative number")
    root = Path(cache_root).expanduser()
    try:
        root = root.resolve()
    except OSError:
        root = root.absolute()
    now_epoch = time.time() if now is None else float(now)
    cutoff = now_epoch - float(days) * 86400.0
    if isinstance(project_roots, (str, Path)):
        project_roots = (project_roots,)
    notes = []
    skipped = {}

    def skip(reason, count=1):
        skipped[reason] = skipped.get(reason, 0) + count

    plan = {
        "dry_run": True,
        "cache_root": str(root),
        "days": days,
        "now": now_epoch,
        "cutoff": cutoff,
        "candidates": [],
        "skipped": skipped,
        "total_bytes_freed_if_applied": 0,
        "notes": notes,
        "projects": [],
        "current_project": None,
        "referenced_key_count": 0,
        "referenced_keys": [],
        "blocked_reasons": [],
        "deleted": False,
    }
    if not root.is_dir():
        notes.append(f"Cache root does not exist or is not a directory: {root}")
        return plan

    raw_roots = []
    seen_roots = set()
    for item in project_roots or ():
        normalized = str(_project_root_path(item))
        if normalized not in seen_roots:
            seen_roots.add(normalized)
            raw_roots.append(item)
    project_results = [derive_project_references(item, cache_root=root) for item in raw_roots]
    plan["projects"] = [_project_summary(item) for item in project_results]

    blocked_reasons = plan["blocked_reasons"]
    if not raw_roots:
        notes.append(
            "No known project roots were provided, so no cache entry can be verified as "
            "unreferenced; conservative mode returns 0 candidates. Pass every known project "
            "root with --project-root to enable reference checking."
        )
        blocked_reasons.append("no_known_project_roots")
    for item in project_results:
        if item["status"] == "resolved":
            continue
        detail = f" ({item['detail']})" if item["detail"] else ""
        notes.append(
            f"Cannot complete reference determination for project root {item['project_root']}: "
            f"{item['reason']}{detail}. Conservative mode returns 0 candidates."
        )
        blocked_reasons.append(f"{item['reason']}:{item['project_root']}")
    blocked = bool(blocked_reasons)
    if blocked:
        notes.append(
            "Reference determination is incomplete for at least one known project root; "
            "no cache entry is proposed for deletion."
        )

    referenced_keys = set()
    for item in project_results:
        if item["status"] == "resolved":
            referenced_keys.update(item["keys"])
    resolved = [item for item in project_results if item["status"] == "resolved"]
    current_project = (
        max(resolved, key=lambda item: item["manifest_mtime_ns"] or 0) if resolved else None
    )
    current_keys = set(current_project["keys"]) if current_project else set()
    plan["current_project"] = current_project["project_root"] if current_project else None
    plan["referenced_key_count"] = len(referenced_keys)
    plan["referenced_keys"] = sorted(referenced_keys)
    if current_project is not None:
        notes.append(
            f"Current project (newest edit-project.json mtime): {current_project['project_root']}; "
            f"all {len(current_keys)} of its recomputed reference keys are protected."
        )

    segments_dir = root / SEGMENTS_DIRNAME
    shot_index_dir = root / SHOT_INDEX_DIRNAME
    try:
        with os.scandir(root) as scan:
            top_entries = sorted(scan, key=lambda item: item.name.lower())
    except OSError as exc:
        notes.append(f"Cannot list cache root: {exc}")
        return plan

    segments_entry = None
    for entry in top_entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            skip("unreadable_entry")
            continue
        if _is_link_or_reparse(st):
            skip("link_or_reparse")
            continue
        if stat.S_ISDIR(st.st_mode):
            name = entry.name.lower()
            if name == SHOT_INDEX_DIRNAME:
                # Never descend into or propose anything from cache/shot_index.
                skip("shot_index_protected")
                continue
            if name == SEGMENTS_DIRNAME:
                segments_entry = entry
                continue
            files, _size, _errors = _tree_totals(Path(entry.path))
            skip(f"unsupported_subdirectory:{entry.name}", files)
            continue
        if stat.S_ISREG(st.st_mode):
            skip("top_level_file")
        else:
            skip("unsupported_entry")

    if segments_entry is not None:
        try:
            with os.scandir(segments_entry.path) as scan:
                segment_entries = sorted(scan, key=lambda item: item.name.lower())
        except OSError as exc:
            notes.append(f"Cannot list {segments_dir}: {exc}")
            segment_entries = []
        for entry in segment_entries:
            path = Path(entry.path)
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                skip("unreadable_entry")
                continue
            if _is_link_or_reparse(st):
                skip("link_or_reparse")
                continue
            if stat.S_ISDIR(st.st_mode):
                skip("nested_directory")
                continue
            if not stat.S_ISREG(st.st_mode):
                skip("unsupported_entry")
                continue
            stem = path.stem.lower()
            if path.suffix.lower() != ".mp4" or not _KEY_STEM_RE.fullmatch(stem):
                skip("not_cache_key_entry")
                continue
            if st.st_mtime >= cutoff:
                skip("recently_modified")
                continue
            if st.st_atime >= cutoff:
                skip("recently_accessed")
                continue
            if blocked:
                skip("reference_determination_incomplete")
                continue
            if stem in current_keys:
                skip("referenced_by_current_project")
                continue
            if stem in referenced_keys:
                skip("referenced_by_project")
                continue
            plan["candidates"].append(
                {
                    "path": str(path),
                    "bytes": int(st.st_size),
                    "mtime": round(st.st_mtime, 3),
                    "atime": round(st.st_atime, 3),
                    "mtime_ns": st.st_mtime_ns,
                    "atime_ns": st.st_atime_ns,
                    "mtime_iso": _iso_time(st.st_mtime),
                    "atime_iso": _iso_time(st.st_atime),
                    "age_days": round((now_epoch - st.st_mtime) / 86400.0, 3),
                    "accessed_age_days": round((now_epoch - st.st_atime) / 86400.0, 3),
                    "key": stem,
                }
            )
            plan["total_bytes_freed_if_applied"] += int(st.st_size)

    plan["candidates"].sort(key=lambda item: item["path"])
    if plan["candidates"]:
        notes.append(
            "Only files directly under <cache_root>/segments named <32 or 64 hex>.mp4 that are "
            "older than the cutoff by mtime and atime and unreferenced by every known project "
            "root are proposed; cache/shot_index is never scanned or proposed for deletion."
        )
    return plan


def apply_prune(plan):
    """Explicitly delete plan["candidates"] only. Re-validates every target before unlink."""
    if not isinstance(plan, dict):
        raise CacheMaintenanceError("plan must be the JSON object returned by plan_prune")
    cache_root_raw = plan.get("cache_root")
    candidates = plan.get("candidates")
    if not isinstance(cache_root_raw, str) or not cache_root_raw.strip():
        raise CacheMaintenanceError("plan requires cache_root")
    if not isinstance(candidates, list):
        raise CacheMaintenanceError("plan requires a candidates list")
    root = Path(cache_root_raw).expanduser()
    try:
        root = root.resolve()
    except OSError:
        root = root.absolute()
    segments_dir = (root / SEGMENTS_DIRNAME).resolve()
    shot_index_dir = (root / SHOT_INDEX_DIRNAME).resolve()
    results = []
    removed = skipped = failed = freed = 0
    for item in candidates:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
            results.append(
                {"path": None, "status": "skipped", "detail": "malformed candidate entry", "bytes": 0}
            )
            skipped += 1
            continue
        raw_path = item["path"]
        raw = Path(raw_path).expanduser()
        try:
            parent = raw.parent.resolve()
        except OSError:
            parent = raw.parent.absolute()
        target = parent / raw.name
        detail = None
        try:
            same_tree = os.path.commonpath([str(root), str(target)]) == str(root)
        except ValueError:
            same_tree = False
        if not same_tree:
            detail = "path escapes cache_root"
        elif target == shot_index_dir or shot_index_dir in target.parents:
            detail = "shot_index_protected"
        elif target.parent != segments_dir:
            detail = "path is outside cache_root/segments"
        elif target.suffix.lower() != ".mp4" or not _KEY_STEM_RE.fullmatch(target.stem.lower()):
            detail = "not a cache key entry"
        else:
            try:
                st = target.lstat()
            except OSError:
                detail = "missing since plan"
            else:
                if _is_link_or_reparse(st):
                    detail = "link or reparse point"
                elif not stat.S_ISREG(st.st_mode):
                    detail = "not a regular file"
                elif isinstance(item.get("bytes"), int) and item["bytes"] != st.st_size:
                    detail = "size changed since plan"
                elif item.get("mtime_ns") is not None and item["mtime_ns"] != st.st_mtime_ns:
                    detail = "mtime changed since plan"
        if detail is not None:
            results.append({"path": raw_path, "status": "skipped", "detail": detail, "bytes": 0})
            skipped += 1
            continue
        size = int(st.st_size)
        try:
            target.unlink()
        except OSError as exc:
            results.append({"path": raw_path, "status": "failed", "detail": str(exc), "bytes": 0})
            failed += 1
            continue
        results.append({"path": raw_path, "status": "removed", "detail": None, "bytes": size})
        removed += 1
        freed += size
    return {
        "cache_root": str(root),
        "candidates_considered": len(candidates),
        "results": results,
        "removed_count": removed,
        "skipped_count": skipped,
        "failed_count": failed,
        "freed_bytes": freed,
    }


def build_parser():
    parser = argparse.ArgumentParser(
        description="Read-only managed edit cache inventory and conservative explicit-apply pruning."
    )
    parser.add_argument(
        "--cache-root",
        default=None,
        help="Managed cache root (default: ~/.minimax-design/cache or MINIMAX_EDIT_CACHE).",
    )
    parser.add_argument(
        "--days",
        type=float,
        default=14,
        help="Entries whose mtime and atime are both older than this many days are eligible (default 14).",
    )
    parser.add_argument(
        "--project-root",
        action="append",
        default=[],
        help="Known project root (repeatable). Every root must resolve completely or nothing is proposed.",
    )
    parser.add_argument(
        "--inventory",
        action="store_true",
        help="Print the read-only cache inventory instead of a prune plan.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete the planned candidates (dry-run JSON is printed otherwise).",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    cache_root = Path(args.cache_root).expanduser() if args.cache_root else default_cache_root()
    if args.inventory:
        print(json.dumps(inventory(cache_root), ensure_ascii=False, indent=2))
        return 0
    plan = plan_prune(cache_root, days=args.days, project_roots=tuple(args.project_root))
    if not args.apply:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    report = apply_prune(plan)
    print(
        json.dumps(
            {"mode": "apply", "cache_root": plan["cache_root"], "plan": plan, "apply": report},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
