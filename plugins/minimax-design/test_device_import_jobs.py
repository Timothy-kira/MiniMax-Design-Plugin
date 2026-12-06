import subprocess
import sys
import time
from pathlib import Path

import pytest

import controller
import device_import
import device_import_jobs as jobs


@pytest.fixture(autouse=True)
def temporary_import_home(monkeypatch, tmp_path):
    monkeypatch.setenv("MINIMAX_DESIGN_IMPORT_HOME", str(tmp_path / "jobs"))


def _write(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def _wait(job_id, phases, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = jobs.device_import_status(job_id)
        if status["phase"] in phases:
            return status
        time.sleep(0.05)
    pytest.fail(f"Import {job_id} did not reach {phases}: {status}")


def test_background_cancel_and_resume_retains_manifest_receipts_and_filters(tmp_path, monkeypatch):
    source, target = tmp_path / "card", tmp_path / "originals"
    early = _write(source / "a.mov", b"real file one")
    late = _write(source / "b.mov", b"real file two")
    launch_args = []
    monkeypatch.setattr(controller, "background", lambda *args, arguments, **kwargs: launch_args.append(arguments))
    response = jobs.start_device_import(str(source), str(target), pipeline=False)
    job_id = response["job_id"]
    assert response["phase"] == "queued"
    job = Path(response["status_directory"])

    real_record = jobs._record

    def cancel_after_checkpoint(job, items, identities):
        real_record(job, items, identities)
        if items[0]["source"] == str(early):
            jobs.cancel_device_import(job_id)
            time.sleep(0.3)

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "_record", cancel_after_checkpoint)
        jobs._worker(job, *launch_args[-1])
    cancelled = jobs.device_import_status(job_id)
    assert cancelled["phase"] == "cancelled", cancelled
    assert (cancelled["copied"], cancelled["total"]) == (1, 2)
    assert (target / early.name).read_bytes() == early.read_bytes()
    assert not (target / late.name).exists()
    newly_added = _write(source / "c.mov", b"file added after inventory")
    partial = _write(target / f".ingest-{job_id}-ab12.part", b"incomplete")
    other_partial = _write(target / ".ingest-another-job.part", b"other job")
    progress_cursor = cancelled["next_cursor"]
    assert jobs.resume_device_import(job_id)["phase"] == "queued"
    with monkeypatch.context() as patch:
        def unexpected_scan(*args, **kwargs):
            pytest.fail("resume tried to rescan the source")
        patch.setattr(device_import, "selected_originals", unexpected_scan)
        jobs._worker(job, *launch_args[-1])
    done = jobs.device_import_status(job_id, since=progress_cursor)
    assert (done["phase"], done["copied"], done["total"], done["errors"]) == ("completed", 2, 2, 0), done
    assert all(event["cursor"] > progress_cursor for event in done["events"])
    assert (target / late.name).read_bytes() == late.read_bytes()
    assert not (target / newly_added.name).exists()
    assert not partial.exists() and other_partial.exists()
    assert jobs.remove_device_import_job(job_id) == {"job_id": job_id, "removed": True}
    assert (target / early.name).is_file() and (target / late.name).is_file() and not job.exists()


def test_detached_monitor_records_worker_exit_and_actual_resume(tmp_path, monkeypatch):
    source, target = tmp_path / "card", tmp_path / "originals"
    selected = _write(source / "a.mov", b"synthetic local media")
    _write(source / "b.mov", b"outside allowlist")
    launch = controller.background
    # Run the real monitor and worker entry points while stubbing OS notifications for this test.
    short = _write(tmp_path / "worker_stub.py", (
        "import os, sys\n"
        f"sys.path.insert(0, {str(Path(jobs.__file__).parent)!r})\n"
        "import controller, device_import_jobs\n"
        "if sys.argv[1] == 'run' and os.environ.get('TEST_IMPORT_WORKER_EXIT') == '1':\n"
        "    os._exit(37)\n"
        "background = controller.background\n"
        "def reroute(*args, script, **kwargs):\n"
        "    return background(*args, script=__file__, **kwargs)\n"
        "controller.background = reroute\n"
        "controller.notify = lambda job, outcome: None\n"
        "device_import_jobs.main()\n"
    ).encode("utf-8"))

    def stubbed(*args, script, **kwargs):
        return launch(*args, script=short, **kwargs)

    monkeypatch.setattr(controller, "background", stubbed)
    monkeypatch.setenv("TEST_IMPORT_WORKER_EXIT", "1")
    started = jobs.start_device_import(str(source), str(target), allowed_paths=[str(selected)])
    job_id = started["job_id"]
    interrupted = _wait(job_id, {"interrupted", "failed"})
    assert interrupted["phase"] == "interrupted", interrupted
    assert "37" in interrupted["error"]
    assert sum(event["event"] == "worker_start_retried" for event in interrupted["events"]) == 1
    assert sum(event["event"] == "worker_started" for event in interrupted["events"]) == 2
    assert not target.exists()

    monkeypatch.delenv("TEST_IMPORT_WORKER_EXIT")
    deadline = time.monotonic() + 5
    while True:
        try:
            jobs.resume_device_import(job_id)
            break
        except ValueError as error:
            if "finishing" not in str(error) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)
    done = _wait(job_id, {"completed", "failed", "interrupted"})
    assert (done["phase"], done["copied"], done["total"]) == ("completed", 1, 1), done
    destination = target / selected.name
    assert destination.read_bytes() == selected.read_bytes()
    assert not (target / "b.mov").exists()
    reply = subprocess.run(
        [sys.executable, "-B", str(Path(jobs.__file__)), "status", job_id, "--since", str(done["next_cursor"])],
        capture_output=True, text=True, check=True, timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    assert '"phase": "completed"' in reply.stdout
