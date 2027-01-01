"""Tests for the call log, its read-only summary and the CLI / MCP wiring."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = PLUGIN_DIR / "skills" / "edit-from-source" / "scripts"
for _extra in (PLUGIN_DIR, SCRIPTS_DIR):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import call_log  # noqa: E402
import call_log_summary  # noqa: E402


@pytest.fixture()
def log_dir(tmp_path, monkeypatch):
    directory = tmp_path / "logs"
    monkeypatch.setenv(call_log.ENV_DIR, str(directory))
    monkeypatch.delenv(call_log.ENV_DISABLE, raising=False)
    monkeypatch.delenv(call_log.ENV_PARENT, raising=False)
    call_log._pruned = False
    return directory


def read_all(directory):
    entries = []
    for path in sorted(Path(directory).glob("calls-*.jsonl*")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
    return entries


def test_record_writes_one_line_with_the_expected_fields(log_dir):
    call_log.record(source="mcp", server="minimax-design-compute", tool="probe_edit_media",
                    args={"source": "C:/tmp/a.mp4"}, status="ok", ts_start=100.0, ts_end=101.5)
    entries = read_all(log_dir)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["source"] == "mcp"
    assert entry["server"] == "minimax-design-compute"
    assert entry["tool"] == "probe_edit_media"
    assert entry["status"] == "ok"
    assert entry["duration_ms"] == 1500
    assert entry["pid"] == os.getpid()
    assert "via" not in entry


def test_logging_can_be_disabled(log_dir, monkeypatch):
    monkeypatch.setenv(call_log.ENV_DISABLE, "0")
    call_log.record(source="mcp", server="s", tool="t", status="ok", ts_start=1.0, ts_end=2.0)
    assert read_all(log_dir) == []


def test_digest_redacts_sensitive_keys_and_shortens_paths():
    view = call_log.digest({
        "api_key": "abc",
        "source": "C:\\Users\\Akira\\secret\\clip.mp4",
        "frames": [1, 2, 3],
    })
    assert view["api_key"] == "[redacted]"
    assert view["source"].endswith("secret\\clip.mp4")
    assert "Akira" not in view["source"]
    assert view["frames"] == [1, 2, 3]


def test_timed_entry_records_ok_fail_and_skipped(log_dir):
    with call_log.timed(source="mcp", server="s", tool="ok"):
        pass
    failed = call_log.timed(source="mcp", server="s", tool="fail")
    failed.fail(ValueError("boom"))
    failed.close()
    skipped = call_log.timed(source="mcp", server="s", tool="skip")
    skipped.skipped("no ffprobe")
    skipped.close()
    entries = read_all(log_dir)
    assert {entry["tool"]: entry["status"] for entry in entries} == {
        "ok": "ok", "fail": "error", "skip": "skipped",
    }
    assert any(entry["error"] == "boom" for entry in entries)


def test_child_of_mcp_tool_follows_the_parent_environment(monkeypatch):
    monkeypatch.delenv(call_log.ENV_PARENT, raising=False)
    assert call_log.child_of_mcp_tool() is False
    monkeypatch.setenv(call_log.ENV_PARENT, "1")
    assert call_log.child_of_mcp_tool() is True


def test_iter_records_skips_malformed_lines_and_honours_days(log_dir):
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "calls-20260101.jsonl").write_text(
        '{"ts_end": 1, "tool": "old"}\nnot json\n{"ts_end": 9999999999, "tool": "new"}\n',
        encoding="utf-8")
    assert [entry["tool"] for entry in call_log.iter_records()] == ["old", "new"]
    assert [entry["tool"] for entry in call_log.iter_records(days=1)] == ["new"]


def test_rotation_renames_an_oversized_log(log_dir, monkeypatch):
    monkeypatch.setattr(call_log, "MAX_BYTES", 10)
    call_log.record(source="mcp", server="s", tool="t", status="ok", ts_start=1.0, ts_end=2.0)
    call_log.record(source="mcp", server="s", tool="t", status="ok", ts_start=2.0, ts_end=3.0)
    assert len(list(Path(log_dir).glob("calls-*.jsonl*"))) == 2


def test_prune_drops_logs_older_than_the_retention_window(log_dir):
    log_dir.mkdir(parents=True, exist_ok=True)
    stale_file = log_dir / "calls-20000101.jsonl"
    stale_file.write_text('{"ts_end": 0}\n', encoding="utf-8")
    stale = time.time() - (call_log.KEEP_DAYS + 1) * 86400
    os.utime(stale_file, (stale, stale))
    now = time.time()
    call_log.record(source="mcp", server="s", tool="t", status="ok", ts_start=now - 1, ts_end=now)
    assert not stale_file.exists()


def test_summary_aggregates_counts_durations_and_errors():
    report = call_log_summary.summarize([
        {"source": "mcp", "server": "s", "tool": "t", "status": "ok", "duration_ms": 10, "ts_end": 1},
        {"source": "mcp", "server": "s", "tool": "t", "status": "error", "duration_ms": 30,
         "ts_end": 2, "error": "boom"},
        {"source": "skill_script", "server": "s", "tool": "u", "status": "skipped",
         "duration_ms": 20, "ts_end": 3},
    ], top=5)
    assert report["records"] == 3
    assert report["by_source"] == {"mcp": 2, "skill_script": 1}
    assert report["by_tool"]["s/t"]["calls"] == 2
    assert report["by_tool"]["s/t"]["errors"] == 1
    assert report["by_tool"]["s/u"]["skipped"] == 1
    assert report["error_count"] == 1
    assert report["errors"][0]["error"] == "boom"
    assert report["duration_ms"]["max"] == 30
    assert report["slowest"][0]["duration_ms"] == 30


def test_run_logged_records_a_direct_cli_run(log_dir, monkeypatch):
    import call_log_cli

    monkeypatch.setattr(sys, "argv", ["fast_media.py", "metadata", "C:/x/y.mp4"])
    assert call_log_cli.run_logged("fast_media.py", lambda: 0) == 0
    entries = read_all(log_dir)
    assert len(entries) == 1
    assert entries[0]["source"] == "skill_script"
    assert entries[0]["server"] == "cli"
    assert entries[0]["tool"] == "fast_media.py:metadata"
    assert entries[0]["via"] == "direct"
    assert entries[0]["status"] == "ok"


def test_run_logged_skips_when_started_by_an_mcp_tool(log_dir, monkeypatch):
    import call_log_cli

    monkeypatch.setenv(call_log.ENV_PARENT, "1")
    assert call_log_cli.run_logged("fast_media.py", lambda: 0) == 0
    assert read_all(log_dir) == []


def test_run_logged_records_a_non_zero_exit(log_dir, monkeypatch):
    import call_log_cli

    monkeypatch.setattr(sys, "argv", ["inspect_audio.py", "C:/x/y.wav"])

    def boom():
        raise SystemExit(2)

    with pytest.raises(SystemExit):
        call_log_cli.run_logged("inspect_audio.py", boom, subcommand=False)
    entries = read_all(log_dir)
    assert entries[0]["tool"] == "inspect_audio.py"
    assert entries[0]["status"] == "error"


def test_compute_dispatch_logs_tool_calls(log_dir):
    import server

    result = server.dispatch({"method": "tools/call",
                              "params": {"name": "definitely_not_a_tool", "arguments": {"a": 1}}})
    assert result.get("isError") is True
    entries = read_all(log_dir)
    assert len(entries) == 1
    assert entries[0]["source"] == "mcp"
    assert entries[0]["server"] == "minimax-design-compute"
    assert entries[0]["tool"] == "definitely_not_a_tool"
    assert entries[0]["status"] == "error"


def test_studio_dispatch_logs_tool_calls(log_dir):
    import studio_server

    result = studio_server.dispatch({"method": "tools/call",
                                     "params": {"name": "definitely_not_a_tool", "arguments": {}}})
    assert result.get("isError") is True
    entries = read_all(log_dir)
    assert len(entries) == 1
    assert entries[0]["server"] == "minimax-design"
    assert entries[0]["status"] == "error"


def test_non_tool_calls_are_not_logged(log_dir):
    import server

    server.dispatch({"method": "tools/list", "params": {}})
    assert read_all(log_dir) == []


def _stub_media_input(monkeypatch):
    stub = types.ModuleType("media_input")
    stub.subprocess_priority_kwargs = lambda mode: {}
    stub.wrap_polite_command = lambda command, mode: command
    monkeypatch.setitem(sys.modules, "media_input", stub)


def test_run_media_tool_logs_and_marks_the_child(log_dir, monkeypatch):
    import media_tools

    _stub_media_input(monkeypatch)
    monkeypatch.setattr(media_tools, "python_for", lambda script, action=None: "python")
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(command, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(media_tools, "subprocess",
                        types.SimpleNamespace(DEVNULL=subprocess.DEVNULL, run=fake_run))
    assert media_tools.run_media_tool("fast_media.py", ["metadata", "C:/tmp/a.mp4"]) == {"ok": True}
    assert seen["env"][call_log.ENV_PARENT] == "1"
    entries = read_all(log_dir)
    assert len(entries) == 1
    assert entries[0]["source"] == "skill_script"
    assert entries[0]["via"] == "mcp_tool"
    assert entries[0]["tool"] == "fast_media.py"
    assert entries[0]["status"] == "ok"


def test_run_logged_records_a_question_exit_code_as_skipped(log_dir, monkeypatch):
    import call_log_cli

    monkeypatch.setattr(sys, "argv", ["overlay_engine.py", "--source", "x"])
    assert call_log_cli.run_logged("overlay_engine.py", lambda: 3, subcommand=False,
                                   question_exit_codes=(3,)) == 3
    entries = read_all(log_dir)
    assert len(entries) == 1
    assert entries[0]["status"] == "skipped"
    assert "needs dependency" in entries[0]["error"]


def test_run_media_tool_records_a_failing_child(log_dir, monkeypatch):
    import media_tools

    _stub_media_input(monkeypatch)
    monkeypatch.setattr(media_tools, "python_for", lambda script, action=None: "python")

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")

    monkeypatch.setattr(media_tools, "subprocess",
                        types.SimpleNamespace(DEVNULL=subprocess.DEVNULL, run=fake_run))
    with pytest.raises(ValueError):
        media_tools.run_media_tool("fast_media.py", ["metadata", "C:/tmp/a.mp4"])
    entries = read_all(log_dir)
    assert len(entries) == 1
    assert entries[0]["status"] == "error"
    assert "boom" in entries[0]["error"]
