"""Append one call_log record for a media script started as a CLI.

Scripts run through `media_tools.run_media_tool` are already logged by the parent,
so nothing is written here when `MINIMAX_DESIGN_CALL_LOG_PARENT` is set.  Logging is
best effort: any failure leaves the script behaviour untouched.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parents[3]


def _call_log():
    try:
        if str(_PLUGIN_DIR) not in sys.path:
            sys.path.insert(0, str(_PLUGIN_DIR))
        import call_log
    except Exception:
        return None
    return call_log


def run_logged(script, main, argv=None, *, subcommand=True, question_exit_codes=()):
    """Run `main` and record one `skill_script` entry.

    `subcommand` says whether the first positional argument names an action
    (`fast_media.py segment ...`) or is already data (`inspect_audio.py <source>`).
    """
    log = _call_log()
    if log is None or log.child_of_mcp_tool():
        return main() if argv is None else main(argv)
    try:
        raw = list(sys.argv[1:]) if argv is None else list(argv)
        first = raw[0] if raw and not raw[0].startswith("-") else None
        tool = f"{script}:{first}" if subcommand and first else script
        entry = log.timed(
            source="skill_script",
            server="minimax-design-compute" if log.child_of_mcp_tool() else "cli",
            tool=tool,
            args=raw,
            via="direct",
        )
    except Exception:
        entry = None
    try:
        result = main() if argv is None else main(argv)
    except SystemExit as exit_error:
        code = exit_error.code if isinstance(exit_error.code, int) else 1
        if entry is not None:
            if code in question_exit_codes:
                entry.skipped(f"needs dependency (exit {code})")
            elif code == 0:
                entry.ok()
            else:
                entry.fail(f"exit code {code}")
        raise
    except BaseException as error:
        if entry is not None:
            entry.fail(error)
        raise
    else:
        code = result if isinstance(result, int) else 0
        if entry is not None:
            if code in question_exit_codes:
                entry.skipped(f"needs dependency (exit {code})")
            elif code == 0:
                entry.ok()
            else:
                entry.fail(f"exit code {code}")
        return result
    finally:
        if entry is not None:
            entry.close()
