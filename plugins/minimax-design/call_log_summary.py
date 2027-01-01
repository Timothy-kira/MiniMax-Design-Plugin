"""Read-only summary of the MiniMax Design call log.

Usage:
    python call_log_summary.py [--days 7] [--top 10] [--directory DIR]

Nothing is written or deleted; the log itself lives outside the deployed plugin.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import call_log  # noqa: E402


def _percentile(sorted_values, fraction):
    if not sorted_values:
        return 0
    index = min(len(sorted_values) - 1, max(0, int(round(fraction * (len(sorted_values) - 1)))))
    return int(sorted_values[index])


def summarize(records, *, top=10):
    """Aggregate parsed log records into counts, durations and failure samples."""
    by_source = {}
    by_tool = {}
    durations = []
    errors = []
    slowest = []
    total = 0
    for entry in records:
        total += 1
        source = entry.get("source") or "unknown"
        by_source[source] = by_source.get(source, 0) + 1
        key = f"{entry.get('server')}/{entry.get('tool')}"
        slot = by_tool.setdefault(key, {"calls": 0, "errors": 0, "skipped": 0, "total_ms": 0, "max_ms": 0})
        slot["calls"] += 1
        status = entry.get("status")
        if status == "error":
            slot["errors"] += 1
            errors.append({"server": entry.get("server"), "tool": entry.get("tool"),
                           "ts_end": entry.get("ts_end"), "error": entry.get("error")})
        elif status == "skipped":
            slot["skipped"] += 1
        duration = int(entry.get("duration_ms") or 0)
        slot["total_ms"] += duration
        slot["max_ms"] = max(slot["max_ms"], duration)
        durations.append(duration)
        slowest.append((duration, entry.get("server"), entry.get("tool"), entry.get("ts_end")))
    durations.sort()
    slowest.sort(reverse=True)
    return {
        "records": total,
        "by_source": by_source,
        "by_tool": {name: {**slot, "mean_ms": int(slot["total_ms"] / slot["calls"]) if slot["calls"] else 0}
                    for name, slot in sorted(by_tool.items())},
        "duration_ms": {
            "p50": _percentile(durations, 0.50),
            "p95": _percentile(durations, 0.95),
            "max": durations[-1] if durations else 0,
        },
        "errors": errors[:top],
        "error_count": len(errors),
        "slowest": [{"duration_ms": item[0], "server": item[1], "tool": item[2], "ts_end": item[3]}
                    for item in slowest[:top]],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=7.0, help="only look at the last N days")
    parser.add_argument("--directory", help="log directory (defaults to the configured one)")
    parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args(argv)
    records = call_log.iter_records(days=args.days, directory=args.directory)
    report = summarize(records, top=args.top)
    report["directory"] = str(Path(args.directory) if args.directory else call_log.log_dir())
    report["days"] = args.days
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
