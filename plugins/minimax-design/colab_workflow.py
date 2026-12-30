"""Local evidence for setup, authorized notification watches, and completed videos."""

from hashlib import sha256 as hash_bytes
import json
from pathlib import Path
import os
import re

import controller
import handoffs
import relax_dependency
from model_cards import read_json, sha256


def authorize_video_watch(job_id, watch_id, thread_id, phases, user_request, authorization_source,
                          workspace=None, interval_seconds=None, deadline_seconds=None, stalled_seconds=None):
    if not isinstance(user_request, str) or not user_request.strip():
        raise ValueError("Record the exact user's authorization before preparing a watch")
    if authorization_source not in {"user_message", "questionnaire"}:
        raise ValueError("Record authorization from a user message or the host questionnaire")
    if not isinstance(watch_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", watch_id):
        raise ValueError("Use a short unique watch ID")
    if not isinstance(thread_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", thread_id):
        raise ValueError("Supply the exact authorized host thread ID")
    if (not isinstance(phases, list) or not phases
            or any(not isinstance(phase, str) or phase not in controller.WATCH_PHASES for phase in phases)
            or len(set(phases)) != len(phases)):
        raise ValueError("Select distinct supported video phases")
    host = os.environ.get("RELAX_AGENT_HOST")
    if host not in {"minimax", "codex", "antigravity"}:
        raise ValueError("Prepare the watch from its installed host")
    current = controller.status(job_id)
    receipt_path = controller.directory(job_id) / "watch-authorizations" / f"{watch_id}.json"
    value = {"job_id": job_id, "watch_id": watch_id, "authorized": True, "thread_id": thread_id,
             "allowed_thread_id": thread_id, "user_request": user_request, "authorization_source": authorization_source,
             "allowed_progress_files": [current["status_path"]], "delivery_host": host, "phases": phases}
    if workspace is not None:
        if not Path(workspace).is_absolute():
            raise ValueError("Supply the authorized session's absolute workspace")
        value["workspace"] = str(Path(workspace).resolve())
    if host == "minimax" and "workspace" not in value:
        raise ValueError("MiniMax Code requires the authorized session's original workspace")
    options = {key: setting for key, setting in {"interval_seconds": interval_seconds,
               "deadline_seconds": deadline_seconds, "stalled_seconds": stalled_seconds}.items() if setting is not None}
    if options:
        value["watch_options"] = options
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    prepared_path = receipt_path.with_suffix(".prepared.json")
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    with controller.exclusive_file_lock(receipt_path.with_suffix(".lock"), "This watch is already being prepared"):
        if prepared_path.is_file() or (receipt_path.is_file() and receipt_path.read_bytes() != raw):
            raise ValueError("This watch receipt already exists; use its frozen configuration or a new authorized watch ID")
        if not receipt_path.exists():
            with receipt_path.open("xb") as stream:
                stream.write(raw)
        try:
            prepared = controller.prepare_video_watch(job_id, watch_id, thread_id, str(receipt_path), phases,
                                                       workspace=value.get("workspace"), **options)
        except FileExistsError as error:
            raise ValueError("This watch is already frozen; check its existing status in Relax Agent") from error
        result = {**prepared, "authorization_receipt": str(receipt_path), "authorization_sha256": hash_bytes(raw).hexdigest()}
        controller.save(prepared_path, result)
        return result


def colab_overview(limit=10):
    """Gather local readiness without running the CLI or contacting the provider."""
    dependency = relax_dependency.dependency_status()
    accounts = {"items": [], "status": "dependency_unavailable"}
    try:
        if dependency.get("path"):
            listed = controller.account(action="list")
            accounts = {"status": "local_only", "items": [
                {"name": item.get("name"), "transport": item.get("transport"),
                 "verified": bool(item.get("verified_email"))} for item in listed.get("accounts", [])]}
    except (OSError, RuntimeError, ValueError, ImportError) as error:
        accounts = {"items": [], "status": "unavailable", "error_type": type(error).__name__}
    local = controller.settings()
    pending = []
    try:
        import studio_deliverables

        pending = studio_deliverables.pending_sessions(compact=True)
    except Exception:
        pending = []
    return {"dependency": dependency, "accounts": accounts, "cards": controller.list_cards(),
            "loras": controller.list_loras(), "history": controller.colab_history_summary(limit=max(20, int(limit or 10))),
            "recent": handoffs.list_handoffs(limit)["items"],
            "pending_final_sessions": pending,
            "settings": {key: local.get(key) for key in ("gpus", "cache_dir", "wheelhouse", "drive_cache_relative", "offline")},
            "provider_checked": False}


def job_report(job_id, verify_outputs=False):
    state = controller.status(job_id)
    job = controller.directory(job_id)
    lease_path = job / "lease.json"
    lease = read_json(lease_path) if lease_path.is_file() else {}
    evidence = lease.get("release_evidence")
    acknowledged = lease.get("released") is True and evidence == "stop_ack"
    absent = lease.get("released") is True and evidence in {
        "no_active_server_sessions", "absent_from_named_server_sessions"}
    if acknowledged or absent:
        release_state = "confirmed_stopped" if acknowledged else "confirmed_absent"
    elif (evidence in {"request_not_issued", "allocation_rejected"} and lease.get("released") is True
          or not lease and not state.get("session")):
        release_state = "no_confirmed_allocation"
    else:
        release_state = "unconfirmed"
    download_receipts = state.get("segment_outputs", [])
    artifact_path = job / "artifact.json"
    if not download_receipts and artifact_path.is_file():
        artifact = read_json(artifact_path)
        download_receipts = artifact.get("segment_outputs") or ([artifact] if "video_path" in artifact else [])
    outputs = []
    for item in download_receipts:
        if not all(key in item for key in ("video_path", "sha256", "size_bytes")):
            continue
        path = Path(item["video_path"])
        owned = path.is_absolute() and not path.is_symlink() and path.resolve().parent == job.resolve()
        present = owned and path.is_file() and path.stat().st_size == item["size_bytes"]
        checked = None
        if verify_outputs is True:
            try:
                checked = bool(present and sha256(path) == item["sha256"])
            except OSError:
                checked = False
        outputs.append({**{key: item[key] for key in ("id", "video_path", "sha256", "size_bytes") if key in item},
                        "present_with_recorded_size": present, "fresh_sha256_matches": checked})
    return {"job_id": job_id, "phase": state["phase"], "outcome": state.get("outcome"),
            "release": {"state": release_state, "verified": acknowledged or absent, "evidence": evidence,
                        "session": lease.get("session"), "receipt_path": str(lease_path) if lease else None},
            "outputs": outputs, "status_path": state["status_path"], "events_path": state["events_path"],
            "log_path": state["log_path"]}
