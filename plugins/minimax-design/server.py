"""Codex MCP tools for local video jobs. The worker is independent of this process."""
import json
import sys
import threading

import os
from pathlib import Path
from read_tools import LOCAL_READS
from runtime_lifecycle import LIFECYCLE

with open(os.path.join(os.path.dirname(__file__), "plugin.json"), encoding="utf-8") as manifest:
    PLUGIN_VERSION = json.load(manifest)["version"]


NATIVE_CHAT_TOOLS = {"authorize_video_watch", "prepare_video_watch"}


def dispatch(packet, *, progress=None):
    method = packet.get("method")
    params = packet.get("params", {})
    if method == "initialize":
        requested = params.get("protocolVersion")
        versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
        return {"protocolVersion": requested if requested in versions else "2025-11-25",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "minimax-design-compute", "version": PLUGIN_VERSION}}
    if method == "ping":
        return {}
    from tool_registry import TOOLS, valid_arguments
    local_notifications = os.environ.get("MINIMAX_DESIGN_LOCAL_NOTIFICATIONS") == "1"
    if method == "tools/list":
        return {"tools": [schema for name, (_, schema) in TOOLS.items()
                          if not local_notifications or name not in NATIVE_CHAT_TOOLS]}
    if method != "tools/call":
        raise NotImplementedError(method)
    try:
        name = params["name"]
        if local_notifications and name in NATIVE_CHAT_TOOLS:
            raise ValueError("This connector uses local job notifications. Use video_status or job_report.")
        tool, schema = TOOLS[name]
        args = params.get("arguments", {})
        if not valid_arguments(schema, args):
            raise ValueError("Invalid tool arguments")
        result = tool(**args)
        structured = result if isinstance(result, dict) else {"items": result}
        return {"structuredContent": structured,
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
    except Exception as error:
        return {"isError": True, "content": [{"type": "text", "text": str(error)}]}


def is_local_read(packet):
    if packet.get("method") != "tools/call":
        return True
    params = packet.get("params") or {}
    if not isinstance(params, dict):
        return False
    name = params.get("name")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    binding_read = (
        name == "prompt_asset_bindings"
        and (
            args.get("action") in ("get", "list", "history", "diff")
            or (args.get("action") == "sequence" and args.get("scenes") is None)
        )
    )
    return (name in LOCAL_READS
            or (name == "configure_runtime" and not args)
            or binding_read)


def main():
    output_lock = threading.Lock()

    def respond(packet):
        try:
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
        key = {"render_edit_segment": "output", "export_video_screenshots": "directory",
               "align_edit_timeline": "output", "concat_edit_videos": "output",
               "interactive_drama_edit": "output_zip" if isinstance(args, dict) and args.get("output_zip") else "output"}.get(params["name"])
        if key and isinstance(args, dict) and isinstance(args.get(key), str):
            try:
                identity = os.path.normcase(str(Path(args[key]).resolve()))
            except (OSError, ValueError):
                identity = args[key]
            with writes[hash(identity) % len(writes)]:
                respond(packet)
        elif params["name"] in {"render_edit_segment", "align_edit_timeline",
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
                "concat_segments", "concat_edit_videos", "burn_approved_subtitles", "export_edit_subtitles",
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
