"""Codex MCP tools for local video jobs. The worker is independent of this process."""
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import os
from pathlib import Path
from read_tools import LOCAL_READS, DESIGN_READS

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
        if params["name"] == "import_device_media" and progress is not None:
            args = {**args, "on_item": progress}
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


def is_design_read(packet):
    """Design reads can proceed while an unrelated cloud operation is pending."""
    params = packet.get("params")
    return (packet.get("method") == "tools/call" and isinstance(params, dict)
            and (params.get("name") in DESIGN_READS or params.get("name") == "ensure_design"))


def main():
    def check_update():
        import controller
        try:
            controller.check_cli_update_on_startup()
        except Exception as error:
            controller.save(controller.ROOT / "cli-update.json", {"error": str(error)})

    threading.Thread(target=check_update, daemon=True).start()
    output_lock = threading.Lock()

    def respond(packet):
        try:
            params = packet.get("params")
            meta = params.get("_meta") if isinstance(params, dict) else None
            token = meta.get("progressToken") if (isinstance(meta, dict)
                                                    and params.get("name") == "import_device_media") else None
            if isinstance(token, str) or type(token) is int:
                completed = 0

                def progress(item, result):
                    nonlocal completed
                    completed += 1
                    write({"jsonrpc": "2.0", "method": "notifications/progress",
                           "params": {"progressToken": token, "progress": completed,
                                      "message": json.dumps(item, ensure_ascii=False)}})

                result = dispatch(packet, progress=progress)
            else:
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
        key = {"render_edit_segment": "output", "confirm_rough_cut": "receipt",
               "export_video_screenshots": "directory", "align_edit_timeline": "output"}.get(params["name"])
        if key and isinstance(args, dict) and isinstance(args.get(key), str):
            try:
                identity = os.path.normcase(str(Path(args[key]).resolve()))
            except (OSError, ValueError):
                identity = args[key]
            with writes[hash(identity) % len(writes)]:
                respond(packet)
        elif params["name"] in {"preview_rough_cut", "render_edit_segment", "confirm_rough_cut", "align_edit_timeline",
                                "process_audio_bgm"}:
            respond(packet)
        else:
            with legacy_edit:
                respond(packet)

    read_workers = min(6, max(4, os.cpu_count() or 4))
    with (ThreadPoolExecutor(max_workers=1) as operations, ThreadPoolExecutor(max_workers=1) as job_controls,
          ThreadPoolExecutor(max_workers=1) as design_reads,
          ThreadPoolExecutor(max_workers=1) as batches,
          ThreadPoolExecutor(max_workers=read_workers) as local_reads, ThreadPoolExecutor(max_workers=1) as asset_reads,
          ThreadPoolExecutor(max_workers=2) as media_edits, ThreadPoolExecutor(max_workers=1) as imports):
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
                "find_local_assets", "clear_local_asset_index", "upsert_audio_assets", "scan_device_media"
            }:
                asset_reads.submit(respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") == "read_batch":
                batches.submit(respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") == "import_device_media":
                imports.submit(respond, packet)
            elif (isinstance(packet.get("params"), dict) and packet["params"].get("name") == "process_audio_bgm"
                  and isinstance(packet["params"].get("arguments"), dict)
                  and (packet["params"]["arguments"].get("mode") == "cancel"
                       or packet["params"]["arguments"].get("execution") == "background")):
                job_controls.submit(respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") in {
                "align_edit_timeline", "extract_edit_dialogue", "match_edit_clip", "trim_segment_to_edit_frames",
                "concat_segments", "burn_approved_subtitles", "export_edit_subtitles",
                "episode_cleanup", "series_cleanup", "upsert_series_episode",
                "preview_rough_cut", "confirm_rough_cut", "render_edit_segment", "export_video_screenshots",
                "process_audio_bgm",
            }:
                media_edits.submit(respond_edit, packet)
            elif is_local_read(packet):
                local_reads.submit(respond, packet)
            elif is_design_read(packet):
                design_reads.submit(respond, packet)
            elif isinstance(packet.get("params"), dict) and packet["params"].get("name") in {
                "start_video", "cancel_video", "resume_video", "review_runtime", "retry_cleanup",
                "prepare_video_watch", "authorize_video_watch", "deliver_video_to_design", "reconcile_video_claim",
                "start_device_import", "cancel_device_import", "resume_device_import", "remove_device_import_job",
                "prepare_audio_separation_model",
            }:
                # Existing jobs have frozen plans; start/cancel/review retain FIFO ordering.
                job_controls.submit(respond, packet)
            else:
                operations.submit(respond, packet)


if __name__ == "__main__":
    main()
