"""Local queue, official Colab transport, artifact hook, and independent watchdog."""
import argparse
import base64
import ctypes
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
from queue import Empty, Queue
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid

import colab_eta
import lora_evidence
import managed_cli
import relax_dependency
from job_log import RunLog, LogCursor
from model_cards import (
    GPU_MEMORY, HERE, SHA256, _component_path, build_component, build_lora, builtin_card_ids,
    compose_custom_card, list_component_records, list_lora_registrations, load_cards, make_plan,
    official_resolutions_for_card, read_json, sha256, validate_card, validate_comfy_options,
)

LEGACY_ROOT = Path.home() / ".h3-colab"
DATA_DIR = LEGACY_ROOT if LEGACY_ROOT.exists() else Path.home() / ".minimax-design-colab"
ROOT = Path(os.environ.get("MINIMAX_DESIGN_COLAB_HOME") or os.environ.get("H3_COLAB_HOME") or DATA_DIR).resolve()
JOB_ID = re.compile(r"h3-[a-f0-9]{24}")
MARK = "H3COLAB "
REMOTE_SETUP_EVENT_FIELDS = {
    "gpu_verified": ("gpu", "vram_gib", "free_vram_gib", "ram_gib"),
    "preflight_ready": (),
    "environment_setup_started": ("shared_cache", "revision"),
    "environment_ready": ("cache_hit", "revision"),
    "setup_failed": ("error_kind",),
    "assets_ready": ("count", "shared_cache"),
    "prepared": ("asset_count", "environment_cache_hit"),
}
COLAB_ALLOCATION_TIMEOUT = 390
COLAB_ALLOCATION_SETTLE = 15
COLAB_CANCEL_ALLOCATION_SETTLE = 20
COLAB_PREFLIGHT_RESERVE = 45
COLAB_BACKEND_RETRY_ATTEMPTS = 30
COLAB_BACKEND_RETRY_BACKOFF_MAX = 30
COLAB_THROTTLE_BACKOFF = 60
COLAB_SETUP_RESERVE = 900
COLAB_RENDER_RESERVE_PER_SECOND = 72
MAX_TIMEOUT_SECONDS = 86400
POLL_MAX_CONSECUTIVE_FAILURES = 16
GENERATION_PRELUDE_BACKOFF = (5, 15, 30, 60, 120)
CLI_TRANSPORTS = ("auto", "native", "configured")
RUNTIME_SHAPES = ("auto", "standard", "high_mem")
QUEUE_HOOK_MODES = ("events", "notify", "off")
TERMINAL = {"completed", "failed", "cancelled", "cleanup_pending", "review_pending"}
DEFAULT_IDLE_TIMEOUT_SECONDS = 1800
MAX_IDLE_TIMEOUT_SECONDS = 7200
DEFAULT_REVIEW_TIMEOUT_SECONDS = 1800
MAX_REVIEW_TIMEOUT_SECONDS = 14400
ATTACH_SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
ENV_VAR_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
CONFIRMED_RELEASE_EVIDENCE = frozenset({
    "stop_ack", "no_active_server_sessions", "absent_from_named_server_sessions",
    "allocation_rejected", "request_not_issued",
})
HOT_SWAP_ACTIVE_PHASES = frozenset({
    "generating", "sampling", "downloading", "uploading", "preparing_runtime",
    "resume_accepted", "comfy_reused", "continuation_ready", "environment_ready",
    "assets_ready", "asset_progress", "environment_setup_started", "comfy_kept_warm",
    "detached_started", "output_ready", "generation_interrupted",
})
CAPACITY = re.compile(r"RESOURCE_EXHAUSTED|no available (?:runtime|accelerator|gpu)|"
                      r"(?:accelerator|gpu|runtime) (?:is )?unavailable|allocation (?:capacity|quota)|"
                      r"(?:not enough|insufficient) (?:resources|capacity)|no compatible runtime spec|"
                      r"^\[colab\] (?:(?P<accelerator_rejected>Backend rejected accelerator '[A-Za-z0-9]+'\.)|"
                      r"Allocation refused \(precondition failed\)\.)", re.I | re.M)
COLAB_BACKEND_HTTP_STATUS = {"Bad Gateway": 502, "Service Unavailable": 503, "Gateway Timeout": 504,
                             "Too Many Requests": 429}
COLAB_ASSIGN_BACKEND_ERROR = re.compile(
    r"^ColabRequestError: Failed to issue request (GET|POST)\b[^\r\n]*"
    r"(?:\r?\n[^\r\n]+){0,3}?:[ \t]*(Bad Gateway|Service Unavailable|Gateway Timeout|Too Many Requests)[ \t\r]*$", re.M)
COLAB_ASSIGN_REQUEST_METHOD = re.compile(r"\bin _(get|post)_assignment\b")
COLAB_ASSIGN_DISCONNECT = re.compile(
    r"^(?:requests\.exceptions\.)?ConnectionError:[ \t]+\('Connection aborted\.',\s*"
    r"RemoteDisconnected\('Remote end closed\s+connection without response'\)\)", re.M)
COLAB_ASSIGN_PROXY_ERROR = re.compile(r"^(?:requests\.exceptions\.)?ProxyError:", re.M)
COLAB_CHAINED_EXCEPTION = re.compile(r"^(?:During handling of the above exception|The above exception was the direct cause)", re.M)
COLAB_ASSIGN_NOT_ISSUED = re.compile(
    r"No valid default credentials found\.|google\.auth\.exceptions\.|\bin _get_assignment\b")
COLAB_SESSION_ROW = re.compile(r"\[([^\]]+)\] .+ \| Hardware: [^|]+ \| Shape: [^|]+ \| Variant: \S+")
COLAB_PRUNED_SESSIONS = re.compile(r"\[colab\] Pruned \d+ stale local session\(s\)\.")


if os.name == "nt":
    import _winapi
    from ctypes import wintypes

    class _RenameInfo(ctypes.Structure):
        _fields_ = [("flags", wintypes.DWORD), ("root", wintypes.HANDLE),
                    ("length", wintypes.DWORD), ("name", wintypes.WCHAR * 1)]

    _set_file_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    _set_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _set_file_info.restype = wintypes.BOOL


def _publish_json(temp, path):
    if os.name == "nt":
        # FileRenameInfoEx atomically exchanges the directory entry, retaining any open snapshot.
        encoded = os.path.abspath(path).encode("utf-16-le")
        buf = ctypes.create_string_buffer(ctypes.sizeof(_RenameInfo) + len(encoded))
        info = _RenameInfo.from_buffer(buf)
        info.flags = 3  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
        info.length = len(encoded)
        ctypes.memmove(ctypes.addressof(info) + _RenameInfo.name.offset, encoded, len(encoded))
        handle = _winapi.CreateFile(str(temp), 0x10000, 7, 0, _winapi.OPEN_EXISTING, 0x80, 0)
        try:
            if _set_file_info(handle, 22, buf, len(buf)):
                return
            code = ctypes.get_last_error()
            if code not in (1, 50, 87):  # Unsupported information class/filesystem.
                raise ctypes.WinError(code)
        finally:
            _winapi.CloseHandle(handle)
    temp.replace(path)


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".new-", mode="w",
                                     encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        deadline = time.monotonic() + 0.87
        delay = 0.001
        while True:
            try:
                _publish_json(temp, path)
                break
            except PermissionError as error:
                remaining = deadline - time.monotonic()
                if getattr(error, "winerror", None) not in (5, 32, 33) or remaining <= 0:
                    raise
                # External readers can hold a short non-shareable handle at high frequency.
                time.sleep(min(delay, remaining))
                delay = min(0.008, delay * 2)
    finally:
        temp.unlink(missing_ok=True)


def settings():
    path = ROOT / "settings.json"
    return read_json(path) if path.exists() else {}


def configure_runtime(**changes):
    config = settings()
    config.update(changes)
    if "queue_hook" in changes and config["queue_hook"] not in QUEUE_HOOK_MODES:
        raise ValueError("queue_hook must be events, notify, or off")
    gpus = config.get("gpus", [])
    if "gpus" in changes and (not gpus or len(gpus) != len(set(gpus)) or any(gpu not in GPU_MEMORY for gpu in gpus)):
        raise ValueError("Configure an ordered list of distinct Colab GPU names")
    for key in ("cache_dir", "wheelhouse"):
        if config.get(key) and (not PurePosixPath(config[key]).is_absolute() or ".." in PurePosixPath(config[key]).parts):
            raise ValueError(f"{key} must be an absolute path in the Linux Colab VM")
    drive = config.get("drive_cache_relative")
    if drive and (not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part) for part in drive.split("/"))
                  or config.get("cache_dir")):
        raise ValueError("Drive caching needs a relative folder name and is exclusive with cache_dir")
    if config.get("offline") and (drive or not config.get("cache_dir")):
        raise ValueError("Offline setup needs an already-mounted cache_dir with an executable environment")
    if "asset_workers" in config and (type(config["asset_workers"]) is not int or not 1 <= config["asset_workers"] <= 6):
        raise ValueError("asset_workers must be an integer from 1 through 6")
    if "download_streams" in changes:
        ds = config["download_streams"]
        if type(ds) is not int or not 1 <= ds <= 16:
            raise ValueError("download_streams must be an integer from 1 through 16")
    if "review_timeout_seconds" in changes:
        rt = config["review_timeout_seconds"]
        if type(rt) is not int or (rt != 0 and not 60 <= rt <= MAX_REVIEW_TIMEOUT_SECONDS):
            raise ValueError(f"review_timeout_seconds must be 0 (disable) or an integer from 60 to {MAX_REVIEW_TIMEOUT_SECONDS}")
    if "hf_token_env" in changes:
        ev = config["hf_token_env"]
        if ev and (not isinstance(ev, str) or not ENV_VAR_NAME_RE.fullmatch(ev)):
            raise ValueError("hf_token_env must be an environment variable name such as 'HF_TOKEN', never a raw secret")
    if "comfy_options" in changes:
        config["comfy_options"] = validate_comfy_options(config["comfy_options"])
    if "fallback_accounts" in changes:
        fa = config["fallback_accounts"]
        if not isinstance(fa, list) or any(not isinstance(a, str) or not a.strip() for a in fa):
            raise ValueError("fallback_accounts must be a list of saved Colab account names")
    if changes:
        save(ROOT / "settings.json", config)
    return config


def load_relax_path():
    folder = str(relax_dependency.legacy_module_path())
    if folder not in sys.path:
        sys.path.insert(0, folder)


def backend():
    load_relax_path()
    import colab_accounts
    import colab_transport
    import resource_pool
    return colab_accounts, colab_transport, resource_pool


def directory(job_id):
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid MiniMax Design Colab job ID")
    return ROOT / "jobs" / job_id


_HISTORY_CACHE = {"root": None, "at": 0.0, "data": None}


def _cached_history_summary(ttl_seconds=120.0):
    now = time.monotonic()
    key = str(ROOT)
    if (_HISTORY_CACHE["root"] == key and _HISTORY_CACHE["data"] is not None
            and 0.0 <= now - _HISTORY_CACHE["at"] < ttl_seconds):
        return _HISTORY_CACHE["data"]
    data = colab_history_summary(limit=25)
    _HISTORY_CACHE.update(root=key, at=now, data=data)
    return data


def status(job_id):
    job = directory(job_id)
    status_file = job / "status.json"
    try:
        value = read_json(status_file)
    except (ValueError, OSError) as error:
        raise ValueError(f"Cannot read status for {job_id} at {status_file}: {error}") from error
    if not isinstance(value, dict) or not isinstance(value.get("phase"), str):
        raise ValueError(f"Invalid status for {job_id} at {status_file}: missing phase")
    phase = value["phase"]
    if phase == "completed" or (phase == "cleanup_pending" and value.get("outcome") == "completed"):
        # Older jobs can retain their first allocation failure after producing an artifact.
        value.pop("allocation_failure", None)
    if value.get("segments"):
        progress = job / "segment-outputs.json"
        value["segment_outputs"] = read_json(progress) if progress.exists() else []
    if value["phase"] == "review_pending":
        kept = job / "runtime-review-keep.json"
        if kept.exists():
            value["runtime_review"].update(read_json(kept))
        value["runtime_review"]["release_requested"] = (job / "runtime-review-release.json").exists()
    hook = job / "queue-hook.json"
    if hook.is_file():
        value.update(queue_hook=read_json(hook), queue_hook_path=str(hook))
    archived_log = job / "run.log.1"
    if archived_log.is_file():
        value["previous_log_path"] = str(archived_log)
    wf_files = sorted(job.glob("workflow-round-*.json"))
    if wf_files:
        value["workflow_path"] = str(wf_files[-1])
    if phase in colab_eta.ACTIVE_PHASES:
        plan_path = job / "plan.json"
        if plan_path.is_file():
            try:
                plan_data = read_json(plan_path)
                if isinstance(plan_data, dict):
                    started_file = job / "started"
                    base_dl = None
                    if started_file.is_file() and isinstance(plan_data.get("timeout_seconds"), (int, float)):
                        base_dl = started_file.stat().st_mtime + float(plan_data["timeout_seconds"])
                    eff_dl = _effective_deadline(job, base_dl) if base_dl is not None else None
                    eta = colab_eta.compute_eta(
                        job, plan_data, value,
                        history=_cached_history_summary(),
                        effective_deadline=eff_dl,
                        read_json_fn=read_json,
                        save_fn=save,
                        mark=MARK,
                    )
                    if eta is not None:
                        value["eta"] = eta
            except Exception:
                pass
    return {**value, "status_path": str(job / "status.json"), "log_path": str(job / "run.log"), "events_path": str(job / "events.jsonl"),
            "cancel_requested": (job / "cancel").exists()}


WATCH_PHASES = {
    "awaiting_generation": "stage", "warm_idle": "stage", "output_ready": "stage",
    "sampling": "stage", "preview_ready": "stage",
    "review_pending": "blocked", "cleanup_pending": "blocked",
    "failed": "error", "completed": "complete", "cancelled": "blocked",
}


def stop_video_watches(job_id):
    """Best-effort stop all active Relax stage_watch owners bound to job_id so cancelled jobs never spam chat."""
    stopped = []
    seen = set()
    job = directory(job_id)
    watch_ids = []
    auth_dir = job / "watch-authorizations"
    if auth_dir.is_dir():
        for prep in sorted(auth_dir.glob("*.prepared.json")):
            try:
                data = read_json(prep)
                wid = data.get("watch_id")
                if isinstance(wid, str) and wid and wid not in seen:
                    seen.add(wid)
                    watch_ids.append(wid)
            except (OSError, ValueError):
                continue
    # Also scan Relax stage-watch home in case a watch was created directly via stage_watch.
    relax_home = Path(os.environ.get("KAGGLE_AGENT_HOME") or Path.home() / ".kaggle-agent").expanduser() / "stage-watch"
    if relax_home.is_dir():
        for cfg_path in sorted(relax_home.glob("*/config.json")):
            wid = cfg_path.parent.name
            if wid in seen:
                continue
            try:
                cfg = read_json(cfg_path)
                ident = cfg.get("identity") if isinstance(cfg, dict) else None
                if isinstance(ident, dict) and ident.get("path") == "job_id" and ident.get("equals") == job_id:
                    seen.add(wid)
                    watch_ids.append(wid)
            except (OSError, ValueError):
                continue
    if not watch_ids:
        return stopped
    try:
        load_relax_path()
        import stage_watch
    except Exception:
        return stopped
    for wid in watch_ids:
        try:
            res = stage_watch.stop(wid)
            if not res.get("already_terminal"):
                stopped.append(wid)
        except Exception:
            continue
    if stopped:
        log_event(job, "video_watches_stopped", watch_ids=stopped)
    return stopped


def prepare_video_watch(job_id, watch_id, thread_id, authorization_receipt, phases, workspace=None,
                        interval_seconds=None, deadline_seconds=None, stalled_seconds=None):
    """Bind a Design status file to the current host's Relax stage watcher."""
    host = os.environ.get("RELAX_AGENT_HOST")
    if host not in {"minimax", "codex", "antigravity"}:
        raise ValueError("Prepare the video watch from the installed host plugin")
    if (not isinstance(phases, list) or not phases
            or any(not isinstance(phase, str) or phase not in WATCH_PHASES for phase in phases)
            or len(set(phases)) != len(phases)):
        raise ValueError("Select distinct supported video phases")
    config = {
        "delivery_host": host, "thread_id": thread_id, "authorization_receipt": authorization_receipt,
        "progress_file": str(directory(job_id) / "status.json"), "identity": {"path": "job_id", "equals": job_id},
        "rules": [{"id": phase, "path": "phase", "equals": phase, "event_kind": WATCH_PHASES[phase],
                   "terminal": phase in TERMINAL} for phase in phases],
        "progress_keys": ["phase", "updated_at"],
    }
    for key, value in (("workspace", workspace), ("interval_seconds", interval_seconds),
                       ("deadline_seconds", deadline_seconds), ("stalled_seconds", stalled_seconds)):
        if value is not None:
            config[key] = value
    load_relax_path()
    import stage_watch
    return stage_watch.prepare(watch_id, config)


def snapshot_profile(profile):
    keys = ("id", "verified_email", "credential_file", "transport", "config_path",
            "distribution", "executable", "network_route_sha256")
    data = [profile[k] for k in keys if k in profile]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def list_cards():
    items = []
    for card in load_cards(ROOT).values():
        entry = {
            "id": card["id"],
            "mode": card.get("mode", "custom"),
            "native_h3": bool(card.get("native_h3")),
            "limits": card.get("limits"),
            "variants": [{"id": v["id"], "precision": v["precision"], "min_vram_gib": v["min_vram_gib"],
                          "min_ram_gib": v["min_ram_gib"], "gpus": list(v.get("gpus", [])),
                          "components": {key: asset["path"] for key, asset in v["assets"].items()}}
                         for v in card["variants"]],
            "loras": list(card.get("loras", {})),
        }
        official = official_resolutions_for_card(card)
        if official is not None:
            entry["official_resolutions"] = official
        items.append(entry)
    return items


def _median(values):
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return round(ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0, 2)


def colab_history_summary(limit=30):
    """Aggregate recent local Colab job performance, GPU availability and A100 VRAM observations without network I/O."""
    jobs_root = ROOT / "jobs"
    if not jobs_root.is_dir():
        return {"scanned_jobs": 0, "gpu_stats": {}, "profiles": [], "recent_runs": []}
    candidates = []
    try:
        for entry in os.scandir(jobs_root):
            if entry.is_dir() and JOB_ID.fullmatch(entry.name):
                try:
                    candidates.append((entry.stat().st_mtime, Path(entry.path)))
                except OSError:
                    continue
    except OSError:
        return {"scanned_jobs": 0, "gpu_stats": {}, "profiles": [], "recent_runs": []}
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    gpu_stats = {}
    profiles = {}
    recent_runs = []
    scanned = 0
    for _, job_dir in candidates[:max(1, min(int(limit), 80))]:
        status_path = job_dir / "status.json"
        plan_path = job_dir / "plan.json"
        if not status_path.is_file() or not plan_path.is_file():
            continue
        try:
            st = read_json(status_path)
            pl = read_json(plan_path)
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict) or not isinstance(pl, dict):
            continue
        scanned += 1
        phase = st.get("phase", "")
        card_id = pl.get("card", "")
        width, height = pl.get("width"), pl.get("height")
        res_key = f"{width}x{height}" if width and height else ""
        gpu = st.get("gpu")
        variant = st.get("variant")
        segs = len(pl.get("segments") or []) or 1
        if len(recent_runs) < 10:
            recent_runs.append({
                "job_id": job_dir.name,
                "card": card_id,
                "resolution": res_key,
                "gpu": gpu,
                "variant": variant,
                "phase": phase,
                "segments": segs,
                "timeout_seconds": pl.get("timeout_seconds"),
                "updated_at": st.get("updated_at"),
                **({"error": str(st["error"])[:140]} if st.get("error") else {}),
            })
        if gpu:
            g = gpu_stats.setdefault(gpu, {
                "completed": 0, "failed": 0, "cancelled": 0,
                "accelerator_rejected": 0, "backend_503_events": 0, "observed_vram_gib": {},
            })
            if phase == "completed":
                g["completed"] += 1
            elif phase == "cancelled":
                g["cancelled"] += 1
            elif phase in {"failed", "review_pending", "cleanup_pending"}:
                g["failed"] += 1
        alloc_sec = setup_sec = seg_sec = step_sec = None
        events_path = job_dir / "events.jsonl"
        if events_path.is_file():
            try:
                alloc_start = alloc_end = env_start = assets_end = None
                for raw in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not raw.strip():
                        continue
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    ename = ev.get("event")
                    at = ev.get("at")
                    if ename == "queue_hook" and ev.get("phase") == "allocating" and alloc_start is None and at:
                        alloc_start = at
                    elif ename == "queue_hook" and ev.get("phase") == "allocated" and at:
                        alloc_end = at
                    elif ename == "environment_setup_started" and env_start is None and at:
                        env_start = at
                    elif ename == "assets_ready" and at:
                        assets_end = at
                    elif ename == "gpu_verified" and gpu:
                        vram = ev.get("vram_gib")
                        if isinstance(vram, (int, float)) and vram > 0:
                            bucket = f"{int(round(vram))}GB"
                            gpu_stats[gpu]["observed_vram_gib"][bucket] = gpu_stats[gpu]["observed_vram_gib"].get(bucket, 0) + 1
                    elif ename == "gpu_unavailable" and ev.get("gpu"):
                        gg = gpu_stats.setdefault(ev["gpu"], {
                            "completed": 0, "failed": 0, "cancelled": 0,
                            "accelerator_rejected": 0, "backend_503_events": 0, "observed_vram_gib": {},
                        })
                        if ev.get("kind") == "accelerator_rejected":
                            gg["accelerator_rejected"] += 1
                    elif ename == "allocation_failed" and ev.get("http_status") == 503 and gpu:
                        gpu_stats[gpu]["backend_503_events"] += 1
                if alloc_start and alloc_end and alloc_end >= alloc_start:
                    alloc_sec = alloc_end - alloc_start
                if env_start and assets_end and assets_end >= env_start:
                    setup_sec = assets_end - env_start
            except OSError:
                pass
        # Extract real step speed & per-segment render duration from run.log sampling heartbeats (fast tail scan).
        log_path = job_dir / "run.log"
        if log_path.is_file() and phase in {"completed", "cancelled", "failed"}:
            try:
                size = log_path.stat().st_size
                with log_path.open("rb") as fh:
                    if size > 262144:
                        fh.seek(size - 262144)
                    tail_txt = fh.read().decode("utf-8", errors="replace")
                step_first = {}
                max_steps_seen = None
                for line in tail_txt.splitlines():
                    idx = line.find(MARK)
                    if idx < 0:
                        continue
                    try:
                        m = json.loads(line[idx + len(MARK):])
                    except ValueError:
                        continue
                    if m.get("phase") == "sampling_heartbeat" and isinstance(m.get("step"), int) and isinstance(m.get("elapsed_seconds"), (int, float)):
                        step_first.setdefault((m.get("segment_id"), m["step"]), float(m["elapsed_seconds"]))
                        if isinstance(m.get("max_steps"), int):
                            max_steps_seen = m["max_steps"]
                # Compute linear step delta across steps >= 1 within each segment.
                by_seg = {}
                for (sid, step_num), elapsed in step_first.items():
                    if step_num >= 1:
                        by_seg.setdefault(sid, []).append((step_num, elapsed))
                deltas = []
                for points in by_seg.values():
                    points.sort()
                    if len(points) >= 2 and points[-1][0] > points[0][0]:
                        deltas.append((points[-1][1] - points[0][1]) / (points[-1][0] - points[0][0]))
                if deltas:
                    step_sec = _median(deltas)
                    if max_steps_seen:
                        seg_sec = round(step_sec * max_steps_seen + 240.0, 1)
            except OSError:
                pass
        if card_id and gpu and variant and res_key:
            pkey = (card_id, gpu, variant, res_key)
            prof = profiles.setdefault(pkey, {
                "card": card_id, "gpu": gpu, "variant": variant, "resolution": res_key,
                "completed": 0, "failed": 0, "alloc_secs": [], "setup_secs": [],
                "step_secs": [], "seg_secs": [], "last_run_at": 0,
            })
            if phase == "completed":
                prof["completed"] += 1
            elif phase in {"failed", "review_pending", "cleanup_pending"}:
                prof["failed"] += 1
            if alloc_sec is not None:
                prof["alloc_secs"].append(alloc_sec)
            if setup_sec is not None:
                prof["setup_secs"].append(setup_sec)
            if step_sec is not None:
                prof["step_secs"].append(step_sec)
            if seg_sec is not None:
                prof["seg_secs"].append(seg_sec)
            prof["last_run_at"] = max(prof["last_run_at"], float(st.get("updated_at") or 0))

    summarized_profiles = []
    for prof in sorted(profiles.values(), key=lambda p: p["last_run_at"], reverse=True)[:12]:
        med_seg = _median(prof["seg_secs"])
        summarized_profiles.append({
            "card": prof["card"],
            "gpu": prof["gpu"],
            "variant": prof["variant"],
            "resolution": prof["resolution"],
            "completed": prof["completed"],
            "failed": prof["failed"],
            "median_alloc_seconds": _median(prof["alloc_secs"]),
            "median_setup_seconds": _median(prof["setup_secs"]),
            "median_seconds_per_step": _median(prof["step_secs"]),
            "estimated_minutes_per_segment": round(med_seg / 60.0, 1) if med_seg else None,
            "last_run_at": prof["last_run_at"],
        })
    return {
        "scanned_jobs": scanned,
        "gpu_stats": gpu_stats,
        "profiles": summarized_profiles,
        "recent_runs": recent_runs,
    }


def register_card(path, replace=False):
    source = Path(path)
    if not source.is_absolute() or not source.is_file():
        raise ValueError("Provide the absolute path of a local model-card JSON file")
    card = validate_card(read_json(source))
    destination = ROOT / "cards" / (card["id"] + ".json")
    if card["id"] in load_cards(ROOT) and not replace:
        raise ValueError("A card with this ID already exists. Set replace only to update it.")
    save(destination, card)
    return {"id": card["id"], "path": str(destination)}


def unregister_card(card_id):
    if not isinstance(card_id, str) or not card_id:
        raise ValueError("Provide a registered custom card_id to unregister")
    if card_id in builtin_card_ids():
        raise ValueError(f"Built-in model card '{card_id}' cannot be unregistered")
    target = ROOT / "cards" / f"{card_id}.json"
    if not target.is_file():
        raise ValueError(f"Custom model card '{card_id}' is not registered")
    target.unlink()
    return {"card_id": card_id, "removed": True, "path": str(target)}


def list_loras():
    return [lora_evidence.with_gpu_evidence(ROOT, item) for item in list_lora_registrations(ROOT)]


def register_lora(*, replace=False, **arguments):
    if "sha256" in arguments and "sha256_hex" not in arguments:
        arguments["sha256_hex"] = arguments.pop("sha256")
    registration = build_lora(ROOT, **arguments)
    destination = ROOT / "loras" / registration["card_id"] / (registration["lora_id"] + ".json")
    if destination.exists() and replace is not True:
        raise ValueError("This model card already has the LoRA registered. Set replace only to update it.")
    save(destination, registration)
    return {**registration, "path": str(destination), "gpu_load_verified": False}


def unregister_lora(card_id, lora_id):
    if not isinstance(card_id, str) or not isinstance(lora_id, str) or not card_id or not lora_id:
        raise ValueError("Provide card_id and lora_id to unregister")
    target = ROOT / "loras" / card_id / f"{lora_id}.json"
    if not target.is_file():
        raise ValueError(f"LoRA '{lora_id}' on card '{card_id}' is not registered")
    target.unlink()
    return {"card_id": card_id, "lora_id": lora_id, "removed": True, "path": str(target)}


def register_component(kind, component_id, spec, *, replace=False):
    record = build_component(kind, component_id, spec)
    target = _component_path(ROOT, kind, component_id)
    if target.exists() and replace is not True:
        raise ValueError(f"Component {kind}/{component_id} already exists. Set replace=true to overwrite.")
    save(target, record)
    return {**record, "path": str(target)}


def list_components(kind=None):
    return {"items": list_component_records(ROOT, kind=kind)}


def unregister_component(kind, component_id):
    target = _component_path(ROOT, kind, component_id)
    if not target.is_file():
        raise ValueError(f"Component {kind}/{component_id} is not registered")
    target.unlink()
    return {"kind": kind, "id": component_id, "removed": True, "path": str(target)}


def compose_card(*, card_id, workflow=None, variants=None, engine=None, custom_nodes=None,
                 loras=None, limits=None, mode=None, native_h3=False, replace=False):
    if card_id in builtin_card_ids():
        raise ValueError(f"Cannot overwrite built-in model card '{card_id}'; pick a new card_id")
    card = compose_custom_card(
        ROOT, card_id=card_id, workflow=workflow, variants=variants, engine=engine,
        custom_nodes=custom_nodes, loras=loras, limits=limits, mode=mode, native_h3=native_h3,
    )
    destination = ROOT / "cards" / f"{card['id']}.json"
    if destination.exists() and replace is not True:
        raise ValueError(f"Custom model card '{card_id}' already exists. Set replace=true to overwrite.")
    save(destination, card)
    return {"id": card["id"], "path": str(destination), "variants": [v["id"] for v in card["variants"]],
            "custom_nodes": [n["name"] for n in card.get("custom_nodes", [])],
            "comfy_repository": card.get("comfy_repository")}


def account(action="list", **arguments):
    accounts, transport, _ = backend()
    options = {"list", "add", "auth", "verify", "use", "rename", "remove", "usage"}
    if action not in options:
        raise ValueError("Unknown Colab account action")
    if action == "add" and set(arguments) - {"name", "credential_file", "config_path",
            "expected_email", "transport", "distribution", "executable"}:
        raise ValueError("Provide ADC file paths only. Credential contents are never passed through MCP.")
    if action == "add" and arguments.get("transport", "native") == "native" and os.name == "nt":
        name = accounts._name(arguments.get("name"))
        profile_id = uuid.uuid4().hex
        shell_config = ROOT / "accounts" / profile_id
        credential = Path(arguments.get("credential_file") or shell_config / "application_default_credentials.json")
        expected = arguments.get("expected_email") or (name if "@" in name else "")
        if not credential.is_absolute() or (expected and not accounts.EMAIL_RE.fullmatch(expected)):
            raise ValueError("Supply an absolute ADC file path and a valid expected Google email")
        with accounts._transaction() as data:
            if name in data["accounts"] or any(Path(p["credential_file"]) == credential
                                               for p in data["accounts"].values()):
                raise ValueError("This Colab account name or ADC file is already registered")
            data["accounts"][name] = {"name": name, "id": profile_id, "credential_file": str(credential),
                                      "config_path": str(shell_config / "sessions.json"), "transport": "native",
                                      "distribution": "", "executable": "colab", "expected_email": expected.lower(),
                                      "verified_email": "", "network_route_spec": "", "network_route_sha256": ""}
            if not data.get("active"):
                data["active"] = name
        return {"status": "added", "account": name, "verified": False}
    if action in {"auth", "verify"}:
        profile = accounts.resolve(arguments.get("name", ""))
        if action == "verify" and managed_cli.supports(profile):
            version = managed_cli.latest() or managed_cli.BASELINE
            candidates = [version] if version == managed_cli.BASELINE else [version, managed_cli.BASELINE]
            answer = None
            google = None
            for cand_ver in candidates:
                client = managed_cli.NativeCLI(ROOT, profile, cand_ver, transport)
                answer = client.run_colab(profile["name"], ["whoami"], timeout_seconds=28)
                if answer["exit_code"] == 0 and answer["stdout"].strip():
                    try:
                        google = accounts.parse_whoami(answer["stdout"])
                        break
                    except Exception:
                        google = None
            if google is not None:
                expected = profile.get("expected_email") or profile.get("verified_email")
                if expected and google["email"] != expected:
                    raise RuntimeError("ADC belongs to another Google identity")
                with accounts._transaction() as data:
                    current = data["accounts"].get(profile["name"])
                    if not current or snapshot_profile(current) != snapshot_profile(profile):
                        raise RuntimeError("Profile changed while its identity was checked")
                    if any(p["id"] != profile["id"] and p.get("verified_email") == google["email"]
                           for p in data["accounts"].values()):
                        raise RuntimeError("This Google identity is already registered")
                    if accounts._has_claim(profile["id"]) and current.get("verified_email") != google["email"]:
                        raise RuntimeError("An active job owns this profile")
                    from datetime import datetime, timezone
                    current.update(verified_email=google["email"], verified_at=datetime.now(timezone.utc).isoformat())
                return {"status": "verified", "account": profile["name"], **google}
        if action == "auth" and profile["transport"] == "native":
            config = ROOT / "accounts" / profile["id"]
            return {"account": profile["name"], "human_authorization_required": True,
                    "command_argv": ["gcloud", "auth", "application-default", "login",
                                     "--scopes=" + ",".join(accounts.SCOPES)],
                    "environment": {"CLOUDSDK_CONFIG": str(config)},
                    "generated_adc_file": str(config / "application_default_credentials.json"),
                    "expected_adc_file": profile["credential_file"]}
    if action == "usage":
        cli_transport = validate_cli_transport(arguments.get("cli_transport", "auto"))
        profile = accounts.resolve(arguments.get("name", ""))
        client, _ = select_cli(profile, accounts, transport, cli_transport=cli_transport)
        reply = client.run_colab(profile["name"], ["usage"], timeout_seconds=20)
        lines = [line for line in reply["stdout"].splitlines()
                 if line.startswith(("Current balance:", "Usage rate:", "Active assignments:"))]
        return {"account": profile["name"], "identity": profile.get("verified_email"), "usage": lines,
                "verified": reply["exit_code"] == 0 and bool(lines)}
    result = accounts.manage({"action": action, **arguments})
    if action == "list":
        result["accounts"] = [{key: value for key, value in profile.items()
                               if key in {"name", "transport", "verified_email", "verified_at"}}
                              for profile in result["accounts"]]
    if action == "add" and isinstance(result.get("account"), dict):
        result["account"] = result["account"]["name"]
    if "reason" in result:
        result["reason"] = transport.redact(result["reason"])[-2000:]
    return result


def validate_cli_transport(value):
    if value not in CLI_TRANSPORTS:
        raise ValueError("cli_transport must be auto, native, or configured")
    return value


def parse_cli_version(stdout):
    return next((line.partition(":")[2].strip() for line in stdout.splitlines()
                 if line.strip().startswith("Version:")), "")


def wsl_proxy_diagnostics(stderr):
    for line in clean_cli_text(stderr).splitlines():
        folded = line.casefold()
        if ("wsl:" in folded and "localhost" in folded
                and ("not mirrored" in folded or "未镜像" in folded or "不支持 localhost 代理" in folded)):
            return ["wsl_localhost_proxy_not_mirrored"]
    return []


def transport_preference(profile, mode):
    use_configured = mode == "configured" or mode == "auto" and (
        profile["transport"] == "wsl" or profile.get("network_route_spec"))
    return {
        "configured": profile["transport"],
        "preferred": profile["transport"] if use_configured else "native",
        "explicit_network_route": bool(profile.get("network_route_spec")),
    }


def select_cli(profile, accounts, legacy, bound=None, *, cli_transport="auto"):
    """An unbound native selection always verifies this profile with a live whoami."""
    validate_cli_transport(cli_transport)
    if ((cli_transport == "native" and bound == "legacy")
            or (cli_transport == "configured" and bound not in (None, "legacy"))):
        raise RuntimeError("The saved Colab CLI binding conflicts with the planned transport")
    if bound == "legacy":
        return managed_cli.configured(legacy, profile), "legacy"
    if bound:
        return managed_cli.NativeCLI(ROOT, profile, bound, legacy), bound
    if cli_transport == "configured" or (cli_transport == "auto" and (
            profile["transport"] == "wsl" or profile.get("network_route_spec"))):
        return managed_cli.configured(legacy, profile), "legacy"
    if profile.get("network_route_spec"):
        raise RuntimeError("Native Colab CLI cannot use this profile's explicitly configured network route")
    if managed_cli.supports(profile):
        version = managed_cli.latest()
        for candidate in dict.fromkeys(x for x in (version, managed_cli.BASELINE) if x):
            try:
                native = managed_cli.NativeCLI(ROOT, profile, candidate, legacy)
                reply = native.run_colab(profile["name"], ["whoami"], timeout_seconds=25)
                if (reply["exit_code"] == 0 and
                        accounts.parse_whoami(reply["stdout"])["email"] == profile["verified_email"]):
                    return native, candidate
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
    if cli_transport == "native" or (os.name == "nt" and profile["transport"] == "native"):
        raise RuntimeError("The native CLI could not verify this account. Check ADC and the official CLI version.")
    return managed_cli.configured(legacy, profile), "legacy"


def checked_cli(profile, accounts, legacy, bound=None, *, cli_transport, timeout, diagnostics=None):
    client, selected = select_cli(profile, accounts, legacy, bound, cli_transport=cli_transport)
    if bound is None and selected != "legacy":
        return client, selected, True
    reply = client.run_colab(profile["name"], ["whoami"], timeout_seconds=timeout)
    if selected == "legacy" and profile["transport"] == "wsl" and diagnostics is not None:
        diagnostics.extend(wsl_proxy_diagnostics(reply.get("stderr", "")))
    verified = reply["exit_code"] == 0 and accounts.parse_whoami(reply["stdout"])["email"] == profile.get("verified_email")
    return client, selected, verified


def check_cli_update(name="", cli_transport="auto"):
    validate_cli_transport(cli_transport)
    accounts, legacy, _ = backend()
    profile = accounts.resolve(name)
    client, selected = select_cli(profile, accounts, legacy, cli_transport=cli_transport)
    reply = client.run_colab(profile["name"], ["version"], timeout_seconds=18)
    installed = parse_cli_version(reply["stdout"])
    result = {"version": installed, "latest": managed_cli.latest(), "native": selected != "legacy",
              "cli_transport": cli_transport, "exit_code": reply["exit_code"], "checked_at": time.time()}
    save(ROOT / "cli-update.json", result)
    return result


def check_cli_update_on_startup():
    """A user-requested check remains live; reuse a recent successful background check."""
    receipt = ROOT / "cli-update.json"
    try:
        cached = read_json(receipt)
        if (isinstance(cached, dict) and cached.get("exit_code") == 0 and cached.get("latest")
                and 0 <= time.time() - float(cached["checked_at"]) < 24 * 60 * 60):
            return
    except (OSError, KeyError, TypeError, ValueError):
        pass
    check_cli_update()


def doctor(name="", live=False, cli_transport="auto"):
    validate_cli_transport(cli_transport)
    accounts, transport, _ = backend()
    state = transport.doctor(name)
    keys = ("status", "account", "transport", "cli_installed", "adc_file_exists", "verified_email", "reason")
    result = {key: state[key] for key in keys if key in state}
    if live:
        profile = accounts.resolve(name)
        diagnostics = []
        client, selected, result["cli_authenticated"] = checked_cli(
            profile, accounts, transport, cli_transport=cli_transport, timeout=20, diagnostics=diagnostics)
        result["active_cli"] = f"native {selected}" if selected != "legacy" else profile["transport"]
        result["cli_route"] = transport_preference(profile, cli_transport)
        if result["cli_authenticated"]:
            version_reply = client.run_colab(profile["name"], ["version"], timeout_seconds=15)
            if (selected == "legacy" and profile["transport"] == "wsl"
                    and "wsl_localhost_proxy_not_mirrored" not in diagnostics):
                diagnostics.extend(wsl_proxy_diagnostics(version_reply.get("stderr", "")))
            cli_version = parse_cli_version(version_reply["stdout"]) if version_reply["exit_code"] == 0 else ""
            if cli_version or selected != "legacy":
                result["cli_version"] = cli_version or selected
            if selected == "legacy" and cli_version == "0.8.0" and isinstance(client, managed_cli.WSLExecCLI):
                result["cli_route"]["kernel_websocket_policy"] = "child_compat_if_jupyter_0.9.0"
            if selected != "legacy":
                result.update(status="ready", cli_installed=True, adc_file_exists=True)
            elif result.get("status") == "ready_for_identity_check":
                result["status"] = "ready"
        if diagnostics:
            result["cli_diagnostics"] = diagnostics
            if managed_cli.supports(profile):
                result["cli_route"]["native_probe_available"] = True
    configuration = settings()
    result.update(home=str(ROOT), cold_start=not bool(configuration.get("cache_dir") or configuration.get("drive_cache_relative")),
                  cache_dir=configuration.get("cache_dir"), offline=configuration.get("offline", False))
    try:
        from runtime_lifecycle import LIFECYCLE
        result["runtime_lifecycle"] = LIFECYCLE.status()
    except Exception:
        pass
    return result


def _resolve_vault_plan_references(arguments):
    """Expand ``from_prompt_binding`` and ``vault_references`` into concrete local file paths."""
    refs = dict(arguments.get("references") or {})
    binding_path = arguments.get("from_prompt_binding")
    if binding_path:
        import prompt_bindings

        bound = prompt_bindings.get_prompt_assets(binding_path)
        if not bound.get("usable", True):
            raise ValueError(bound.get("warning") or f"Prompt binding is inactive: {binding_path}")
        for item in bound.get("assets") or []:
            kind = item.get("kind")
            slot = item.get("slot")
            fpath = item.get("path")
            if kind in ("image", "video", "audio") and isinstance(slot, int) and isinstance(fpath, str) and fpath:
                key = f"{kind}_{slot}"
                refs.setdefault(key, fpath)
    vault_refs = arguments.get("vault_references")
    if vault_refs is not None:
        if not isinstance(vault_refs, dict):
            raise ValueError("vault_references must map reference slots (e.g. image_1) to Studio Vault asset/version IDs")
        import asset_vault

        for slot_key, ref_id in vault_refs.items():
            if not isinstance(ref_id, str) or not ref_id.strip():
                raise ValueError(f"vault_references[{slot_key!r}] must be a nonempty Studio Vault asset or version ID")
            is_ver = ref_id.startswith("ver-")
            resolved = asset_vault.resolve_asset_file_path(
                asset_id=None if is_ver else ref_id,
                version_id=ref_id if is_ver else None,
            )
            if not resolved or not Path(resolved).is_file():
                raise ValueError(f"Studio Vault asset {ref_id!r} for slot {slot_key!r} has no readable local file")
            refs[slot_key] = resolved
    if refs:
        arguments["references"] = refs


def plan_video(**arguments):
    raw_plan_args = {k: v for k, v in arguments.items() if k not in {"hf_token"}}
    _resolve_vault_plan_references(arguments)
    cli_transport = validate_cli_transport(arguments.get("cli_transport", "auto"))
    runtime_shape = arguments.get("runtime_shape", "auto")
    if runtime_shape not in RUNTIME_SHAPES:
        raise ValueError("runtime_shape must be auto, standard, or high_mem")
    config = settings()
    if "comfy_options" not in arguments and isinstance(config.get("comfy_options"), dict):
        arguments["comfy_options"] = dict(config["comfy_options"])
    elif isinstance(arguments.get("comfy_options"), dict) and isinstance(config.get("comfy_options"), dict):
        arguments["comfy_options"] = {**config["comfy_options"], **arguments["comfy_options"]}
    queue_hook_mode = arguments.get("queue_hook", config.get("queue_hook", "events"))
    if queue_hook_mode not in QUEUE_HOOK_MODES:
        raise ValueError("queue_hook must be events, notify, or off")
    plan = make_plan(ROOT, arguments, config)
    preflight_only = arguments.get("preflight_only", False)
    if type(preflight_only) is not bool:
        raise ValueError("preflight_only must be a boolean")
    hold_for_generation = arguments.get("hold_for_generation", False)
    if type(hold_for_generation) is not bool or preflight_only and hold_for_generation:
        raise ValueError("Choose either standalone preflight or preparation on a retained runtime")
    keep_runtime = arguments.get("keep_runtime", False)
    if type(keep_runtime) is not bool or (preflight_only and keep_runtime):
        raise ValueError("keep_runtime must be a boolean and cannot be combined with preflight_only")
    idle_timeout = arguments.get("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS)
    if type(idle_timeout) is not int or not 60 <= idle_timeout <= MAX_IDLE_TIMEOUT_SECONDS:
        raise ValueError(f"idle_timeout_seconds must be an integer from 60 to {MAX_IDLE_TIMEOUT_SECONDS}")
    review_timeout = arguments.get("review_timeout_seconds", config.get("review_timeout_seconds", DEFAULT_REVIEW_TIMEOUT_SECONDS))
    if type(review_timeout) is not int or (review_timeout != 0 and not 60 <= review_timeout <= MAX_REVIEW_TIMEOUT_SECONDS):
        raise ValueError(f"review_timeout_seconds must be 0 or an integer from 60 to {MAX_REVIEW_TIMEOUT_SECONDS}")
    download_streams = arguments.get("download_streams", config.get("download_streams", 12))
    if type(download_streams) is not int or not 1 <= download_streams <= 16:
        raise ValueError("download_streams must be an integer from 1 to 16")
    hf_token_env = arguments.get("hf_token_env", config.get("hf_token_env", "HF_TOKEN"))
    if hf_token_env and (not isinstance(hf_token_env, str) or not ENV_VAR_NAME_RE.fullmatch(hf_token_env)):
        raise ValueError("hf_token_env must be an environment variable name such as 'HF_TOKEN'")
    attach_session = arguments.get("attach_session")
    if attach_session is not None and (not isinstance(attach_session, str) or not ATTACH_SESSION_RE.fullmatch(attach_session)):
        raise ValueError("attach_session must be a valid existing Colab session identifier")
    release_on_finish = arguments.get("release_on_finish", True if attach_session is None else False)
    if type(release_on_finish) is not bool:
        raise ValueError("release_on_finish must be a boolean")
    check_cu = arguments.get("check_cu_before_start", False)
    if type(check_cu) is not bool:
        raise ValueError("check_cu_before_start must be a boolean")
    accounts, _, _ = backend()
    profile = accounts.resolve(arguments.get("account", ""))
    if not profile.get("verified_email"):
        raise ValueError("Verify the saved Colab account before planning a run")
    if cli_transport == "native" and profile.get("network_route_spec"):
        raise ValueError("Native Colab CLI cannot use this profile's explicitly configured network route")
    raw_fallbacks = arguments.get("fallback_accounts", config.get("fallback_accounts", []))
    if not isinstance(raw_fallbacks, list):
        raise ValueError("fallback_accounts must be a list of verified Colab account names")
    fallback_accounts = []
    for fb in raw_fallbacks:
        if not isinstance(fb, str) or not fb.strip() or fb == profile["name"] or fb in fallback_accounts:
            continue
        fb_prof = accounts.resolve(fb)
        if not fb_prof.get("verified_email"):
            raise ValueError(f"Fallback Colab account '{fb}' must be verified first")
        fallback_accounts.append(fb_prof["name"])
    segment_count = len(plan.get("segments", ())) or 1
    pixels = int(plan["width"]) * int(plan["height"])
    per_segment_default = 3600 if pixels >= 900_000 else 1800
    default_timeout = (COLAB_ALLOCATION_TIMEOUT + COLAB_ALLOCATION_SETTLE + COLAB_PREFLIGHT_RESERVE
                       if preflight_only else min(43200, 1800 + per_segment_default * segment_count))
    timeout = arguments.get("timeout_seconds", default_timeout)
    setup = arguments.get("setup_timeout_seconds", min(timeout, 1800) if type(timeout) is int else 1800)
    if type(timeout) is not int or type(setup) is not int or not 60 <= setup <= timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"Expected 60 ≤ setup_timeout_seconds ≤ timeout_seconds ≤ {MAX_TIMEOUT_SECONDS}")
    runtime_options = {k: config[k] for k in ("cache_dir", "offline", "wheelhouse", "asset_workers") if k in config}
    runtime_options["download_streams"] = download_streams
    if hf_token_env:
        runtime_options["hf_token_env"] = hf_token_env
    if plan.get("comfy_options"):
        runtime_options["comfy_options"] = plan["comfy_options"]
    if plan.get("comfy_repository"):
        runtime_options["comfy_repository"] = plan["comfy_repository"]
    if plan.get("custom_nodes"):
        runtime_options["custom_nodes"] = plan["custom_nodes"]
    plan["drive_cache_relative"] = config.get("drive_cache_relative", "")
    for key in ("cache_dir", "wheelhouse"):
        if runtime_options.get(key) and not PurePosixPath(runtime_options[key]).is_absolute():
            raise ValueError(f"{key} must be an absolute Colab filesystem path")
    requested_id = "h3-" + uuid.uuid4().hex[:24]
    job = directory(requested_id)
    plan.update(job_id=requested_id, account=profile["name"], profile_id=profile["id"],
                profile_fingerprint=snapshot_profile(profile), timeout_seconds=timeout,
                runner_sha256=sha256(HERE / "runtime_remote.py"),
                setup_timeout_seconds=setup, runtime_options=runtime_options, preflight_only=preflight_only,
                loras=arguments.get("loras", {}), cli_transport=cli_transport, runtime_shape=runtime_shape,
                hold_for_generation=hold_for_generation, keep_runtime=keep_runtime,
                idle_timeout_seconds=idle_timeout, review_timeout_seconds=review_timeout,
                queue_hook=queue_hook_mode,
                **({"attach_session": attach_session, "release_on_finish": release_on_finish} if attach_session else {}),
                **({"fallback_accounts": fallback_accounts} if fallback_accounts else {}),
                **({"check_cu_before_start": True} if check_cu else {}))
    save(job / "plan.json", plan)
    save(job / "plan-args.json", raw_plan_args)
    digest = sha256(job / "plan.json")
    batch = {"segments": plan["segments"]} if "segments" in plan else {}
    save(job / "status.json", {"job_id": requested_id, "phase": "planned", "plan_sha256": digest,
                                "runtime_released": None, "updated_at": time.time(),
                                "preflight_only": preflight_only, "cli_transport": cli_transport,
                                "runtime_shape": runtime_shape, "hold_for_generation": hold_for_generation,
                                "audio_mode": plan["audio_mode"], "continuation": plan["continuation"],
                                "takes": plan["takes"], **batch})
    history_hints = None
    if not preflight_only:
        hist = colab_history_summary(limit=25)
        res_key = f"{plan['width']}x{plan['height']}"
        cand_gpus = {c["gpu"] for c in plan["candidates"]}
        matching = [p for p in hist["profiles"] if p["card"] == plan["card"] and p["resolution"] == res_key and p["gpu"] in cand_gpus]
        relevant_gpus = {g: hist["gpu_stats"][g] for g in sorted(cand_gpus) if g in hist["gpu_stats"]}
        if matching or relevant_gpus:
            history_hints = {"gpu_stats": relevant_gpus, "matching_profiles": matching[:4]}
            timed = [p["estimated_minutes_per_segment"] for p in matching if p.get("estimated_minutes_per_segment")]
            if timed:
                est_total_s = int(max(timed) * 60 * segment_count + 900)
                history_hints["estimated_total_seconds"] = est_total_s
                if est_total_s > timeout:
                    plan.setdefault("warnings", []).append(
                        f"Based on local history ({max(timed):.1f} min/segment × {segment_count} segments + setup), "
                        f"estimated runtime (~{est_total_s}s) exceeds timeout_seconds ({timeout}s). "
                        "Consider raising timeout_seconds (up to 86400s) or splitting segments; you can also call "
                        "update_video_timeout while running."
                    )
    return {k: plan[k] for k in ("job_id", "card", "loras", "width", "height", "seconds", "account",
                                 "timeout_seconds", "setup_timeout_seconds", "preflight_only", "cli_transport",
                                 "runtime_shape", "hold_for_generation", "keep_runtime", "idle_timeout_seconds",
                                 "review_timeout_seconds", "queue_hook", "audio_mode", "continuation", "takes")} | {
        "plan_sha256": digest,
        "cli_route": transport_preference(profile, cli_transport),
        "candidates": [{"gpu": c["gpu"], "variant": c["variant"], "precision": c["precision"],
                        "total_model_bytes": sum(a["size_bytes"] for a in c["assets"]),
                        "upload_paths": [] if preflight_only else [a["local_path"] for a in c["uploads"]]}
                       for c in plan["candidates"]],
        "setup_mode": "drive_cache" if plan["drive_cache_relative"] else "offline_cache" if runtime_options.get("offline") else
                      "persistent_cache" if runtime_options.get("cache_dir") else "cold_boot",
        "charged": False, **batch,
        **({k: plan[k] for k in ("official_resolution", "sampling", "comfy_options", "custom_nodes",
                                 "comfy_repository", "attach_session", "release_on_finish",
                                 "fallback_accounts", "check_cu_before_start") if k in plan}),
        **({"history_hints": history_hints} if history_hints else {}),
        **({"warnings": plan["warnings"]} if plan.get("warnings") else {})}


class _DetachedProcess:
    """Minimal Popen-compatible handle for a WMI-spawned Windows process."""

    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        if os.name != "nt":
            return None
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, self.pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return 1
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259:  # STILL_ACTIVE
                return None
            return int(code.value)
        finally:
            kernel32.CloseHandle(handle)

    def kill(self):
        if os.name != "nt":
            return
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x0001, False, self.pid)  # PROCESS_TERMINATE
        if not handle:
            return
        try:
            kernel32.TerminateProcess(handle, 1)
        finally:
            kernel32.CloseHandle(handle)

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while True:
            code = self.poll()
            if code is not None:
                return code
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(cmd=f"pid:{self.pid}", timeout=timeout)
            time.sleep(0.1)


def _terminate_worker(worker, timeout=12):
    """Terminate the worker process (and its child CLI tree for real OS processes) and confirm exit."""
    is_real_proc = isinstance(worker, (subprocess.Popen, _DetachedProcess))
    pid = getattr(worker, "pid", None) if is_real_proc else None
    if is_real_proc and isinstance(pid, int) and pid > 0:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL, capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=10, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            import signal
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    try:
        if worker.poll() is None:
            worker.kill()
    except OSError:
        pass
    try:
        worker.wait(timeout=timeout)
        return True
    except (subprocess.TimeoutExpired, OSError):
        return worker.poll() is not None


def _shorten_cancelled_allocation_deadline(job, killed_at):
    """After worker tree termination on user cancel, tighten unknown allocation settle to COLAB_CANCEL_ALLOCATION_SETTLE."""
    lease_path = job / "lease.json"
    if not lease_path.is_file():
        return
    try:
        lease = read_json(lease_path)
    except (OSError, ValueError):
        return
    if not isinstance(lease, dict) or lease.get("released") is True or lease.get("new_outcome") != "unknown":
        return
    current = lease.get("allocation_deadline")
    tight = float(killed_at) + COLAB_CANCEL_ALLOCATION_SETTLE
    if isinstance(current, (int, float)) and math.isfinite(current):
        tight = min(float(current), tight)
    updated = {**lease, "allocation_deadline": tight, "cancelled_at": float(killed_at)}
    save(lease_path, updated)
    log_event(job, "allocation_cancel_settle_tightened", session=lease.get("session"),
              allocation_deadline=tight, settle_seconds=max(0, int(math.ceil(tight - killed_at))))


def _spawn_detached_via_wmi(argv, cwd, log_path):
    """Spawn a Windows background process via WMI so it escapes a restrictive parent Job Object."""
    exe = Path(argv[0])
    pythonw = exe.with_name("pythonw.exe")
    cmd_argv = [str(pythonw if exe.name.lower() == "python.exe" and pythonw.is_file() else exe),
                *argv[1:], "--log-file", str(log_path)]
    cmdline = subprocess.list2cmdline(cmd_argv)
    env_items = [f"{k}={v}" for k, v in os.environ.items() if "=" not in k]
    env_json_b64 = base64.b64encode(json.dumps(env_items, ensure_ascii=False).encode("utf-8")).decode("ascii")
    ps = (
        "$ProgressPreference='SilentlyContinue'\n"
        f"$envArr = [string[]](ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{env_json_b64}'))))\n"
        "$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0; EnvironmentVariables = $envArr }\n"
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{"
        f"CommandLine={cmdline!r}; CurrentDirectory={str(cwd)!r}; ProcessStartupInformation=$startup"
        "}\n"
        'Write-Output "$($r.ReturnValue) $($r.ProcessId)"\n'
    )
    encoded = base64.b64encode(ps.encode("utf-16le")).decode("ascii")
    reply = subprocess.run(
        ["powershell", "-NoProfile", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=20,
    )
    parts = reply.stdout.strip().split()
    if reply.returncode == 0 and len(parts) == 2 and parts[0] == "0" and parts[1].isdigit() and int(parts[1]) > 0:
        return _DetachedProcess(int(parts[1]))
    raise OSError(f"Win32_Process.Create failed: rc={reply.returncode} out={reply.stdout.strip()!r}")


def background(command, job, log_name, *, script=None, arguments=()):
    script = Path(__file__).resolve() if script is None else script
    argv = [sys.executable, "-B", str(script), command, job.name, *arguments]
    log_path = job / log_name
    with log_path.open("ab") as log:
        if os.name != "nt":
            return subprocess.Popen(argv, cwd=HERE, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True)
        base_flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        detached = base_flags | getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
        try:
            return subprocess.Popen(argv, cwd=HERE, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    creationflags=detached, close_fds=True)
        except OSError:
            try:
                return _spawn_detached_via_wmi(argv, HERE, log_path)
            except (OSError, subprocess.SubprocessError):
                return subprocess.Popen(argv, cwd=HERE, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                        creationflags=base_flags, close_fds=True)


def colab_capacity(plan, pool):
    report = pool.status(provider="colab", account_id=plan["profile_id"], active_only=True)
    usage = report["usage"][0]
    slots = [{"claim_id": claim["id"], "job_id": claim["run_id"], "state": claim["state"],
              "accelerator": claim["accelerator"], "external": claim["external"],
              "age_seconds": max(0, int(time.time() - claim["created_at"]))} for claim in report["claims"]]
    return {"total": usage["total"], "limit": usage["total_limit"], "active_claims": slots}


def capacity_message(capacity):
    holders = ", ".join(f"{slot['claim_id']} ({slot['job_id']}, {slot['state']}, {slot['accelerator']}, "
                        f"{slot['age_seconds']}s)" for slot in capacity["active_claims"])
    return (f"Local Colab admission occupied {capacity['total']}/{capacity['limit']}; "
            f"active claims at check: {holders or 'none'}. No allocation request was submitted by this attempt.")


def _timeout_override_path(job):
    return job / "timeout-override.json"


def _effective_deadline(job, base_deadline):
    """Read live dynamic timeout extension/override if present without mutating frozen plan.json."""
    path = _timeout_override_path(job)
    if path.is_file():
        try:
            data = read_json(path)
            raw = data.get("deadline_epoch") if isinstance(data, dict) else None
            if isinstance(raw, (int, float)) and math.isfinite(raw) and raw > 0:
                return float(raw)
        except (OSError, ValueError):
            pass
    return float(base_deadline)


def update_video_timeout(job_id, *, timeout_seconds=None, extend_seconds=None, reason=""):
    """Dynamically adjust or extend a live Colab job's timeout without altering its frozen plan_sha256."""
    if (timeout_seconds is None) == (extend_seconds is None):
        raise ValueError("Provide exactly one of timeout_seconds or extend_seconds")
    job = directory(job_id)
    state = status(job_id)
    if state["phase"] in {"completed", "failed", "cancelled"}:
        raise ValueError(f"Cannot adjust timeout on finished job in phase '{state['phase']}'")
    plan = read_json(job / "plan.json")
    now = time.time()
    started_file = job / "started"
    started_epoch = started_file.stat().st_mtime if started_file.is_file() else now
    current_deadline = _effective_deadline(job, started_epoch + float(plan["timeout_seconds"]))
    if extend_seconds is not None:
        if type(extend_seconds) is not int or not 1 <= extend_seconds <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"extend_seconds must be an integer from 1 to {MAX_TIMEOUT_SECONDS}")
        new_deadline = min(started_epoch + MAX_TIMEOUT_SECONDS, max(now, current_deadline) + extend_seconds)
    else:
        if type(timeout_seconds) is not int or not 60 <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds must be an integer from 60 to {MAX_TIMEOUT_SECONDS}")
        new_deadline = started_epoch + timeout_seconds
        if new_deadline <= now + 30:
            raise ValueError("New timeout_seconds would expire immediately; choose a larger value or use cancel_video")
    effective_total = max(60, int(round(new_deadline - started_epoch)))
    record = {
        "job_id": job_id,
        "deadline_epoch": new_deadline,
        "effective_timeout_seconds": effective_total,
        "updated_at": now,
        "reason": str(reason or "").strip()[:240],
    }
    save(_timeout_override_path(job), record)
    update(job, state["phase"], effective_timeout_seconds=effective_total, effective_deadline=new_deadline)
    log_event(job, "timeout_updated", effective_timeout_seconds=effective_total,
              deadline_epoch=new_deadline, remaining_seconds=max(0, int(new_deadline - now)),
              reason=record["reason"])
    return {
        "job_id": job_id,
        "phase": state["phase"],
        "effective_timeout_seconds": effective_total,
        "effective_deadline": new_deadline,
        "remaining_seconds": max(0, int(new_deadline - now)),
        "override_path": str(_timeout_override_path(job)),
    }


def audit_video_claims(job_id):
    """Inspect local claims for the account of one saved plan, including stale review/orphaned claims."""
    plan = read_json(directory(job_id) / "plan.json")
    _, _, pool = backend()
    report = colab_capacity(plan, pool)
    now = time.time()
    for slot in report["active_claims"]:
        owned_job = slot["job_id"]
        if slot["external"] or not JOB_ID.fullmatch(owned_job):
            continue
        job = directory(owned_job)
        try:
            state = read_json(job / "status.json")
            lease = read_json(job / "lease.json") if (job / "lease.json").is_file() else {}
            claim = read_json(job / "claim.json")
            owned_plan = read_json(job / "plan.json") if (job / "plan.json").is_file() else {}
            if claim["id"] != slot["claim_id"]:
                slot["local_evidence"] = "claim_mismatch"
                continue
            slot["job_phase"] = state["phase"]
            heartbeat = job / "monitor-heartbeat"
            hb_age = int(max(0, now - (heartbeat.stat().st_mtime if heartbeat.is_file() else float(state.get("updated_at") or 0))))
            slot["heartbeat_age_seconds"] = hb_age
            slot["runtime_released"] = state.get("runtime_released")
            slot["lease_released"] = lease.get("released")
            slot["review_decision"] = (state.get("runtime_review") or {}).get("decision")
            settled = (not lease) or allocation_has_settled(lease)
            if lease:
                slot["allocation_settled"] = settled
                rem = allocation_settle_remaining(lease)
                if rem is not None and rem > 0:
                    slot["allocation_settle_remaining_seconds"] = rem
            budget = int(owned_plan.get("timeout_seconds") or 10800)
            is_terminal = state["phase"] in {"completed", "failed", "cancelled"}
            is_releasing_active = state["phase"] == "releasing" and hb_age <= 180
            is_stale_retained = state["phase"] in {"review_pending", "cleanup_pending", "releasing"} and hb_age > 180
            is_orphaned_expired = hb_age > 180 and slot["age_seconds"] > budget + 600
            if is_releasing_active:
                slot["releasing_in_progress"] = True
                slot["reconcilable"] = False
            if is_terminal:
                slot["terminal_job_with_active_claim"] = True
                slot["inconsistent_release"] = (slot["runtime_released"] is True
                                                and (slot["lease_released"] is False
                                                     or slot["review_decision"] == "pending"))
            if is_terminal or is_stale_retained or is_orphaned_expired:
                slot["reconcilable"] = (hb_age > 180) and settled
                if is_stale_retained or is_orphaned_expired:
                    slot["stale_claim"] = True
                slot["evidence_paths"] = [str(job / name) for name in
                                          ("status.json", "lease.json", "claim.json", "events.jsonl")
                                          if (job / name).is_file()]
        except (OSError, ValueError, KeyError, TypeError):
            slot["local_evidence"] = "missing_or_invalid_job_receipt"
    return report


def reconcile_video_claim(job_id, claim_id, confirm=False):
    """Release an exact terminal, review_pending, cleanup_pending or stale orphaned job's internal claim after live Colab absence verification."""
    if confirm is not True:
        raise ValueError("Set confirm=true after reviewing the local audit and exact claim ID")
    job = directory(job_id)
    state = read_json(job / "status.json")
    phase = state["phase"]
    heartbeat = job / "monitor-heartbeat"
    hb_recent = heartbeat.exists() and time.time() - heartbeat.stat().st_mtime < 180
    if hb_recent:
        raise ValueError("The job monitor was recently active; wait until it no longer owns cleanup")
    plan_path = job / "plan.json"
    plan_hash = sha256(plan_path)
    started_path = job / "started"
    if not started_path.is_file() or started_path.read_text(encoding="utf-8").strip() != plan_hash:
        raise ValueError("The running plan no longer matches the approved plan")
    plan = read_json(plan_path)
    stale_nonterminal = (phase not in {"completed", "failed", "cancelled", "review_pending", "cleanup_pending", "releasing"}
                         and time.time() - float(state.get("updated_at") or 0) > 180)
    if phase not in {"completed", "failed", "cancelled", "review_pending", "cleanup_pending", "releasing"} and not stale_nonterminal:
        raise ValueError("Claim reconciliation applies only to terminal, review/cleanup/releasing, or stale orphaned jobs")
    claim = read_json(job / "claim.json")
    if claim["id"] != claim_id:
        raise ValueError("Provide the claim ID recorded for this job")
    lease_path = job / "lease.json"
    lease = read_json(lease_path) if lease_path.is_file() else None
    session = lease["session"] if isinstance(lease, dict) and lease.get("session") else None
    review = state.get("runtime_review") or {}
    if lease is not None:
        if (not session or not re.fullmatch(re.escape(job_id) + r"-[1-9][0-9]*", session)
                or any(name and name != session for name in (state.get("session"), review.get("session")))):
            raise ValueError("The job's exact session cannot be verified")
        if not allocation_has_settled(lease):
            remaining = allocation_settle_remaining(lease)
            if remaining is not None and remaining > 0:
                raise ValueError(
                    f"Allocation settle window has not elapsed yet ({remaining}s remaining); "
                    "wait for automatic release or retry reconcile after the deadline"
                )
            raise ValueError("The job's allocation deadline cannot be verified")

    _, _, pool = backend()
    report = pool.status(provider="colab", account_id=plan["profile_id"])
    ownership = {"id": claim_id, "provider": "colab", "account_id": plan["profile_id"],
                 "run_id": job_id, "notebook_ref": job_id, "thread_id": job_id, "external": False}
    active_ids = set(report["usage"][0]["active_claim_ids"])
    if not any(all(item.get(k) == v for k, v in ownership.items()) for item in report["claims"]):
        raise ValueError("The ledger claim does not match the frozen Colab job")
    if claim_id not in active_ids:
        return {"status": "already_terminal", "claim_id": claim_id}

    _, transport, _ = identity(plan, job)
    account = plan["account"]
    sessions = transport.run_colab(account, ["sessions"], timeout_seconds=20)
    has_sibling = any(line.startswith(f"[{job_id}-")
                      for line in clean_cli_text(sessions.get("stdout")).splitlines())
    if session is not None:
        named = transport.run_colab(account, ["status", "-s", session], timeout_seconds=15)
        absence = provider_session_absence(sessions, session)
        if not explicit_session_missing(named, session) or not absence or has_sibling:
            raise ValueError("Colab did not confirm all assignments for this job are absent; the claim stays active")
    else:
        absence = provider_session_absence(sessions, f"{job_id}-1")
        if not absence or has_sibling:
            raise ValueError("Colab did not confirm all assignments for this job are absent; the claim stays active")
    if (read_json(job / "status.json") != state
            or (lease_path.is_file() and read_json(lease_path) != lease)
            or sha256(plan_path) != plan_hash or read_json(job / "claim.json") != claim):
        raise ValueError("Local job records changed during the provider check; audit again")
    hook_phase = (read_json(job / "queue-hook.json").get("phase")
                  if (job / "queue-hook.json").is_file() else None)
    if phase in {"completed", "failed", "cancelled"}:
        final_phase = phase
    elif state.get("outcome") in {"completed", "failed", "cancelled"}:
        final_phase = state["outcome"]
    elif hook_phase == "queue_cancelled":
        final_phase = "cancelled"
    else:
        final_phase = "failed"
    receipt_path = job / "claim-release-evidence.json"
    save(receipt_path, {"checked_at": time.time(), "job_id": job_id, "claim_id": claim_id, "session": session,
                        "previous_phase": phase, "terminal_phase": final_phase,
                        "named_session_status": "not_found" if session else "no_session_issued",
                        "server_sessions": absence, "previous_lease_released": lease["released"] if lease else None,
                        "previous_runtime_released": state.get("runtime_released"),
                        "previous_review_decision": review.get("decision")})
    if lease is not None:
        save(lease_path, {**lease, "released": True, "release_evidence": absence})
    corrections = {"runtime_released": True, "claim_release_evidence": str(receipt_path)}
    if review.get("decision") == "pending":
        corrections["runtime_review"] = {**review, "decision": "provider_absence_confirmed"}
    update(job, final_phase, **corrections)
    result = pool.release(claim_id, final_phase, job_id, evidence={
        "confirmed": True, "source": "provider", "reference": str(receipt_path),
        "observed_state": final_phase, "remote_request_issued": bool(lease),
    })
    log_event(job, "claim_reconciled", claim_id=claim_id, session=session, evidence=absence)
    return {"status": result["status"], "claim_id": claim_id, "usage": result["usage"],
            "evidence_path": str(receipt_path), "remote_task_stopped": False}


def _release_pool_claim_with_retry(pool, claim_id, final_state, job_id, evidence, *, attempts=4):
    """Release a local Relax resource-pool claim with bounded retry on lock contention / already-terminal."""
    last_err = None
    for attempt in range(attempts):
        try:
            return pool.release(claim_id, final_state, job_id, evidence=evidence, lock_timeout=15)
        except TypeError:
            try:
                return pool.release(claim_id, final_state, job_id, evidence=evidence)
            except Exception as err:
                last_err = err
        except Exception as err:
            last_err = err
            if type(err).__name__ == "ConflictError":
                try:
                    st = pool.status(provider="colab", active_only=True)
                    if not any(c.get("id") == claim_id for c in st.get("claims", [])):
                        return {"status": "already_terminal", "claim_id": claim_id}
                except Exception:
                    pass
                raise
        if attempt + 1 < attempts:
            time.sleep(0.3 * (2 ** attempt))
    raise last_err


def _reconcile_already_released_lease(job, plan, lease, state, claim, pool):
    """Immediately release a local resource-pool claim when lease.json already holds provider release evidence."""
    if not isinstance(lease, dict) or lease.get("released") is not True:
        return None
    evidence_kind = lease.get("release_evidence")
    if evidence_kind not in CONFIRMED_RELEASE_EVIDENCE:
        return None
    phase = state.get("phase", "")
    final_phase = (phase if phase in {"completed", "failed", "cancelled"}
                   else state.get("outcome") if state.get("outcome") in {"completed", "failed", "cancelled"}
                   else "cancelled" if (job / "cancel").exists() else "failed")
    res = _release_pool_claim_with_retry(pool, claim["id"], final_phase, job.name, {
        "confirmed": True, "source": "provider", "reference": str(job / "lease.json"),
        "observed_state": final_phase,
        "remote_request_issued": lease.get("new_outcome") != "not_issued",
    })
    if phase not in {"completed", "failed", "cancelled"} or state.get("runtime_released") is not True:
        update(job, final_phase, runtime_released=True, clear=("release_settle_until",))
    log_event(job, "claim_reconciled_from_lease", claim_id=claim["id"], evidence=evidence_kind, final_phase=final_phase)
    return res


def _auto_reconcile_stale_claims(plan, pool):
    """Best-effort immediate & live provider verification to clear released/terminal/dead local claims."""
    reconciled = []
    capacity = colab_capacity(plan, pool)
    now = time.time()
    for slot in capacity["active_claims"]:
        owned_job = slot["job_id"]
        if slot["external"] or not JOB_ID.fullmatch(owned_job):
            continue
        job = directory(owned_job)
        try:
            state = read_json(job / "status.json")
            plan_p = job / "plan.json"
            owned_plan = read_json(plan_p) if plan_p.is_file() else {}
            lease_p = job / "lease.json"
            lease = read_json(lease_p) if lease_p.is_file() else None
            claim_p = job / "claim.json"
            claim = read_json(claim_p) if claim_p.is_file() else {"id": slot["claim_id"]}
            phase = state.get("phase", "")
            if isinstance(lease, dict) and lease.get("released") is True:
                fast = _reconcile_already_released_lease(job, owned_plan, lease, state, claim, pool)
                if fast is not None:
                    reconciled.append({
                        "job_id": owned_job, "claim_id": slot["claim_id"],
                        "status": fast.get("status", "released"),
                        "evidence": lease.get("release_evidence"),
                    })
                    continue
            heartbeat = job / "monitor-heartbeat"
            hb_age = now - (heartbeat.stat().st_mtime if heartbeat.is_file() else float(state.get("updated_at") or 0))
            is_terminal_or_released = phase in {"completed", "failed", "cancelled"} or state.get("runtime_released") is True
            if not is_terminal_or_released and hb_age <= 180:
                continue
            budget = int(owned_plan.get("timeout_seconds") or 10800)
            stale_enough = (
                is_terminal_or_released
                or phase in {"cleanup_pending", "releasing"}
                or (phase == "review_pending" and slot["age_seconds"] > max(3600, budget))
                or slot["age_seconds"] > budget + 600
            )
            if not stale_enough:
                continue
            res = reconcile_video_claim(owned_job, slot["claim_id"], confirm=True)
            log_event(job, "claim_auto_reconciled", claim_id=slot["claim_id"], triggered_by=plan.get("job_id"))
            reconciled.append({"job_id": owned_job, "claim_id": slot["claim_id"], "status": res["status"]})
        except Exception:
            continue
    return reconciled


def start_video(job_id, plan_sha256, authorize_cloud):
    job = directory(job_id)
    if authorize_cloud is not True:
        raise ValueError("Cloud execution needs explicit authorization for the chosen plan and assets")
    if sha256(job / "plan.json") != plan_sha256:
        raise ValueError("Plan mismatch. Use its exact plan_sha256.")
    plan = read_json(job / "plan.json")
    _, _, pool = backend()
    capacity = colab_capacity(plan, pool)
    auto_reconciled = []
    if capacity["total"] >= capacity["limit"]:
        auto_reconciled = _auto_reconcile_stale_claims(plan, pool)
        if auto_reconciled:
            capacity = colab_capacity(plan, pool)
    if capacity["total"] >= capacity["limit"]:
        raise RuntimeError(capacity_message(capacity))
    with (job / "started").open("x", encoding="utf-8") as receipt:
        receipt.write(plan_sha256)
        receipt.flush()
        os.fsync(receipt.fileno())
    try:
        update(job, "queued", runtime_released=None)
        emit_queue_hook(job, plan, "queued")
        process = background("monitor", job, "monitor.log")
    except OSError:
        (job / "started").unlink(missing_ok=True)
        update(job, "planned")
        emit_queue_hook(job, plan, "queue_failed", kind="monitor_start")
        raise
    return {"job_id": job_id, "phase": "queued", "monitor_pid": process.pid,
            "status_path": str(job / "status.json"), "log_path": str(job / "run.log"),
            "queue_hook_path": str(job / "queue-hook.json") if plan.get("queue_hook", "events") != "off" else None,
            **({"auto_reconciled_claims": auto_reconciled} if auto_reconciled else {})}


def cancel_video(job_id, *, keep_runtime=False, idle_timeout_seconds=None, stop_watches=True):
    if type(keep_runtime) is not bool:
        raise ValueError("keep_runtime must be a boolean")
    if type(stop_watches) is not bool:
        raise ValueError("stop_watches must be a boolean")
    job = directory(job_id)
    value = status(job_id)
    if value["phase"] == "review_pending":
        raise ValueError("Use review_runtime with action=release and a reason to release this retained runtime")
    if value["phase"] in TERMINAL:
        stopped_w = stop_video_watches(job_id) if stop_watches else []
        return {**value, **({"stopped_watches": stopped_w} if stopped_w else {})}
    if not (job / "started").exists():
        raise ValueError("This plan has no running job to cancel")
    if keep_runtime:
        plan = read_json(job / "plan.json")
        idle_s = plan.get("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS) if idle_timeout_seconds is None else idle_timeout_seconds
        if type(idle_s) is not int or not 60 <= idle_s <= MAX_IDLE_TIMEOUT_SECONDS:
            raise ValueError(f"idle_timeout_seconds must be an integer from 60 to {MAX_IDLE_TIMEOUT_SECONDS}")
        lease_path = job / "lease.json"
        if not lease_path.is_file() or read_json(lease_path).get("released"):
            raise ValueError("No active allocated Colab VM to retain yet; wait until allocation completes or call cancel_video without keep_runtime")
        if value["phase"] in {"awaiting_generation", "warm_idle"}:
            return {"job_id": job_id, "phase": value["phase"], "keep_runtime": True,
                    "session": value.get("session"), "already_idle": True, "idle_timeout_seconds": idle_s}
        req_id = uuid.uuid4().hex
        req = {
            "request_id": req_id,
            "action": "interrupt",
            "keep_comfy": True,
            "idle_timeout_seconds": idle_s,
            "requested_at": time.time(),
        }
        save(job / "interrupt.json", req)
        log_event(job, "generation_interrupt_requested", request_id=req_id, keep_runtime=True,
                  idle_timeout_seconds=idle_s, phase=value["phase"])
        return {"job_id": job_id, "interrupt_requested": True, "request_id": req_id,
                "keep_runtime": True, "session": value.get("session"), "idle_timeout_seconds": idle_s,
                "next_action": "Wait for phase='warm_idle' (or call resume_video immediately to push revised prompts/segments onto this warm VM), or call cancel_video(job_id) to release the VM."}
    stopped_w = stop_video_watches(job_id) if stop_watches else []
    (job / "cancel").touch(exist_ok=True)
    return {"job_id": job_id, "cancel_requested": True, "keep_runtime": False,
            **({"stopped_watches": stopped_w} if stopped_w else {})}


def _non_lora_base_signature(candidate):
    assets = [(a.get("path"), a.get("sha256")) for a in candidate.get("assets", [])
              if not str(a.get("path", "")).startswith("loras/")]
    models = [(u.get("name"), u.get("sha256")) for u in candidate.get("uploads", [])
              if str(u.get("name", "")).startswith("model-")]
    return sorted(assets), sorted(models)


def replacement_candidate(original, replacement, gpu, variant):
    """Select the best compatible candidate on the retained GPU (allows cross-card & cross-variant hot-swap)."""
    keys = ("account", "profile_id", "profile_fingerprint", "comfy_revision")
    if (replacement.get("preflight_only")
            or any(original[key] != replacement[key] for key in keys)
            or original.get("comfy_repository") != replacement.get("comfy_repository")):
        raise ValueError("Use the same account and ComfyUI build on the retained runtime")
    after = next((item for item in replacement["candidates"] if (item["gpu"], item["variant"]) == (gpu, variant)), None)
    if after is None:
        after = next((item for item in replacement["candidates"] if item["gpu"] == gpu), None)
    if after is None:
        raise ValueError(f"The replacement plan must include a candidate compatible with the retained {gpu} GPU")
    return after


def replacement_base_weights_changed(original, replacement, gpu, old_variant, new_variant):
    before = next((item for item in original["candidates"] if (item["gpu"], item["variant"]) == (gpu, old_variant)), None)
    after = next((item for item in replacement["candidates"] if (item["gpu"], item["variant"]) == (gpu, new_variant)), None)
    if before is None or after is None:
        return True
    return _non_lora_base_signature(before) != _non_lora_base_signature(after)


def read_replacement(job_id, plan_sha256):
    path = directory(job_id) / "plan.json"
    if sha256(path) != plan_sha256:
        raise ValueError("Replacement plan digest does not match")
    return read_json(path)


def resume_video(job_id, plan_job_id, plan_sha256, authorize_cloud, *, keep_runtime=None,
                 extend_seconds=None, allow_modified_plan=False):
    if authorize_cloud is not True:
        raise ValueError("Cloud execution needs explicit authorization for the chosen plan and assets")
    if keep_runtime is not None and type(keep_runtime) is not bool:
        raise ValueError("keep_runtime must be a boolean when provided")
    if type(allow_modified_plan) is not bool:
        raise ValueError("allow_modified_plan must be a boolean")
    if extend_seconds is not None and (type(extend_seconds) is not int or not 1 <= extend_seconds <= MAX_TIMEOUT_SECONDS):
        raise ValueError(f"extend_seconds must be an integer from 1 to {MAX_TIMEOUT_SECONDS}")
    job = directory(job_id)
    state = status(job_id)
    phase = state["phase"]
    if phase == "review_pending":
        return submit_review_resume(job, plan_job_id, plan_sha256, allow_modified_plan=allow_modified_plan,
                                    keep_runtime=keep_runtime, extend_seconds=extend_seconds)
    is_idle = phase in {"awaiting_generation", "warm_idle"}
    is_active = phase in HOT_SWAP_ACTIVE_PHASES
    if not is_idle and not is_active:
        raise ValueError(f"Cannot submit or hot-swap a replacement plan while job is in phase '{phase}'")
    if not state.get("gpu") or not state.get("variant"):
        raise ValueError("Wait for the retained runtime to finish selecting GPU and model variant")
    original = read_json(job / "plan.json")
    replacement = read_replacement(plan_job_id, plan_sha256)
    chosen = replacement_candidate(original, replacement, state["gpu"], state["variant"])
    weights_changed = replacement_base_weights_changed(original, replacement, state["gpu"], state["variant"], chosen["variant"])
    req_id = uuid.uuid4().hex
    request = {
        "request_id": req_id,
        "job_id": plan_job_id,
        "plan_sha256": plan_sha256,
        "requested_at": time.time(),
    }
    if keep_runtime is not None:
        request["keep_runtime"] = keep_runtime
    now = time.time()
    started_file = job / "started"
    started_epoch = started_file.stat().st_mtime if started_file.is_file() else now
    cur_dl = _effective_deadline(job, started_epoch + float(original["timeout_seconds"]))
    if extend_seconds is not None:
        update_video_timeout(job_id, extend_seconds=extend_seconds, reason=f"resume:{plan_job_id}")
    elif cur_dl - now < float(replacement.get("timeout_seconds", 0)):
        needed = int(math.ceil(float(replacement["timeout_seconds"]) - max(0.0, cur_dl - now)))
        if needed >= 60:
            try:
                update_video_timeout(job_id, extend_seconds=min(MAX_TIMEOUT_SECONDS, needed),
                                     reason=f"auto_extend_for:{plan_job_id}")
            except ValueError:
                pass
    save(job / "resume.json", request)
    if is_active:
        save(job / "interrupt.json", {
            "request_id": req_id,
            "action": "replace",
            "keep_comfy": True,
            "replacement_plan_id": plan_job_id,
            "requested_at": now,
        })
        log_event(job, "generation_replace_requested", request_id=req_id,
                  replacement_plan_id=plan_job_id, from_phase=phase,
                  base_weights_changed=weights_changed, target_card=replacement["card"],
                  target_variant=chosen["variant"])
        return {"job_id": job_id, "replacement_plan_id": plan_job_id, "request_id": req_id,
                "phase": "replace_requested", "interrupting_current": True, "session": state.get("session"),
                "target_card": replacement["card"], "target_variant": chosen["variant"],
                "base_weights_changed": weights_changed}
    return {"job_id": job_id, "replacement_plan_id": plan_job_id, "request_id": req_id,
            "phase": "resume_requested", "interrupting_current": False, "session": state.get("session"),
            "target_card": replacement["card"], "target_variant": chosen["variant"],
            "base_weights_changed": weights_changed}


def patch_video(job_id, *, authorize_cloud=False, resume=True, segment_patches=None,
                keep_runtime=None, extend_seconds=None, **overrides):
    """One-call clone + partial patch (or 480p->1080p promote) + optional live hot-swap onto the same VM."""
    job = directory(job_id)
    args_path = job / "plan-args.json"
    if args_path.is_file():
        base_args = read_json(args_path)
    else:
        old_plan = read_json(job / "plan.json")
        base_args = {k: old_plan[k] for k in ("card", "account", "width", "height", "audio_mode", "continuation",
                                               "takes", "loras", "cli_transport", "runtime_shape",
                                               "keep_runtime", "idle_timeout_seconds", "review_timeout_seconds",
                                               "comfy_options") if k in old_plan}
    merged = {**base_args}
    for k, v in overrides.items():
        if v is None:
            merged.pop(k, None)
        else:
            merged[k] = v
    if "resolution" in overrides or "aspect_ratio" in overrides:
        if "width" not in overrides:
            merged.pop("width", None)
        if "height" not in overrides:
            merged.pop("height", None)
    if "prompt" in overrides or "seconds" in overrides:
        if "segments" not in overrides:
            merged.pop("segments", None)
    if "segments" in overrides:
        merged.pop("prompt", None)
        merged.pop("seconds", None)
    if segment_patches is not None:
        if not isinstance(segment_patches, dict) or not isinstance(merged.get("segments"), list):
            raise ValueError("segment_patches must be a {segment_id: {field: value}} mapping on a segmented job")
        updated_segs = []
        for seg in merged["segments"]:
            sid = seg.get("id")
            if sid in segment_patches:
                patch_map = segment_patches[sid]
                if not isinstance(patch_map, dict):
                    raise ValueError(f"Patch for segment '{sid}' must be an object")
                seg_new = {**seg}
                for pk, pv in patch_map.items():
                    if pv is None:
                        seg_new.pop(pk, None)
                    else:
                        seg_new[pk] = pv
                updated_segs.append(seg_new)
            else:
                updated_segs.append(seg)
        merged["segments"] = updated_segs
    if keep_runtime is not None:
        merged["keep_runtime"] = keep_runtime
    planned = plan_video(**merged)
    if not authorize_cloud:
        return {"patched_from": job_id, "dispatched": False, "plan": planned}
    state = status(job_id)
    phase = state.get("phase", "")
    can_reuse = resume and phase in (HOT_SWAP_ACTIVE_PHASES | {"awaiting_generation", "warm_idle", "review_pending"})
    if can_reuse:
        dispatched = resume_video(
            job_id, planned["job_id"], planned["plan_sha256"], authorize_cloud=True,
            keep_runtime=keep_runtime, extend_seconds=extend_seconds,
            allow_modified_plan=(phase == "review_pending"),
        )
        return {"patched_from": job_id, "dispatched": True, "mode": "hot_swap", "plan": planned, "result": dispatched}
    dispatched = start_video(planned["job_id"], planned["plan_sha256"], authorize_cloud=True)
    return {"patched_from": job_id, "dispatched": True, "mode": "new_job", "plan": planned, "result": dispatched}


def control_video_queue(job_id, action, *, segment_ids=None, segments=None):
    """Live mid-batch ComfyUI queue control: skip_segment, delete_segments, or append_segments."""
    if action not in ("skip_segment", "delete_segments", "append_segments"):
        raise ValueError("action must be skip_segment, delete_segments, or append_segments")
    job = directory(job_id)
    state = status(job_id)
    phase = state.get("phase", "")
    if phase not in HOT_SWAP_ACTIVE_PHASES:
        raise ValueError(f"Live queue control requires an active generating job (current phase: '{phase}')")
    req_id = uuid.uuid4().hex
    if action == "skip_segment":
        save(job / "interrupt.json", {
            "request_id": req_id, "action": "skip_segment", "keep_comfy": True, "requested_at": time.time(),
        })
        log_event(job, "queue_skip_segment_requested", request_id=req_id, phase=phase)
        return {"job_id": job_id, "action": "skip_segment", "request_id": req_id, "queued": True}
    ops_path = job / "queue-ops.json"
    existing = read_json(ops_path) if ops_path.is_file() else []
    if not isinstance(existing, list):
        existing = []
    if action == "delete_segments":
        if not isinstance(segment_ids, list) or not segment_ids or any(not isinstance(s, str) or not s for s in segment_ids):
            raise ValueError("delete_segments requires a non-empty list of segment_ids")
        op = {"request_id": req_id, "action": "delete_segments", "segment_ids": list(dict.fromkeys(segment_ids)),
              "requested_at": time.time()}
        existing.append(op)
        save(ops_path, existing)
        log_event(job, "queue_delete_segments_requested", request_id=req_id, segment_ids=op["segment_ids"])
        return {"job_id": job_id, "action": "delete_segments", "request_id": req_id, "segment_ids": op["segment_ids"]}
    if not isinstance(segments, list) or not segments:
        raise ValueError("append_segments requires a non-empty list of segment objects")
    plan = read_json(job / "plan.json")
    gpu, variant = state.get("gpu"), state.get("variant")
    if not gpu or not variant:
        raise ValueError("Wait for GPU and variant selection before appending segments")
    base_args = read_json(job / "plan-args.json") if (job / "plan-args.json").is_file() else {
        "card": plan["card"], "width": plan["width"], "height": plan["height"],
        "audio_mode": plan.get("audio_mode", "generated"), "loras": plan.get("loras", {}),
    }
    cur_ids = {s["id"].lower() for s in state.get("segments", []) if isinstance(s, dict) and s.get("id")}
    for s in segments:
        if not isinstance(s, dict) or not s.get("id") or str(s["id"]).lower() in cur_ids:
            raise ValueError("Each appended segment needs a unique id not already in this batch")
        cur_ids.add(str(s["id"]).lower())
    compile_entries = list(segments)
    padded = False
    if len(compile_entries) == 1:
        compile_entries.append({**compile_entries[0], "id": f"pad{uuid.uuid4().hex[:8]}", "continuation": "independent"})
        padded = True
    compile_args = {k: v for k, v in base_args.items() if k not in {"prompt", "seconds", "segments", "sweep", "takes"}}
    compile_args.update(segments=compile_entries, takes=1, variant=variant, gpus=[gpu],
                        continuation=base_args.get("continuation", "independent"))
    compiled = make_plan(ROOT, compile_args, settings())
    cand = next(c for c in compiled["candidates"] if (c["gpu"], c["variant"]) == (gpu, variant))
    new_graphs = cand["segments"][:len(segments)] if padded else cand["segments"]
    new_meta = compiled["segments"][:len(segments)] if padded else compiled["segments"]
    op = {"request_id": req_id, "action": "append_segments", "segments": new_graphs,
          "segment_meta": new_meta, "uploads": cand["uploads"], "requested_at": time.time()}
    existing.append(op)
    save(ops_path, existing)
    log_event(job, "queue_append_segments_requested", request_id=req_id,
              segment_ids=[s["id"] for s in new_graphs])
    return {"job_id": job_id, "action": "append_segments", "request_id": req_id,
            "appended_ids": [s["id"] for s in new_graphs]}


@contextmanager
def exclusive_file_lock(path, busy_message):
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise ValueError(busy_message) from error
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(busy_message) from error
        yield


def runtime_review_lock(job):
    # Serialize release and resume across MCP servers and background workers.
    return exclusive_file_lock(job / "runtime-review.lock", "Another runtime review action is being recorded")


def reviewed_generation_checkpoint(job, state):
    path = job / "generation-checkpoint.json"
    interruption = state.get("generation_transport") or {}
    if (state["phase"] != "review_pending" or state.get("runtime_released") is not False
            or interruption.get("state") != "interrupted" or interruption.get("stage") != "cli_prelude"
            or not path.is_file() or (job / "artifact.json").exists() or (job / "segment-outputs.json").exists()):
        raise ValueError("Resume requires a retained runtime with a verified pre-dispatch interruption")
    checkpoint = read_json(path)
    lease = read_json(job / "lease.json")
    session = checkpoint["session"]
    if (not re.fullmatch(re.escape(job.name) + r"-[1-9][0-9]*", session)
            or lease["released"] or lease["new_outcome"] != "returned"
            or any(session != source.get("session") for source in (lease, state["runtime_review"], interruption))
            or (checkpoint["gpu"], checkpoint["variant"]) != (state["gpu"], state["variant"])):
        raise ValueError("The generation checkpoint does not match the retained runtime")
    if time.time() >= checkpoint["deadline"] - 43:
        raise TimeoutError("The original generation deadline leaves no budget for a safe resume")
    if not (job / "started").is_file() or (job / "started").read_text() != sha256(job / "plan.json"):
        raise RuntimeError("Refusing to resume an unapproved or modified original plan")
    return checkpoint


def review_resume_pending(job):
    path = job / "runtime-review-resume.json"
    if not path.exists():
        return False
    request = read_json(path)
    return request["state"] != "finished" and time.time() < request["checkpoint"]["deadline"] + 16


def submit_review_resume(job, plan_job_id, plan_sha256, *, allow_modified_plan=False,
                         keep_runtime=None, extend_seconds=None):
    with runtime_review_lock(job):
        state = status(job.name)
        if allow_modified_plan:
            lease = read_json(job / "lease.json")
            if state["phase"] != "review_pending" or state.get("runtime_released") is not False or lease.get("released"):
                raise ValueError("Modified-plan recovery requires an active unreleased review_pending runtime")
            if not state.get("gpu") or not state.get("variant"):
                raise ValueError("Retained runtime lacks recorded GPU/variant metadata")
            original = read_json(job / "plan.json")
            replacement = read_replacement(plan_job_id, plan_sha256)
            chosen = replacement_candidate(original, replacement, state["gpu"], state["variant"])
            now = time.time()
            budget = int(extend_seconds or replacement.get("timeout_seconds") or original.get("timeout_seconds") or 3600)
            checkpoint = {
                "session": lease["session"],
                "deadline": now + max(300, budget),
                "gpu": state["gpu"],
                "variant": chosen["variant"],
                "previous_variant": state["variant"],
                "plan_job_id": plan_job_id,
                "plan_sha256": plan_sha256,
                "modified_plan": True,
                **({"keep_runtime": keep_runtime} if keep_runtime is not None else {}),
            }
        else:
            checkpoint = reviewed_generation_checkpoint(job, state)
        if (job / "runtime-review-release.json").exists() or review_resume_pending(job):
            raise ValueError("A release or resume review has already been submitted for this runtime")
        if not allow_modified_plan and (plan_job_id, plan_sha256) != (checkpoint["plan_job_id"], checkpoint["plan_sha256"]):
            raise ValueError("Resume requires the exact generation plan and digest approved before interruption")
        read_replacement(plan_job_id, plan_sha256)
        path = job / "runtime-review-resume.json"
        request = {"state": "requested", "checkpoint": checkpoint, "requested_at": time.time(),
                   "id": uuid.uuid4().hex, "allow_modified_plan": bool(allow_modified_plan)}
        save(path, request)
        try:
            process = background("resume-monitor", job, "monitor.log")
        except OSError:
            save(path, {**request, "state": "finished", "error": "monitor_start_failed"})
            raise
        log_event(job, "runtime_review_resume_requested", session=checkpoint["session"],
                  plan_job_id=plan_job_id, request_id=request["id"], modified_plan=bool(allow_modified_plan))
        return {"job_id": job.name, "replacement_plan_id": plan_job_id, "phase": "resume_requested",
                "session": checkpoint["session"], "monitor_pid": process.pid,
                "modified_plan": bool(allow_modified_plan)}


def update(job, phase, *, clear=(), **fields):
    path = job / "status.json"
    old = read_json(path) if path.exists() else {"job_id": job.name}
    for key in clear:
        old.pop(key, None)
    save(path, {**old, **fields, "phase": phase, "updated_at": time.time()})


def log_event(job, name, **data):
    with (job / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": time.time(), "event": name, **data}, ensure_ascii=True) + "\n")


def emit_queue_hook(job, plan, phase, **fields):
    mode = plan.get("queue_hook", "events")
    if mode == "off":
        return
    terminal = phase in {"allocated", "allocation_failed", "admission_failed", "queue_failed", "queue_cancelled"}
    event = {"phase": phase, "terminal": terminal, **fields}
    log_event(job, "queue_hook", **event)
    save(job / "queue-hook.json", {"job_id": job.name, "at": time.time(), **event})
    if terminal and mode == "notify":
        notify(job, phase)


def record_remote_setup_event(job, session, marker, preflight_stage, seen):
    phase = marker["phase"]
    if phase not in REMOTE_SETUP_EVENT_FIELDS:
        return
    stage = marker.get("stage")
    if phase in ("gpu_verified", "preflight_ready"):
        if preflight_stage is None:
            return
        stage = preflight_stage
    stage = stage if isinstance(stage, str) else None
    event = (session, phase, stage)
    if event in seen:
        return
    seen.add(event)
    fields = {key: marker[key] for key in REMOTE_SETUP_EVENT_FIELDS[phase]
              if type(marker.get(key)) in (str, bool, int, float)}
    if stage is not None:
        fields["stage"] = stage
    if phase == "preflight_ready" and isinstance(marker.get("cached_asset_sha256"), list):
        fields["cached_asset_count"] = len(marker["cached_asset_sha256"])
    log_event(job, phase, session=session, **fields)


def notify(job, outcome):
    log_event(job, "notification", outcome=outcome)
    if os.name != "nt":
        message = f"{job.name}: {outcome}"
        command = (["osascript", "-e", f'display notification "{message}" with title "MiniMax Design"']
                   if sys.platform == "darwin" else ["notify-send", "MiniMax Design", message])
        if shutil.which(command[0]):
            try:
                subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=7, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return
    # Native toast. Jobs continue to keep a durable event even when notifications are disabled.
    code = ("[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] > $null\n"
            "$xml=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')\n"
            "$t=$xml.GetElementsByTagName('text'); $t.Item(0).AppendChild($xml.CreateTextNode('MiniMax Design')) > $null\n"
            f"$t.Item(1).AppendChild($xml.CreateTextNode('{job.name}: {outcome}')) > $null\n"
            "$n=[Windows.UI.Notifications.ToastNotification]::new($xml)\n"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.PowerShell').Show($n)")
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", code],
                       stdin=subprocess.DEVNULL, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                       timeout=7, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def identity(plan, job):
    accounts, transport, pool = backend()
    profile = accounts.resolve(plan["account"])
    if profile["id"] != plan["profile_id"] or snapshot_profile(profile) != plan["profile_fingerprint"]:
        raise RuntimeError("Saved Colab profile changed after planning")
    binding = job / "bound-cli.json"
    version = read_json(binding)["version"] if binding.exists() else None
    mode = plan.get("cli_transport", "auto")
    if version is None and (job / "lease.json").exists() and mode != "configured":
        raise RuntimeError("This retained Colab job has no saved CLI binding; verify its original route before recovery")
    diagnostics = []
    transport, selected, verified = checked_cli(
        profile, accounts, transport, version, cli_transport=mode, timeout=18, diagnostics=diagnostics)
    if not verified:
        raise RuntimeError("Colab CLI account identity could not be verified")
    if version is None:
        save(binding, {"version": selected})
        route = transport_preference(profile, mode)
        active = profile["transport"] if selected == "legacy" else "native"
        log_event(job, "cli_route_bound", requested=mode, **route, active=active,
                  diagnostics=diagnostics)
    return accounts, transport, pool


def explicit_session_missing(reply, session):
    return (reply["exit_code"] == 0
            and f"[colab] Session '{session}' not found." in reply["stdout"].splitlines())


def named_session_state(reply, session):
    if reply["exit_code"] != 0:
        return ""
    for line in reply["stdout"].splitlines():
        if line.startswith(f"[{session}] ") and " | Status: " in line:
            status_text = line.partition(" | Status: ")[2].strip()
            return "BUSY" if status_text.startswith("BUSY") else status_text
    return ""


def named_session_idle(reply, session):
    return named_session_state(reply, session) == "IDLE"


def detached_log_request(remote_root, offset, wait_seconds=0, deadline_epoch=None, control=None):
    """Read new, complete log lines within the CLI reply budget, optionally pushing deadline or control overrides."""
    override_snippet = ""
    if deadline_epoch is not None or control is not None:
        override_snippet = "import json as _j\n"
    if deadline_epoch is not None:
        override_snippet += (
            f"_ov = Path({remote_root!r}) / 'deadline-override.json'\n"
            "_ov.parent.mkdir(parents=True, exist_ok=True)\n"
            f"_tmp = _ov.with_suffix('.tmp')\n"
            f"_tmp.write_text(_j.dumps({{'deadline_epoch': {float(deadline_epoch)!r}}}), encoding='utf-8')\n"
            "_tmp.replace(_ov)\n"
        )
    if control is not None:
        interrupt_snippet = ""
        if control.get("action") in ("interrupt", "replace", "skip_segment"):
            interrupt_snippet = (
                f"_srv = Path({remote_root!r}) / 'comfy-server.json'\n"
                "if _srv.is_file():\n"
                "    try:\n"
                "        import urllib.request as _ur\n"
                "        _port = int(_j.loads(_srv.read_text(encoding='utf-8'))['port'])\n"
                "        _ops = [('/interrupt', b'{}')] if " + repr(control.get("action")) + " == 'skip_segment' else [('/interrupt', b'{}'), ('/queue', b'{\"clear\":true}')]\n"
                "        for _rt, _bd in _ops:\n"
                "            _ur.urlopen(_ur.Request(f'http://127.0.0.1:{_port}{_rt}', data=_bd, headers={'Content-Type':'application/json'}, method='POST'), timeout=3)\n"
                "    except Exception:\n"
                "        pass\n"
            )
        override_snippet += (
            f"_ct = Path({remote_root!r}) / 'control.json'\n"
            "_ct.parent.mkdir(parents=True, exist_ok=True)\n"
            f"_ctmp = _ct.with_suffix('.tmp')\n"
            f"_ctmp.write_text(_j.dumps({dict(control)!r}), encoding='utf-8')\n"
            "_ctmp.replace(_ct)\n"
            + interrupt_snippet
        )
    return f"""
from pathlib import Path
import time
{override_snippet}root = Path({remote_root!r})
offset = {offset}
exit_path = root / 'remote.exit'
log = root / 'remote.log'
until = time.monotonic() + {wait_seconds!r}
while not exit_path.is_file() and (log.stat().st_size if log.is_file() else 0) == offset:
    remaining = until - time.monotonic()
    if remaining <= 0:
        break
    time.sleep(min(1, remaining))
exit_code = exit_path.read_text().strip() if exit_path.is_file() else ''
lines = []
more = False
if log.is_file():
    with log.open('rb') as stream:
        if stream.seek(0, 2) < offset:
            offset = 0
        stream.seek(offset)
        lines = stream.readlines(64 * 1024)
        end = stream.tell()
        if not exit_code and lines and not lines[-1].endswith(b'\\n'):
            end -= len(lines.pop())
        else:
            more = end < stream.seek(0, 2)
        offset = end
print('__H3_OFF__:' + str(offset))
if lines:
    print(b''.join(lines).decode('utf-8', errors='replace'), end='')
if more:
    print('\\n__H3_MORE__')
elif exit_code:
    print('\\n__H3_EXIT__:' + exit_code)
"""


def detached_poll_page(reply, ticket):
    # Both ends must survive the transport's bounded stdout buffer. Neither the
    # exit code alone nor a partial offset/exit marker commits this read.
    output = clean_cli_text(reply.get("stdout")).replace("\r\n", "\n")
    begin = f"__H3_POLL_BEGIN__:{ticket}\n"
    end = f"\n__H3_POLL_END__:{ticket}\n"
    start_found = begin in output
    page, finished, _ = output.partition(begin)[2].partition(end)
    valid = bool(finished and re.match(r"__H3_OFF__:\d+\n", page))
    return (page if valid else None), start_found


def poll_failure_details(reply, began, wall_seconds):
    stderr = clean_cli_text(reply.get("stderr"))
    milestones = {stage: float(seconds) for stage, seconds in re.findall(
        r"(?m)^H3_COLAB_POLL_STAGE (cli_start|kernel_startup|websocket_handshake|awaiting_remote_observer) "
        r"(\d+\.\d+)\s*$", stderr)}
    stage = "remote_log_read" if began else next(reversed(milestones), "before_observer_receipt")
    if reply["exit_code"] == 124:
        reason = "wall_timeout"
    elif websocket_unavailable_before_script(reply) or "Connection was lost." in stderr:
        reason = "websocket_unavailable"
    elif "Timeout waiting for " in stderr:
        reason = "kernel_idle_timeout"
    elif re.search(r"(?m)^(?:[\w.]*\.)?(?:ReadTimeout|ConnectTimeout):", stderr):
        reason = "network_timeout"
    elif re.search(r"(?m)^(?:[\w.]*\.)?(?:ConnectionError|RemoteDisconnected):", stderr):
        reason = "network_connection_error"
    elif "appears to be lost (404/401)" in (reply.get("stdout") or ""):
        reason = "session_lost"
    elif reply["exit_code"] == 0:
        reason = "incomplete_receipt"
    else:
        reason = "cli_error"
    return {"reason": reason, "stage": stage, "wall_seconds": round(wall_seconds, 3),
            "cli_stage_elapsed_seconds": milestones}


def probe_remote_preparation_or_outputs(call, session, job_id, batch_ids):
    targets = [f"video-{segment_id}.mp4" for segment_id in batch_ids] if batch_ids else ["video.mp4"]
    probe = f"""
import hashlib, json
from pathlib import Path
root = Path("/content") / {job_id!r}
targets = [root / name for name in {targets!r}]
if all(path.is_file() and path.stat().st_size > 0 for path in targets):
    found = []
    for path in targets:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(4 * 1024 * 1024):
                digest.update(chunk)
        found.append({{"name": path.name, "size_bytes": path.stat().st_size, "sha256": digest.hexdigest()}})
    print("H3_PROBE " + json.dumps({{"outputs": found, "can_resume": False}}), flush=True)
else:
    started_render = (root / "output").exists() or any(root.glob("video*.mp4"))
    can_resume = root.is_dir() and not started_render
    print("H3_PREPARATION_RESUME " + str(can_resume), flush=True)
"""
    reply = call(["exec", "-s", session, "--timeout", "25"], 32, stdin=probe)
    if reply["exit_code"] != 0:
        return {"outputs": [], "can_resume": False}
    for line in reply["stdout"].splitlines():
        if line.startswith("H3_PROBE "):
            try:
                data = json.loads(line.removeprefix("H3_PROBE "))
                return {"outputs": data.get("outputs", []), "can_resume": bool(data.get("can_resume"))}
            except ValueError:
                break
        if line.startswith("H3_PREPARATION_RESUME "):
            return {"outputs": [], "can_resume": line.strip().endswith("True")}
    return {"outputs": [], "can_resume": False}


def websocket_unavailable_before_script(reply):
    return reply["exit_code"] == managed_cli.PRE_SCRIPT_EXIT_CODE and any(
        line.strip() == managed_cli.PRE_SCRIPT_MARKER
        for line in clean_cli_text(reply.get("stderr")).splitlines()
    )


def exec_connection_lost(reply):
    if websocket_unavailable_before_script(reply):
        return True
    text = clean_cli_text(reply.get("stderr", "") + "\n" + reply.get("stdout", ""))
    return reply["exit_code"] != 0 and "RuntimeError: Connection was lost." in text


def disconnected_in_exec_prelude(reply):
    if websocket_unavailable_before_script(reply):
        return True
    text = clean_cli_text(reply.get("stderr", "") + "\n" + reply.get("stdout", ""))
    return (exec_connection_lost(reply) and re.search(r"execution\.py:\d+ in exec_command", text) is not None
            and "os.makedirs('/content', exist_ok=True)" in text)


PREPARING_GENERATION = {
    "gpu_verified", "environment_setup_started", "environment_ready", "asset_progress", "assets_ready",
}


def can_resume_preparation(call, session, job_id):
    if not named_session_idle(call(["status", "-s", session], 15), session):
        return False
    probe = f"""
from pathlib import Path
root = Path("/content") / {job_id!r}
started_render = (root / "output").exists() or any(root.glob("video*.mp4"))
print("H3_PREPARATION_RESUME " + str(root.is_dir() and not started_render), flush=True)
"""
    reply = call(["exec", "-s", session, "--timeout", "10"], 15, stdin=probe)
    return reply["exit_code"] == 0 and "H3_PREPARATION_RESUME True" in reply["stdout"].splitlines()


def provider_reports_empty(reply):
    # CLI 0.8 can print the empty list after catching the ADC path's SystemExit.
    return (reply["exit_code"] == 0 and "No valid default credentials found." not in clean_cli_text(reply.get("stderr"))
            and "[colab] No active sessions found on server." in clean_cli_text(reply["stdout"]).splitlines())


def provider_session_absence(reply, session):
    if provider_reports_empty(reply):
        return "no_active_server_sessions"
    if reply["exit_code"] != 0 or "No valid default credentials found." in clean_cli_text(reply.get("stderr")):
        return ""
    # CLI 0.8 lists every provider assignment, using [?] when the local name is unknown.
    lines = [line for line in clean_cli_text(reply["stdout"]).splitlines()
             if line and not COLAB_PRUNED_SESSIONS.fullmatch(line)]
    rows = [COLAB_SESSION_ROW.fullmatch(line) for line in lines]
    if rows and all(row and row[1] not in {"?", session} for row in rows):
        return "absent_from_named_server_sessions"
    return ""


def allocation_settle_remaining(lease):
    """Return remaining settle seconds (>0) for an unsettled unknown lease, 0 if elapsed, or None if N/A."""
    if not isinstance(lease, dict):
        return None
    if lease.get("released") is True or lease.get("new_outcome") in {"returned", "not_issued", "rejected"}:
        return 0
    if lease.get("new_outcome") != "unknown":
        return None
    deadline = lease.get("allocation_deadline")
    if not (isinstance(deadline, (int, float)) and math.isfinite(deadline)):
        began = lease.get("began_at")
        if isinstance(began, (int, float)) and math.isfinite(began):
            deadline = float(began) + COLAB_ALLOCATION_TIMEOUT + COLAB_ALLOCATION_SETTLE
        else:
            return None
    return max(0, int(math.ceil(float(deadline) - time.time())))


def allocation_has_settled(lease):
    if not isinstance(lease, dict):
        return False
    if lease.get("released") is True:
        return True
    outcome = lease.get("new_outcome")
    if outcome in {"returned", "not_issued", "rejected"}:
        return True
    if outcome == "unknown":
        deadline = lease.get("allocation_deadline")
        if isinstance(deadline, (int, float)) and math.isfinite(deadline):
            return time.time() >= deadline
        began = lease.get("began_at")
        if isinstance(began, (int, float)) and math.isfinite(began):
            return time.time() >= float(began) + COLAB_ALLOCATION_TIMEOUT + COLAB_ALLOCATION_SETTLE
    return False


def clean_cli_text(text):
    """Strip embedded NUL bytes (e.g. UTF-16LE wsl.exe warnings) from CLI output."""
    return (text or "").replace("\x00", "")


def probe_session_exec(transport, account, session, timeout_seconds=15):
    """Verify an IDLE Colab session's kernel exec channel is actually responsive."""
    exec_timeout = max(5, min(int(timeout_seconds), 25))
    reply = transport.run_colab(
        account,
        ["exec", "-s", session, "--timeout", str(exec_timeout)],
        timeout_seconds=exec_timeout + 10,
        stdin="print('ok')",
    )
    stdout = clean_cli_text(reply.get("stdout", ""))
    stderr = clean_cli_text(reply.get("stderr", ""))
    reachable = reply.get("exit_code") == 0 and "ok" in stdout.splitlines()
    return {
        "exec_reachable": reachable,
        "exec_exit_code": reply.get("exit_code"),
        "stderr": stderr.strip(),
    }


def probe_session(account, session, *, timeout_seconds=15):
    """Check both provider status and kernel exec reachability for a retained session."""
    _, transport, _ = backend()
    receipt = {
        "session": session,
        "provider_state": "ambiguous",
        "session_idle": False,
        "exec_reachable": False,
        "exec_exit_code": None,
        "stderr": "",
    }
    reply = transport.run_colab(account, ["status", "-s", session], timeout_seconds=15)
    if reply["exit_code"] == 0:
        session_status = next(
            (line.partition(" | Status: ")[2] for line in clean_cli_text(reply["stdout"]).splitlines()
             if line.startswith(f"[{session}] ") and " | Status: " in line),
            "",
        )
        if session_status == "IDLE" or session_status.startswith("BUSY ("):
            receipt.update(provider_state="active", session_idle=session_status == "IDLE")
            if session_status == "IDLE":
                receipt.update(probe_session_exec(transport, account, session, timeout_seconds=timeout_seconds))
        elif explicit_session_missing(reply, session):
            sessions = transport.run_colab(account, ["sessions"], timeout_seconds=20)
            evidence = provider_session_absence(sessions, session)
            if evidence:
                receipt["provider_state"] = ("account_empty" if evidence == "no_active_server_sessions"
                                             else "session_absent")
    return receipt


def review_runtime(job_id, action, reason="", *, probe_exec=False):
    if action not in ("inspect", "keep", "release") or not isinstance(reason, str):
        raise ValueError("Choose inspect, keep or release and provide a text reason when needed")
    reason = reason.strip()
    job = directory(job_id)
    state = status(job_id)
    if state["phase"] != "review_pending":
        raise ValueError("This job is not pending a runtime review")
    lease = read_json(job / "lease.json")
    session = lease["session"]
    if lease["released"] or state["runtime_review"]["session"] != session:
        raise ValueError("The retained runtime no longer matches the review")
    if action == "inspect":
        plan = read_json(job / "plan.json")
        _, transport, _ = identity(plan, job)
        receipt = {"job_id": job_id, "phase": state["phase"], "session": session,
                   "provider_state": "ambiguous", "session_idle": False, "runtime_released": False}
        reply = transport.run_colab(plan["account"], ["status", "-s", session], timeout_seconds=15)
        if reply["exit_code"] == 0:
            session_status = next((line.partition(" | Status: ")[2] for line in clean_cli_text(reply["stdout"]).splitlines()
                                   if line.startswith(f"[{session}] ") and " | Status: " in line), "")
            if session_status == "IDLE" or session_status.startswith("BUSY ("):
                receipt.update(provider_state="active", session_idle=session_status == "IDLE")
                if session_status == "IDLE":
                    if probe_exec:
                        receipt.update(probe_session_exec(transport, plan["account"], session))
                    if not review_resume_pending(job) and not (job / "runtime-review-release.json").exists():
                        try:
                            checkpoint = reviewed_generation_checkpoint(job, state)
                        except (ValueError, OSError, RuntimeError):
                            pass
                        else:
                            receipt["resume_plan"] = {key: checkpoint[key] for key in
                                                      ("plan_job_id", "plan_sha256", "deadline")}
            elif explicit_session_missing(reply, session) and allocation_has_settled(lease):
                sessions = transport.run_colab(plan["account"], ["sessions"], timeout_seconds=20)
                evidence = provider_session_absence(sessions, session)
                if evidence:
                    receipt["provider_state"] = ("account_empty" if evidence == "no_active_server_sessions"
                                                 else "session_absent")
        log_event(job, "runtime_review_inspected", session=session, provider_state=receipt["provider_state"],
                  session_idle=receipt["session_idle"],
                  **({"exec_reachable": receipt["exec_reachable"]} if "exec_reachable" in receipt else {}))
        return receipt
    with runtime_review_lock(job):
        state = status(job_id)
        lease = read_json(job / "lease.json")
        if state["phase"] != "review_pending" or lease["released"] or state["runtime_review"]["session"] != session:
            raise ValueError("The retained runtime no longer matches the review")
        return submit_review_decision(job, action, reason, session)


def submit_review_decision(job, action, reason, session):
    if review_resume_pending(job):
        raise ValueError("A resume review has already been submitted for this runtime")
    release_request = job / "runtime-review-release.json"
    if release_request.exists():
        raise ValueError("A release review has already been submitted for this runtime")
    decision = {"decision": action, "reason": reason, "session": session, "decided_at": time.time()}
    if action == "keep":
        save(job / "runtime-review-keep.json", decision)
        log_event(job, "runtime_review_kept", session=session, reason=reason)
        return status(job.name)
    if not reason:
        raise ValueError("Provide a reason before releasing the retained runtime")
    if not (job / "started").exists() or (job / "started").read_text() != sha256(job / "plan.json"):
        raise RuntimeError("Refusing to release an unapproved or modified plan")
    with release_request.open("x", encoding="utf-8") as stream:
        json.dump(decision, stream)
        stream.flush()
        os.fsync(stream.fileno())
    log_event(job, "runtime_review_release_requested", session=session, reason=reason)
    try:
        process = background("review-release", job, "monitor.log")
    except OSError:
        release_request.unlink(missing_ok=True)
        raise
    return {"job_id": job.name, "phase": "review_release_requested", "session": session,
            "monitor_pid": process.pid}


def recover_allocation(job, transport, plan, lease, timeout):
    session = lease["session"]
    try:
        reply = transport.run_colab(plan["account"], ["status", "-s", session], timeout_seconds=timeout)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        log_event(job, "allocation_status_error", session=session, error_type=type(error).__name__)
        return False
    if not named_session_idle(reply, session):
        return False
    lease["new_outcome"] = "returned"
    save(job / "lease.json", lease)
    log_event(job, "allocation_recovered", session=session, evidence="named_provider_status")
    return True


def recover_pending_allocation(job, transport, plan, lease, deadline, wait_for_settle, check_cancel):
    # A named idle session is sufficient positive evidence before the lease settles.
    # Its temporary absence is not evidence that the allocation can be retried yet.
    while True:
        check_cancel()
        timeout = min(COLAB_ALLOCATION_SETTLE, math.floor(deadline - time.time()) - COLAB_PREFLIGHT_RESERVE)
        if timeout > 0 and recover_allocation(job, transport, plan, lease, timeout):
            return True
        remaining = lease["allocation_deadline"] - time.time()
        if not wait_for_settle or remaining <= 0:
            return False
        time.sleep(min(30, remaining))


def allocation_failure_details(job, session, reply):
    reason = clean_cli_text(reply["stdout"]) + "\n" + clean_cli_text(reply["stderr"])
    responses = list(COLAB_ASSIGN_BACKEND_ERROR.finditer(reason))
    methods = COLAB_ASSIGN_REQUEST_METHOD.findall(reason)
    post_attempted = "post" in methods or any(match[1] == "POST" for match in responses)
    for match in responses:
        log_event(job, "allocation_http_response", session=session, method=match[1],
                  http_status=COLAB_BACKEND_HTTP_STATUS[match[2]])

    final_error = reason[responses[-1].end():] if responses else reason
    failure = {"cli_exit_code": reply["exit_code"]}
    if reply["exit_code"] == 124 or "requests.exceptions.ReadTimeout:" in final_error:
        failure.update(kind="allocation_timeout", message=(
            "Colab allocation timed out and its outcome could not be verified. Check run.log."))
    elif post_attempted and COLAB_ASSIGN_PROXY_ERROR.search(final_error):
        failure.update(kind="proxy_error", message=(
            "The Colab CLI could not reach the provider through its proxy; "
            "the allocation outcome could not be verified. Check run.log."))
    elif post_attempted and COLAB_ASSIGN_DISCONNECT.search(final_error):
        failure.update(kind="transport_lost", message=(
            "Connection to Colab closed without a response to the allocation request."))
    elif post_attempted and responses and COLAB_CHAINED_EXCEPTION.search(final_error):
        failure.update(kind="allocation_outcome_unknown", message=(
            "The Colab CLI failed during reconciliation of an allocation request. "
            "Its outcome could not be verified. Check run.log."))
    else:
        backend_error = responses[-1] if responses and not COLAB_CHAINED_EXCEPTION.search(final_error) else None
        return reason, post_attempted, None, backend_error
    if methods:
        failure["request_method"] = methods[-1].upper()
    return reason, post_attempted, failure, None


def confirm_unallocated(job, transport, plan, lease):
    session = lease["session"]
    acct = lease.get("account") or plan["account"]
    try:
        reply = transport.run_colab(acct, ["status", "-s", session], timeout_seconds=15)
        if not explicit_session_missing(reply, session):
            return False
        if lease.get("new_outcome") == "rejected":
            evidence = "allocation_rejected"
        else:
            evidence = (provider_session_absence(transport.run_colab(acct, ["sessions"], timeout_seconds=20),
                                                 session) if allocation_has_settled(lease) else "")
            if not evidence:
                return False
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        log_event(job, "allocation_status_error", session=session, error_type=type(error).__name__)
        return False
    lease.update(released=True, release_evidence=evidence)
    save(job / "lease.json", lease)
    return True


def cleanup(job, transport, plan, lease):
    if lease["released"]:
        return True
    session = lease["session"]
    acct = lease.get("account") or plan["account"]
    for attempt in range(3):
        stopped = absent = False
        evidence = ""
        try:
            answer = transport.run_colab(acct, ["stop", "-s", session], timeout_seconds=20)
            stopped = answer["exit_code"] == 0 and "[colab] Session terminated." in answer["stdout"].splitlines()
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            log_event(job, "release_transport_error", session=session, operation="stop", error_type=type(error).__name__)
        if not stopped:
            try:
                absent = explicit_session_missing(transport.run_colab(
                    acct, ["status", "-s", session], timeout_seconds=15), session)
                if absent and allocation_has_settled(lease):
                    sessions = transport.run_colab(acct, ["sessions"], timeout_seconds=20)
                    evidence = provider_session_absence(sessions, session)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                log_event(job, "release_transport_error", session=session, operation="status", error_type=type(error).__name__)
        log_event(job, "release_attempt", session=session, attempt=attempt + 1,
                  provider_stop_ack=stopped, provider_reports_missing=absent,
                  provider_account_empty=evidence == "no_active_server_sessions",
                  provider_session_absent=bool(evidence))
        if stopped:
            evidence = "stop_ack"
        elif absent and lease.get("new_outcome") == "rejected":
            evidence = "allocation_rejected"
        if evidence:
            lease.update(released=True, release_evidence=evidence)
            save(job / "lease.json", lease)
            return True
        if attempt < 2:
            time.sleep(2 ** attempt)
    return False


def require_colab_reply(reply, phase):
    if reply["exit_code"] != 0:
        raise RuntimeError(f"{phase} failed (Colab exit {reply['exit_code']}). Check run.log.")
    return reply


def require_remote(markers, reply, phase):
    if failure := markers.get("failed"):
        kind = failure.get("error_kind") or "remote_failure"
        detail = failure.get("message") or "Check run.log."
        raise RuntimeError(f"{phase} failed ({kind}). {detail}")
    return require_colab_reply(reply, phase)


def generation_config(job, plan, item, nonce):
    remote_config = {**plan["runtime_options"], "job_id": job.name, "nonce": nonce, "gpu": item["gpu"],
                     "min_vram_gib": item["min_vram_gib"], "min_ram_gib": item["min_ram_gib"],
                     "comfy_revision": plan["comfy_revision"], "timeout_seconds": plan["timeout_seconds"],
                     "setup_timeout_seconds": plan["setup_timeout_seconds"]}
    apply_generation_inputs(remote_config, item, plan)
    return remote_config


def apply_generation_inputs(remote_config, candidate, active_plan):
    for key in ("segments", "graph", "output_node"):
        remote_config.pop(key, None)
    workflow_keys = ("segments",) if "segments" in candidate else ("graph", "output_node")
    remote_config.update({key: candidate[key] for key in workflow_keys})
    remote_config["assets"] = candidate["assets"]
    remote_config["reference_uploads"] = [
        {"name": ref["name"], "sha256": ref["sha256"]}
        for ref in candidate["uploads"] if ref["name"].startswith("reference-")
    ]
    remote_config["audio_mode"] = active_plan.get("audio_mode", "generated")
    if active_plan.get("comfy_options"):
        remote_config["comfy_options"] = active_plan["comfy_options"]
    if active_plan.get("custom_nodes"):
        remote_config["custom_nodes"] = active_plan["custom_nodes"]
    if active_plan.get("comfy_repository"):
        remote_config["comfy_repository"] = active_plan["comfy_repository"]


def _save_round_workflow(job, round_num, remote_config):
    """Export ComfyUI API workflow JSON locally for reproducibility and drag-and-drop reuse."""
    try:
        payload = {"round": round_num, "saved_at": time.time()}
        if "segments" in remote_config:
            payload["segments"] = [
                {"id": s["id"], "output_node": s["output_node"], "graph": s["graph"]}
                for s in remote_config["segments"]
            ]
        elif "graph" in remote_config:
            payload["output_node"] = remote_config.get("output_node")
            payload["graph"] = remote_config["graph"]
        save(job / f"workflow-round-{round_num}.json", payload)
    except OSError:
        pass


def approved_runner(plan):
    runner = HERE / "runtime_remote.py"
    if sha256(runner) != plan["runner_sha256"]:
        raise RuntimeError("The remote runner changed after planning; create a new plan")
    return runner.read_text(encoding="utf-8")


def run_review_resume_worker(job, plan, request):
    checkpoint = request["checkpoint"]
    session = checkpoint["session"]
    request_path = job / "runtime-review-resume.json"
    with runtime_review_lock(job):
        stored = read_json(request_path)
        lease = read_json(job / "lease.json")
        if (stored != request or request["state"] != "monitoring"
                or status(job.name)["phase"] != "review_resuming"
                or lease["released"] or lease["session"] != session
                or (job / "runtime-review-release.json").exists()):
            raise ValueError("The review no longer authorizes generation on this runtime")
        save(request_path, {**request, "state": "started"})

    active_plan = read_replacement(checkpoint["plan_job_id"], checkpoint["plan_sha256"])
    modified = bool(request.get("allow_modified_plan") or checkpoint.get("modified_plan"))
    prev_variant = checkpoint.get("previous_variant") or checkpoint["variant"]
    if modified:
        item = replacement_candidate(plan, active_plan, checkpoint["gpu"], prev_variant)
        if "keep_runtime" in checkpoint:
            active_plan = {**active_plan, "keep_runtime": bool(checkpoint["keep_runtime"])}
    else:
        item = next(item for item in plan["candidates"]
                    if (item["gpu"], item["variant"]) == (checkpoint["gpu"], checkpoint["variant"]))
    source = approved_runner(plan)
    nonce = uuid.uuid4().hex
    remote_config = generation_config(job, plan, item, nonce)
    if drive := plan.get("drive_cache_relative"):
        remote_config.update(cache_dir=f"/content/drive/MyDrive/{drive}", local_environment=True)
    if modified:
        apply_generation_inputs(remote_config, item, active_plan)
        if replacement_base_weights_changed(plan, active_plan, checkpoint["gpu"], prev_variant, item["variant"]):
            remote_config["unload_models_before_render"] = True
    elif plan.get("hold_for_generation"):
        replacement = replacement_candidate(plan, active_plan, item["gpu"], item["variant"])
        apply_generation_inputs(remote_config, replacement, active_plan)

    _, transport, pool = identity(plan, job)
    claim_id = read_json(job / "claim.json")["id"]
    claims = pool.status(provider="colab", account_id=plan["profile_id"], active_only=True)["claims"]
    if not any(claim["id"] == claim_id and claim["thread_id"] == job.name and claim["run_id"] == job.name
               and claim["state"] != "stopping" for claim in claims):
        raise RuntimeError("The original runtime claim is no longer active for this job")

    def call(arguments, timeout, **options):
        return transport.run_colab(plan["account"], arguments, timeout_seconds=timeout, **options)

    def check_cancel():
        if (job / "cancel").exists():
            raise InterruptedError("Cancellation requested")

    check_cancel()
    if time.time() >= checkpoint["deadline"] - 43:
        raise TimeoutError("The original generation deadline leaves no budget for a safe resume")
    if not named_session_idle(call(["status", "-s", session], 15), session):
        raise RuntimeError("The exact retained Colab session was not confirmed IDLE")
    check_cancel()

    log_event(job, "runtime_review_generation_resumed", session=session, request_id=request["id"],
              modified_plan=modified)
    markers = {}
    output_events = Queue()
    reconnecting = threading.Event()
    reconnecting.set()
    seen = set()
    with RunLog(job / "run.log") as run_log:
        stream, flush_sampling = remote_stream(
            job, session, nonce, run_log, markers, output_events, reconnecting,
            lambda marker: record_remote_setup_event(job, session, marker, None, seen),
        )
        if modified:
            # Archive any partial outputs from the failed run and upload modified references/LoRAs.
            round_dir = job / "round-0"
            for mp4 in sorted(job.glob("video*.mp4")):
                round_dir.mkdir(exist_ok=True)
                mp4.replace(round_dir / mp4.name)
            (job / "artifact.json").unlink(missing_ok=True)
            (job / "segment-outputs.json").unlink(missing_ok=True)
            if item.get("uploads"):
                remote_in = f"/content/{job.name}/input"
                require_colab_reply(call(["exec", "-s", session, "--timeout", "20"], 30, stdin=(
                    f"from pathlib import Path\nPath({remote_in!r}).mkdir(parents=True, exist_ok=True)\n"
                )), "Create remote input directory for modified resume")
                for ref in item["uploads"]:
                    if sha256(ref["local_path"]) != ref["sha256"]:
                        raise ValueError(f"Local upload changed since planning: {Path(ref['local_path']).name}")
                    sz = Path(ref["local_path"]).stat().st_size
                    utimeout = max(600, sz // 500_000 + 120)
                    require_colab_reply(call(["upload", "-s", session, str(ref["local_path"]), f"{remote_in}/{ref['name']}"],
                                             utimeout, on_output=stream), "Upload modified resume input")
            update(job, "review_resuming", card=active_plan["card"], variant=item["variant"],
                   loras=active_plan.get("loras", {}), segments=active_plan.get("segments", []),
                   audio_mode=remote_config["audio_mode"], error=None, clear=("segment_outputs",))
            _save_round_workflow(job, 1, remote_config)
        generate_on_session(job, plan, active_plan, remote_config, checkpoint, source, call,
                            check_cancel, stream, flush_sampling, markers, output_events, reconnecting)


def run_worker(job, plan):
    with RunLog(job / "run.log") as run_log:
        return _run_worker(job, plan, run_log)


def _run_worker(job, plan, run_log):
    source = approved_runner(plan)
    accounts, transport, pool = identity(plan, job)
    probe_only = plan.get("preflight_only", False)
    if plan.get("drive_cache_relative") and not probe_only and not isinstance(transport, managed_cli.NativeCLI):
        raise RuntimeError("Automatic persistent Drive cache requires the verified managed Colab CLI")
    with accounts._transaction() as data:
        profile = data["accounts"].get(plan["account"])
        if not profile or snapshot_profile(profile) != plan["profile_fingerprint"]:
            raise RuntimeError("Colab account changed during admission")
        try:
            claim = pool.admit(provider="colab", account_id=plan["profile_id"], notebook_ref=job.name,
                               run_id=job.name, accelerator="gpu", thread_id=job.name)["claim"]
        except pool.CapacityError as error:
            capacity = colab_capacity(plan, pool)
            update(job, "admission_failed", admission_failure=capacity)
            log_event(job, "admission_failed", **capacity)
            raise RuntimeError(capacity_message(capacity)) from error
        save(job / "claim.json", claim)

    active_account = {"name": plan["account"], "transport": transport}

    def call(arguments, timeout, **options):
        return active_account["transport"].run_colab(active_account["name"], arguments, timeout_seconds=timeout, **options)

    def check_cancel():
        if (job / "cancel").exists():
            raise InterruptedError("Cancellation requested")

    def _cu_exhausted_check():
        if not plan.get("check_cu_before_start"):
            return False
        try:
            u = call(["usage"], 18)
            txt = clean_cli_text(u.get("stdout", "")) + "\n" + clean_cli_text(u.get("stderr", ""))
            m = re.search(r"(?:balance|remaining|compute\s*units?)\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", txt, re.I)
            if m and float(m.group(1)) <= 0.0:
                log_event(job, "account_cu_exhausted", account=active_account["name"], balance=float(m.group(1)))
                return True
        except Exception:
            pass
        return False

    base_deadline = time.time() + plan["timeout_seconds"]
    def live_deadline():
        return _effective_deadline(job, base_deadline)

    attach_session = plan.get("attach_session")
    account_order = [plan["account"], *[a for a in (plan.get("fallback_accounts") or []) if a != plan["account"]]]
    session_counter = 0
    for acct_idx, acct_name in enumerate(account_order):
        if acct_idx > 0:
            try:
                fb_profile = accounts.resolve(acct_name)
                _, base_tr, _ = backend()
                fb_tr, _, fb_ok = checked_cli(
                    fb_profile, accounts, base_tr, None, cli_transport=plan.get("cli_transport", "auto"), timeout=18
                )
            except Exception as err:
                log_event(job, "account_failover_skipped", account=acct_name, error_type=type(err).__name__)
                continue
            if not fb_ok:
                log_event(job, "account_failover_skipped", account=acct_name, reason="unverified")
                continue
            prev_acct = active_account["name"]
            active_account["name"] = acct_name
            active_account["transport"] = fb_tr
            log_event(job, "account_failover", from_account=prev_acct, to_account=acct_name)
            update(job, "allocating", account=acct_name)
        if _cu_exhausted_check():
            if acct_idx < len(account_order) - 1:
                continue
            raise RuntimeError(f"Colab account '{active_account['name']}' has 0 remaining Compute Units")

        exhausted = set()
        tried_gpus = set()
        allocation_retried = set()
        for index, item in enumerate(plan["candidates"]):
            check_cancel()
            if not attach_session and (item["gpu"] in exhausted or item["gpu"] in tried_gpus or time.time() >= live_deadline() - COLAB_PREFLIGHT_RESERVE):
                continue
            session_counter += 1
            session = attach_session if attach_session else f"{job.name}-{session_counter}"
            nonce = uuid.uuid4().hex
            preflight_stage = None
            seen_setup_events = set()
            output_events = Queue()
            reconnecting = threading.Event()
            markers = {}
            stream, flush_sampling = remote_stream(
                job, session, nonce, run_log, markers, output_events, reconnecting,
                lambda marker: record_remote_setup_event(job, session, marker, preflight_stage, seen_setup_events),
            )

            remote_config = generation_config(job, plan, item, nonce)

            def preflight_config():
                config = {key: value for key, value in remote_config.items()
                          if key not in {"graph", "output_node", "segments", "reference_uploads", "assets"}}
                config["assets"] = [{key: value for key, value in asset.items()
                                    if key in {"path", "sha256", "size_bytes", "upload_name"}}
                                    for asset in remote_config["assets"]]
                return {**config, "preflight_only": True}

            def remote_exec(config, budget):
                return call(["exec", "-s", session, "--timeout", str(budget)], budget + 8,
                            stdin="CONFIG = " + repr(config) + "\n" + source, on_output=stream)

            if attach_session:
                if not named_session_idle(call(["status", "-s", session], 15), session):
                    raise RuntimeError(f"Attached Colab session '{session}' is not IDLE or not found")
                lease = {"session": session, "released": False, "new_outcome": "returned",
                         "began_at": time.time(), "attached": True,
                         "release_on_finish": bool(plan.get("release_on_finish", False))}
                if active_account["name"] != plan["account"]:
                    lease["account"] = active_account["name"]
                save(job / "lease.json", lease)
                pool.update(claim["id"], "running", job.name)
                update(job, "preflight", gpu=item["gpu"], variant=item["variant"],
                       precision=item["precision"], session=session, runtime_released=False, attached=True)
                log_event(job, "session_attached", session=session,
                          release_on_finish=lease["release_on_finish"])
                rejected_gpu = False
            else:
                runtime_shape = plan.get("runtime_shape", "auto")
                high_memory = runtime_shape == "high_mem" or (runtime_shape == "auto" and item["min_ram_gib"] >= 20)
                memory_flag = ["--high-mem"] if high_memory else []
                rejected_gpu = False
                max_alloc_attempts = 2 if probe_only else 4
                backend_retry_attempts = 2 if probe_only else COLAB_BACKEND_RETRY_ATTEMPTS
                generation_reserve = (min(plan.get("setup_timeout_seconds", COLAB_SETUP_RESERVE), COLAB_SETUP_RESERVE)
                                      + sum(part.get("seconds", 0) for part in plan.get("segments", []))
                                      * COLAB_RENDER_RESERVE_PER_SECOND)
                for alloc_attempt in range(max(max_alloc_attempts, backend_retry_attempts)):
                    check_cancel()
                    started = time.time()
                    # Give CLI 0.8's assignment GET/POST and first same-hash reconciliation time to finish.
                    alloc_timeout = min(COLAB_ALLOCATION_TIMEOUT, math.floor(live_deadline() - started) - COLAB_PREFLIGHT_RESERVE)
                    if alloc_timeout < 1:
                        raise TimeoutError("Video job budget expired before Colab allocation")
                    lease = {"session": session, "released": False, "new_outcome": "unknown",
                             "began_at": started, "allocation_deadline": started + alloc_timeout + COLAB_ALLOCATION_SETTLE}
                    if active_account["name"] != plan["account"]:
                        lease["account"] = active_account["name"]
                    save(job / "lease.json", lease)
                    if index == 0 and alloc_attempt == 0 and acct_idx == 0:
                        pool.update(claim["id"], "submitting", job.name)
                    update(job, "allocating", clear=("allocation_failure",),
                           gpu=item["gpu"], variant=item["variant"],
                           precision=item["precision"], session=session, runtime_released=False)
                    emit_queue_hook(job, plan, "allocating", session=session, gpu=item["gpu"], attempt=session_counter)
                    reply = call(["new", "-s", session, "--gpu", item["gpu"], *memory_flag], alloc_timeout, on_output=stream)
                    if reply["exit_code"] == 0:
                        lease["new_outcome"] = "returned"
                        save(job / "lease.json", lease)
                        emit_queue_hook(job, plan, "allocated", session=session, gpu=item["gpu"], attempt=session_counter)
                        break
                    reason, post_attempted, transport_failure, backend_error = allocation_failure_details(job, session, reply)
                    if transport_failure:
                        update(job, "allocating", allocation_failure=transport_failure)
                        log_event(job, "allocation_failed", session=session, **transport_failure)
                    if backend_error:
                        http_reason = backend_error[2]
                        http_status = COLAB_BACKEND_HTTP_STATUS[http_reason]
                        throttled = http_status == 429
                        kind = "backend_throttled" if throttled else "backend_unavailable"
                        message = "Colab rate-limited the allocation request" if throttled else "Colab allocation backend is temporarily unavailable"
                        detail = f"{message} (HTTP {http_status} {http_reason})."
                        failure = {"kind": kind, "http_status": http_status, "message": detail,
                                   "cli_exit_code": reply["exit_code"]}
                        update(job, "allocation_failed", allocation_failure=failure)
                        log_event(job, "allocation_failed", session=session, **failure)
                        retry_budget = COLAB_ALLOCATION_TIMEOUT + COLAB_ALLOCATION_SETTLE + COLAB_PREFLIGHT_RESERVE
                        backoff = (COLAB_THROTTLE_BACKOFF if throttled
                                   else min(COLAB_BACKEND_RETRY_BACKOFF_MAX, 15 * (2 ** alloc_attempt)))
                        remaining = live_deadline() - time.time()
                        # A 503 from the assignment backend is the normal answer while a contended GPU shape has
                        # no capacity, and the streak can last for hours. Keep probing for as long as a late
                        # allocation could still set up and render every segment inside this job's budget.
                        patient = (alloc_attempt >= max_alloc_attempts - 1
                                   and alloc_attempt < backend_retry_attempts - 1
                                   and remaining >= retry_budget + backoff + generation_reserve)
                        if not probe_only and remaining >= retry_budget + backoff and (
                                alloc_attempt < max_alloc_attempts - 1 or patient):
                            check_cancel()
                            sessions_reply = call(["sessions"], 20)
                            if evidence := provider_session_absence(sessions_reply, session):
                                log_event(job, "allocation_retry", gpu=item["gpu"], previous_session=session,
                                          reason=f"http_{http_status}", backoff_seconds=backoff, release_evidence=evidence,
                                          patient=patient)
                                emit_queue_hook(job, plan, "allocation_retry", session=session, gpu=item["gpu"])
                                time.sleep(backoff)
                                session_counter += 1
                                session = f"{job.name}-{session_counter}"
                                continue
                        elif not probe_only:
                            # No retry is left. Record the authoritative absence so the job ends failed instead
                            # of waiting for a human review of a session the provider never created.
                            check_cancel()
                            if evidence := provider_session_absence(call(["sessions"], 20), session):
                                lease.update(released=True, release_evidence=evidence)
                                save(job / "lease.json", lease)
                        raise RuntimeError(detail)
                    if not transport_failure and not post_attempted and COLAB_ASSIGN_NOT_ISSUED.search(reason):
                        # The CLI stopped before it could send the assignment POST, so no provider session can exist.
                        lease.update(new_outcome="not_issued", released=True, release_evidence="request_not_issued")
                        save(job / "lease.json", lease)
                        detail = "Colab CLI failed before it sent the allocation request."
                        update(job, "allocation_failed", allocation_failure={
                            "kind": "not_issued", "message": detail, "cli_exit_code": reply["exit_code"]})
                        log_event(job, "allocation_not_issued", session=session, cli_exit_code=reply["exit_code"])
                        retry_budget = COLAB_ALLOCATION_TIMEOUT + COLAB_ALLOCATION_SETTLE + COLAB_PREFLIGHT_RESERVE
                        backoff = min(60, 15 * (2 ** alloc_attempt))
                        if (alloc_attempt < max_alloc_attempts - 1
                                and live_deadline() - time.time() >= retry_budget + backoff):
                            check_cancel()
                            log_event(job, "allocation_retry", gpu=item["gpu"], previous_session=session,
                                      reason="request_not_issued", backoff_seconds=backoff,
                                      release_evidence="request_not_issued")
                            emit_queue_hook(job, plan, "allocation_retry", session=session, gpu=item["gpu"])
                            time.sleep(backoff)
                            session_counter += 1
                            session = f"{job.name}-{session_counter}"
                            continue
                        raise RuntimeError(detail)
                    if (not transport_failure and "Assignment request failed; retrying" not in reason
                            and (rejection := CAPACITY.search(reason))):
                        lease["new_outcome"] = "rejected"
                        save(job / "lease.json", lease)
                        if confirm_unallocated(job, active_account["transport"], plan, lease):
                            exhausted.add(item["gpu"])
                            # The official CLI emits this exact diagnostic for HTTP 400 with an explicit accelerator.
                            evidence = {"kind": "accelerator_rejected", "http_status": 400} if rejection["accelerator_rejected"] else {}
                            log_event(job, "gpu_unavailable", gpu=item["gpu"], session=session, **evidence)
                            emit_queue_hook(job, plan, "candidate_unavailable", session=session, gpu=item["gpu"], **evidence)
                            rejected_gpu = True
                            break
                    if transport_failure:
                        retry_budget = COLAB_ALLOCATION_TIMEOUT + COLAB_ALLOCATION_SETTLE + COLAB_PREFLIGHT_RESERVE
                        wait_for_settle = (alloc_attempt < max_alloc_attempts - 1 and item["gpu"] not in allocation_retried
                                           and live_deadline() - max(time.time(), lease["allocation_deadline"]) >= retry_budget)
                        if wait_for_settle:
                            log_event(job, "allocation_reconciling", session=session, reason=transport_failure["kind"],
                                      allocation_deadline=lease["allocation_deadline"])
                        if recover_pending_allocation(job, active_account["transport"], plan, lease, live_deadline(), wait_for_settle, check_cancel):
                            update(job, "allocating", clear=("allocation_failure",))
                            emit_queue_hook(job, plan, "allocated", session=session, gpu=item["gpu"], attempt=session_counter,
                                            recovered=True)
                            break
                        if wait_for_settle:
                            check_cancel()
                            if confirm_unallocated(job, active_account["transport"], plan, lease) and live_deadline() - time.time() >= retry_budget:
                                allocation_retried.add(item["gpu"])
                                log_event(job, "allocation_retry", gpu=item["gpu"], previous_session=session,
                                          reason=transport_failure["kind"], release_evidence=lease["release_evidence"])
                                emit_queue_hook(job, plan, "allocation_retry", session=session, gpu=item["gpu"])
                                session_counter += 1
                                session = f"{job.name}-{session_counter}"
                                continue
                    if transport_failure:
                        update(job, "allocation_failed")
                        raise RuntimeError(transport_failure["message"])
                    raise RuntimeError("Colab allocation failed or its outcome could not be verified. Check run.log.")
            if rejected_gpu:
                continue
            tried_gpus.add(item["gpu"])
            pool.update(claim["id"], "running", job.name)
            check_cancel()
            if time.time() > live_deadline() - COLAB_PREFLIGHT_RESERVE:
                raise TimeoutError("Video job has insufficient time for Colab preflight after allocation")
            update(job, "preflight", session=session)
            preflight_stage = "hardware_storage"
            log_event(job, "preflight_started", session=session, stage=preflight_stage)
            initial = preflight_config()
            if plan.get("drive_cache_relative"):
                initial["assets"] = []
            result = remote_exec(initial, 35)
            if (result["exit_code"] != 0 and not markers.get("failed") and not markers.get("preflight_ready")
                    and (result["exit_code"] == 124 or exec_connection_lost(result))
                    and time.time() < live_deadline() - 45):
                check_cancel()
                log_event(job, "preflight_retry", session=session, exit_code=result["exit_code"])
                time.sleep(2)
                result = remote_exec(initial, 35)
            # If Colab allocated a smaller-VRAM GPU of the same family (e.g. A100-40GB instead of A100-80GB),
            # automatically adapt in-place to the highest-ranked fitting candidate on THIS ALREADY-ALLOCATED VM!
            failed_marker = markers.get("failed") or {}
            if (failed_marker.get("error_kind") == "capacity_mismatch"
                    and isinstance(failed_marker.get("free_vram_gib"), (int, float))
                    and isinstance(failed_marker.get("ram_gib"), (int, float))):
                actual_vram = float(failed_marker["free_vram_gib"])
                actual_ram = float(failed_marker["ram_gib"])
                adapted = next(
                    (cand for cand in plan["candidates"][index + 1:]
                     if (cand["gpu"] == item["gpu"] or bool(attach_session))
                     and cand["min_vram_gib"] <= actual_vram
                     and cand["min_ram_gib"] <= actual_ram),
                    None,
                )
                if adapted is not None:
                    prev_variant = item["variant"]
                    item = adapted
                    remote_config = generation_config(job, plan, item, nonce)
                    log_event(job, "variant_adapted_to_hardware", session=session, gpu=item["gpu"],
                              hardware=failed_marker.get("gpu"), free_vram_gib=actual_vram, ram_gib=actual_ram,
                              from_variant=prev_variant, to_variant=item["variant"])
                    update(job, "preflight", session=session, variant=item["variant"], precision=item["precision"],
                           error=None)
                    markers.clear()
                    retry_initial = preflight_config()
                    if plan.get("drive_cache_relative"):
                        retry_initial["assets"] = []
                    result = remote_exec(retry_initial, 35)
            require_remote(markers, result, "Hardware and storage preflight")
            if not markers.get("gpu_verified") or not markers.get("preflight_ready"):
                raise RuntimeError("Colab did not report a completed hardware and storage preflight")
            if probe_only:
                receipt = {"session": session, "requested_gpu": item["gpu"], "variant": item["variant"],
                           "gpu": {key: value for key, value in markers["gpu_verified"].items()
                                   if key not in {"job_id", "nonce", "phase"}},
                           "cache_checked": not bool(plan.get("drive_cache_relative"))}
                save(job / "preflight.json", receipt)
                log_event(job, "standalone_preflight_passed", gpu=receipt["gpu"])
                return
            if drive := plan.get("drive_cache_relative"):
                check_cancel()
                update(job, "mounting_model_cache")
                preflight_stage = "model_cache"
                log_event(job, "preflight_started", session=session, stage=preflight_stage)
                require_colab_reply(call(["drivemount", "-s", session, "/content/drive"], 75, on_output=stream),
                        "Authorized Drive cache mount")
                model_cache = f"/content/drive/MyDrive/{drive}"
                require_colab_reply(call(["exec", "-s", session, "--timeout", "20"], 28, stdin=(
                    "from pathlib import Path\n"
                    "drive = Path('/content/drive/MyDrive')\n"
                    "if not drive.is_dir(): raise RuntimeError('Colab Drive mount is missing')\n"
                    "Path(" + repr(model_cache) + ").mkdir(parents=True,exist_ok=True)\n")),
                    "Initialize the configured Drive model folder")
                remote_config.update(cache_dir=model_cache, local_environment=True)
                markers.clear()
                require_remote(markers, remote_exec(preflight_config(), 35), "Persistent model cache preflight")
                if not markers.get("preflight_ready"):
                    raise RuntimeError("Drive model cache preflight did not report usable storage")
            cached = set(markers.get("preflight_ready", {}).get("cached_asset_sha256", []))
            remaining_uploads = [ref for ref in item["uploads"]
                                 if not ref["name"].startswith("model-") or ref["sha256"] not in cached]
            def upload_inputs(refs, *, skip_mkdir=False):
                if not refs:
                    return
                check_cancel()
                update(job, "uploading")
                remote = f"/content/{job.name}/input"
                if not skip_mkdir and not remote_input_state["ready"]:
                    mkdir_cmd = ["exec", "-s", session, "--timeout", "25"]
                    mkdir_stdin = "from pathlib import Path\nPath(" + repr(remote) + ").mkdir(parents=True,exist_ok=True)\n"
                    mkdir_reply = call(mkdir_cmd, 35, stdin=mkdir_stdin)
                    if (mkdir_reply["exit_code"] == 124 or exec_connection_lost(mkdir_reply)) and time.time() < live_deadline() - 45:
                        check_cancel()
                        log_event(job, "upload_mkdir_retry", session=session, exit_code=mkdir_reply["exit_code"])
                        time.sleep(2)
                        mkdir_reply = call(mkdir_cmd, 35, stdin=mkdir_stdin)
                    require_colab_reply(mkdir_reply, "Create remote input directory")
                    remote_input_state["ready"] = True

                def upload_with_retry(local_path, remote_path, label):
                    try:
                        file_size = Path(local_path).stat().st_size
                    except OSError:
                        file_size = 0
                    per_timeout = max(600, file_size // 500_000 + 120)
                    for attempt in range(3):
                        check_cancel()
                        remaining = min(per_timeout, math.floor(live_deadline() - time.time()))
                        if remaining < 10:
                            raise TimeoutError("Video generation deadline reached during uploads")
                        reply = call(["upload", "-s", session, str(local_path), remote_path],
                                     remaining, on_output=stream)
                        if reply["exit_code"] == 0:
                            return
                        if attempt < 2 and (reply["exit_code"] == 124 or exec_connection_lost(reply)) and time.time() < live_deadline() - 30:
                            log_event(job, "upload_retry", session=session, target=remote_path, exit_code=reply["exit_code"])
                            time.sleep(2 * (attempt + 1))
                            continue
                        require_colab_reply(reply, label)

                for ref in refs:
                    if sha256(ref["local_path"]) != ref["sha256"]:
                        raise ValueError(f"Local upload changed since planning: {Path(ref['local_path']).name}")
                if len(refs) == 1:
                    ref = refs[0]
                    upload_with_retry(ref["local_path"], f"{remote}/{ref['name']}", "Upload approved input")
                    return
                bundle = job / f".upload-bundle-{uuid.uuid4().hex[:8]}.tar"
                try:
                    with tarfile.open(bundle, "w") as archive:
                        for ref in refs:
                            archive.add(ref["local_path"], arcname=ref["name"])
                    remote_bundle = f"{remote}/.upload-bundle.tar"
                    upload_with_retry(bundle, remote_bundle, "Upload approved input bundle")
                    extract_stdin = (
                        "import tarfile\nfrom pathlib import Path\n"
                        f"bundle = Path({remote_bundle!r})\n"
                        f"with tarfile.open(bundle, 'r') as tf:\n    tf.extractall({remote!r})\n"
                        "bundle.unlink(missing_ok=True)\n"
                    )
                    require_colab_reply(call(["exec", "-s", session, "--timeout", "45"], 55, stdin=extract_stdin),
                            "Extract approved input bundle")
                finally:
                    bundle.unlink(missing_ok=True)

            remote_input_state = {"ready": False}
            upload_inputs(remaining_uploads)
            active_plan = plan
            active_item = item
            current_uploads = {ref["name"]: ref["sha256"] for ref in item["uploads"]}
            request_path = job / "resume.json"
            interrupt_path = job / "interrupt.json"

            def _poll_resume_request():
                if not request_path.is_file():
                    return None
                try:
                    data = read_json(request_path)
                except (OSError, json.JSONDecodeError, ValueError):
                    return None
                return data if isinstance(data, dict) and data.get("job_id") and data.get("plan_sha256") else None

            def _wait_for_resume(wait_phase, idle_limit_seconds=None):
                now_w = time.time()
                idle_until = min(live_deadline() - 20, now_w + idle_limit_seconds) if idle_limit_seconds else (live_deadline() - 20)
                extra = {"warm_idle_until": idle_until} if wait_phase == "warm_idle" else {}
                update(job, wait_phase, runtime_released=False, **extra)
                log_event(job, wait_phase, session=session, **extra)
                if wait_phase == "warm_idle":
                    notify(job, "warm_idle")
                while True:
                    check_cancel()
                    req = _poll_resume_request()
                    if req is not None:
                        return req
                    cur_limit = min(live_deadline() - 20, idle_until) if idle_limit_seconds else (live_deadline() - 20)
                    if time.time() >= cur_limit:
                        if wait_phase == "warm_idle":
                            log_event(job, "warm_idle_expired", session=session)
                            return None
                        raise TimeoutError("Retained Colab runtime reached its generation deadline")
                    time.sleep(0.5)

            def _archive_round_outputs(round_num):
                archived = []
                round_dir = job / f"round-{round_num}"
                art_p = job / "artifact.json"
                seg_p = job / "segment-outputs.json"
                for mp4 in sorted(job.glob("video*.mp4")):
                    round_dir.mkdir(exist_ok=True)
                    dest = mp4.replace(round_dir / mp4.name)
                    archived.append(str(dest))
                record = {"round": round_num, "plan_job_id": active_id, "archived_files": archived,
                          "archived_at": time.time()}
                if art_p.is_file():
                    try:
                        record["artifact"] = read_json(art_p)
                    except (OSError, ValueError):
                        pass
                    art_p.unlink(missing_ok=True)
                if seg_p.is_file():
                    try:
                        record["segment_outputs"] = read_json(seg_p)
                    except (OSError, ValueError):
                        pass
                    seg_p.unlink(missing_ok=True)
                if archived or "artifact" in record or "segment_outputs" in record:
                    hist_p = job / "round-outputs-history.json"
                    history = read_json(hist_p) if hist_p.is_file() else []
                    history.append(record)
                    save(hist_p, history)
                    return history
                return None

            def _apply_replacement(request, *, round_num, is_hot_swap=False):
                nonlocal active_plan, active_item, current_uploads
                next_plan = read_replacement(request["job_id"], request["plan_sha256"])
                replacement = replacement_candidate(plan, next_plan, item["gpu"], active_item["variant"])
                weights_changed = _non_lora_base_signature(active_item) != _non_lora_base_signature(replacement)
                if "keep_runtime" in request:
                    next_plan = {**next_plan, "keep_runtime": bool(request["keep_runtime"])}
                sha_to_existing = {}
                for ename, esha in current_uploads.items():
                    if not ename.startswith("model-"):
                        sha_to_existing.setdefault(esha, ename)
                link_ops = []
                changed_uploads = []
                for ref in replacement["uploads"]:
                    rname, rsha = ref["name"], ref["sha256"]
                    if current_uploads.get(rname) == rsha:
                        continue
                    if not rname.startswith("model-") and rsha in sha_to_existing:
                        link_ops.append((sha_to_existing[rsha], rname))
                    else:
                        changed_uploads.append(ref)
                current_names = {ref["name"] for ref in replacement["uploads"]}
                removed_refs = [name for name in current_uploads if not name.startswith("model-") and name not in current_names]
                if link_ops or removed_refs:
                    remote_input = f"/content/{job.name}/input"
                    lines = [
                        "import os, shutil",
                        "from pathlib import Path",
                        f"root = Path({remote_input!r})",
                        "root.mkdir(parents=True, exist_ok=True)",
                    ]
                    for src_n, dst_n in link_ops:
                        lines.append(
                            f"s, d = root / {src_n!r}, root / {dst_n!r}\n"
                            "if s.is_file():\n"
                            "    d.unlink(missing_ok=True)\n"
                            "    try: os.link(s, d)\n"
                            "    except OSError: shutil.copy2(s, d)"
                        )
                    for rname in removed_refs:
                        lines.append(f"(root / {rname!r}).unlink(missing_ok=True)")
                    require_colab_reply(call(["exec", "-s", session, "--timeout", "20"], 30, stdin="\n".join(lines) + "\n"),
                            "Sync reference inputs on retained runtime")
                    remote_input_state["ready"] = True
                upload_inputs(changed_uploads)
                current_uploads = {ref["name"]: ref["sha256"] for ref in replacement["uploads"]}
                active_plan = next_plan
                active_item = replacement
                apply_generation_inputs(remote_config, replacement, active_plan)
                remote_config["unload_models_before_render"] = bool(weights_changed)
                if is_hot_swap:
                    remote_config["nonce"] = uuid.uuid4().hex
                    history = _archive_round_outputs(round_num)
                    update(job, "resume_accepted", replacement_plan_id=request["job_id"],
                           card=active_plan["card"], variant=active_item["variant"],
                           precision=active_item.get("precision"),
                           loras=active_plan.get("loras", {}), segments=active_plan.get("segments", []),
                           audio_mode=remote_config["audio_mode"],
                           continuation=active_plan.get("continuation", "independent"),
                           takes=active_plan.get("takes", 1), round=round_num + 1,
                           clear=("sampling_progress", "segment_outputs", "warm_idle_until", "latest_preview"),
                           **({"round_history": history} if history else {}))
                    log_event(job, "generation_hot_swapped", session=session,
                              replacement_plan_id=request["job_id"], round=round_num + 1,
                              card=active_plan["card"], variant=active_item["variant"],
                              base_weights_changed=weights_changed)
                else:
                    update(job, "resume_accepted", replacement_plan_id=request["job_id"],
                           card=active_plan["card"], variant=active_item["variant"],
                           loras=active_plan.get("loras", {}), segments=active_plan.get("segments", []),
                           audio_mode=remote_config["audio_mode"],
                           continuation=active_plan.get("continuation", "independent"),
                           takes=active_plan.get("takes", 1))
                    log_event(job, "generation_resumed", session=session, replacement_plan_id=request["job_id"],
                              card=active_plan["card"], variant=active_item["variant"])
                request_path.unlink(missing_ok=True)
                interrupt_path.unlink(missing_ok=True)

            approval = job / "started"
            active_id = job.name
            active_digest = approval.read_text().strip() if approval.is_file() else None
            if plan.get("hold_for_generation"):
                check_cancel()
                remaining = math.floor(live_deadline() - time.time())
                if remaining < 20:
                    raise TimeoutError("Video generation deadline reached before retained setup")
                preflight_stage = None
                markers.clear()
                setup_budget = min(remaining, plan["setup_timeout_seconds"])
                update(job, "preparing_runtime")
                setup_config = {key: value for key, value in remote_config.items()
                                if key not in ("graph", "segments", "output_node")}
                require_remote(markers, remote_exec({**setup_config, "prepare_only": True,
                                            "timeout_seconds": setup_budget, "setup_timeout_seconds": setup_budget},
                                           setup_budget), "Prepare retained Colab runtime")
                if "prepared" not in markers:
                    raise RuntimeError("The retained Colab runtime did not report preparation complete")
                req = _wait_for_resume("awaiting_generation")
                _apply_replacement(req, round_num=0, is_hot_swap=False)
                active_id, active_digest = req["job_id"], req["plan_sha256"]

            preflight_stage = None
            round_num = 1
            while True:
                check_cancel()
                if round_num == 1:
                    early_req = _poll_resume_request()
                    if early_req is not None:
                        _apply_replacement(early_req, round_num=0, is_hot_swap=False)
                        active_id, active_digest = early_req["job_id"], early_req["plan_sha256"]
                keep_after = bool(active_plan.get("keep_runtime", False))
                remote_config["keep_runtime_alive"] = keep_after
                _save_round_workflow(job, round_num, remote_config)
                round_events = output_events if round_num == 1 else Queue()
                if round_num > 1:
                    stream, flush_sampling = remote_stream(
                        job, session, remote_config["nonce"], run_log, markers, round_events, reconnecting,
                        lambda marker: record_remote_setup_event(job, session, marker, None, seen_setup_events),
                    )
                checkpoint = {"session": session, "deadline": live_deadline(), "gpu": item["gpu"], "variant": active_item["variant"],
                              "plan_job_id": active_id, "plan_sha256": active_digest}
                gen_outcome = generate_on_session(job, plan, active_plan, remote_config, checkpoint, source, call,
                                                  check_cancel, stream, flush_sampling, markers, round_events, reconnecting,
                                                  upload_inputs=upload_inputs, current_uploads=current_uploads)
                if isinstance(gen_outcome, dict) and gen_outcome.get("interrupted"):
                    int_req = gen_outcome.get("request") or {}
                    interrupt_path.unlink(missing_ok=True)
                    pending_req = _poll_resume_request()
                    if pending_req is not None:
                        _apply_replacement(pending_req, round_num=round_num, is_hot_swap=True)
                        active_id, active_digest = pending_req["job_id"], pending_req["plan_sha256"]
                        round_num += 1
                        continue
                    idle_s = int(int_req.get("idle_timeout_seconds") or active_plan.get("idle_timeout_seconds") or DEFAULT_IDLE_TIMEOUT_SECONDS)
                    next_req = _wait_for_resume("warm_idle", idle_limit_seconds=idle_s)
                    if next_req is None:
                        return {"cancelled": True, "warm_idle_expired": True}
                    _apply_replacement(next_req, round_num=round_num, is_hot_swap=True)
                    active_id, active_digest = next_req["job_id"], next_req["plan_sha256"]
                    round_num += 1
                    continue
                pending_after = _poll_resume_request()
                if pending_after is not None:
                    interrupt_path.unlink(missing_ok=True)
                    _apply_replacement(pending_after, round_num=round_num, is_hot_swap=True)
                    active_id, active_digest = pending_after["job_id"], pending_after["plan_sha256"]
                    round_num += 1
                    continue
                if interrupt_path.is_file():
                    try:
                        late_int = read_json(interrupt_path)
                    except (OSError, ValueError):
                        late_int = None
                    interrupt_path.unlink(missing_ok=True)
                    if isinstance(late_int, dict) and late_int.get("action") == "interrupt":
                        keep_after = True
                        late_idle = int(late_int.get("idle_timeout_seconds") or active_plan.get("idle_timeout_seconds") or DEFAULT_IDLE_TIMEOUT_SECONDS)
                        active_plan = {**active_plan, "idle_timeout_seconds": late_idle}
                if keep_after:
                    idle_s = int(active_plan.get("idle_timeout_seconds") or DEFAULT_IDLE_TIMEOUT_SECONDS)
                    next_req = _wait_for_resume("warm_idle", idle_limit_seconds=idle_s)
                    if next_req is None:
                        return
                    _apply_replacement(next_req, round_num=round_num, is_hot_swap=True)
                    active_id, active_digest = next_req["job_id"], next_req["plan_sha256"]
                    round_num += 1
                    continue
                return
    raise RuntimeError("No compatible Colab GPU was allocated from the allowed candidates")


def remote_stream(job, session, nonce, run_log, markers, output_events, reconnecting, setup_event):
    log_lock = threading.Lock()
    def flush_sampling(pending):
        if pending:
            sys_stats = pending.pop("_system_stats", None)
            extra = {"system_stats": sys_stats} if isinstance(sys_stats, dict) else {}
            update(job, "sampling", sampling_progress=pending.copy(), **extra)
            pending.clear()

    def _save_preview_frame(marker):
        raw_b64 = marker.get("preview_b64")
        if not isinstance(raw_b64, str) or not raw_b64:
            return None
        ext = "png" if str(marker.get("format", "")).lower() == "png" else "jpg"
        try:
            data = base64.b64decode(raw_b64, validate=False)
            if not data or len(data) > 256 * 1024:
                return None
            latest = job / f"preview-latest.{ext}"
            tmp = job / f".preview-latest.{uuid.uuid4().hex[:8]}.tmp"
            tmp.write_bytes(data)
            tmp.replace(latest)
            seg_tag = re.sub(r"[^a-zA-Z0-9_-]", "", str(marker.get("segment_id") or "single"))[:24] or "single"
            step_tag = int(marker.get("step") or 0)
            snap = job / f"preview-{seg_tag}-step{step_tag:03d}.{ext}"
            snap.write_bytes(data)
            snaps = sorted(
                [p for p in job.glob("preview-*-step*.*") if p.is_file()],
                key=lambda p: p.stat().st_mtime,
            )
            while len(snaps) > 8:
                snaps.pop(0).unlink(missing_ok=True)
            return str(latest)
        except Exception:
            return None

    def stream(line, pending=None):
        clean_line = line.replace("\x00", "")
        if clean_line:
            with log_lock:
                run_log.write(clean_line)
            marker_start = clean_line.find(MARK)
            if marker_start >= 0:
                try:
                    marker = json.loads(clean_line[marker_start + len(MARK):])
                except (TypeError, ValueError):
                    return
                if (isinstance(marker, dict) and isinstance(marker.get("phase"), str)
                        and marker.get("job_id") == job.name and marker.get("nonce") == nonce):
                    marker_phase = marker["phase"]
                    if marker_phase == "sampling_heartbeat":
                        markers["sampling"] = marker
                        if isinstance(marker.get("step"), int) and isinstance(marker.get("max_steps"), int):
                            progress = {
                                "step": marker["step"],
                                "max_steps": marker["max_steps"],
                                "observed_at": time.time(),
                            }
                            for num_key in ("elapsed_seconds", "step_elapsed_seconds"):
                                if isinstance(marker.get(num_key), (int, float)):
                                    progress[num_key] = marker[num_key]
                            if isinstance(marker.get("step_times"), list):
                                progress["step_times"] = marker["step_times"]
                            for opt_key in ("segment_id", "executing_node", "executing_node_type",
                                            "cached_node_count", "queue_remaining"):
                                if opt_key in marker and marker[opt_key] is not None:
                                    progress[opt_key] = marker[opt_key]
                            sys_stats = marker.get("system_stats") if isinstance(marker.get("system_stats"), dict) else None
                            if pending is None:
                                extra = {"system_stats": sys_stats} if sys_stats else {}
                                update(job, "sampling", sampling_progress=progress, **extra)
                            else:
                                if pending.get("segment_id") != progress.get("segment_id"):
                                    flush_sampling(pending)
                                pending.update(progress)
                                if sys_stats:
                                    pending["_system_stats"] = sys_stats
                        elif isinstance(marker.get("system_stats"), dict):
                            update(job, status(job.name).get("phase", "sampling"),
                                   system_stats=marker["system_stats"])
                        return
                    if marker_phase == "preview_ready":
                        markers["preview_ready"] = {k: v for k, v in marker.items() if k != "preview_b64"}
                        preview_path = _save_preview_frame(marker)
                        if preview_path:
                            cur_phase = read_json(job / "status.json").get("phase", "sampling") if (job / "status.json").is_file() else "sampling"
                            info = {
                                "path": preview_path,
                                "step": marker.get("step"),
                                "max_steps": marker.get("max_steps"),
                                "segment_id": marker.get("segment_id"),
                                "format": marker.get("format", "jpeg"),
                                "updated_at": time.time(),
                            }
                            update(job, cur_phase, latest_preview=info)
                            log_event(job, "preview_ready", session=session,
                                      step=marker.get("step"), segment_id=marker.get("segment_id"),
                                      path=preview_path)
                        return
                    flush_sampling(pending)
                    markers[marker_phase] = marker
                    if marker_phase in {"segment_skipped", "segment_deleted"}:
                        output_events.put(marker)
                        log_event(job, marker_phase, session=session, segment_id=marker.get("segment_id"))
                        return
                    phase = "remote_failed" if marker_phase == "failed" else marker_phase
                    fields = {"remote_marker": {k: v for k, v in marker.items() if k != "nonce"}}
                    if isinstance(marker.get("system_stats"), dict):
                        fields["system_stats"] = marker["system_stats"]
                    if reconnecting.is_set():
                        reconnecting.clear()
                        recovery = {"state": "recovered", "session": session, "remote_phase": marker_phase}
                        fields["generation_transport"] = recovery
                        log_event(job, "generation_transport_recovered", **recovery)
                    update(job, phase, **fields)
                    setup_event(marker)
                    if marker_phase == "output_ready":
                        output_events.put(marker)

    return stream, flush_sampling


def generate_on_session(job, plan, active_plan, remote_config, checkpoint, source, call, check_cancel,
                        stream, flush_sampling, markers, output_events, reconnecting,
                        *, upload_inputs=None, current_uploads=None):
    session = checkpoint["session"]
    base_deadline = checkpoint["deadline"]
    def cur_deadline():
        return _effective_deadline(job, base_deadline)

    check_cancel()
    remaining = math.floor(cur_deadline() - time.time())
    if remaining < 20:
        raise TimeoutError("Video generation deadline reached before setup")
    update(job, "generating", generation_transport=None, error=None, runtime_review=None)
    markers.clear()
    result = {}
    nonce = remote_config["nonce"]
    remote_root_path = f"/content/{job.name}"
    interrupt_file = job / "interrupt.json"
    queue_ops_file = job / "queue-ops.json"
    interrupt_lock = threading.Lock()
    dispatched_interrupt = {"id": None, "req": None}
    batch_lock = threading.Lock()
    batch_ids = [entry["id"] for entry in active_plan.get("segments", [])]
    initial_had_batch = bool(batch_ids)
    skipped_ids = []

    def read_pending_interrupt():
        if not interrupt_file.is_file():
            return None
        try:
            data = read_json(interrupt_file)
        except (OSError, ValueError):
            return None
        if isinstance(data, dict) and data.get("action") in ("interrupt", "replace", "skip_segment"):
            return data
        return None

    def dispatch_remote_control(payload):
        if not isinstance(payload, dict):
            return
        action = payload.get("action", "interrupt")
        req_id = str(payload.get("request_id") or "")
        interrupt_block = ""
        if action in ("interrupt", "replace", "skip_segment"):
            ops_code = "[('/interrupt', b'{}')]" if action == "skip_segment" else "[('/interrupt', b'{}'), ('/queue', b'{\"clear\":true}')]"
            interrupt_block = (
                "srv = root / 'comfy-server.json'\n"
                "if srv.is_file():\n"
                "    try:\n"
                "        import urllib.request as ur\n"
                "        port = int(json.loads(srv.read_text(encoding='utf-8'))['port'])\n"
                f"        for rt, bd in {ops_code}:\n"
                "            ur.urlopen(ur.Request(f'http://127.0.0.1:{port}{rt}', data=bd, headers={'Content-Type':'application/json'}, method='POST'), timeout=3)\n"
                "    except Exception:\n"
                "        pass\n"
            )
        code = (
            "import json\nfrom pathlib import Path\n"
            f"root = Path({remote_root_path!r})\nroot.mkdir(parents=True, exist_ok=True)\n"
            f"tmp = root / 'control.tmp'\ntmp.write_text(json.dumps({payload!r}), encoding='utf-8')\n"
            "tmp.replace(root / 'control.json')\n"
            + interrupt_block
        )
        log_event(job, "remote_control_dispatched", session=session, request_id=req_id, action=action)
        try:
            call(["exec", "-s", session, "--timeout", "18"], 25, stdin=code)
        except Exception as error:
            log_event(job, "remote_control_dispatch_error", session=session, request_id=req_id,
                      action=action, error_type=type(error).__name__)

    def dispatch_remote_interrupt(req):
        if not req:
            return
        req_id = str(req.get("request_id") or "")
        with interrupt_lock:
            if dispatched_interrupt["id"] == req_id and req_id:
                return
            dispatched_interrupt["id"] = req_id
            dispatched_interrupt["req"] = req
        payload = {"request_id": req_id, "action": req.get("action", "interrupt"),
                   "keep_comfy": bool(req.get("keep_comfy", True)), "target_nonce": nonce}
        dispatch_remote_control(payload)
        if req.get("action") == "skip_segment":
            interrupt_file.unlink(missing_ok=True)

    def _drain_queue_ops():
        if not queue_ops_file.is_file():
            return
        try:
            ops = read_json(queue_ops_file)
            queue_ops_file.unlink(missing_ok=True)
        except (OSError, ValueError):
            return
        if not isinstance(ops, list):
            return
        for op in ops:
            if not isinstance(op, dict):
                continue
            act = op.get("action")
            req_id = str(op.get("request_id") or uuid.uuid4().hex)
            if act == "delete_segments":
                target_ids = [s for s in (op.get("segment_ids") or []) if isinstance(s, str)]
                if target_ids:
                    dispatch_remote_control({
                        "request_id": req_id, "action": "delete_segments",
                        "segment_ids": target_ids, "target_nonce": nonce,
                    })
            elif act == "append_segments":
                new_segs = op.get("segments") or []
                if not new_segs:
                    continue
                if upload_inputs is not None and op.get("uploads"):
                    known = current_uploads if isinstance(current_uploads, dict) else {}
                    needed = [u for u in op["uploads"] if known.get(u["name"]) != u["sha256"]]
                    if needed:
                        upload_inputs(needed)
                        if isinstance(current_uploads, dict):
                            for u in needed:
                                current_uploads[u["name"]] = u["sha256"]
                with batch_lock:
                    for s in new_segs:
                        if s["id"] not in batch_ids:
                            batch_ids.append(s["id"])
                cur_st = read_json(job / "status.json") if (job / "status.json").is_file() else {}
                cur_meta = list(cur_st.get("segments") or [])
                cur_meta.extend(op.get("segment_meta") or [])
                update(job, cur_st.get("phase", "sampling"), segments=cur_meta)
                dispatch_remote_control({
                    "request_id": req_id, "action": "append_segments",
                    "segments": new_segs, "target_nonce": nonce,
                })

    def poll_detached_remote():
        remote_root = remote_root_path
        offset = 0
        poll_failures = 0
        quiet = False
        pushed_deadline = base_deadline
        while True:
            check_cancel()
            _drain_queue_ops()
            eff_deadline = cur_deadline()
            if time.time() >= eff_deadline:
                return {"exit_code": 124, "stdout": "", "stderr": "Detached generation deadline reached"}
            pending_int = read_pending_interrupt()
            ctrl_payload = None
            if pending_int is not None:
                ctrl_payload = {"request_id": str(pending_int.get("request_id") or ""),
                                "action": pending_int.get("action", "interrupt"),
                                "keep_comfy": bool(pending_int.get("keep_comfy", True)),
                                "target_nonce": nonce}
            # Observe quiet runs in one remote invocation. New output, exit, or interrupt wakes it early.
            wait = 2 if ctrl_payload is not None else max(0, min(48 if quiet else 24, int(eff_deadline - time.time()) - 10))
            poll_started = time.monotonic()
            ticket = uuid.uuid4().hex
            received_at = {}
            begin = f"__H3_POLL_BEGIN__:{ticket}"
            end = f"__H3_POLL_END__:{ticket}"
            def observe_page(output):
                for line in output.splitlines():
                    if line == begin or line == end:
                        event = "remote_started_seconds" if line == begin else "page_received_seconds"
                        received_at.setdefault(event, round(time.monotonic() - poll_started, 3))

            push_epoch = eff_deadline if abs(eff_deadline - pushed_deadline) >= 1.0 else None
            poll_src = (managed_cli.POLL_SCRIPT + f"print('{begin}', flush=True)\n"
                        + detached_log_request(remote_root, offset, wait, deadline_epoch=push_epoch, control=ctrl_payload)
                        + f"\nprint('\\n{end}', flush=True)\n")
            reply = call(["exec", "-s", session, "--timeout", str(20 + wait)], 30 + wait,
                         stdin=poll_src, on_output=observe_page)
            elapsed = time.monotonic() - poll_started
            page, began = detached_poll_page(reply, ticket)
            if page is None:
                poll_failures += 1
                backoff = min(30, 5 * (2 ** min(poll_failures - 1, 3)))
                log_event(job, "generation_poll_retry", session=session, attempt=poll_failures,
                          exit_code=reply["exit_code"], offset=offset, remote_wait_seconds=wait,
                          backoff_seconds=backoff,
                          **poll_failure_details(reply, began, elapsed), **received_at)
                if poll_failures >= POLL_MAX_CONSECUTIVE_FAILURES:
                    if reply["exit_code"] == 0:
                        raise RuntimeError(f"Incomplete detached log receipt after {POLL_MAX_CONSECUTIVE_FAILURES} consecutive failed reads. "
                                           "See generation_poll_retry in events.jsonl.")
                    return reply
                sleep_left = float(backoff)
                while sleep_left > 0:
                    check_cancel()
                    step = min(1.0, sleep_left)
                    time.sleep(step)
                    sleep_left -= step
                continue
            if ctrl_payload is not None and ctrl_payload.get("action") == "skip_segment":
                interrupt_file.unlink(missing_ok=True)
            if push_epoch is not None:
                pushed_deadline = push_epoch
            if reply["exit_code"] != 0:
                log_event(job, "generation_poll_receipt_recovered", session=session, offset=offset,
                          exit_code=reply["exit_code"], stage="after_remote_receipt",
                          wall_seconds=round(elapsed, 3), **received_at)
            poll_failures = 0
            exit_rc = None
            more = False
            previous_offset = offset
            pending = {}
            for line in page.splitlines(keepends=True):
                stripped = line.strip()
                if stripped.startswith("__H3_OFF__:"):
                    try:
                        offset = int(stripped.split(":", 1)[1])
                    except ValueError:
                        pass
                elif stripped == "__H3_MORE__":
                    more = True
                elif stripped.startswith("__H3_EXIT__:"):
                    try:
                        exit_rc = int(stripped.split(":", 1)[1])
                    except ValueError:
                        exit_rc = 1
                else:
                    stream(line, pending)
            flush_sampling(pending)
            if exit_rc is not None:
                return {"exit_code": exit_rc, "stdout": "", "stderr": ""}
            quiet = offset == previous_offset and not more
            if not more:
                # A partial log line may still return immediately without advancing the cursor.
                cadence = 18 if quiet else 12
                pause = max(0, cadence - (time.monotonic() - poll_started)) if quiet else 12
                sleep_budget = min(pause, max(0, cur_deadline() - time.time()))
                while sleep_budget > 0:
                    check_cancel()
                    if read_pending_interrupt() is not None or queue_ops_file.is_file():
                        break
                    step = min(0.5, sleep_budget)
                    time.sleep(step)
                    sleep_budget -= step

    def run_generation(budget):
        eff = cur_deadline()
        inner_cfg = {**remote_config, "timeout_seconds": min(MAX_TIMEOUT_SECONDS, max(60, int(budget))),
                     "deadline_epoch": eff,
                     "setup_timeout_seconds": min(max(60, int(budget)), plan["setup_timeout_seconds"])}
        tok_env = str(remote_config.get("hf_token_env") or "HF_TOKEN")
        hf_token = os.environ.get(tok_env) or os.environ.get("HF_TOKEN") or ""
        if budget >= 600:
            # Never embed hf_token into runner_src (which is written to remote_runner.py); pass only via _hf_token env!
            runner_src = "CONFIG = " + repr(inner_cfg) + "\n" + source
            launch_cfg = {**inner_cfg, "detached": True,
                          "_runner_b64": base64.b64encode(runner_src.encode("utf-8")).decode("ascii")}
            if hf_token:
                launch_cfg["_hf_token"] = hf_token
            reply = call(["exec", "-s", session, "--timeout", "60"], 70,
                         stdin="CONFIG = " + repr(launch_cfg) + "\n" + source, on_output=stream)
            if "detached_started" in markers:
                return poll_detached_remote()
            return reply
        fg_cfg = {**inner_cfg, "hf_token": hf_token} if hf_token else inner_cfg
        return call(["exec", "-s", session, "--timeout", str(budget)], budget + 8,
                    stdin="CONFIG = " + repr(fg_cfg) + "\n" + source, on_output=stream)

    def generate():
        try:
            reply = run_generation(remaining)
            for attempt, delay in enumerate(GENERATION_PRELUDE_BACKOFF, 1):
                if markers or not disconnected_in_exec_prelude(reply):
                    break
                # Reserve time for the IDLE query, a viable render budget and CLI shutdown.
                if cur_deadline() - time.time() < delay + 15 + 20 + 8:
                    break
                until = time.monotonic() + delay
                while (sleep := until - time.monotonic()) > 0:
                    check_cancel()
                    time.sleep(min(1, sleep))
                check_cancel()
                if not named_session_idle(call(["status", "-s", session], 15), session):
                    break
                budget = math.floor(cur_deadline() - time.time()) - 8
                if budget < 20:
                    break
                check_cancel()
                reconnecting.set()
                log_event(job, "generation_transport_retry", session=session, stage="cli_prelude",
                          attempt=attempt, backoff_seconds=delay)
                reply = run_generation(budget)
            confirmed_prelude = not markers and disconnected_in_exec_prelude(reply)
            if not confirmed_prelude and exec_connection_lost(reply) and "failed" not in markers:
                last = status(job.name).get("remote_marker", {}).get("phase")
                with batch_lock:
                    batch_list = list(batch_ids)
                session_st = named_session_state(call(["status", "-s", session], 15), session)
                if session_st == "BUSY" and cur_deadline() - time.time() >= 60:
                    log_event(job, "generation_transport_waiting", session=session, remote_phase=last)
                    while session_st == "BUSY" and cur_deadline() - time.time() >= 45:
                        check_cancel()
                        time.sleep(min(10, max(1, cur_deadline() - time.time() - 45)))
                        session_st = named_session_state(call(["status", "-s", session], 15), session)
                if session_st == "IDLE" and cur_deadline() - time.time() >= 45:
                    outcome_probe = probe_remote_preparation_or_outputs(call, session, job.name, batch_list)
                    if outcome_probe["outputs"]:
                        already_done = {item["id"] for item in downloaded}
                        pending_outputs = [
                            item_out for item_out in outcome_probe["outputs"]
                            if not batch_list or item_out["name"].removeprefix("video-").removesuffix(".mp4") not in already_done
                        ]
                        log_event(job, "generation_transport_recovered", state="recovered",
                                  session=session, remote_phase="output_ready",
                                  recovered_outputs=len(pending_outputs))
                        for item_out in pending_outputs:
                            extra = {}
                            if batch_list:
                                extra["segment_id"] = item_out["name"].removeprefix("video-").removesuffix(".mp4")
                            output_events.put({
                                "job_id": job.name, "nonce": nonce, "phase": "output_ready",
                                "sha256": item_out["sha256"], "size_bytes": item_out["size_bytes"], **extra,
                            })
                        result["response"] = {"exit_code": 0, "stdout": "", "stderr": ""}
                        return
                    if (last in PREPARING_GENERATION and "sampling" not in markers
                            and "output_ready" not in markers and "detached_started" not in markers
                            and cur_deadline() - time.time() >= 75
                            and outcome_probe["can_resume"]):
                        check_cancel()
                        reconnecting.set()
                        log_event(job, "generation_transport_retry", session=session, stage="preparation",
                                  remote_phase=last)
                        reply = run_generation(math.floor(cur_deadline() - time.time()))
            if exec_connection_lost(reply) and "failed" not in markers:
                stage = "cli_prelude" if confirmed_prelude else (
                    "script_dispatched" if markers else "dispatch_unconfirmed")
                detail = ("Colab's Jupyter connection dropped before the generation script was sent."
                          if stage == "cli_prelude" else
                          "Lost the Colab Jupyter connection. Inspect the retained session for generation progress.")
                failure = {"state": "interrupted", "session": session, "stage": stage,
                           "remote_phase": (status(job.name).get("remote_marker", {}).get("phase")
                                            if markers else None)}
                if confirmed_prelude and checkpoint["plan_sha256"]:
                    save(job / "generation-checkpoint.json", checkpoint)
                log_event(job, "generation_transport_failed", **failure)
                state = status(job.name)
                update(job, state["phase"], generation_transport=failure)
                raise RuntimeError(detail)
            result["response"] = reply
        except Exception as error:
            result["error"] = error
        finally:
            output_events.put(None)

    downloaded = []
    render_thread = threading.Thread(target=generate, name="colab-render", daemon=True)
    render_thread.start()
    while True:
        while True:
            wait_left = cur_deadline() + 16 - time.time()
            if wait_left <= 0:
                raise TimeoutError("Colab did not report a completed output before the deadline")
            try:
                artifact = output_events.get(timeout=min(1.0, wait_left))
                break
            except Empty:
                check_cancel()
                _drain_queue_ops()
                pending_int = read_pending_interrupt()
                if pending_int is not None:
                    req_id = str(pending_int.get("request_id") or "")
                    if dispatched_interrupt["id"] != req_id:
                        threading.Thread(target=dispatch_remote_interrupt, args=(pending_int,),
                                         name="colab-interrupt", daemon=True).start()
                continue
        if artifact is None:
            if "error" in result:
                raise result["error"]
            pending_int = dispatched_interrupt["req"] or read_pending_interrupt()
            is_batch_interrupt = isinstance(pending_int, dict) and pending_int.get("action") in ("interrupt", "replace")
            with batch_lock:
                cur_batch = list(batch_ids)
            if "generation_interrupted" in markers or (
                    is_batch_interrupt and "failed" not in markers
                    and not (bool(cur_batch) and len(downloaded) == len(cur_batch))):
                log_event(job, "generation_interrupted_handled", session=session,
                          request_id=str((pending_int or {}).get("request_id") or ""),
                          action=(pending_int or {}).get("action", "interrupt"),
                          downloaded_segments=len(downloaded))
                return {"completed": False, "interrupted": True, "request": pending_int or {}}
            if initial_had_batch and not cur_batch and not downloaded and skipped_ids:
                return {"completed": False, "cancelled": True, "skipped_segments": skipped_ids}
            all_verified = bool(cur_batch) and len(downloaded) == len(cur_batch)
            if all_verified and markers.get("failed", {}).get("error_kind") == "timeout":
                log_event(job, "verified_outputs_after_timeout", segments=cur_batch)
            else:
                require_remote(markers, result["response"], "ComfyUI inference")
            if not all_verified:
                raise RuntimeError("ComfyUI did not report all planned outputs")
            save(job / "artifact.json", {"segment_outputs": downloaded,
                                         **({"skipped_segments": skipped_ids} if skipped_ids else {})})
            return {"completed": True, "interrupted": False}
        check_cancel()
        if artifact.get("phase") in {"segment_skipped", "segment_deleted"}:
            sid = artifact.get("segment_id")
            if sid:
                with batch_lock:
                    if sid in batch_ids:
                        batch_ids.remove(sid)
                if sid not in skipped_ids:
                    skipped_ids.append(sid)
                cur_p = status(job.name).get("phase", "sampling")
                update(job, cur_p, skipped_segments=list(skipped_ids))
            continue
        segment_id = artifact.get("segment_id")
        with batch_lock:
            has_batch = bool(batch_ids) or initial_had_batch
            expected_id = batch_ids[len(downloaded)] if len(downloaded) < len(batch_ids) else None
        if has_batch:
            if segment_id != expected_id:
                raise RuntimeError("ComfyUI output did not match the next planned segment")
            stem = f"video-{segment_id}"
        else:
            if segment_id is not None:
                raise RuntimeError("Unexpected segment ID in single video output")
            update(job, "downloading")
            stem = "video"
        receipt = download_output(job, session, call, stream, check_cancel, artifact, stem)
        try:
            lora_evidence.record_gpu_evidence(ROOT, job.name, active_plan, remote_config, checkpoint,
                                              segment_id, receipt, save)
        except (OSError, ValueError, KeyError) as error:
            log_event(job, "lora_evidence_write_failed", error_type=type(error).__name__)
        if not has_batch:
            save(job / "artifact.json", receipt)
            if remote_config.get("keep_runtime_alive") or interrupt_file.is_file() or (job / "resume.json").is_file():
                render_thread.join(timeout=15)
            return {"completed": True, "interrupted": False}
        downloaded.append({"id": segment_id, **receipt})
        save(job / "segment-outputs.json", downloaded)
        update(job, status(job.name)["phase"], segment_outputs=downloaded)


def download_output(job, session, call, stream, check_cancel, marker, stem):
    digest = marker.get("sha256")
    size = marker.get("size_bytes")
    if (not SHA256.fullmatch(str(digest or "")) or type(size) is not int or size <= 0):
        raise RuntimeError("ComfyUI output marker did not contain an integrity receipt")
    segment = {"segment_id": marker["segment_id"]} if "segment_id" in marker else {}
    log_event(job, "output_ready_hook", session=session, **segment)
    partial = job / f"{stem}.part"
    transfer_timeout = max(90, min(300, size // 100_000 + 60))
    try:
        for attempt in range(3):
            check_cancel()
            partial.unlink(missing_ok=True)
            try:
                reply = call(["download", "-s", session, f"/content/{job.name}/{stem}.mp4", str(partial)],
                             transfer_timeout, on_output=stream)
            except (OSError, subprocess.SubprocessError) as error:
                log_event(job, "download_transport_error", error_type=type(error).__name__, **segment)
                reply = None
            if (reply is not None and reply["exit_code"] == 0 and partial.is_file() and partial.stat().st_size == size
                    and sha256(partial) == digest):
                target = partial.replace(job / f"{stem}.mp4")
                log_event(job, "output_downloaded", sha256=digest, **segment)
                audio = {"audio_tracks": marker["audio_tracks"]} if "audio_tracks" in marker else {}
                return {"video_path": str(target), "sha256": digest, "size_bytes": size, **audio}
            log_event(job, "download_retry" if attempt < 2 else "download_failed", attempt=attempt + 1, **segment)
            if attempt < 2:
                time.sleep(2)
        raise RuntimeError("Video download failed integrity verification after 3 attempts")
    finally:
        partial.unlink(missing_ok=True)


def finish(job, plan, outcome, *, reviewed_session=None, **fields):
    lease_path = job / "lease.json"
    lease = read_json(lease_path) if lease_path.exists() else None
    claim_path = job / "claim.json"
    state_path = job / "status.json"
    last_phase = read_json(state_path)["phase"] if state_path.exists() else "initialization"
    hook_path = job / "queue-hook.json"
    if outcome in {"failed", "cancelled"} and hook_path.is_file() and not read_json(hook_path)["terminal"]:
        state = read_json(state_path) if state_path.exists() else {}
        if outcome == "cancelled":
            emit_queue_hook(job, plan, "queue_cancelled")
        elif state.get("admission_failure"):
            emit_queue_hook(job, plan, "admission_failed", **state["admission_failure"])
        elif failure := state.get("allocation_failure"):
            emit_queue_hook(job, plan, "allocation_failed",
                            **{k: failure[k] for k in ("kind", "http_status") if k in failure})
        else:
            emit_queue_hook(job, plan, "queue_failed", kind="worker_failed", last_phase=last_phase)
    released = not lease or lease["released"]
    if outcome == "failed" and not released and reviewed_session != lease["session"]:
        if claim_path.is_file() and lease["new_outcome"] == "unknown":
            try:
                _, _, pool = backend()
                pool.update(read_json(claim_path)["id"], "unknown", job.name)
            except Exception as error:
                log_event(job, "claim_update_error", error_type=type(error).__name__)
        review_timeout = int(plan.get("review_timeout_seconds") or 0)
        review_meta = {"session": lease["session"], "last_phase": last_phase,
                       "new_outcome": lease["new_outcome"], "decision": "pending"}
        if review_timeout > 0:
            review_meta["auto_release_at"] = time.time() + review_timeout
        update(job, "review_pending", runtime_released=False, outcome=outcome,
               runtime_review=review_meta, **fields)
        log_event(job, "diagnostic_required", phase="review_pending", last_phase=last_phase,
                  runtime_released=False, session=lease["session"],
                  **({"review_timeout_seconds": review_timeout} if review_timeout > 0 else {}))
        notify(job, "review_pending")
        return
    try:
        if not released and lease.get("attached") and lease.get("release_on_finish") is False and outcome != "cancelled" and not (job / "cancel").exists():
            lease.update(released=True, release_evidence="attached_session_retained")
            save(lease_path, lease)
            released = True
            log_event(job, "attached_session_retained", session=lease["session"])
        if not released:
            settle_until = (float(lease["allocation_deadline"])
                            if lease.get("new_outcome") == "unknown"
                            and isinstance(lease.get("allocation_deadline"), (int, float))
                            and math.isfinite(lease["allocation_deadline"])
                            else None)
            extra_releasing = ({"release_settle_until": settle_until}
                               if settle_until is not None and settle_until > time.time() else {})
            update(job, "releasing", **extra_releasing)
            if settle_until is not None:
                while True:
                    (job / "monitor-heartbeat").touch()
                    now_before = time.time()
                    remaining = settle_until - now_before
                    if remaining <= 0:
                        break
                    step = min(15.0, remaining)
                    time.sleep(step)
                    if time.time() <= now_before:
                        if remaining > step:
                            time.sleep(remaining - step)
                        break
            (job / "monitor-heartbeat").touch()
            _, transport, _ = identity(plan, job)
            reviewed_absence = reviewed_session == lease["session"] and confirm_unallocated(job, transport, plan, lease)
            released = reviewed_absence or cleanup(job, transport, plan, lease)
        if claim_path.exists():
            _, _, pool = backend()
            claim = read_json(claim_path)
            if released:
                final = outcome if lease else "not_submitted"
                evidence = {"confirmed": True, "source": "provider" if lease else "owner",
                            "reference": str(lease_path if lease else job / "status.json"), "observed_state": final,
                            "remote_request_issued": bool(lease) and lease.get("new_outcome") != "not_issued"}
                _release_pool_claim_with_retry(pool, claim["id"], final, job.name, evidence=evidence)
            else:
                pool.update(claim["id"], "unknown", job.name)
    except Exception as error:
        log_event(job, "cleanup_error", detail=str(error))
        fields["cleanup_error"] = str(error)
    phase = outcome if released and "cleanup_error" not in fields else "cleanup_pending"
    clear_keys = ("release_settle_until", "allocation_failure") if outcome == "completed" else ("release_settle_until",)
    update(job, phase, clear=clear_keys,
           runtime_released=released, outcome=outcome, cleanup_error=fields.pop("cleanup_error", None), **fields)
    if phase in {"failed", "cleanup_pending"}:
        log_event(job, "diagnostic_required", phase=phase, last_phase=last_phase, runtime_released=released)
    notify(job, phase)


def release_reviewed_runtime(job, plan):
    state = status(job.name)
    lease = read_json(job / "lease.json")
    decision = read_json(job / "runtime-review-release.json")
    if (state["phase"] not in {"review_pending", "cleanup_pending", "releasing"}
            or state.get("outcome") != "failed" or decision.get("decision") != "release"
            or decision.get("session") != lease["session"] or not str(decision.get("reason", "")).strip()):
        raise RuntimeError("The release review does not authorize this retained runtime")
    finish(job, plan, "failed", reviewed_session=lease["session"],
           runtime_review={**state["runtime_review"], **decision})


def _wait_review_auto_release(job, plan, timeout_seconds):
    """Automatically release a review_pending runtime if no keep/resume/release decision arrives within review_timeout_seconds."""
    st = status(job.name)
    review = st.get("runtime_review") or {}
    deadline = float(review.get("auto_release_at") or (time.time() + timeout_seconds))
    while True:
        (job / "monitor-heartbeat").touch()
        cur = read_json(job / "status.json") if (job / "status.json").is_file() else {}
        if cur.get("phase") != "review_pending":
            return
        if ((job / "runtime-review-keep.json").exists()
                or (job / "runtime-review-release.json").exists()
                or review_resume_pending(job)):
            return
        cancelled = (job / "cancel").exists()
        if cancelled or time.time() >= deadline:
            reason = "cancelled_during_review" if cancelled else f"review_timeout_expired_{int(timeout_seconds)}s"
            try:
                with runtime_review_lock(job):
                    cur = read_json(job / "status.json") if (job / "status.json").is_file() else {}
                    lease = read_json(job / "lease.json") if (job / "lease.json").is_file() else {}
                    if (cur.get("phase") != "review_pending" or lease.get("released")
                            or (job / "runtime-review-keep.json").exists()
                            or (job / "runtime-review-release.json").exists()
                            or review_resume_pending(job)):
                        return
                    save(job / "runtime-review-release.json", {
                        "decision": "release", "reason": reason,
                        "session": lease["session"], "decided_at": time.time(), "auto": True,
                    })
                    log_event(job, "runtime_review_auto_release", session=lease["session"], reason=reason)
                release_reviewed_runtime(job, plan)
            except Exception as error:
                log_event(job, "runtime_review_auto_release_error", error_type=type(error).__name__, detail=str(error))
            return
        time.sleep(min(2.0, max(0.2, deadline - time.time())))


def monitor(job, plan, *, resume_request=None):
    log_event(job, "monitor_started", pid=os.getpid())
    worker = background("resume-worker" if resume_request else "worker", job, "worker.log")
    base_deadline = (resume_request["checkpoint"]["deadline"] if resume_request
                     else time.time() + plan["timeout_seconds"])
    guard_pad = 16 if resume_request else 160
    seen = set()
    last_observation = time.time()
    reason = ""
    keywords = (MARK, "Traceback", "out of memory", "RESOURCE_EXHAUSTED", "output_ready", "assets_ready")
    overlap = max(map(len, keywords)) - 1
    tail = ""
    with LogCursor(job / "run.log") as logs:
        while worker.poll() is None:
            (job / "monitor-heartbeat").touch()
            body = logs.read()
            if body:
                last_observation = time.time()
                text = tail + body.lower()
                tail = text[-overlap:]
                for keyword in keywords:
                    if keyword not in seen and keyword.lower() in text:
                        seen.add(keyword)
                        log_event(job, "new_log_keyword", keyword=keyword)
            stalled = time.time() - last_observation > 300
            if stalled and "stalled" not in seen:
                cur_phase = read_json(job / "status.json").get("phase") if (job / "status.json").is_file() else ""
                if cur_phase not in {"awaiting_generation", "warm_idle"}:
                    log_event(job, "no_log_progress", duration_seconds=300)
                    seen.add("stalled")
            cancelled = (job / "cancel").exists()
            effective_expires = _effective_deadline(job, base_deadline) + guard_pad
            if cancelled or time.time() > effective_expires:
                reason = "cancelled" if cancelled else "deadline"
                tree_stopped = _terminate_worker(worker, timeout=12)
                if cancelled and tree_stopped:
                    _shorten_cancelled_allocation_deadline(job, time.time())
                break
            time.sleep(2)
    result = {"monitor_reason": reason} if reason else {}
    result_path = job / ("resume-worker-result.json" if resume_request else "worker-result.json")
    if result_path.exists():
        worker_result = read_json(result_path)
        if not resume_request or worker_result.pop("request_id", None) == resume_request["id"]:
            result.update(worker_result)
    if (job / "artifact.json").exists():
        result.update(read_json(job / "artifact.json"))
        outcome = "completed"
    elif plan.get("preflight_only") and (job / "preflight.json").exists():
        result["preflight"] = read_json(job / "preflight.json")
        outcome = "completed"
    else:
        outcome = "cancelled" if reason == "cancelled" or result.get("cancelled") else "failed"
    finish(job, plan, outcome, **result)
    review_timeout = int(plan.get("review_timeout_seconds") or 0)
    if review_timeout > 0 and (job / "status.json").is_file() and read_json(job / "status.json").get("phase") == "review_pending":
        _wait_review_auto_release(job, plan, review_timeout)


def monitor_review_resume(job, plan):
    path = job / "runtime-review-resume.json"
    with runtime_review_lock(job):
        request = read_json(path)
        if request["state"] != "requested":
            raise ValueError("This runtime resume is already being handled")
        try:
            st = status(job.name)
            if request.get("allow_modified_plan"):
                lease = read_json(job / "lease.json")
                if (st["phase"] != "review_pending" or lease.get("released")
                        or lease.get("session") != request["checkpoint"]["session"]
                        or (job / "runtime-review-release.json").exists()):
                    raise ValueError("The retained runtime changed before modified-plan resume")
            else:
                checkpoint = reviewed_generation_checkpoint(job, st)
                if checkpoint != request["checkpoint"] or (job / "runtime-review-release.json").exists():
                    raise ValueError("The retained runtime changed before resume")
            save(path, {**request, "state": "monitoring"})
            update(job, "review_resuming", error=None)
        except (OSError, ValueError, RuntimeError, TimeoutError) as error:
            save(path, {**request, "state": "finished", "error": str(error)})
            log_event(job, "runtime_review_resume_aborted", request_id=request["id"], detail=str(error))
            raise
    try:
        monitor(job, plan, resume_request=request)
    except Exception as error:
        # The monitor may have lost its worker after spawning it. Keep the request
        # in flight through its original deadline rather than dispatching twice.
        log_event(job, "runtime_review_resume_monitor_failed", request_id=request["id"], detail=str(error))
        finish(job, plan, "failed", error=str(error))
    else:
        save(path, {**request, "state": "finished"})


def retry_cleanup(job_id):
    job = directory(job_id)
    state = status(job_id)
    if state["phase"] == "review_pending":
        raise ValueError("Use review_runtime with action=release and a reason before requesting cleanup")
    heartbeat = job / "monitor-heartbeat"
    stale = not heartbeat.exists() or time.time() - heartbeat.stat().st_mtime > 180
    if state["phase"] in {"completed", "failed", "cancelled"} and state.get("runtime_released"):
        raise ValueError("This job already has provider-confirmed cleanup")
    if state["phase"] != "cleanup_pending" and (not stale or not (job / "started").exists()
                                                 or time.time() - state["updated_at"] < 180):
        raise ValueError("Cleanup is only available after an unresolved or interrupted job")
    with (job / "cleanup-retried").open("x", encoding="utf-8") as file:
        file.write(str(time.time()))
    try:
        process = background("recovery", job, "monitor.log")
    except OSError:
        (job / "cleanup-retried").unlink(missing_ok=True)
        raise
    return {"job_id": job_id, "phase": "cleanup_requested", "monitor_pid": process.pid}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("monitor", "worker", "recovery", "review-release", "resume-monitor", "resume-worker", "status"))
    parser.add_argument("job_id")
    parser.add_argument("--log-file", default="")
    args = parser.parse_args()
    if args.log_file:
        log_stream = open(args.log_file, "a", encoding="utf-8", errors="replace", buffering=1)
        try:
            os.dup2(log_stream.fileno(), 1)
            os.dup2(log_stream.fileno(), 2)
        except OSError:
            pass
        sys.stdout = log_stream
        sys.stderr = log_stream
    job = directory(args.job_id)
    if args.command == "status":
        print(json.dumps(status(args.job_id), ensure_ascii=True, indent=2))
        return
    plan = read_json(job / "plan.json")
    if (job / "started").read_text() != sha256(job / "plan.json"):
        raise RuntimeError("Refusing an unapproved or modified plan")
    if args.command == "monitor":
        try:
            monitor(job, plan)
        except Exception as error:
            finish(job, plan, "failed", error=str(error))
    elif args.command == "resume-monitor":
        monitor_review_resume(job, plan)
    elif args.command == "resume-worker":
        request = read_json(job / "runtime-review-resume.json")
        try:
            run_review_resume_worker(job, plan, request)
        except Exception as error:
            save(job / "resume-worker-result.json", {"request_id": request["id"], "error": str(error),
                                                     "cancelled": isinstance(error, InterruptedError)})
    elif args.command == "review-release":
        release_reviewed_runtime(job, plan)
    elif args.command == "recovery":
        if (job / "runtime-review-release.json").exists():
            release_reviewed_runtime(job, plan)
            return
        data = read_json(job / "artifact.json") if (job / "artifact.json").exists() else {}
        if plan.get("preflight_only") and (job / "preflight.json").exists():
            data["preflight"] = read_json(job / "preflight.json")
        state = status(job.name)
        outcome = "completed" if data else "cancelled" if state.get("outcome") == "cancelled" else "failed"
        finish(job, plan, outcome, **data)
    else:
        try:
            worker_out = run_worker(job, plan)
            if isinstance(worker_out, dict):
                save(job / "worker-result.json", worker_out)
        except Exception as error:
            save(job / "worker-result.json", {"error": str(error), "cancelled": isinstance(error, InterruptedError)})


if __name__ == "__main__":
    main()
