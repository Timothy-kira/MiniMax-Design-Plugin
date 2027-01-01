"""Append-only call log shared by the MiniMax Design MCP servers and skill scripts.

Every tool call writes one JSON line so both hosts can answer "who called what,
when, how long did it take and did it fail" without depending on host logs that
rotate away.  Logging is best effort: any failure is swallowed and never changes
what a tool returns.

Sources
-------
`mcp`             an MCP `tools/call` handled by `server.py` / `studio_server.py`
`tool_inprocess`  an in-process media tool call that never reached `run_media_tool`
`skill_script`    a media script run as a subprocess (`via="mcp_tool"`) or started
                    directly by an agent sandbox (`via="direct"`)

Environment
-----------
`MINIMAX_DESIGN_CALL_LOG=0`       disable logging entirely
`MINIMAX_DESIGN_CALL_LOG_DIR`     override the log directory
`MINIMAX_DESIGN_CALL_LOG_PARENT`  set by `run_media_tool` so the child CLI does not
                                    log the same script twice
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

ENV_DISABLE = "MINIMAX_DESIGN_CALL_LOG"
ENV_DIR = "MINIMAX_DESIGN_CALL_LOG_DIR"
ENV_PARENT = "MINIMAX_DESIGN_CALL_LOG_PARENT"

MAX_BYTES = 20 * 1024 * 1024
KEEP_DAYS = 14
MAX_VALUE_CHARS = 160
MAX_ERROR_CHARS = 300
MAX_ITEMS = 8
MAX_DEPTH = 2

_SENSITIVE_KEYS = (
    "token", "secret", "password", "passwd", "authorization", "api_key", "apikey", "credential",
)
_pruned = False


def enabled() -> bool:
    return os.environ.get(ENV_DISABLE, "1") != "0"


def log_dir() -> Path:
    override = os.environ.get(ENV_DIR)
    if override:
        return Path(override)
    return Path.home() / ".minimax-design" / "logs"


def host() -> str:
    return os.environ.get("RELAX_AGENT_HOST") or "unknown"


def child_of_mcp_tool() -> bool:
    """True when this process was started by `media_tools.run_media_tool`."""
    return bool(os.environ.get(ENV_PARENT))


def _clip(text: str, limit: int = MAX_VALUE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _looks_like_path(text: str) -> bool:
    return ("\\" in text or "/" in text) and len(text) > 2


def _redact_path(text: str) -> str:
    """Keep the drive and the last two components so logs stay readable but short."""
    parts = [part for part in text.replace("/", "\\").split("\\") if part]
    if len(parts) <= 2:
        return text
    drive = parts[0] if parts[0].endswith(":") else ""
    tail = "\\".join(parts[-2:])
    return f"{drive}\\...\\{tail}" if drive else f"...\\{tail}"


def digest(value, *, key: str = "", depth: int = 0):
    """Return a compact, redacted view of tool arguments."""
    lowered = key.lower()
    if any(token in lowered for token in _SENSITIVE_KEYS):
        return "[redacted]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return _clip(_redact_path(value) if _looks_like_path(value) else value)
    if isinstance(value, dict):
        if depth >= MAX_DEPTH:
            return f"<dict:{len(value)}>"
        return {
            str(name): digest(item, key=str(name), depth=depth + 1)
            for name, item in list(value.items())[:MAX_ITEMS]
        }
    if isinstance(value, (list, tuple, set)):
        if depth >= MAX_DEPTH:
            return f"<list:{len(value)}>"
        return [digest(item, key=key, depth=depth + 1) for item in list(value)[:MAX_ITEMS]]
    return _clip(repr(value))


def _record_path(now: float) -> Path:
    return log_dir() / time.strftime("calls-%Y%m%d.jsonl", time.localtime(now))


def _rotate(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size >= MAX_BYTES:
            stamp = time.strftime("%H%M%S", time.localtime())
            path.replace(path.with_name(f"{path.stem}-{stamp}{path.suffix}"))
    except OSError:
        pass


def _prune(directory: Path, now: float) -> None:
    cutoff = now - KEEP_DAYS * 86400
    for entry in directory.glob("calls-*.jsonl*"):
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue


def record(*, source, server, tool, args=None, status, error=None, ts_start, ts_end,
           duration_ms=None, via=None) -> None:
    """Append one JSON line.  Never raises."""
    if not enabled():
        return
    try:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = _record_path(ts_end)
        _rotate(path)
        global _pruned
        if not _pruned:
            _prune(directory, ts_end)
            _pruned = True
        entry = {
            "ts_start": round(ts_start, 3),
            "ts_end": round(ts_end, 3),
            "duration_ms": int(duration_ms if duration_ms is not None else (ts_end - ts_start) * 1000),
            "host": host(),
            "source": source,
            "server": server,
            "tool": tool,
            "args_digest": digest(args) if args is not None else None,
            "status": status,
            "error": _clip(str(error), MAX_ERROR_CHARS) if error is not None else None,
            "pid": os.getpid(),
        }
        if via:
            entry["via"] = via
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(handle, line)
        finally:
            os.close(handle)
    except Exception:
        pass


class _Entry:
    __slots__ = ("_fields", "_status", "_error", "_t0", "_mono", "_closed")

    def __init__(self, fields):
        self._fields = fields
        self._status = None
        self._error = None
        self._t0 = time.time()
        self._mono = time.monotonic()
        self._closed = False

    def ok(self) -> None:
        self._status = "ok"

    def fail(self, error) -> None:
        self._status = "error"
        self._error = error

    def skipped(self, reason=None) -> None:
        """Record a path that was tried and abandoned without failing the call."""
        self._status = "skipped"
        self._error = reason

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        record(
            **self._fields,
            status=self._status or "ok",
            error=self._error,
            ts_start=self._t0,
            ts_end=time.time(),
            duration_ms=(time.monotonic() - self._mono) * 1000,
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self.fail(exc)
        self.close()
        return False


def timed(*, source, server, tool, args=None, via=None) -> _Entry:
    """Start a timed entry; call `ok()` / `fail()` then `close()` (or use `with`)."""
    return _Entry({"source": source, "server": server, "tool": tool, "args": args, "via": via})


def iter_records(*, days=None, directory=None):
    """Yield parsed log records, skipping unreadable or malformed lines."""
    base = Path(directory) if directory else log_dir()
    if not base.is_dir():
        return
    cutoff = time.time() - days * 86400 if days else None
    for path in sorted(base.glob("calls-*.jsonl*")):
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if cutoff is not None and entry.get("ts_end", 0) < cutoff:
                        continue
                    yield entry
        except OSError:
            continue
