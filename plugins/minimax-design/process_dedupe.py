"""Read-only detection of duplicate plugin MCP server processes.

This module never terminates, signals, suspends, or modifies any process, and never writes
files. It enumerates local processes (Get-CimInstance Win32_Process via PowerShell on
Windows with a wmic fallback, ps on POSIX), groups instances of the plugin's MCP server
entry scripts, and reports duplicate starts so a human can decide which instance to keep.
Enumeration failures degrade to an empty result plus a reason instead of raising.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import io
import json
import os
from pathlib import PureWindowsPath
import re
import subprocess

SERVER_SCRIPTS = ("studio_server.py", "doubao_design_server.py", "server.py")
# A script name must start at a command/token boundary so "studio_server.py" never matches
# the bare "server.py" group and unrelated "*_server.py" scripts are ignored.
_SERVER_RE = re.compile(
    r"(?:^|[\s\"'=,;/\\])(studio_server\.py|doubao_design_server\.py|server\.py)(?=$|[\s\"';,])",
    re.IGNORECASE,
)
WARNING_HEADER = "检测到重复启动，请手动确认，插件不会自动结束进程"

_PS_SCRIPT = (
    "$ErrorActionPreference='Stop';"
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
    "Get-CimInstance Win32_Process | "
    "Select-Object ProcessId,ParentProcessId,Name,CommandLine,CreationDate | "
    "ConvertTo-Json -Depth 2 -Compress"
)


def _coerce_started_at(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone().isoformat(
                timespec="seconds"
            )
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        match = re.fullmatch(r"/Date\((-?\d+)(?:[+-]\d{4})?\)/", text)
        if match:
            try:
                return datetime.fromtimestamp(
                    int(match.group(1)) / 1000.0, tz=timezone.utc
                ).astimezone().isoformat(timespec="seconds")
            except (OverflowError, OSError, ValueError):
                return None
        return text
    return str(value)


def _decode(raw) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8-sig", errors="replace")
    return str(raw or "")


def _run_capture(cmd, timeout=30):
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        **kwargs,
    )


def _parse_windows_json(raw):
    text = _decode(raw).strip()
    if not text:
        raise ValueError("empty process listing")
    data = json.loads(text)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("unexpected process listing shape")
    processes = []
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            pid = int(row.get("ProcessId"))
        except (TypeError, ValueError):
            continue
        try:
            ppid = int(row.get("ParentProcessId"))
        except (TypeError, ValueError):
            ppid = None
        command_line = row.get("CommandLine")
        processes.append(
            {
                "pid": pid,
                "ppid": ppid,
                "name": row.get("Name"),
                "command_line": command_line if isinstance(command_line, str) else "",
                "started_at": _coerce_started_at(row.get("CreationDate")),
            }
        )
    return processes


def _parse_wmic_csv(raw):
    text = _decode(raw)
    reader = csv.DictReader(io.StringIO(text))
    processes = []
    for row in reader:
        if not isinstance(row, dict):
            continue
        pid_raw = row.get("ProcessId")
        if pid_raw is None or not str(pid_raw).strip():
            continue
        try:
            pid = int(str(pid_raw).strip())
        except ValueError:
            continue
        ppid_raw = row.get("ParentProcessId")
        try:
            ppid = int(str(ppid_raw).strip()) if ppid_raw is not None and str(ppid_raw).strip() else None
        except ValueError:
            ppid = None
        processes.append(
            {
                "pid": pid,
                "ppid": ppid,
                "name": (row.get("Name") or "").strip() or None,
                "command_line": row.get("CommandLine") or "",
                "started_at": _coerce_started_at((row.get("CreationDate") or "").strip() or None),
            }
        )
    return processes


def _enumerate_windows():
    errors = []
    powershell = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _PS_SCRIPT]
    try:
        proc = _run_capture(powershell)
        if proc.returncode == 0:
            return {
                "ok": True,
                "source": "powershell:Get-CimInstance Win32_Process",
                "error": None,
                "processes": _parse_windows_json(proc.stdout),
            }
        errors.append(f"powershell exit {proc.returncode}: {_decode(proc.stderr).strip()[:200]}")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        errors.append(f"powershell: {type(exc).__name__}: {exc}")
    try:
        proc = _run_capture(
            ["wmic", "process", "get", "ProcessId,ParentProcessId,Name,CommandLine,CreationDate", "/format:csv"]
        )
        if proc.returncode == 0:
            processes = _parse_wmic_csv(proc.stdout)
            if processes:
                return {"ok": True, "source": "wmic:Win32_Process", "error": None, "processes": processes}
            errors.append("wmic returned no rows")
        else:
            errors.append(f"wmic exit {proc.returncode}")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        errors.append(f"wmic: {type(exc).__name__}: {exc}")
    return {
        "ok": False,
        "source": None,
        "error": "; ".join(errors) or "process enumeration failed",
        "processes": [],
    }


def _enumerate_posix():
    cmd = ["ps", "-eo", "pid=,ppid=,lstart=,args="]
    try:
        proc = _run_capture(cmd)
        if proc.returncode != 0:
            raise OSError(f"ps exit {proc.returncode}: {_decode(proc.stderr).strip()[:200]}")
        text = _decode(proc.stdout)
        processes = []
        for line in text.splitlines():
            bits = line.split(None, 7)
            if len(bits) < 4:
                continue
            try:
                pid = int(bits[0])
                ppid = int(bits[1])
            except ValueError:
                continue
            started_at = " ".join(bits[2:7]) if len(bits) >= 7 else None
            command_line = bits[7] if len(bits) > 7 else ""
            name = None
            head = command_line.split(None, 1)
            if head:
                name = PureWindowsPath(head[0]).name or head[0]
            processes.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "name": name,
                    "command_line": command_line,
                    "started_at": started_at,
                }
            )
        return {"ok": True, "source": "ps -eo pid=,ppid=,lstart=,args=", "error": None, "processes": processes}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {
            "ok": False,
            "source": None,
            "error": f"ps: {type(exc).__name__}: {exc}",
            "processes": [],
        }


def _current_platform():
    return "windows" if os.name == "nt" else "posix"


def enumerate_processes():
    """Read-only local process enumeration. Never raises; failures return ok=False + error."""
    try:
        platform = _current_platform()
        if platform == "windows":
            return _enumerate_windows()
        return _enumerate_posix()
    except Exception as exc:  # noqa: BLE001 - enumeration must degrade gracefully
        return {
            "ok": False,
            "source": None,
            "error": f"{type(exc).__name__}: {exc}",
            "processes": [],
        }


def server_script_name(command_line):
    """Return the plugin MCP server script named in a command line, or None."""
    if not isinstance(command_line, str) or not command_line:
        return None
    match = _SERVER_RE.search(command_line)
    if not match:
        return None
    return match.group(1).lower()


def summarize_command_line(command_line, limit=220):
    text = " ".join(str(command_line or "").split())
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def detect_duplicate_servers(processes=None):
    """Group plugin MCP server processes by entry script and report duplicate groups.

    processes=None enumerates the local machine read-only. A dict returned by
    enumerate_processes() or a plain list of process dicts may also be supplied.
    """
    if processes is None:
        data = enumerate_processes()
    elif isinstance(processes, dict):
        data = processes
    else:
        data = {"ok": True, "source": "injected", "error": None, "processes": list(processes)}
    if not data.get("ok", False):
        return {
            "available": False,
            "source": data.get("source"),
            "reason": data.get("error") or "process enumeration failed",
            "scanned": 0,
            "scripts_seen": {},
            "groups": {},
            "findings": [],
            "duplicates_detected": False,
        }
    normalized = []
    for item in data.get("processes") or []:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("pid"))
        except (TypeError, ValueError):
            continue
        try:
            ppid = int(item.get("ppid")) if item.get("ppid") is not None else None
        except (TypeError, ValueError):
            ppid = None
        command_line = item.get("command_line")
        normalized.append(
            {
                "pid": pid,
                "ppid": ppid,
                "name": item.get("name") or None,
                "command_line": command_line if isinstance(command_line, str) else "",
                "started_at": item.get("started_at"),
            }
        )
    names_by_pid = {proc["pid"]: proc["name"] for proc in normalized if proc["name"]}
    groups = {}
    for proc in normalized:
        script = server_script_name(proc["command_line"])
        if script is None:
            continue
        groups.setdefault(script, []).append(
            {
                "pid": proc["pid"],
                "ppid": proc["ppid"],
                "parent_name": names_by_pid.get(proc["ppid"]) if proc["ppid"] is not None else None,
                "name": proc["name"],
                "started_at": proc["started_at"],
                "command_summary": summarize_command_line(proc["command_line"]),
            }
        )
    for instances in groups.values():
        instances.sort(key=lambda inst: inst["pid"])
    scripts_seen = {name: len(instances) for name, instances in sorted(groups.items())}
    findings = []
    for script in sorted(groups):
        instances = groups[script]
        if len(instances) < 2:
            continue
        findings.append(
            {
                "server": script,
                "count": len(instances),
                "pids": [inst["pid"] for inst in instances],
                "instances": instances,
            }
        )
    return {
        "available": True,
        "source": data.get("source"),
        "reason": None,
        "scanned": len(normalized),
        "scripts_seen": scripts_seen,
        "groups": groups,
        "findings": findings,
        "duplicates_detected": bool(findings),
    }


def format_warning(findings):
    """Human-readable warning text for detect_duplicate_servers() output or a findings list."""
    if isinstance(findings, dict):
        result = findings
    else:
        result = {"available": True, "findings": list(findings or [])}
    if result.get("available") is False:
        reason = result.get("reason") or "unknown error"
        return "\n".join(
            [
                WARNING_HEADER,
                f"无法枚举本机进程，已按空结果处理：{reason}",
                "插件不会自动结束进程；本模块为只读检查。",
            ]
        )
    groups = result.get("findings") or []
    if not groups:
        return (
            "未检测到重复启动的插件 MCP server 进程。\n"
            "（本次为只读检查；即使发现重复，插件也不会自动结束进程。）"
        )
    lines = [
        WARNING_HEADER,
        "",
        f"发现 {len(groups)} 组重复启动的插件 MCP server 进程（只读检测，未对任何进程做修改）：",
    ]
    for group in groups:
        if not isinstance(group, dict):
            continue
        server = group.get("server") or "unknown"
        instances = group.get("instances") or []
        count = group.get("count", len(instances))
        lines.append(f"- {server} × {count}")
        for inst in instances:
            if not isinstance(inst, dict):
                continue
            ppid = inst.get("ppid")
            parent_name = inst.get("parent_name") or "未知"
            parent = f"{parent_name} (PID {ppid})" if ppid is not None else parent_name
            started = inst.get("started_at") or "未知"
            summary = inst.get("command_summary") or ""
            lines.append(
                f"    - PID {inst.get('pid')} | 父进程: {parent} | 启动时间: {started} | 命令: {summary}"
            )
    lines.append("")
    lines.append("请手动确认哪一个实例属于当前宿主，再由你手动结束多余进程；插件不会自动结束进程。")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only duplicate plugin MCP server process detector (never kills processes)."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print the raw detection result as JSON instead of the warning text.",
    )
    args = parser.parse_args(argv)
    result = detect_duplicate_servers()
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_warning(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
