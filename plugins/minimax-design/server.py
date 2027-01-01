"""Codex MCP tools for local video jobs. The worker is independent of this process."""
import importlib
import json
import os
from pathlib import Path
import sys
import threading
import time

from runtime_lifecycle import FEATURE_MODULES, LIFECYCLE

PLUGIN_DIR = Path(__file__).resolve().parent
NATIVE_CHAT_TOOLS = {"authorize_video_watch", "prepare_video_watch"}
_RELOAD_LOCK = threading.Lock()
_LAST_CHECK_MONO = 0.0
_RELOAD_CHECK_INTERVAL_S = 1.0


def _read_plugin_version() -> str:
    try:
        with open(PLUGIN_DIR / "plugin.json", encoding="utf-8") as manifest:
            return str(json.load(manifest)["version"])
    except (OSError, ValueError, KeyError):
        return "0.9.0"


def _scan_plugin_mtime_ns() -> int:
    latest = 0
    try:
        for entry in os.scandir(PLUGIN_DIR):
            if entry.is_file() and (entry.name.endswith(".py") or entry.name == "plugin.json"):
                mt = entry.stat().st_mtime_ns
                if mt > latest:
                    latest = mt
    except OSError:
        pass
    return latest


PLUGIN_VERSION = _read_plugin_version()
_LOADED_MTIME_NS = _scan_plugin_mtime_ns()


def maybe_hot_reload(*, force: bool = False) -> bool:
    """Reload tool schemas and lazy feature modules in-process when disk files are updated by install.py."""
    global PLUGIN_VERSION, _LOADED_MTIME_NS, _LAST_CHECK_MONO
    now = time.monotonic()
    if not force and (now - _LAST_CHECK_MONO) < _RELOAD_CHECK_INTERVAL_S:
        return False
    with _RELOAD_LOCK:
        now = time.monotonic()
        if not force and (now - _LAST_CHECK_MONO) < _RELOAD_CHECK_INTERVAL_S:
            return False
        _LAST_CHECK_MONO = now
        current_mtime = _scan_plugin_mtime_ns()
        if current_mtime <= _LOADED_MTIME_NS:
            return False
        _LOADED_MTIME_NS = current_mtime
        PLUGIN_VERSION = _read_plugin_version()
        importlib.invalidate_caches()
        ordered = ("asset_vault", *sorted(FEATURE_MODULES - {"asset_vault"}), "read_tools", "tool_registry")
        for mod_name in ordered:
            mod_obj = sys.modules.get(mod_name)
            if mod_obj is not None:
                try:
                    importlib.reload(mod_obj)
                except Exception:
                    pass
        return True


def dispatch(packet, *, progress=None):
    method = packet.get("method")
    params = packet.get("params", {})
    maybe_hot_reload()
    if method == "initialize":
        requested = params.get("protocolVersion")
        versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
        return {"protocolVersion": requested if requested in versions else "2025-11-25",
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "minimax-design-compute", "version": PLUGIN_VERSION}}
    if method == "ping":
        return {}
    import tool_registry
    TOOLS = tool_registry.TOOLS
    hidden = getattr(tool_registry, "LEGACY_HIDDEN_TOOLS", frozenset())
    local_notifications = os.environ.get("MINIMAX_DESIGN_LOCAL_NOTIFICATIONS") == "1"
    if method == "tools/list":
        return {"tools": [schema for name, (_, schema) in TOOLS.items()
                          if name not in hidden and (not local_notifications or name not in NATIVE_CHAT_TOOLS)]}
    if method != "tools/call":
        raise NotImplementedError(method)
    try:
        import call_log

        entry = call_log.timed(source="mcp", server="minimax-design-compute",
                               tool=params.get("name"), args=params.get("arguments"))
    except Exception:
        entry = None
    try:
        name = params["name"]
        if local_notifications and name in NATIVE_CHAT_TOOLS:
            raise ValueError("This connector uses local job notifications. Use video_status or job_report.")
        if name not in TOOLS:
            maybe_hot_reload(force=True)
            TOOLS = tool_registry.TOOLS
        if name not in TOOLS:
            close = [k for k in TOOLS if name.lower() in k.lower() or k.lower() in name.lower()][:8]
            hint = f" Similar tools: {', '.join(close)}." if close else ""
            raise ValueError(f"Unknown tool {name!r}.{hint}")
        tool, schema = TOOLS[name]
        args = params.get("arguments", {})
        arg_err = tool_registry.explain_argument_error(schema, args, tool_name=name)
        if arg_err is not None:
            raise ValueError(arg_err)
        result = tool(**args)
        structured = result if isinstance(result, dict) else {"items": result}
        payload = {"structuredContent": structured,
                   "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
        if entry is not None:
            entry.ok()
        return payload
    except Exception as error:
        if entry is not None:
            entry.fail(error)
        return {"isError": True, "content": [{"type": "text", "text": str(error)}]}
    finally:
        if entry is not None:
            entry.close()


def is_local_read(packet):
    if packet.get("method") != "tools/call":
        return True
    params = packet.get("params") or {}
    if not isinstance(params, dict):
        return False
    import read_tools
    name = params.get("name")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    binding_read = (
        name == "prompt_asset_bindings"
        and (
            args.get("action") in ("get", "list", "history", "diff", "recommend", "audit")
            or (args.get("action") == "sequence" and args.get("scenes") is None)
        )
    )
    return (name in read_tools.LOCAL_READS
            or (name == "configure_runtime" and not args)
            or binding_read)


def main():
    output_lock = threading.Lock()

    def respond(packet):
        try:
            if maybe_hot_reload():
                write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            result = dispatch(packet)
            reply = {"jsonrpc": "2.0", "id": packet["id"], "result": result}
        except NotImplementedError as error:
            reply = {"jsonrpc": "2.0", "id": packet["id"], "error": {"code": -32601, "message": str(error)}}
        except (TypeError, ValueError, AttributeError) as error:
            reply = {"jsonrpc": "2.0", "id": packet["id"], "error": {"code": -32600, "message": str(error)}}
        write(reply)

    def write(reply):
        with output_lock:
            sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=True).encode() + b"\n")
            sys.stdout.buffer.flush()

    writes = [threading.Lock() for _ in range(32)]
    legacy_edit = threading.Lock()

    def respond_edit(packet):
        params = packet["params"]
        args = params.get("arguments") or {}
        key = {"render_edit_segment": "output", "assemble_edit_video": "output",
               "export_video_screenshots": "directory", "align_edit_timeline": "output",
               "concat_edit_videos": "output",
               "interactive_drama_edit": "output_zip" if isinstance(args, dict) and args.get("output_zip") else "output"}.get(params["name"])
        if key and isinstance(args, dict) and isinstance(args.get(key), str):
            try:
                identity = os.path.normcase(str(Path(args[key]).resolve()))
            except (OSError, ValueError):
                identity = args[key]
            with writes[hash(identity) % len(writes)]:
                respond(packet)
        elif params["name"] in {"render_edit_segment", "assemble_edit_video", "align_edit_timeline",
                                "process_audio_bgm", "concat_edit_videos", "interactive_drama_edit"}:
            respond(packet)
        else:
            with legacy_edit:
                respond(packet)

    read_workers = min(6, max(4, os.cpu_count() or 4))
    try:
        for line in sys.stdin.buffer:
            try:
                packet = json.loads(line)
                if not isinstance(packet, dict):
                    raise ValueError("MCP messages must be objects")
            except ValueError as error:
                write({"jsonrpc": "2.0", "id": None,
                       "error": {"code": -32600, "message": str(error)}})
                continue
            if "id" not in packet:
                continue
            if packet.get("method") != "tools/call":
                respond(packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") in {
                "find_local_assets", "clear_local_asset_index", "upsert_audio_assets"
            }:
                LIFECYCLE.submit("asset_reads", 1, respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") == "read_batch":
                LIFECYCLE.submit("batches", 1, respond, packet)
            elif (isinstance(packet.get("params"), dict) and packet["params"].get("name") == "process_audio_bgm"
                  and isinstance(packet["params"].get("arguments"), dict)
                  and (packet["params"]["arguments"].get("mode") == "cancel"
                       or packet["params"]["arguments"].get("execution") == "background")):
                LIFECYCLE.submit("job_controls", 1, respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") in {
                "align_edit_timeline", "extract_edit_dialogue", "match_edit_clip", "trim_segment_to_edit_frames",
                "concat_segments", "concat_edit_videos", "assemble_edit_video",
                "burn_approved_subtitles", "export_edit_subtitles",
                "episode_cleanup", "series_cleanup", "upsert_series_episode",
                "render_edit_segment", "export_video_screenshots", "process_audio_bgm",
                "interactive_drama_edit",
            }:
                LIFECYCLE.submit("media_edits", 2, respond_edit, packet)
            elif is_local_read(packet):
                LIFECYCLE.submit("local_reads", read_workers, respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") in {
                "start_video", "cancel_video", "resume_video", "review_runtime", "retry_cleanup",
                "prepare_video_watch", "authorize_video_watch", "reconcile_video_claim",
                "prepare_audio_separation_model",
            }:
                # Existing jobs have frozen plans; start/cancel/review retain FIFO ordering.
                LIFECYCLE.submit("job_controls", 1, respond, packet)
            else:
                LIFECYCLE.submit("operations", 1, respond, packet)
    finally:
        LIFECYCLE.shutdown()


if __name__ == "__main__":
    main()
