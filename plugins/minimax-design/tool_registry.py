"""Compute tool schemas and implementations, loaded lazily on first use."""
import time
from concurrent.futures import ThreadPoolExecutor

from read_tools import BATCHABLE, LOCAL_READS
from runtime_lifecycle import lazy

STR = {"type": "string"}
BOOL = {"type": "boolean"}
INT = {"type": "integer"}
NUM = {"type": "number"}
DICT = {"type": "object"}
MUSIC_ICON = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Absolute path to a transparent PNG. Defaults to the bundled outlined note."},
        "intervals": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number", "minimum": 0}},
            "description": "Display windows in playback-relative seconds, start included and end excluded.",
        },
        "x": {"type": "integer", "minimum": 0},
        "y": {"type": "integer", "minimum": 0, "description": "Absolute top edge in output pixels."},
        "lyric_center_y": {
            "type": "integer", "minimum": 0,
            "description": "Lyric center in output pixels. Center the note here and raise it by 4 px per 1080 px of picture height.",
        },
        "width": {
            "type": "integer", "minimum": 1,
            "description": "Optional width in output pixels. By default the image height is 32 px per 1080 px of picture height.",
        },
    },
    "required": ["intervals", "x"],
    "oneOf": [{"required": ["y"]}, {"required": ["lyric_center_y"]}],
    "additionalProperties": False,
}
CLI_TRANSPORT = {"type": "string", "enum": ["auto", "native", "configured"]}
QUEUE_HOOK = {"type": "string", "enum": ["events", "notify", "off"]}
RUNTIME_SHAPES_ENUM = ["auto", "standard", "high_mem"]
GPU_MEMORY_ENUM = ["G4", "H100", "A100", "L4", "T4"]
AUDIO_KINDS_ENUM = ["bgm", "sfx"]
SEGMENT_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}"
TEXT_LIST = {"type": "array", "items": STR}
FINGERPRINT = {"enum": ["strict", "trusted-local"]}
OBJECT_LIST = {"type": "array", "items": DICT}
WATCH_PHASES = {"type": "array", "minItems": 1, "uniqueItems": True,
                "items": {"type": "string", "enum": [
                    "awaiting_generation", "warm_idle", "review_pending", "cleanup_pending",
                    "output_ready", "sampling", "preview_ready",
                    "failed", "completed", "cancelled",
                ]}}
H3_SAMPLER_ENUM = [
    "res_multistep", "euler", "euler_ancestral", "uni_pc", "uni_pc_bh2",
    "dpmpp_2m", "dpmpp_2m_sde", "dpmpp_sde", "dpmpp_3m_sde", "heun", "deis", "lcm", "er_sde",
]
H3_SCHEDULER_ENUM = [
    "simple", "beta", "normal", "sgm_uniform", "karras", "exponential", "ddim_uniform", "linear_quadratic",
]
COMPONENT_KIND_ENUM = ["weight", "custom_node", "workflow", "engine"]


def mapping(value):
    return {"type": "object", "additionalProperties": value}


TOOLS = {}


def expose(name, handler, description, properties=None, required=()):
    TOOLS[name] = (handler, {
        "name": name, "description": description, "inputSchema": {
            "type": "object", "properties": properties or {}, "required": list(required),
            "additionalProperties": False}})
    if name in LOCAL_READS:
        TOOLS[name][1]["annotations"] = {"readOnlyHint": True}


expose("relax_dependency_status", lazy("relax_dependency", "dependency_status", "colab"),
       "Read the paired Relax Agent version, local installation and next action for this host. No network or installation.")
expose("setup_relax_dependency", lazy("relax_dependency", "setup_relax_dependency", "colab"),
       "Ensure the paired Relax Agent version for Colab. Existing older versions update automatically. When a fresh installation needs authorization, ask the user with the host questionnaire and pass authorized=true only after a positive response.",
       {"authorized": BOOL})
expose("doctor", lazy("controller", "doctor", "colab"), "Check the local Colab transport, login and runtime configuration without starting cloud compute. Live checks use the selected cli_transport.",
       {"name": STR, "live": BOOL, "cli_transport": CLI_TRANSPORT})
expose("check_colab_cli_update", lazy("controller", "check_cli_update", "colab"), "Check the upstream official Colab CLI release and validate the best available version without allocating compute.",
       {"name": STR, "cli_transport": CLI_TRANSPORT})
expose("configure_runtime", lazy("controller", "configure_runtime", "colab"), "Read or update local-only runtime settings, including preferred GPUs, ComfyUI launch options, preview method, download concurrency, review auto-release timeout, and optional pre-mounted caches.",
       {"gpus": {"type": "array", "items": STR},
        "cache_dir": STR, "drive_cache_relative": STR, "wheelhouse": STR, "offline": BOOL, "asset_workers": INT,
        "download_streams": INT, "preview_method": {"type": "string", "enum": ["none", "latent2rgb", "taesd", "auto"]},
        "hf_token_env": STR, "review_timeout_seconds": INT, "comfy_options": DICT,
        "design_executable": STR, "queue_hook": QUEUE_HOOK})
expose("colab_accounts", lazy("controller", "account", "colab"), "List, add, sign in, verify, select, rename or remove saved Colab accounts, or read usage. Use ADC file paths only; auth returns the official interactive sign-in command.",
       {"action": {"type": "string", "enum": ["list", "add", "auth", "verify", "use", "rename", "remove", "usage"]},
        "name": STR, "new_name": STR, "expected_email": STR, "credential_file": STR, "config_path": STR,
        "transport": {"enum": ["wsl", "native"]}, "cli_transport": CLI_TRANSPORT, "distribution": STR, "executable": STR})
expose("list_cards", lazy("controller", "list_cards", "colab"), "List available Colab model cards, weight variants and LoRAs.")
expose("register_card", lazy("controller", "register_card", "colab"), "Install a user-supplied local model-card JSON. No GPU is allocated.",
       {"path": STR, "replace": BOOL}, ["path"])
expose("unregister_card", lazy("controller", "unregister_card", "colab"), "Remove a custom installed model card JSON. Built-in cards cannot be removed.",
       {"card_id": STR}, ["card_id"])
expose("register_component", lazy("controller", "register_component", "colab"),
       "Register a reusable modular model-card building block: weight (safetensors/gguf/ckpt), custom_node (SHA-pinned ComfyUI node repo), workflow (ComfyUI API graph template), or engine (ComfyUI repo/fork + launch options).",
       {"kind": {"type": "string", "enum": COMPONENT_KIND_ENUM}, "component_id": STR, "spec": DICT, "replace": BOOL},
       ["kind", "component_id", "spec"])
expose("list_components", lazy("controller", "list_components", "colab"),
       "List registered modular model-card components (weights, custom_nodes, workflows, engines).",
       {"kind": {"type": "string", "enum": COMPONENT_KIND_ENUM}})
expose("unregister_component", lazy("controller", "unregister_component", "colab"),
       "Remove a registered modular component by kind and component_id.",
       {"kind": {"type": "string", "enum": COMPONENT_KIND_ENUM}, "component_id": STR},
       ["kind", "component_id"])
expose("compose_card", lazy("controller", "compose_card", "colab"),
       "Assemble and install a custom model card dynamically from registered weight, custom_node, workflow and engine components (e.g. MAGI-2, Wan, custom ComfyUI forks or GGUF models).",
       {"card_id": STR, "workflow": {"oneOf": [STR, DICT]}, "variants": OBJECT_LIST,
        "engine": {"oneOf": [STR, DICT]}, "custom_nodes": {"type": "array", "items": {"oneOf": [STR, DICT]}},
        "loras": DICT, "limits": DICT, "mode": STR, "native_h3": BOOL, "replace": BOOL},
       ["card_id", "variants"])
expose("list_loras", lazy("controller", "list_loras", "colab"), "List independently registered LoRAs with their compatible model cards and active variants.")
expose("register_lora", lazy("controller", "register_lora", "colab"), "Register a local, Hugging Face, or direct HTTPS safetensors LoRA independently of an existing native H3 model card. Compatible variants are auto-inferred from local safetensors metadata when omitted. No GPU is allocated and remote weights are not downloaded.",
       {"card_id": STR, "lora_id": STR, "variants": {"type": "array", "items": STR}, "replace": BOOL,
        "local_path": STR, "hf_repo": STR, "hf_revision": STR, "hf_file": STR, "hf_token": STR,
        "url": STR, "sha256": STR, "size_bytes": INT, "steps": INT},
       ["card_id", "lora_id"])
expose("unregister_lora", lazy("controller", "unregister_lora", "colab"), "Remove an independently registered LoRA from a card.",
       {"card_id": STR, "lora_id": STR}, ["card_id", "lora_id"])
expose("plan_video", lazy("controller", "plan_video", "colab"),
       "Freeze a local plan with assets, LoRAs, ComfyUI options and GPU candidates. All native H3 Ref2VA cards (h3-r2v and "
       "h3-r2v-1080) accept image_1..image_9, optional video_1..video_3 and optional audio_1..audio_3 references "
       "(up to 12 files total) and share compatible ref2va LoRAs. Prefer official H3 resolution presets via "
       "resolution ('480p'|'768p'|'1080p') + aspect_ratio ('16:9'|'9:16'|'1:1'|'4:3'|'3:4'|'21:9'). "
       "Supports up to 12 takes, parameter sweep grids (sweep={param: [values]}), full per-segment overrides "
       "(audio_mode, loras, steps, sampler, scheduler, resolution, denoise, continue_from, guide_video, priority), "
       "ComfyUI launch/VRAM/preview tuning (comfy_options), attach_session to reuse an existing Colab session, "
       "fallback_accounts + check_cu_before_start for multi-account resilience, and review_timeout_seconds auto-release "
       "on errors. Multi-segment batches default to native 22-frame AV-overlap continuation (previous_tail) or "
       "continuation='independent' for unrelated shots.",
       {"card": STR, "account": STR, "cli_transport": CLI_TRANSPORT,
        "runtime_shape": {"type": "string", "enum": RUNTIME_SHAPES_ENUM},
        "audio_mode": {"type": "string", "enum": ["generated", "mute"]},
        "continuation": {"type": "string", "enum": ["independent", "previous_tail"]},
        "prompt": STR,
        "resolution": {"type": "string", "enum": ["480p", "768p", "1080p"]},
        "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]},
        "width": INT, "height": INT, "seconds": NUM, "seed": INT,
        "takes": {"type": "integer", "minimum": 1, "maximum": 12},
        "sweep": mapping({"type": "array", "minItems": 1}),
        "segments": {"type": "array", "minItems": 2, "maxItems": 16, "items": {
            "type": "object", "properties": {
                "id": {"type": "string", "pattern": SEGMENT_ID_PATTERN},
                "prompt": STR, "seconds": NUM, "seed": INT,
                "continuation": {"type": "string", "enum": ["independent", "previous_tail"]},
                "continue_from": STR,
                "guide_video": STR, "guide_frame_idx": INT,
                "audio_mode": {"type": "string", "enum": ["generated", "mute"]},
                "loras": mapping(NUM),
                "steps": INT,
                "sampler": {"type": "string", "enum": H3_SAMPLER_ENUM},
                "scheduler": {"type": "string", "enum": H3_SCHEDULER_ENUM},
                "ref_image_size": {"type": "string", "enum": ["match", "max"]},
                "shift_video": NUM, "shift_audio": NUM, "denoise": NUM,
                "resolution": {"type": "string", "enum": ["480p", "768p", "1080p"]},
                "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]},
                "width": INT, "height": INT,
                "priority": {"type": "string", "enum": ["normal", "front"]},
                "references": mapping(STR),
                "design_references": mapping({"type": "object", "properties": {"project_id": STR, "version_id": STR},
                                              "required": ["project_id", "version_id"], "additionalProperties": False}),
            },
            "required": ["id", "prompt", "seconds"], "additionalProperties": False}},
        "gpus": {"type": "array", "items": {"type": "string", "enum": GPU_MEMORY_ENUM}},
        "variant": STR, "loras": mapping(NUM), "references": mapping(STR),
        "design_references": mapping({"type": "object", "properties": {"project_id": STR, "version_id": STR},
                                      "required": ["project_id", "version_id"], "additionalProperties": False}),
        "bindings": DICT, "steps": INT,
        "sampler": {"type": "string", "enum": H3_SAMPLER_ENUM},
        "scheduler": {"type": "string", "enum": H3_SCHEDULER_ENUM},
        "ref_image_size": {"type": "string", "enum": ["match", "max"]},
        "shift_video": NUM, "shift_audio": NUM, "denoise": NUM,
        "guide_video": STR, "guide_frame_idx": INT,
        "comfy_options": DICT, "download_streams": INT, "hf_token_env": STR,
        "preflight_only": BOOL, "hold_for_generation": BOOL,
        "keep_runtime": BOOL, "idle_timeout_seconds": INT, "review_timeout_seconds": INT,
        "attach_session": STR, "release_on_finish": BOOL,
        "fallback_accounts": TEXT_LIST, "check_cu_before_start": BOOL,
        "queue_hook": QUEUE_HOOK,
        "timeout_seconds": INT, "setup_timeout_seconds": INT})
expose("start_video", lazy("controller", "start_video", "colab"), "Run a frozen plan in its own Colab GPU session. Up to two jobs per account can run independently, subject to Colab capacity. Download each verified MP4 and release only this job's session.",
       {"job_id": STR, "plan_sha256": STR, "authorize_cloud": BOOL}, ["job_id", "plan_sha256", "authorize_cloud"])
expose("video_status", lazy("controller", "status", "colab"),
       "Read the local persisted status, smoothed real-time ETA (current segment & full batch remaining time, "
       "confidence, step speed and timeout risk), release receipt and verified paths, including already downloaded "
       "segments of an unfinished batch.",
       {"job_id": STR}, ["job_id"])
expose("colab_overview", lazy("colab_workflow", "colab_overview", "colab"),
       "Read local Relax readiness, account verification, model cards, LoRAs, cache settings and recent handoffs together. Does not contact Colab.",
       {"limit": INT})
expose("job_report", lazy("colab_workflow", "job_report", "colab"),
       "Report download receipts and verified provider release evidence separately. Rehash originals only when verify_outputs is requested.",
       {"job_id": STR, "verify_outputs": BOOL}, ["job_id"])
expose("prepare_video_watch", lazy("controller", "prepare_video_watch", "colab"),
       "Prepare native current-chat notifications for selected video job phases using Relax Agent. "
       "Pass the returned watch_id and config SHA to the host's kaggle_stage_watch start action.",
       {"job_id": STR, "watch_id": STR, "thread_id": STR, "authorization_receipt": STR,
        "phases": WATCH_PHASES,
        "workspace": STR, "interval_seconds": INT, "deadline_seconds": INT, "stalled_seconds": INT},
       ["job_id", "watch_id", "thread_id", "authorization_receipt", "phases"])
expose("authorize_video_watch", lazy("colab_workflow", "authorize_video_watch", "colab"),
       "Record an explicit human grant for this exact host thread and freeze the watch. Use the user's actual words. Does not start or deliver the watch.",
       {"job_id": STR, "watch_id": STR, "thread_id": STR, "phases": WATCH_PHASES, "user_request": STR,
        "authorization_source": {"enum": ["user_message", "questionnaire"]},
        "workspace": STR, "interval_seconds": INT, "deadline_seconds": INT, "stalled_seconds": INT},
       ["job_id", "watch_id", "thread_id", "phases", "user_request", "authorization_source"])
expose("trim_segment_to_edit_frames", lazy("h3_posts", "trim_segment_to_edit_frames", "edit"),
       "Render one exact H3 segment from its verified original and frozen edit_frames into a new MP4 with a local edit receipt.",
       {"job_id": STR, "segment_id": STR, "take": INT, "output": STR}, ["job_id", "segment_id", "output"])
expose("concat_segments", lazy("h3_posts", "concat_segments", "edit"),
       "Join verified originals from one H3 take in frozen or explicitly supplied order. Automatically trims anchored "
       "AV-overlap prefix frames and applies a 25ms sample-aligned audio crossfade across overlap seams (override via crossfade_ms). "
       "Returns exact edits, audio checks and seam measurements.",
       {"job_id": STR, "output": STR, "take": INT, "order": TEXT_LIST, "crossfade_ms": INT}, ["job_id", "output"])
expose("cancel_video", lazy("controller", "cancel_video", "colab"),
       "Cancel one owned run. By default (keep_runtime=false) stops and releases its exact Colab VM immediately and "
       "automatically stops any Relax stage_watch watchers bound to this job (disable via stop_watches=false). "
       "Pass keep_runtime=true to interrupt ONLY the active ComfyUI sampling while keeping the allocated VM, ComfyUI "
       "server and loaded model weights warm in warm_idle (auto-releases after idle_timeout_seconds, default 1800s) so "
       "you can push revised prompts/segments/references via resume_video without requeuing.",
       {"job_id": STR, "keep_runtime": BOOL, "idle_timeout_seconds": INT, "stop_watches": BOOL}, ["job_id"])
expose("update_video_timeout", lazy("controller", "update_video_timeout", "colab"),
       "Dynamically extend or adjust timeout on a planned or live running Colab video job (up to 86400s) without "
       "altering its frozen plan_sha256. Pushes the updated deadline to both the local monitor and the live Colab VM.",
       {"job_id": STR, "timeout_seconds": INT, "extend_seconds": INT, "reason": STR}, ["job_id"])
expose("audit_video_claims", lazy("controller", "audit_video_claims", "colab"),
       "Inspect local Colab capacity and terminal jobs with still-active claims for one saved plan.",
       {"job_id": STR}, ["job_id"])
expose("reconcile_video_claim", lazy("controller", "reconcile_video_claim", "colab"),
       "Reconcile the exact terminal job's internal claim after a fresh Colab absence check. Never stops a session.",
       {"job_id": STR, "claim_id": STR, "confirm": BOOL}, ["job_id", "claim_id", "confirm"])
expose("review_runtime", lazy("controller", "review_runtime", "colab"), "Inspect a retained failed Colab runtime, record a decision to keep it, or release it after review.",
       {"job_id": STR, "action": {"type": "string", "enum": ["inspect", "keep", "release"]}, "reason": STR},
       ["job_id", "action"])
expose("resume_video", lazy("controller", "resume_video", "colab"),
       "Submit or hot-swap a frozen replacement plan (new prompts, segments, continuation, references, LoRAs, "
       "or even another card/resolution/variant) onto an existing live Colab VM. Works in awaiting_generation, warm_idle, "
       "OR directly mid-sampling/generating. Pass allow_modified_plan=true in review_pending to recover from OOM/bad-prompt "
       "errors on the same retained VM with a fixed plan.",
       {"job_id": STR, "plan_job_id": STR, "plan_sha256": STR, "authorize_cloud": BOOL,
        "keep_runtime": BOOL, "extend_seconds": INT, "allow_modified_plan": BOOL},
       ["job_id", "plan_job_id", "plan_sha256", "authorize_cloud"])
expose("patch_video", lazy("controller", "patch_video", "colab"),
       "One-call clone + partial patch (prompt, seed, loras, resolution/aspect_ratio 480p->1080p promote, card, "
       "segment_patches, comfy_options) of a previous plan. When authorize_cloud=true and the original VM is live "
       "(generating/sampling/warm_idle/awaiting_generation/review_pending), hot-swaps directly onto that same VM.",
       {"job_id": STR, "authorize_cloud": BOOL, "resume": BOOL, "keep_runtime": BOOL, "extend_seconds": INT,
        "segment_patches": mapping(DICT),
        "card": STR, "variant": STR, "prompt": STR, "seconds": NUM, "seed": INT,
        "resolution": {"type": "string", "enum": ["480p", "768p", "1080p"]},
        "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]},
        "width": INT, "height": INT, "takes": INT, "audio_mode": {"type": "string", "enum": ["generated", "mute"]},
        "continuation": {"type": "string", "enum": ["independent", "previous_tail"]},
        "loras": mapping(NUM), "references": mapping(STR), "segments": OBJECT_LIST,
        "steps": INT, "sampler": {"type": "string", "enum": H3_SAMPLER_ENUM},
        "scheduler": {"type": "string", "enum": H3_SCHEDULER_ENUM},
        "denoise": NUM, "comfy_options": DICT, "timeout_seconds": INT},
       ["job_id"])
expose("control_video_queue", lazy("controller", "control_video_queue", "colab"),
       "Live mid-batch ComfyUI queue control on a running job without restarting the batch: "
       "action='skip_segment' interrupts only the active segment and continues to the next segment; "
       "action='delete_segments' drops queued future segment IDs; "
       "action='append_segments' uploads any new references and appends new segment(s) onto the live batch.",
       {"job_id": STR, "action": {"type": "string", "enum": ["skip_segment", "delete_segments", "append_segments"]},
        "segment_ids": TEXT_LIST, "segments": OBJECT_LIST},
       ["job_id", "action"])
expose("retry_cleanup", lazy("controller", "retry_cleanup", "colab"), "Recover and release the exact owned session from an unresolved or interrupted job.",
       {"job_id": STR}, ["job_id"])
expose("design_projects", lazy("design_bridge", "list_projects", "design"), "Read the local MiniMax Design project list.")
expose("ensure_design", lazy("design_bridge", "ensure_design", "design"),
       "Start the installed local MiniMax Design app when needed, wait for its MCP, verify list_projects, and optionally open/switch to a target project by project_id or project_name.",
       {"project_id": STR, "project_name": STR})
expose("list_task_handoffs", lazy("design_bridge", "list_handoffs", "design"),
       "Find recent Design handoffs and Colab jobs from any MCP client using the same local state directory.",
       {"limit": INT})
expose("design_asset_search", lazy("design_bridge", "design_asset_search", "design"),
       "Search compositions and their member names in one Design project. Keep filters unchanged when following nextCursor.",
       {"project_id": STR, "text": STR, "type": STR, "attributes": mapping(STR),
        "lifecycle": {"type": "array", "items": {"enum": ["active", "archived", "deleted"]}},
        "order": {"type": "object", "properties": {"by": {"enum": ["createdAt", "updatedAt", "position"]},
                  "direction": {"enum": ["asc", "desc"]}}, "required": ["by", "direction"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50}, "cursor": STR}, ["project_id"])
expose("design_asset_members", lazy("design_bridge", "design_asset_members", "design"),
       "Read composition members in one project, batching native reads, following member cursors and preserving per-item results in input order.",
       {"project_id": STR, "composition_ids": TEXT_LIST}, ["project_id", "composition_ids"])
expose("probe_edit_media", lazy("media_tools", "probe_edit_media", "edit"),
       "Read a local media file's duration, stream start times, stream indices, codecs, dimensions and frame rates "
       "without modifying it. Accepts an absolute path. Uses PyAV when ffprobe is unavailable.",
       {"source": STR}, ["source"])
expose("align_edit_timeline", lazy("media_tools", "align_timeline", "edit"),
       "Reuse approved local dialogue and BGM timings on another cut of the same source. "
       "Uses original media, edit cuts, and optionally an existing clip match. "
       "Follow-picture keeps source music phase. Continuous keeps the music bed playing through cuts. "
       "Writes a new JSON result only when output is provided.",
       {"project": STR, "reference_project": STR, "tracks": {"enum": ["dialogue", "bgm", "both"]},
        "captions": mapping(STR), "matched_source": STR, "matched_receipt": STR,
        "music_mode": {"enum": ["follow-picture", "continuous"]},
        "music_projects": {"type": "array", "items": STR}, "output": STR}, ["project"])
expose("extract_edit_dialogue", lazy("media_tools", "extract_dialogue", "edit"),
       "Transcribe local original audio using an existing faster-whisper model, with cached source timings. "
       "Use a Markdown script or storyboard for dialogue text and search windows. "
       "Returns a draft and discrepancies for review before subtitle approval.",
       {"source": STR, "model": STR, "cache": STR, "script": STR, "audio_stream": INT,
        "language": STR, "review": {"type": "array", "items": {"type": "array", "minItems": 2,
                                                    "maxItems": 2, "items": NUM}}},
       ["source", "model", "cache"])
expose("match_edit_clip", lazy("media_tools", "match_clip", "edit"),
       "Find the time range of a single original-speed clip in its original video using a unique audio match. "
       "Saves a local receipt that align_edit_timeline can reuse. For multi-cut exports, use the recorded cut list.",
       {"source": STR, "clip": STR, "receipt": STR}, ["source", "clip", "receipt"])
expose("export_video_screenshots", lazy("media_tools", "export_video_screenshots", "edit"),
       "Export native-resolution lossless PNG screenshots from a local video. Provide either zero-based original "
       "frame numbers or seconds from the first displayed picture. Frames export directly; times return neighboring "
       "candidates with original frame numbers and presentation times for visual review; select a frame and call again. "
       "Default 8-bit PNG is lossless after quantization; 16-bit is available on request. Verified D-Log uses its Rec.709 LUT by default; "
       "set auto_dlog=false to keep recorded color, or supply a matching absolute dlog_lut. "
       "Set accurate_preview=true to apply the LUT at original resolution before resizing candidates.",
       {"source": STR, "directory": STR,
        "frames": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 0}},
        "times": {"type": "array", "minItems": 1, "items": {"type": "number", "minimum": 0}},
        "dlog_lut": STR, "auto_dlog": BOOL, "fingerprint": FINGERPRINT,
        "preview_width": {"type": "integer", "minimum": 64, "maximum": 3840}, "accurate_preview": BOOL,
        "bit_depth": {"type": "integer", "enum": [8, 16]}}, ["source", "directory"])
expose("preview_rough_cut", lazy("media_tools", "preview_rough_cut", "edit"),
       "Export every original presentation frame in two windows around approximate cut points in seconds. "
       "Default window is ±0.2 s per point. Writes frame images, contact sheets and a source-bound review receipt "
       "to a separate local edit directory. Show the frames to the user for selection. Verified DJI Pocket 4 D-Log "
       "uses the installed official LUT automatically. The optional dlog_lut specifies a matching LUT explicitly; "
       "the confirmed export reuses the exact LUT bound during preview. Set accurate_preview=true to grade "
       "before resizing the preview frames, or auto_dlog=false to retain recorded color.",
       {"source": STR, "edit_directory": STR, "start": NUM, "end": NUM,
        "radius": {"type": "number", "exclusiveMinimum": 0, "maximum": 2},
        "width": {"type": "integer", "minimum": 64, "maximum": 1920},
        "dlog_lut": STR, "auto_dlog": BOOL, "fingerprint": FINGERPRINT, "accurate_preview": BOOL},
       ["source", "edit_directory", "start", "end"])
expose("probe_edit_color", lazy("media_tools", "probe_edit_color", "edit"),
       "Read the original file's capture color mode. Recognizes verified DJI Pocket 4 firmware and its metadata "
       "signatures; unverified files return unknown. Does not edit or export media.",
       {"source": STR}, ["source"])
expose("render_edit_segment", lazy("media_tools", "render_edit_segment", "edit"),
       "Render one silent picture segment from an original before assembling a mixed edit. "
       "Automatically restore verified D-Log with the matched local LUT before encoding; normal, unknown, "
       "and previously rendered sources keep their color. Set auto_dlog=false to preserve the recording color "
       "or pass an explicit matching .cube for other confirmed Log sources. Mix the original audio separately.",
       {"source": STR, "output": STR, "start": NUM, "duration": NUM, "cache": STR, "encoder": STR,
        "dlog_lut": STR, "auto_dlog": BOOL, "fingerprint": FINGERPRINT}, ["source", "output"])
expose("concat_edit_videos", lazy("media_tools", "concat_edit_videos", "edit"),
       "Join two or more local MP4 clips with zero re-encoding when compatible, or automatically re-encode ONLY "
       "mismatched clip(s) (e.g. different H.264 profile/level/SPS-PPS or invalid color=0 tags) to match the untouched "
       "anchor clip while preventing file-size bloat and verifying total decoded frames.",
       {"sources": TEXT_LIST, "output": STR, "anchor_index": INT, "encoder": STR},
       ["sources", "output"])
expose("confirm_rough_cut", lazy("media_tools", "confirm_rough_cut", "edit"),
       "After the user selects frame numbers from both rough-cut review windows, record their exact request "
       "and render a new local MP4 with the original audio. Both selected frames are retained. "
       "Writes an edit project bound to the original SHA-256.",
       {"receipt": STR, "start_frame": INT, "end_frame": INT, "user_request": STR, "fingerprint": FINGERPRINT},
       ["receipt", "start_frame", "end_frame", "user_request"])
expose("upsert_audio_assets", lazy("audio_library", "upsert_audio_assets", "edit"),
       "Register existing local BGM and sound effects in an edit-audio-library.json file. "
       "Each asset needs an absolute path and kind (bgm or sfx), with optional title, artist, origin, tags and absolute stream index. "
       "Record where the file came from as origin when known. No media files are copied or moved.",
       {"index": STR, "assets": {"type": "array", "minItems": 1, "items": {
           "type": "object", "properties": {"path": STR, "kind": {"enum": AUDIO_KINDS_ENUM},
               "title": {"type": ["string", "null"]}, "artist": {"type": ["string", "null"]},
               "origin": {"type": ["string", "null"]}, "tags": TEXT_LIST, "stream": INT},
           "required": ["path", "kind"], "additionalProperties": False}}}, ["index", "assets"])
expose("find_audio_assets", lazy("audio_library", "find_audio_assets", "edit"),
       "Search a local audio library by kind, text or exact tags. Use the asset ID to verify its file hash "
       "and obtain a source record for edit-project.json. Reports missing or changed files.",
       {"index": STR, "kind": {"enum": AUDIO_KINDS_ENUM}, "query": STR, "tags": TEXT_LIST,
        "asset_id": STR, "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "offset": {"type": "integer", "minimum": 0}}, ["index"])
expose("episode_cleanup", lazy("cleanup_tools", "episode_cleanup", "edit"),
       "List or preview registered episode intermediate cleanup. Apply only for the user's chosen final, its preview ID and explicit confirmation.",
       {"project": STR, "action": {"enum": ["list", "preview", "apply"]}, "final": STR,
        "preview_id": STR, "confirm": BOOL}, ["project"])
expose("series_index", lazy("episode_index", "series_index", "edit"),
       "Read a local series index. Find an episode or its registered script/project, surrounding episodes, season files, and adjacent seasons without moving cleanup progress.",
       {"index": STR, "episode": STR, "season": INT, "before": INT, "after": INT,
        "kind": {"enum": ["regular", "special"]}, "query": STR, "file_kind": STR}, ["index"])
expose("upsert_series_episode", lazy("episode_index", "upsert_series_episode", "edit"),
       "Register or update one episode, its story order and linked files. IDs are stable. Omit unconfirmed season numbers or set position_confirmed=false when order is uncertain.",
       {"index": STR, "episode": DICT}, ["index", "episode"])
expose("series_cleanup", lazy("series_cleanup", "series_cleanup", "edit"),
       "Preview or schedule approved intermediate-only cleanup, or advance the regular editing cursor when the next episode actually starts. Reads are side-effect free. Schedule requires the user's explicit approval of the exact preview and final. Advance executes only due scheduled previews.",
       {"index": STR, "action": {"enum": ["status", "preview", "schedule", "advance", "cancel"]},
        "episode": STR, "final": STR, "preview_id": STR, "user_request": STR, "confirm": BOOL}, ["index"])
expose("split_storyboard", lazy("editorial_tools", "split_storyboard", "editorial"),
       "Split a structured storyboard at absolute millisecond cuts. Preserve original text and IDs; convert shot and event intervals into the segment's clock.",
       {"mother": DICT, "cuts": {"type": "array", "items": INT}}, ["mother", "cuts"])
expose("verify_split", lazy("editorial_tools", "verify_split", "editorial"),
       "Compare independent storyboard segments with the canonical split of the current mother storyboard and report changed or missing segments.",
       {"mother": DICT, "cuts": {"type": "array", "items": INT}, "segments": OBJECT_LIST},
       ["mother", "cuts", "segments"])
expose("sync_storyboard_splits", lazy("editorial_tools", "sync_storyboard_splits", "editorial"),
       "Rebuild all named timeline layouts from the same reviewed mother storyboard, keeping a common fingerprint.",
       {"mother": DICT, "layouts": mapping({"type": "array", "items": INT})}, ["mother", "layouts"])
expose("sync_markdown_storyboard", lazy("editorial_tools", "sync_markdown_storyboard", "editorial"),
       "Verify or synchronize matching timed rows across a Markdown mother storyboard and its segments. "
       "Each segment has an absolute path, a zero-based mother section and a section-relative start_ms. "
       "Preview exact edits before applying their preview_sha256.",
       {"mother": STR, "segments": OBJECT_LIST, "edits": OBJECT_LIST, "preview_sha256": STR},
       ["mother", "segments"])
expose("propose_prompt_patches", lazy("editorial_tools", "propose_prompt_patches", "editorial"),
       "Save identified minimal prompt replacements against the exact current source. Does not edit it.",
       {"source": STR, "proposals": OBJECT_LIST}, ["source", "proposals"])
expose("approve_prompt_patches", lazy("editorial_tools", "approve_prompt_patches", "editorial"),
       "Record the exact human approval and selected proposal item IDs.",
       {"proposal_id": STR, "approved_ids": TEXT_LIST, "user_request": STR},
       ["proposal_id", "approved_ids", "user_request"])
expose("apply_prompt_patches", lazy("editorial_tools", "apply_prompt_patches", "editorial"),
       "Apply recorded approved changes only to a new file, after rechecking the source fingerprint.",
       {"proposal_id": STR, "output": STR}, ["proposal_id", "output"])
expose("review_dialogue_draft", lazy("editorial_tools", "review_dialogue_draft", "editorial"),
       "Identify draft dialogue discrepancies and return a fingerprint for explicit review decisions.",
       {"draft": STR}, ["draft"])
expose("approve_dialogue_draft", lazy("editorial_tools", "approve_dialogue_draft", "editorial"),
       "Write approved dialogue cue data after the user resolves the reported discrepancy IDs.",
       {"draft": STR, "review_sha256": STR, "decisions": OBJECT_LIST, "user_request": STR, "output": STR},
       ["draft", "review_sha256", "decisions", "user_request", "output"])
expose("approve_subtitle_export", lazy("editorial_tools", "approve_subtitle_export", "editorial"),
       "Record human approval of this exact ASS file, source video, and optional music icon after preview review.",
       {"source": STR, "ass": STR, "user_request": STR, "output": STR, "dialogue_approval": STR,
        "music_icon": MUSIC_ICON},
       ["source", "ass", "user_request", "output"])
expose("burn_approved_subtitles", lazy("editorial_tools", "burn_approved_subtitles", "edit"),
       "Verify the approved ASS, source and optional music icon, then burn the approved overlays into a new MP4.",
       {"source": STR, "ass": STR, "approval": STR, "output": STR, "encoder": STR, "video_stream": INT},
       ["source", "ass", "approval", "output"])
expose("export_edit_subtitles", lazy("media_tools", "export_subtitles", "edit"),
       "Burn a prepared ASS or SSA into a new local MP4 on the user's request to add subtitles. "
       "Keep the original audio stream and record the request separately from exact-text approval. "
       "An optional standalone music note can appear during multiple windows without a song title.",
       {"source": STR, "ass": STR, "output": STR, "user_request": STR, "encoder": STR, "video_stream": INT,
        "music_icon": MUSIC_ICON},
       ["source", "ass", "output", "user_request"])

expose("scan_device_media", lazy("device_import", "scan_device_media", "device"),
       "Read an explicit mounted camera, card or media directory. List supported originals, sizes, "
       "and date totals before choosing what to import. Pass dates as YYYY-MM-DD to narrow results. "
       "Does not copy or modify media.",
       {"source": STR, "dates": TEXT_LIST}, ["source"])
expose("import_device_media", lazy("device_import", "import_device_media", "device"),
       "Copy original media from an explicit mounted camera, card or media folder to a local project folder. "
       "Recursively find media and skip exact copies already in the destination or imported earlier in the batch. "
       "Specify a device label to group under destination/device/原片/YYYY-MM-DD and create a sibling 剪辑 directory. "
       "Uses the DJI filename recording date when available and last modified date otherwise. "
       "Supply dates in YYYY-MM-DD format to copy only the chosen dates. "
       "Pass allowed_paths from the scan result to import an exact selection. Set pipeline=true to overlap I/O. "
       "Use an MCP progress token to receive per-file updates. Returns local paths and leaves originals intact.",
       {"source": STR, "destination": STR, "device": STR, "dates": TEXT_LIST, "allowed_paths": TEXT_LIST,
        "pipeline": BOOL}, ["source", "destination"])
expose("start_device_import", lazy("device_import_jobs", "start_device_import", "device"),
       "Start a detached, resumable local copy from a mounted camera, card or media directory. "
       "Returns a job ID immediately. Defaults to a bounded transfer pipeline. "
       "Use device_import_status for progress; the job survives the MCP connection ending.",
       {"source": STR, "destination": STR, "device": STR, "dates": TEXT_LIST, "allowed_paths": TEXT_LIST,
        "pipeline": BOOL}, ["source", "destination"])
expose("device_import_status", lazy("device_import_jobs", "device_import_status", "device"),
       "Read a local import's durable progress and events. Pass the previous next_cursor as since to read newer events.",
       {"job_id": STR, "since": {"type": "integer", "minimum": 0}}, ["job_id"])
expose("cancel_device_import", lazy("device_import_jobs", "cancel_device_import", "device"),
       "Request a local device import to stop. Verified files already published are kept for resume.",
       {"job_id": STR}, ["job_id"])
expose("resume_device_import", lazy("device_import_jobs", "resume_device_import", "device"),
       "Continue a cancelled, failed or interrupted local import using its saved selection and verified file receipts.",
       {"job_id": STR}, ["job_id"])
expose("remove_device_import_job", lazy("device_import_jobs", "remove_device_import_job", "device"),
       "Remove the local control state of a terminal device import. Published media is kept.",
       {"job_id": STR}, ["job_id"])
expose("find_local_assets", lazy("local_assets", "search", "edit"),
       "Find media and documents by filename prefix in a specified local folder tree. First use builds a local index. "
       "Use scanned_at/refresh_recommended to assess freshness. Raise scan budgets for large roots or select a subfolder. "
       "Use refresh after filesystem changes, and follow nextCursor with the same root and prefix.",
       {"root": STR, "prefix": STR, "refresh": BOOL, "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "cursor": STR, "max_entries": {"type": "integer", "minimum": 1},
        "scan_timeout_seconds": {"type": "integer", "minimum": 1}}, ["root"])
expose("clear_local_asset_index", lazy("local_assets", "clear_index", "edit"),
       "Reclaim the plugin's rebuildable local index for one directory. Original assets stay in place. "
       "The next search without a cursor rebuilds the inventory.", {"root": STR}, ["root"])
expose("find_design_tasks", lazy("design_bridge", "project_tasks", "design"),
       "Read tasks in one Design project; pass nextCursor unchanged with the same filters.",
       {"project_id": STR, "limit": {"type": "integer", "minimum": 1, "maximum": 50}, "cursor": STR,
        "status": {"type": "array", "items": {"enum": ["accepted", "running", "waiting_user", "unknown",
                                                     "completed", "failed", "cancelled"]}},
        "operation": {"type": "array", "items": {"enum": ["generate_image", "generate_video",
                                                          "generate_speech", "generate_music"]}},
        "resource_id": STR, "composition_id": STR}, ["project_id"])
expose("continue_design_task", lazy("design_bridge", "continue_task", "design"),
       "Record the original project and task IDs for handoff, then inspect the same task and its recovery actions. Set wait for one provider wait on that task.",
       {"project_id": STR, "task_id": STR, "wait": BOOL}, ["project_id", "task_id"])
expose("recover_design_task", lazy("design_bridge", "recover_design_task", "design"),
       "Verify and record one exact Design task by ID or by the original session plus tool call or user message. Return ambiguous candidates without recording them.",
       {"project_id": STR, "task_id": STR, "session_id": STR, "tool_use_id": STR, "user_message_id": STR},
       ["project_id"])
expose("place_design_asset", lazy("design_bridge", "place_design_asset", "design"),
       "Place a confirmed current Design asset version in an existing composition by reference, without copying its file. "
       "Retry an unknown result with the same arguments.",
       {"project_id": STR, "composition_id": STR, "version_id": STR, "role": STR},
       ["project_id", "composition_id", "version_id", "role"])
expose("read_design_workflow", lazy("design_bridge", "read_workflow", "design"), "Read a real Design ComfyUI node's draft and model preflight.",
       {"project_id": STR, "source_node_id": STR}, ["project_id", "source_node_id"])
expose("deliver_video_to_design", lazy("design_bridge", "deliver_video", "design"), "Import a verified MP4 up to 50 MiB into Design. Supply segment_id when importing a specific batch segment.",
       {"job_id": STR, "project_id": STR, "composition_id": STR, "name": STR, "segment_id": STR},
       ["job_id", "project_id", "composition_id", "name"])
expose("deliver_asset_to_design", lazy("design_bridge", "deliver_asset_to_design", "design"),
       "Import one or more local images, audio or video files (up to 50 MiB each) into a Design project and optional "
       "canvas composition. Automatically wakes Design, opens closed projects (avoiding PROJECT_NOT_OPEN), fixes "
       "mismatched image extensions from magic bytes, and cleans up staging copies after verified read-back.",
       {"project_id": STR, "paths": TEXT_LIST, "composition_id": STR, "composition_name": STR,
        "role": STR, "names": TEXT_LIST},
       ["project_id", "paths"])
expose("audio_separation_status", lazy("audio_separation", "audio_separation_status", "audio"),
       "Read-only cross-platform probe for both fast (UVR-MDX-NET) and high-quality (Bandit-v2 DnR v3 + BS-RoFormer) "
       "audio separation readiness: Python interpreter, dependencies, model integrity, honest active accelerator backend "
       "(CPU/CUDA/ROCm/DirectML/CoreML/MPS), recommended defaults, or detached background job progress when job_id is supplied. "
       "Runs in an isolated short-lived subprocess and never downloads or retains resident memory.",
       {"job_id": STR, "model_path": STR,
        "engine": {"type": "string", "enum": ["auto", "onnxruntime", "sherpa_onnx"]},
        "provider": {"type": "string", "enum": ["auto", "cpu", "cuda", "dml", "coreml", "rocm", "openvino"]},
        "refresh": BOOL})
expose("prepare_audio_separation_model", lazy("audio_separation", "prepare_audio_separation_model", "audio"),
       "Check, adopt an existing verified local file, or download the UVR-MDX-NET-Voc_FT.onnx separation model (~63.7 MiB) "
       "into the canonical ~/.minimax-design/models/audio-separation/ directory. Pass source_path to adopt/hardlink/register "
       "an existing local copy without downloading. Never downloads without authorized=true; when unauthorized, returns mirrors, "
       "exact byte size and SHA-256 so the user can approve first. Authorized downloads support HTTP Range resume, mirror fallback, "
       "SHA-256 verification and atomic install.",
       {"authorized": BOOL, "model_dir": STR,
        "source_path": STR,
        "adopt_mode": {"type": "string", "enum": ["hardlink", "copy", "register"]},
        "mirror": {"type": "string", "enum": ["github_release", "hf_mirror", "huggingface"]},
        "force": BOOL})
expose("process_audio_bgm", lazy("audio_separation", "process_audio_bgm", "audio"),
       "Unified cross-platform audio workflow with fast (default UVR-MDX-NET) and high-quality (Bandit-v2 DnR v3 + BS-RoFormer "
       "native Speech/SFX/Music 3-stem, via local CUDA/ROCm/MPS/CPU or free Kaggle GPU) quality tiers. Supports separation "
       "(mode='separate'), region BGM removal preserving SFX (mode='remove_bgm'), streaming BGM replacement with optional "
       "zero-reencode video remux & spatial/acoustic automation (mode='replace_bgm'), fast BGM mixing (mode='mix_bgm'), or "
       "cancelling background jobs (mode='cancel'). Every inference stage runs in an isolated subprocess and releases VRAM/RAM immediately.",
       {"mode": {"type": "string", "enum": ["separate", "remove_bgm", "replace_bgm", "mix_bgm", "cancel"]},
        "quality": {"type": "string", "enum": ["fast", "high"]},
        "compute_target": {"type": "string", "enum": ["local", "kaggle"]},
        "authorized": BOOL,
        "kaggle_slug": STR,
        "model_preset": {"type": "string", "enum": ["cinematic_ensemble", "bandit_v2_only"]},
        "speech_duck_db": NUM,
        "automation_json": STR,
        "source": STR, "output": STR, "vocals_output": STR, "accompaniment_output": STR,
        "sfx_output": STR, "bgm_output": STR, "separate_sfx": BOOL,
        "clean_audio": STR, "output_video": STR,
        "video_audio_codec": {"type": "string", "enum": ["auto", "aac", "pcm_s24le", "flac"]},
        "start": NUM, "end": NUM, "audio_stream": INT,
        "bit_depth": {"type": "integer", "enum": [16, 24, 32]},
        "preserve_channels": BOOL,
        "execution": {"type": "string", "enum": ["auto", "sync", "background"]},
        "job_id": STR, "overwrite": BOOL,
        "engine": {"type": "string", "enum": ["auto", "onnxruntime", "sherpa_onnx"]},
        "provider": {"type": "string", "enum": ["auto", "cpu", "cuda", "dml", "coreml", "rocm", "openvino"]},
        "num_threads": INT, "chunk_seconds": NUM, "overlap_seconds": NUM, "model_path": STR,
        "sfx_gain": NUM, "harmonic_weight": NUM, "crossfade_seconds": NUM,
        "new_bgm_path": STR, "bgm_gain_db": NUM, "voice_gain_db": NUM,
        "bgm_start": NUM, "bgm_fade_in": NUM, "bgm_fade_out": NUM,
        "bgm_loop": BOOL, "bgm_region_only": BOOL,
        "auto_align_bgm": BOOL, "bgm_headroom_db": NUM,
        "reference_bgm_path": STR, "reference_bgm_db": NUM, "bgm_loudness_group": STR,
        "use_stem_cache": BOOL, "reuse_stems_dir": STR},
       ["mode"])



expose("prompt_asset_bindings", lazy("prompt_bindings", "prompt_asset_bindings", "editorial"),
       "Manage cross-agent JSON manifests (<name>.assets.json), revision snapshots (.doc-revisions/), "
       "iteration lifecycle (active/draft/superseded/discarded), fast diffs, and scene/segment sequence chains "
       "(prompt-sequence.json) for scripts and storyboard prompts. "
       "action='bind' saves ordered @图片N/@视频N/@音频N local files & Design IDs and snapshots the prompt; "
       "action='snapshot' records a named version snapshot for a script or prompt with a change summary; "
       "action='mark' updates lifecycle status (e.g. discarded/superseded) without re-sending assets; "
       "action='history' returns the full revision timeline; "
       "action='diff' diffs any two revisions (v1..vN/live) or two files (compare_path) with changed shots/sections & asset diffs; "
       "action='sequence' writes or reads ordered scenes and 15s/30s sub-segments in prompt-sequence.json and back-links prev/next; "
       "action='get' reads bindings with live drift & discarded-version warnings; "
       "action='list' scans a directory (hiding discarded/superseded by default, ordered by scene/segment); "
       "action='pack' builds one <=1800px labeled JPEG contact sheet of bound images.",
       {"action": {"type": "string", "enum": ["bind", "snapshot", "mark", "history", "diff", "sequence", "get", "list", "pack"]},
        "prompt_path": STR,
        "directory": STR,
        "assets": {"type": "array", "minItems": 1, "items": {
            "type": "object",
            "properties": {
                "slot": {"type": "integer", "minimum": 1},
                "tag": STR,
                "kind": {"type": "string", "enum": ["image", "video", "audio"]},
                "role": STR,
                "character": STR,
                "path": STR,
                "asset_name": STR,
                "design_project_id": STR,
                "design_project_name": STR,
                "composition_id": STR,
                "resource_id": STR,
                "version_id": STR,
                "notes": STR,
            },
            "additionalProperties": False,
        }},
        "project_id": STR,
        "project_name": STR,
        "episode": STR,
        "notes": STR,
        "updated_by": STR,
        "doc_kind": {"type": "string", "enum": ["prompt", "script"]},
        "summary": STR,
        "lifecycle": {"type": "string", "enum": ["active", "draft", "superseded", "discarded"]},
        "superseded_by": STR,
        "discard_reason": STR,
        "supersede_paths": {"type": "array", "items": STR},
        "from_rev": STR,
        "to_rev": STR,
        "compare_path": STR,
        "context_lines": {"type": "integer", "minimum": 0, "maximum": 10},
        "scenes": {"type": "array", "minItems": 1, "items": {
            "type": "object",
            "properties": {
                "scene": {"type": "integer", "minimum": 1},
                "title": STR,
                "mother_path": STR,
                "segments": {"type": "array", "minItems": 1, "items": {
                    "type": "object",
                    "properties": {
                        "path": STR,
                        "label": STR,
                        "duration_s": {"type": "number", "exclusiveMinimum": 0},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                }},
            },
            "required": ["segments"],
            "additionalProperties": False,
        }},
        "mother_path": STR,
        "verify_hash": BOOL,
        "recursive": BOOL,
        "include_discarded": BOOL,
        "output_path": STR,
        "cols": {"type": "integer", "minimum": 1, "maximum": 8},
        "max_side": {"type": "integer", "minimum": 480, "maximum": 1920}},
       ["action"])


def valid_arguments(schema, arguments):
    spec = schema["inputSchema"]
    return (isinstance(arguments, dict) and not arguments.keys() - spec["properties"].keys()
            and not set(spec["required"]) - arguments.keys())


def read_batch(operations, stop_on_error=False):
    """Keep result order stable. Fail-fast requests never start later operations."""
    if not isinstance(operations, list) or not 1 <= len(operations) <= 20:
        raise ValueError("operations must contain 1 to 20 reads")
    if type(stop_on_error) is not bool:
        raise ValueError("stop_on_error must be boolean")
    def run(item):
        index, operation = item
        name = operation.get("tool") if isinstance(operation, dict) else None
        entry = {"index": index, "tool": name}
        start = time.perf_counter()
        try:
            if not isinstance(name, str) or name not in BATCHABLE:
                raise ValueError("Not a batchable read tool")
            handler, schema = TOOLS[name]
            args = operation.get("arguments", {})
            if operation.keys() - {"tool", "arguments"} or not valid_arguments(schema, args):
                raise ValueError("Invalid tool arguments")
            entry.update(ok=True, result=handler(**args))
        except Exception as error:
            entry.update(ok=False, error=str(error))
        entry["ms"] = round((time.perf_counter() - start) * 1000, 1)
        return entry

    results = []
    if stop_on_error or len(operations) == 1:
        for item in enumerate(operations):
            entry = run(item)
            results.append(entry)
            if stop_on_error and not entry["ok"]:
                break
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(operations))) as readers:
            results = list(readers.map(run, enumerate(operations)))
    return {"results": results, "count": len(results), "requested": len(operations)}


expose("read_batch", read_batch,
       "Use one host round trip for 2 to 20 independent reads. Results follow input order. "
       "Use stop_on_error for ordered execution that stops at the first error.",
       {"operations": {"type": "array", "minItems": 1, "maxItems": 20, "items": {
           "type": "object", "properties": {"tool": {"type": "string", "enum": sorted(BATCHABLE)},
                                           "arguments": DICT},
           "required": ["tool"], "additionalProperties": False}},
        "stop_on_error": BOOL}, ["operations"])
