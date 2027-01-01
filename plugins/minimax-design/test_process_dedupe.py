"""Verify read-only duplicate MCP server detection, grouping, warning text, and graceful degradation."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

import process_dedupe


MODULE = Path(__file__).resolve().parent / "process_dedupe.py"


def _sample_processes():
    return {
        "ok": True,
        "source": "test",
        "error": None,
        "processes": [
            {
                "pid": 100,
                "ppid": 10,
                "name": "python.exe",
                "command_line": "python.exe -X utf8 C:\\plugins\\minimax-design\\studio_server.py --stdio",
                "started_at": "2026-12-31T10:00:00+09:00",
            },
            {
                "pid": 101,
                "ppid": 11,
                "name": "python.exe",
                "command_line": 'python.exe -X utf8 "C:\\plugins\\minimax-design\\studio_server.py"',
                "started_at": None,
            },
            {
                "pid": 200,
                "ppid": 10,
                "name": "python.exe",
                "command_line": "python.exe C:\\plugins\\minimax-design\\server.py",
                "started_at": "2026-12-31T10:05:00+09:00",
            },
            {
                "pid": 300,
                "ppid": 10,
                "name": "python.exe",
                "command_line": "python.exe C:\\tools\\my_server.py --watch",
                "started_at": "2026-12-31T10:06:00+09:00",
            },
            {
                "pid": 400,
                "ppid": 10,
                "name": "python.exe",
                "command_line": "python.exe C:\\plugins\\minimax-design\\doubao_design_server.py",
                "started_at": "2026-12-31T10:07:00+09:00",
            },
            {
                "pid": 10,
                "ppid": 1,
                "name": "MiniMax.exe",
                "command_line": "MiniMax.exe --host",
                "started_at": None,
            },
            {
                "pid": 11,
                "ppid": 1,
                "name": "Doubao.exe",
                "command_line": "Doubao.exe",
                "started_at": None,
            },
        ],
    }


def test_groups_and_duplicate_detection(monkeypatch):
    monkeypatch.setattr(process_dedupe, "enumerate_processes", _sample_processes)
    result = process_dedupe.detect_duplicate_servers()
    assert result["available"] is True
    assert result["scanned"] == 7
    assert result["scripts_seen"] == {
        "doubao_design_server.py": 1,
        "server.py": 1,
        "studio_server.py": 2,
    }
    assert result["duplicates_detected"] is True
    assert len(result["findings"]) == 1
    finding = result["findings"][0]
    assert finding["server"] == "studio_server.py"
    assert finding["count"] == 2
    assert finding["pids"] == [100, 101]
    first, second = finding["instances"]
    assert first["pid"] == 100
    assert first["ppid"] == 10
    assert first["parent_name"] == "MiniMax.exe"
    assert first["started_at"] == "2026-12-31T10:00:00+09:00"
    assert "studio_server.py" in first["command_summary"]
    assert second["parent_name"] == "Doubao.exe"
    assert second["started_at"] is None
    assert "my_server.py" not in json.dumps(result)
    assert result["groups"]["server.py"][0]["pid"] == 200
    json.dumps(result)


def test_accepts_explicit_process_list():
    result = process_dedupe.detect_duplicate_servers(_sample_processes()["processes"])
    assert result["duplicates_detected"] is True
    assert result["findings"][0]["pids"] == [100, 101]


def test_single_instances_are_not_duplicates(monkeypatch):
    processes = [
        item
        for item in _sample_processes()["processes"]
        if item["pid"] not in {101, 400}
    ]
    monkeypatch.setattr(
        process_dedupe,
        "enumerate_processes",
        lambda: {"ok": True, "source": "test", "error": None, "processes": processes},
    )
    result = process_dedupe.detect_duplicate_servers()
    assert result["available"] is True
    assert result["findings"] == []
    assert result["duplicates_detected"] is False
    assert result["scripts_seen"] == {"server.py": 1, "studio_server.py": 1}
    text = process_dedupe.format_warning(result)
    assert "未检测到重复启动" in text
    assert "不会自动结束进程" in text


def test_format_warning_contains_required_text(monkeypatch):
    monkeypatch.setattr(process_dedupe, "enumerate_processes", _sample_processes)
    result = process_dedupe.detect_duplicate_servers()
    warning = process_dedupe.format_warning(result)
    assert "检测到重复启动，请手动确认，插件不会自动结束进程" in warning
    assert "不会自动结束进程" in warning
    assert "studio_server.py" in warning
    assert "PID 100" in warning
    assert "MiniMax.exe (PID 10)" in warning
    assert "Doubao.exe (PID 11)" in warning
    assert "2026-12-31T10:00:00+09:00" in warning
    assert "未知" in warning
    assert "python.exe -X utf8" in warning
    from_list = process_dedupe.format_warning(result["findings"])
    assert "检测到重复启动，请手动确认，插件不会自动结束进程" in from_list
    assert "PID 101" in from_list


def test_enumeration_failure_degrades_gracefully(monkeypatch):
    monkeypatch.setattr(
        process_dedupe,
        "enumerate_processes",
        lambda: {
            "ok": False,
            "source": None,
            "error": "powershell failed: boom",
            "processes": [],
        },
    )
    result = process_dedupe.detect_duplicate_servers()
    assert result["available"] is False
    assert result["findings"] == []
    assert result["duplicates_detected"] is False
    assert result["groups"] == {}
    assert "boom" in result["reason"]
    warning = process_dedupe.format_warning(result)
    assert "检测到重复启动，请手动确认，插件不会自动结束进程" in warning
    assert "boom" in warning
    json.dumps(result)


@pytest.mark.parametrize("error", [OSError("no powershell"), subprocess.TimeoutExpired("ps", 1)])
def test_enumerate_processes_never_raises_when_subprocess_fails(monkeypatch, error):
    monkeypatch.setattr(process_dedupe, "_current_platform", lambda: "windows")

    def broken_run(*args, **kwargs):
        raise error

    monkeypatch.setattr(process_dedupe.subprocess, "run", broken_run)
    result = process_dedupe.enumerate_processes()
    assert result["ok"] is False
    assert result["processes"] == []
    assert result["error"]
    assert "powershell" in result["error"]
    assert "wmic" in result["error"]


def test_enumerate_processes_parse_windows_json(monkeypatch):
    monkeypatch.setattr(process_dedupe, "_current_platform", lambda: "windows")
    payload = json.dumps(
        [
            {
                "ProcessId": 100,
                "ParentProcessId": 10,
                "Name": "python.exe",
                "CommandLine": 'python.exe -X utf8 C:\\plugins\\minimax-design\\studio_server.py --stdio',
                "CreationDate": "/Date(1767139200000)/",
            },
            {
                "ProcessId": 101,
                "ParentProcessId": 11,
                "Name": "python.exe",
                "CommandLine": "python.exe C:\\plugins\\minimax-design\\studio_server.py",
                "CreationDate": None,
            },
            {
                "ProcessId": 10,
                "ParentProcessId": 1,
                "Name": "MiniMax.exe",
                "CommandLine": "MiniMax.exe",
                "CreationDate": None,
            },
            {
                "ProcessId": 11,
                "ParentProcessId": 1,
                "Name": "Doubao.exe",
                "CommandLine": "Doubao.exe",
                "CreationDate": None,
            },
        ]
    ).encode("utf-8-sig")

    def fake_run(cmd, **kwargs):
        assert cmd[0] == "powershell.exe"
        assert "Get-CimInstance Win32_Process" in cmd[-1]
        assert kwargs["timeout"] == 30
        return SimpleNamespace(returncode=0, stdout=payload, stderr=b"")

    monkeypatch.setattr(process_dedupe.subprocess, "run", fake_run)
    result = process_dedupe.enumerate_processes()
    assert result["ok"] is True
    assert "Get-CimInstance" in result["source"]
    assert [item["pid"] for item in result["processes"]] == [100, 101, 10, 11]
    first = result["processes"][0]
    assert first["started_at"] is not None
    assert first["started_at"].startswith("2025-12-31T")
    assert result["processes"][1]["started_at"] is None
    detection = process_dedupe.detect_duplicate_servers(result)
    assert detection["duplicates_detected"] is True
    assert detection["findings"][0]["instances"][0]["parent_name"] == "MiniMax.exe"


def test_enumerate_processes_falls_back_to_wmic(monkeypatch):
    monkeypatch.setattr(process_dedupe, "_current_platform", lambda: "windows")
    csv_payload = (
        "Node,CommandLine,CreationDate,Name,ParentProcessId,ProcessId\r\n"
        'HOST,"python.exe C:\\plugins\\minimax-design\\studio_server.py",'
        "20261231000000.000000+540,python.exe,10,100\r\n"
        'HOST,"python.exe C:\\plugins\\minimax-design\\studio_server.py",,python.exe,10,101\r\n'
    ).encode("utf-8")

    def fake_run(cmd, **kwargs):
        if cmd[0] == "powershell.exe":
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"powershell blocked")
        assert cmd[0] == "wmic"
        return SimpleNamespace(returncode=0, stdout=csv_payload, stderr=b"")

    monkeypatch.setattr(process_dedupe.subprocess, "run", fake_run)
    result = process_dedupe.enumerate_processes()
    assert result["ok"] is True
    assert result["source"] == "wmic:Win32_Process"
    assert [item["pid"] for item in result["processes"]] == [100, 101]
    assert result["processes"][0]["name"] == "python.exe"
    assert result["processes"][0]["ppid"] == 10
    assert result["processes"][0]["started_at"] == "20261231000000.000000+540"
    detection = process_dedupe.detect_duplicate_servers(result)
    assert detection["findings"][0]["pids"] == [100, 101]


def test_enumerate_processes_posix_ps_parsing(monkeypatch):
    monkeypatch.setattr(process_dedupe, "_current_platform", lambda: "posix")
    stdout = (
        " 100  10 Mon Jan  5 10:00:00 2026 python -X utf8 /opt/plugins/minimax-design/studio_server.py --stdio\n"
        " 101  11 Mon Jan  5 10:01:00 2026 python -X utf8 /opt/plugins/minimax-design/studio_server.py\n"
    ).encode("utf-8")

    def fake_run(cmd, **kwargs):
        assert cmd[0] == "ps"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(process_dedupe.subprocess, "run", fake_run)
    result = process_dedupe.enumerate_processes()
    assert result["ok"] is True
    assert [item["pid"] for item in result["processes"]] == [100, 101]
    detection = process_dedupe.detect_duplicate_servers(result)
    assert detection["duplicates_detected"] is True
    assert detection["findings"][0]["count"] == 2


@pytest.mark.parametrize(
    "command_line,expected",
    [
        ("python.exe -X utf8 C:\\plugins\\minimax-design\\studio_server.py --stdio", "studio_server.py"),
        ('python.exe "C:\\plugins\\minimax-design\\studio_server.py"', "studio_server.py"),
        ("python.exe C:\\plugins\\minimax-design\\server.py", "server.py"),
        ("python.exe C:\\plugins\\minimax-design\\doubao_design_server.py --x", "doubao_design_server.py"),
        ("python.exe C:\\tools\\my_server.py --watch", None),
        ("python.exe -m http.server", None),
        ("/usr/bin/python3 /opt/plugins/minimax-design/server.py", "server.py"),
        ("", None),
    ],
)
def test_script_name_matching_boundaries(command_line, expected):
    assert process_dedupe.server_script_name(command_line) == expected


def test_module_never_kills_or_writes_files():
    source = MODULE.read_text(encoding="utf-8")
    for token in (
        "os.kill",
        "taskkill",
        "Stop-Process",
        "TerminateProcess",
        "psutil",
        ".kill(",
        "write_text",
        "write_bytes",
        "mkdir",
        "unlink",
        "rmtree",
    ):
        assert token not in source, token


def test_real_enumeration_is_read_only_and_graceful():
    result = process_dedupe.enumerate_processes()
    assert isinstance(result, dict)
    assert set(("ok", "source", "error", "processes")) <= set(result)
    assert isinstance(result["processes"], list)
    detection = process_dedupe.detect_duplicate_servers(result)
    assert isinstance(detection["findings"], list)
    json.dumps(detection)
    assert isinstance(process_dedupe.format_warning(detection), str)
