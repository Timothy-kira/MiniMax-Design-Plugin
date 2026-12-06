"""Detached, resumable jobs for importing a fixed local device inventory."""

import argparse
from contextlib import ExitStack, closing, contextmanager
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import threading
import time
import traceback
import uuid

import controller
import device_import
from job_log import LogCursor


JOB_ID = re.compile(r"ingest-[0-9a-f]{24}")
ACTIVE = {"queued", "scanning", "running"}
STARTUP_GRACE = 30
STALL_SECONDS = 120
ERROR_LOG = re.compile(r"Traceback|ImportError|PermissionError|WinError", re.IGNORECASE)


def _job(job_id):
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid device import job ID")
    job = device_import.import_root() / "jobs" / job_id
    if not job.is_dir() or device_import._linked(job.lstat()):
        raise ValueError("Unknown device import job")
    return job


@contextmanager
def _db(job):
    with closing(sqlite3.connect(job / "state.sqlite", timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous = FULL")
        with db:
            yield db


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _create_state(job):
    with _db(job) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript("""
            CREATE TABLE state (
                token TEXT NOT NULL, phase TEXT NOT NULL, updated_at REAL NOT NULL, error TEXT
            );
            CREATE TABLE receipts (
                source TEXT PRIMARY KEY, status TEXT NOT NULL, bytes INTEGER NOT NULL,
                item TEXT NOT NULL, destination_identity TEXT
            );
            CREATE TABLE events (
                cursor INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, name TEXT NOT NULL, details TEXT NOT NULL
            );
        """)
        db.execute("INSERT INTO state VALUES ('', 'created', ?, NULL)", (time.time(),))


def _event(db, name, **details):
    db.execute("INSERT INTO events (at, name, details) VALUES (?, ?, ?)", (time.time(), name, _encode(details)))


def _state(db):
    return dict(db.execute("SELECT * FROM state").fetchone())


def _phase(db, phase, *, error=None, **details):
    db.execute("UPDATE state SET phase = ?, updated_at = ?, error = ?", (phase, time.time(), error))
    _event(db, phase, **({"error": error} if error is not None else {}), **details)


def _locked(path):
    try:
        with controller.exclusive_file_lock(path, "Active device import"):
            return False
    except ValueError:
        return True


def _phase_now(job, state):
    phase = state["phase"]
    if phase not in ACTIVE:
        return phase
    if (phase == "queued" and time.time() - state["updated_at"] < STARTUP_GRACE
            or _locked(job / "watch.lock") or _locked(job / "worker.lock")):
        return phase
    return "interrupted"


def _control(job):
    return controller.exclusive_file_lock(job.parent / ".control.lock", "Another device import control request is active")


def _launch(job):
    token = uuid.uuid4().hex
    (job / "cancel.request").unlink(missing_ok=True)
    (job / "heartbeat").unlink(missing_ok=True)
    with _db(job) as db:
        db.execute("UPDATE state SET token = ?", (token,))
        _phase(db, "queued")
    try:
        controller.background("watch", job, "monitor.log", script=Path(__file__).resolve(), arguments=(token,))
    except OSError as error:
        with _db(job) as db:
            _phase(db, "failed", error=str(error))
        raise


def start_device_import(source, destination, device=None, *, dates=None, allowed_paths=None, pipeline=True):
    incoming, project, edits = device_import.import_paths(source, destination, device)
    device_import._date_selection(dates)
    device_import._validate_allowed_paths(allowed_paths)
    if not isinstance(pipeline, bool):
        raise ValueError("pipeline must be a boolean")
    job = device_import.import_root() / "jobs" / f"ingest-{uuid.uuid4().hex[:24]}"
    job.mkdir(parents=True)
    controller.save(job / "request.json", {
        "source": str(incoming), "destination": str(Path(destination).expanduser().resolve()),
        "project": str(project), "edits": str(edits) if edits is not None else None, "device": device,
        "dates": dates, "allowed_paths": [str(path) for path in allowed_paths] if allowed_paths is not None else None,
        "pipeline": pipeline,
    })
    _create_state(job)
    with _control(job):
        _launch(job)
    return device_import_status(job.name)


def device_import_status(job_id, since=0):
    if type(since) is not int or since < 0:
        raise ValueError("since must be a nonnegative event cursor")
    job = _job(job_id)
    with _db(job) as db:
        db.execute("BEGIN")
        state = _state(db)
        events = [
            {"cursor": row["cursor"], "at": row["at"], "event": row["name"], **json.loads(row["details"])}
            for row in db.execute("SELECT * FROM events WHERE cursor > ? ORDER BY cursor LIMIT 100", (since,))
        ]
        last = db.execute("SELECT COALESCE(MAX(cursor), 0) FROM events").fetchone()[0]
        counts = {
            row["status"]: (row["count"], row["bytes"])
            for row in db.execute("SELECT status, COUNT(*) AS count, SUM(bytes) AS bytes FROM receipts GROUP BY status")
        }
        scan = db.execute("SELECT details FROM events WHERE name = 'inventory' ORDER BY cursor DESC LIMIT 1").fetchone()
        total = json.loads(scan["details"]) if scan is not None else {}
    phase = _phase_now(job, state)
    if phase == "interrupted" and state["phase"] in ACTIVE:
        with _db(job) as db:
            state = _state(db)
        phase = _phase_now(job, state)
    copied, copied_bytes = counts.get("copied", (0, 0))
    duplicates, duplicate_bytes = counts.get("duplicate", (0, 0))
    errors = counts.get("error", (0, 0))[0]
    cursor = events[-1]["cursor"] if events else since
    error = state["error"]
    if phase == "interrupted" and error is None:
        error = "The import monitor and worker are no longer active. Resume this job to continue."
    return {
        "job_id": job_id, "phase": phase, "error": error, "updated_at": state["updated_at"],
        "cancel_requested": (job / "cancel.request").exists() and phase in ACTIVE,
        "total": total.get("total"), "total_bytes": total.get("total_bytes"),
        "copied": copied, "duplicates": duplicates, "errors": errors,
        "bytes_copied": copied_bytes, "bytes_not_written": duplicate_bytes,
        "events": events, "next_cursor": cursor, "more_events": cursor < last,
        "status_directory": str(job),
    }


def cancel_device_import(job_id):
    job = _job(job_id)
    with _control(job), _db(job) as db:
        phase = _phase_now(job, _state(db))
        if phase in ACTIVE and not (job / "cancel.request").exists():
            controller.save(job / "cancel.request", {"requested_at": time.time()})
            _event(db, "cancel_requested")
    return device_import_status(job_id)


def resume_device_import(job_id):
    job = _job(job_id)
    with _control(job):
        with _db(job) as db:
            phase = _phase_now(job, _state(db))
        if phase not in {"cancelled", "failed", "interrupted"}:
            raise ValueError("Only a cancelled, failed, or interrupted import can resume")
        if _locked(job / "watch.lock") or _locked(job / "worker.lock"):
            raise ValueError("The previous import is finishing; retry shortly")
        _launch(job)
    return device_import_status(job_id)


def _files(manifest):
    return [(Path(row[0]), tuple(row[1]), row[2], row[3]) for row in manifest]


def _cleanup_parts(job, project, edits, originals):
    if not project.is_dir() or project.resolve() != project or device_import._linked(project.lstat()):
        return
    directories = {project / original[2] for original in originals} if edits is not None else {project}
    for directory in directories:
        if not directory.is_dir() or device_import._linked(directory.lstat()):
            continue
        for part in directory.glob(f".ingest-{job.name}-*.part"):
            info = part.lstat()
            if not device_import._linked(info) and part.is_file():
                part.unlink(missing_ok=True)


def remove_device_import_job(job_id):
    job = _job(job_id)
    with _control(job):
        with _db(job) as db:
            if _phase_now(job, _state(db)) in ACTIVE or _locked(job / "watch.lock") or _locked(job / "worker.lock"):
                raise ValueError("Wait for the import to finish before removing its receipt")
        request = controller.read_json(job / "request.json")
        manifest = job / "inventory.json"
        if manifest.exists():
            _cleanup_parts(job, Path(request["project"]), request["edits"], _files(controller.read_json(manifest)))
        shutil.rmtree(job)
    return {"job_id": job_id, "removed": True}


@contextmanager
def _wait_import_lock(cancelled):
    with ExitStack() as locks:
        while True:
            device_import._check_cancel(cancelled)
            try:
                locks.enter_context(device_import.import_lock())
            except ValueError:
                time.sleep(0.5)
            else:
                break
        yield


def _pending(db, originals, project):
    receipts = {
        row["source"]: (json.loads(row["item"]), json.loads(row["destination_identity"]))
        for row in db.execute("SELECT * FROM receipts WHERE status != 'error' AND destination_identity IS NOT NULL")
    }
    pending = []
    for original in originals:
        source = str(original[0])
        if source in receipts:
            item, identity = receipts[source]
            target = Path(item["destination"])
            try:
                info = target.lstat()
                if (target.is_relative_to(project) and target.resolve() == target
                        and not device_import._linked(info) and device_import._identity(info) == tuple(identity)):
                    continue
            except OSError:
                pass
            db.execute("DELETE FROM receipts WHERE source = ?", (source,))
        pending.append(original)
    return pending


def _record(job, items, identities):
    with _db(job) as db:
        db.executemany(
            "INSERT OR REPLACE INTO receipts (source, status, bytes, item, destination_identity) VALUES (?, ?, ?, ?, ?)",
            [(item["source"], item["status"], item["bytes"], _encode(item), _encode(identity) if identity is not None else None)
             for item, identity in zip(items, identities)],
        )
        _event(db, "progress", items=items)
        db.execute("UPDATE state SET updated_at = ?", (time.time(),))


def _worker(job, token):
    with controller.exclusive_file_lock(job / "worker.lock", "This device import worker is already running"):
        with _db(job) as db:
            if _state(db)["token"] != token:
                return
        request = controller.read_json(job / "request.json")
        heartbeat = job / "heartbeat"
        cancel_path = job / "cancel.request"
        next_check = next_beat = 0.0
        stop = False
        signal_lock = threading.Lock()

        def cancelled():
            nonlocal next_check, next_beat, stop
            with signal_lock:
                now = time.monotonic()
                if now >= next_check:
                    stop = cancel_path.exists()
                    next_check = now + 0.25
                if now >= next_beat:
                    heartbeat.touch()
                    next_beat = now + 2
                return stop

        try:
            with _wait_import_lock(cancelled):
                incoming, project, edits = device_import.import_paths(request["source"], request["destination"], request["device"])
                if str(project) != request["project"] or (str(edits) if edits is not None else None) != request["edits"]:
                    raise OSError("Import destination changed after planning")
                manifest = job / "inventory.json"
                if manifest.exists():
                    originals = _files(controller.read_json(manifest))
                else:
                    with _db(job) as db:
                        _phase(db, "scanning")
                    originals = device_import.selected_originals(incoming, request["dates"], request["allowed_paths"], cancelled)
                    controller.save(manifest, [[str(path), *fields] for path, *fields in originals])
                with _db(job) as db:
                    if not db.execute("SELECT 1 FROM events WHERE name = 'inventory'").fetchone():
                        _event(db, "inventory", total=len(originals), total_bytes=sum(row[1][2] for row in originals))
                    pending = _pending(db, originals, project)
                    _phase(db, "running", remaining=len(pending))
                _cleanup_parts(job, project, edits, originals)
                device_import.transfer_originals(
                    incoming, project, edits, pending, dated=request["dates"] is not None, pipeline=request["pipeline"],
                    on_batch=lambda items, identities: _record(job, items, identities), cancelled=cancelled,
                    temporary_prefix=f".ingest-{job.name}-",
                )
                device_import._check_cancel(cancelled)
            with _db(job) as db:
                errors = db.execute("SELECT COUNT(*) FROM receipts WHERE status = 'error'").fetchone()[0]
                _phase(db, "failed" if errors else "completed",
                       error=f"{errors} originals could not be imported. See the progress events." if errors else None)
        except device_import.ImportCancelled:
            with _db(job) as db:
                _phase(db, "cancelled")
        except Exception as error:
            with _db(job) as db:
                _phase(db, "failed", error=str(error))
            traceback.print_exc()


def _watch(job, token):
    notice = None
    with controller.exclusive_file_lock(job / "watch.lock", "This device import monitor is already running"):
        with _db(job) as db:
            if _state(db)["token"] != token or _state(db)["phase"] not in ACTIVE:
                return
        heartbeat = job / "heartbeat"
        retry = False
        reported_timeout = False
        reported_log_error = False
        with LogCursor(job / "worker.log") as log:
            while True:
                try:
                    process = controller.background(
                        "run", job, "worker.log", script=Path(__file__).resolve(), arguments=(token,))
                except OSError as error:
                    with _db(job) as db:
                        _phase(db, "failed", error=str(error))
                    notice = "failed"
                    break
                with _db(job) as db:
                    _event(db, "worker_started", pid=process.pid)
                started = time.time()
                while True:
                    code = process.poll()
                    if ERROR_LOG.search(log.read()) and not reported_log_error:
                        with _db(job) as db:
                            _event(db, "worker_log_error", path=str(job / "worker.log"))
                        reported_log_error = True
                    if code is not None:
                        break
                    try:
                        last = heartbeat.stat().st_mtime
                    except FileNotFoundError:
                        last = started
                    idle_seconds = time.time() - last
                    if idle_seconds >= STALL_SECONDS and not reported_timeout:
                        with _db(job) as db:
                            _event(db, "worker_timeout", idle_seconds=int(idle_seconds), pid=process.pid)
                        controller.notify(job, "device import stalled")
                        reported_timeout = True
                    time.sleep(1)
                with _db(job) as db:
                    phase = _state(db)["phase"]
                    if (code and phase == "queued" and not retry and not heartbeat.exists()
                            and not (job / "cancel.request").exists()):
                        # The detached process exited before its first checkpoint or any original I/O.
                        _event(db, "worker_start_retried", exit_code=code)
                        retry = True
                        continue
                    if phase in ACTIVE:
                        cancelled = (job / "cancel.request").exists()
                        phase = "cancelled" if cancelled else "interrupted"
                        error = None if cancelled else f"Device import worker exited ({code}); resume this job to continue"
                        _phase(db, phase, error=error)
                notice = phase
                break
    if notice is not None:
        controller.notify(job, f"device import {notice}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("watch", "run", "status", "cancel", "resume", "remove"))
    parser.add_argument("job_id")
    parser.add_argument("token", nargs="?")
    parser.add_argument("--since", type=int, default=0)
    parser.add_argument("--log-file", default="")
    args = parser.parse_args()
    if args.log_file:
        log = open(args.log_file, "a", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = sys.stderr = log
    if args.action == "watch":
        _watch(_job(args.job_id), args.token)
    elif args.action == "run":
        _worker(_job(args.job_id), args.token)
    else:
        handlers = {"status": lambda job_id: device_import_status(job_id, args.since), "cancel": cancel_device_import,
                    "resume": resume_device_import, "remove": remove_device_import_job}
        print(json.dumps(handlers[args.action](args.job_id), ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
