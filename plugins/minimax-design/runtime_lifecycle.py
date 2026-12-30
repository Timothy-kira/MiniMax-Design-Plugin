# -*- coding: utf-8 -*-
"""Runtime smart-wake & idle auto-release manager for MiniMax Design MCP servers.

Pure stdlib so importing this module adds negligible startup overhead (~0 ms):
- ``LazyTool`` defers importing all 18 feature modules until a tool in that group is
  actually called (``initialize`` and ``tools/list`` load zero feature modules).
- ``OnDemandPoolManager`` creates concurrency lane ``ThreadPoolExecutor``s lazily on first
  request and shuts down idle lanes automatically when unused (0 idle worker threads).
- Idle subsystem reaper clears module caches, optionally prunes stale ``source-cache``
  entries, runs ``gc.collect()``, and hints the OS to release freed physical working-set
  pages (Windows / Linux / macOS).
- When all subsystems and pools are asleep, no watchdog timer remains armed (0% idle CPU).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import gc
import importlib
import os
from pathlib import Path
import sys
import threading
import time
from time import monotonic as _monotonic
from typing import Any, Callable


FEATURE_MODULES = frozenset({
    "asset_vault",
    "audio_library",
    "audio_separation",
    "cleanup_tools",
    "colab_eta",
    "colab_workflow",
    "controller",
    "editorial_tools",
    "episode_index",
    "h3_posts",
    "handoffs",
    "job_log",
    "local_assets",
    "lora_evidence",
    "managed_cli",
    "media_tools",
    "model_cards",
    "prompt_bindings",
    "relax_dependency",
    "runtime_remote",
    "series_cleanup",
    "storyboard_markdown",
    "studio_audio",
    "studio_deliverables",
})

DEFAULT_POOL_IDLE_SECONDS = 120.0
DEFAULT_SUBSYSTEM_IDLE_SECONDS = 180.0
DEFAULT_DISK_PRUNE_INTERVAL_SECONDS = 3600.0
DEFAULT_SOURCE_CACHE_MAX_BYTES = 128 * 1024 * 1024
DEFAULT_SOURCE_CACHE_MAX_AGE_DAYS = 14.0


def _env_float(name: str, default: float, *, minimum: float = 0.05) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = float(raw)
        return max(minimum, val)
    except ValueError:
        return default


def trim_process_memory() -> bool:
    """Run garbage collection and ask the OS allocator to release freed physical pages."""
    gc.collect()
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetCurrentProcess()
            # Passing (-1, -1) trims unused pages from the process working set safely.
            return bool(kernel32.SetProcessWorkingSetSize(ctypes.c_void_p(handle), ctypes.c_size_t(-1), ctypes.c_size_t(-1)))
        except Exception:
            return False
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6")
            return bool(libc.malloc_trim(0))
        except Exception:
            return False
    return True


def current_rss_mb() -> float | None:
    """Best-effort current process RSS / working-set memory in MiB using stdlib only."""
    if os.name == "nt":
        try:
            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_uint32),
                    ("PageFaultCount", ctypes.c_uint32),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = _PMC()
            pmc.cb = ctypes.sizeof(_PMC)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(handle), ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / (1024 * 1024), 2)
        except Exception:
            return None
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux reports KiB
        div = (1024 * 1024) if sys.platform == "darwin" else 1024
        return round(usage / div, 2)
    except Exception:
        return None


def prune_source_cache(
    cache_dir: str | Path | None = None,
    *,
    max_bytes: int = DEFAULT_SOURCE_CACHE_MAX_BYTES,
    max_age_days: float = DEFAULT_SOURCE_CACHE_MAX_AGE_DAYS,
) -> dict[str, Any]:
    """Bounded LRU/TTL pruning of ``~/.minimax-design/source-cache`` (graded frames & stale indexes).

    Strictly skips symlinks, keeps recent active caches intact, and removes oldest
    ``g-*.pngc`` graded frames first when age exceeds ``max_age_days`` or total exceeds
    ``max_bytes``.
    """
    if cache_dir is None:
        raw = os.environ.get("MINIMAX_SOURCE_CACHE")
        root = Path(raw).expanduser() if raw else (Path.home() / ".minimax-design" / "source-cache")
    else:
        root = Path(cache_dir).expanduser()
    if not root.is_dir():
        return {"directory": str(root), "removed_files": 0, "removed_bytes": 0, "remaining_bytes": 0}

    now = time.time()
    cutoff = now - max(0.0, float(max_age_days)) * 86400.0
    graded: list[tuple[float, int, Path]] = []
    other: list[tuple[float, int, Path]] = []
    total_bytes = 0

    for cur_root, _dirs, files in os.walk(root, followlinks=False):
        cur = Path(cur_root)
        for fn in files:
            fp = cur / fn
            try:
                if fp.is_symlink():
                    continue
                st = fp.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            item = (st.st_mtime, st.st_size, fp)
            if fn.startswith("g-") and fn.endswith(".pngc"):
                graded.append(item)
            elif fn.endswith((".json", ".idx", ".tmp")):
                other.append(item)

    removed_files = 0
    removed_bytes = 0
    remaining_bytes = total_bytes

    def _evict(entry: tuple[float, int, Path]) -> None:
        nonlocal removed_files, removed_bytes, remaining_bytes
        _mt, sz, fp = entry
        try:
            fp.unlink()
        except OSError:
            return
        removed_files += 1
        removed_bytes += sz
        remaining_bytes = max(0, remaining_bytes - sz)

    # 1. Evict graded frames older than max_age_days
    graded.sort(key=lambda x: x[0])
    survivors_graded: list[tuple[float, int, Path]] = []
    for item in graded:
        if item[0] < cutoff:
            _evict(item)
        else:
            survivors_graded.append(item)

    # 2. If still above max_bytes, evict oldest graded frames first, then oldest metadata caches
    for item in survivors_graded:
        if remaining_bytes <= max_bytes:
            break
        _evict(item)
    if remaining_bytes > max_bytes:
        other.sort(key=lambda x: x[0])
        for item in other:
            if remaining_bytes <= max_bytes:
                break
            _evict(item)

    return {
        "directory": str(root),
        "removed_files": removed_files,
        "removed_bytes": removed_bytes,
        "remaining_bytes": remaining_bytes,
    }


class RuntimeLifecycle:
    """Tracks awake functional groups, lazy thread pools, and automatic idle release."""

    def __init__(self):
        self._lock = threading.Lock()
        self._groups: dict[str, dict[str, Any]] = {}
        self._pools: dict[str, dict[str, Any]] = {}
        self._timer: threading.Timer | None = None
        self._colab_update_checked = False
        self._last_disk_prune = 0.0
        self._reaped_count = 0

    @property
    def pool_idle_seconds(self) -> float:
        return _env_float("MINIMAX_DESIGN_POOL_IDLE_SECONDS", DEFAULT_POOL_IDLE_SECONDS)

    @property
    def subsystem_idle_seconds(self) -> float:
        return _env_float("MINIMAX_DESIGN_IDLE_RELEASE_SECONDS", DEFAULT_SUBSYSTEM_IDLE_SECONDS)

    def _arm_timer_locked(self) -> None:
        if self._timer is not None and self._timer.is_alive():
            return
        if not self._groups and not self._pools:
            return
        interval = max(0.05, min(30.0, min(self.pool_idle_seconds, self.subsystem_idle_seconds) * 0.5))
        t = threading.Timer(interval, self._watchdog_tick)
        t.daemon = True
        t.start()
        self._timer = t

    def _watchdog_tick(self) -> None:
        with self._lock:
            self._timer = None
        try:
            self.reap_idle()
        finally:
            with self._lock:
                if self._groups or self._pools:
                    self._arm_timer_locked()

    def mark_group_begin(self, group: str) -> None:
        now = _monotonic()
        trigger_colab_check = False
        with self._lock:
            rec = self._groups.get(group)
            if rec is None:
                rec = {"in_flight": 0, "calls": 0, "last_used": now, "woken_at": now}
                self._groups[group] = rec
            rec["in_flight"] += 1
            rec["calls"] += 1
            rec["last_used"] = now
            if group == "colab" and not self._colab_update_checked:
                self._colab_update_checked = True
                trigger_colab_check = True
            self._arm_timer_locked()
        if trigger_colab_check:
            self._start_lazy_colab_update_check()

    def mark_group_end(self, group: str) -> None:
        now = _monotonic()
        with self._lock:
            rec = self._groups.get(group)
            if rec is not None:
                rec["in_flight"] = max(0, rec["in_flight"] - 1)
                rec["last_used"] = now
            self._arm_timer_locked()

    def _start_lazy_colab_update_check(self) -> None:
        def _worker():
            try:
                controller = sys.modules.get("controller") or importlib.import_module("controller")
                controller.check_cli_update_on_startup()
            except Exception as error:
                try:
                    controller = sys.modules.get("controller")
                    if controller is not None:
                        controller.save(controller.ROOT / "cli-update.json", {"error": str(error)})
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    def submit(self, lane: str, max_workers: int, fn: Callable, *args, **kwargs):
        """Submit work to a lazily created concurrency lane that auto-shuts down on idle."""
        now = _monotonic()
        with self._lock:
            entry = self._pools.get(lane)
            if entry is None:
                entry = {
                    "executor": ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"mm-{lane}"),
                    "max_workers": max_workers,
                    "in_flight": 0,
                    "last_used": now,
                }
                self._pools[lane] = entry
            entry["in_flight"] += 1
            entry["last_used"] = now
            executor = entry["executor"]
            self._arm_timer_locked()

        def _wrapped():
            try:
                return fn(*args, **kwargs)
            finally:
                with self._lock:
                    cur = self._pools.get(lane)
                    if cur is not None:
                        cur["in_flight"] = max(0, cur["in_flight"] - 1)
                        cur["last_used"] = _monotonic()
                    self._arm_timer_locked()

        return executor.submit(_wrapped)

    def _release_group_resources(self, group: str) -> None:
        if group == "audio":
            asep = sys.modules.get("audio_separation")
            if asep is not None:
                for attr in ("_HASH_CACHE", "_RUNTIME_CACHE"):
                    cache = getattr(asep, attr, None)
                    if isinstance(cache, dict):
                        cache.clear()
        elif group == "edit":
            mt = sys.modules.get("media_tools")
            if mt is not None:
                mp = getattr(mt, "media_python", None)
                if mp is not None and hasattr(mp, "cache_clear"):
                    try:
                        mp.cache_clear()
                    except Exception:
                        pass

    def reap_idle(self, *, force: bool = False, prune_disk_cache: bool = True) -> dict[str, Any]:
        """Release idle thread pools, idle Design sessions, in-memory caches, and working-set RAM."""
        now = _monotonic()
        pool_ttl = 0.0 if force else self.pool_idle_seconds
        group_ttl = 0.0 if force else self.subsystem_idle_seconds

        pools_to_close: list[tuple[str, ThreadPoolExecutor]] = []
        groups_to_release: list[str] = []
        should_prune_disk = False

        with self._lock:
            for lane, entry in list(self._pools.items()):
                if entry["in_flight"] == 0 and (force or (now - entry["last_used"]) >= pool_ttl):
                    pools_to_close.append((lane, entry["executor"]))
                    del self._pools[lane]
            for grp, rec in list(self._groups.items()):
                if rec["in_flight"] == 0 and (force or (now - rec["last_used"]) >= group_ttl):
                    groups_to_release.append(grp)
                    del self._groups[grp]
            if prune_disk_cache and (
                force or (groups_to_release and (now - self._last_disk_prune) >= DEFAULT_DISK_PRUNE_INTERVAL_SECONDS)
            ):
                if force or any(g == "edit" for g in groups_to_release):
                    self._last_disk_prune = now
                    should_prune_disk = True

        for _lane, executor in pools_to_close:
            try:
                executor.shutdown(wait=False)
            except Exception:
                pass
        for grp in groups_to_release:
            self._release_group_resources(grp)

        disk_report = None
        if should_prune_disk:
            try:
                disk_report = prune_source_cache()
            except Exception:
                disk_report = None

        trimmed = False
        if pools_to_close or groups_to_release or force:
            trimmed = trim_process_memory()
            with self._lock:
                self._reaped_count += len(pools_to_close) + len(groups_to_release)

        return {
            "released_pools": [lane for lane, _ in pools_to_close],
            "released_groups": groups_to_release,
            "memory_trimmed": trimmed,
            **({"source_cache_pruned": disk_report} if disk_report is not None else {}),
            "rss_mb": current_rss_mb(),
        }

    def shutdown(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            pools = list(self._pools.values())
            self._pools.clear()
            groups = list(self._groups.keys())
            self._groups.clear()
        for entry in pools:
            try:
                entry["executor"].shutdown(wait=True)
            except Exception:
                pass
        for grp in groups:
            self._release_group_resources(grp)

    def status(self) -> dict[str, Any]:
        with self._lock:
            awake = {k: {"in_flight": v["in_flight"], "calls": v["calls"]} for k, v in self._groups.items()}
            pools = {k: {"max_workers": v["max_workers"], "in_flight": v["in_flight"]} for k, v in self._pools.items()}
            reaped = self._reaped_count
        loaded = sorted(m for m in FEATURE_MODULES if m in sys.modules)
        return {
            "rss_mb": current_rss_mb(),
            "awake_groups": awake,
            "active_pools": pools,
            "loaded_feature_modules": loaded,
            "loaded_feature_count": len(loaded),
            "total_feature_modules": len(FEATURE_MODULES),
            "pool_idle_seconds": self.pool_idle_seconds,
            "subsystem_idle_seconds": self.subsystem_idle_seconds,
            "reaped_count": reaped,
        }


LIFECYCLE = RuntimeLifecycle()


class LazyTool:
    """Zero-startup-import callable proxy for MCP tools with automatic wake & idle tracking."""

    def __init__(self, module_name: str, attr_name: str, group: str):
        self.module_name = module_name
        self.attr_name = attr_name
        self.group = group

    def resolve(self) -> Callable:
        mod = importlib.import_module(self.module_name)
        return getattr(mod, self.attr_name)

    def __call__(self, *args, **kwargs):
        LIFECYCLE.mark_group_begin(self.group)
        try:
            fn = self.resolve()
            return fn(*args, **kwargs)
        finally:
            LIFECYCLE.mark_group_end(self.group)


def lazy(module_name: str, attr_name: str, group: str) -> LazyTool:
    return LazyTool(module_name, attr_name, group)
