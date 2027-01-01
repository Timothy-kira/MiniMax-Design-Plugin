# -*- coding: utf-8 -*-
"""Dedicated native STDIO MCP server for Studio Vault (replaces legacy MiniMax Design 18810 bridge).

Serves projects/universes, scripts/episodes, entities & aliases, multi-entity relation graphs,
orthogonal asset management with immutable versions, the open extensible editing SFX/BGM/ambience/
voiceprint library, Git-like deliverable ledgers with repeatable-defer cleanup, prompt asset
bindings, and concurrent read batches — sharing one SQLite WAL database with ``server.py``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

from runtime_lifecycle import FEATURE_MODULES, LIFECYCLE, LazyTool

_PLUGIN_DIR = Path(__file__).resolve().parent
_STUDIO_RELOAD_LOCK = threading.Lock()
_STUDIO_LAST_CHECK = 0.0


def _read_studio_version() -> str:
    try:
        with open(_PLUGIN_DIR / "plugin.json", encoding="utf-8") as _mf:
            return str(json.load(_mf)["version"])
    except (OSError, ValueError, KeyError):
        return "0.9.0"


def _scan_studio_mtime_ns() -> int:
    latest = 0
    try:
        for entry in os.scandir(_PLUGIN_DIR):
            if entry.is_file() and (entry.name.endswith(".py") or entry.name == "plugin.json"):
                mt = entry.stat().st_mtime_ns
                if mt > latest:
                    latest = mt
    except OSError:
        pass
    return latest


PLUGIN_VERSION = _read_studio_version()
_STUDIO_MTIME_NS = _scan_studio_mtime_ns()


def maybe_hot_reload() -> bool:
    global PLUGIN_VERSION, _STUDIO_MTIME_NS, _STUDIO_LAST_CHECK
    now = time.monotonic()
    if (now - _STUDIO_LAST_CHECK) < 1.0:
        return False
    with _STUDIO_RELOAD_LOCK:
        now = time.monotonic()
        if (now - _STUDIO_LAST_CHECK) < 1.0:
            return False
        _STUDIO_LAST_CHECK = now
        cur = _scan_studio_mtime_ns()
        if cur <= _STUDIO_MTIME_NS:
            return False
        _STUDIO_MTIME_NS = cur
        PLUGIN_VERSION = _read_studio_version()
        importlib.invalidate_caches()
        ordered = ("asset_vault", *sorted(FEATURE_MODULES - {"asset_vault"}))
        for mod_name in ordered:
            mod_obj = sys.modules.get(mod_name)
            if mod_obj is not None:
                try:
                    importlib.reload(mod_obj)
                except Exception:
                    pass
        return True


def _lazy(group: str, module: str, attr: str):
    return LazyTool(module, attr, group)


_studio_project = _lazy("vault", "asset_vault", "studio_project")
_studio_script = _lazy("vault", "asset_vault", "studio_script")
_studio_entity = _lazy("vault", "asset_vault", "studio_entity")
_studio_relation = _lazy("vault", "asset_vault", "studio_relation")
_studio_asset = _lazy("vault", "asset_vault", "studio_asset")
_studio_collection = _lazy("vault", "asset_vault", "studio_collection")
_studio_search = _lazy("vault", "asset_vault", "studio_search")
_studio_audio = _lazy("vault_audio", "studio_audio", "studio_audio")
_studio_deliverable = _lazy("vault_ledger", "studio_deliverables", "studio_deliverable")
_prompt_asset_bindings = _lazy("prompt_bindings", "prompt_bindings", "prompt_asset_bindings")


READ_ACTIONS: dict[str, set[str] | None] = {
    "studio_search": None,
    "studio_project": {"list", "get", "stats", "resolve_workspace"},
    "studio_script": {"get", "list", "overview"},
    "studio_entity": {"get", "list", "resolve", "profile"},
    "studio_relation": {"get", "list", "between", "network", "timeline"},
    "studio_asset": {"get", "versions", "lineage", "origins", "usage"},
    "studio_audio": {"search", "check_reuse"},
    "studio_collection": {"get", "list"},
    "studio_deliverable": {"log", "diff", "pending", "list_finals"},
    "prompt_asset_bindings": {"get", "list", "history", "diff", "recommend", "audit"},
}


def _is_read_call(name: str, args: dict[str, Any]) -> bool:
    if name not in READ_ACTIONS:
        return False
    allowed = READ_ACTIONS[name]
    if allowed is None:
        return True
    action = args.get("action")
    if name == "studio_audio" and action == "usage":
        return not args.get("record") and not args.get("script_id")
    if name == "prompt_asset_bindings" and action == "sequence":
        return args.get("scenes") is None
    return action in allowed


def studio_read_batch(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Run up to 24 read-only Studio Vault calls concurrently and return ordered results."""
    if not isinstance(calls, list) or not 1 <= len(calls) <= 24:
        raise ValueError("Provide 1 to 24 read-only Studio calls")
    for idx, item in enumerate(calls):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError(f"Batch call {idx} must be an object with 'name'")
        args = item.get("arguments") or {}
        if not isinstance(args, dict) or not _is_read_call(item["name"], args):
            raise ValueError(f"Batch call {idx} ({item['name']}) is not read-only")

    def run_one(item: dict[str, Any]) -> dict[str, Any]:
        name = item["name"]
        args = item.get("arguments") or {}
        try:
            tool, _ = STUDIO_TOOLS[name]
            return {"name": name, "ok": True, "result": tool(**args)}
        except Exception as exc:
            return {"name": name, "ok": False, "error": str(exc)}

    workers = min(len(calls), max(2, min(6, os.cpu_count() or 4)))
    if workers <= 1:
        results = [run_one(item) for item in calls]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_one, calls))
    return {"results": results}


def _obj(props: dict[str, Any], required: list[str] | None = None, *, extra: bool = True) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": extra}
    if required:
        schema["required"] = required
    return schema


STUDIO_TOOLS: dict[str, tuple[Any, dict[str, Any]]] = {
    "studio_project": (
        _studio_project,
        {
            "name": "studio_project",
            "description": (
                "【项目工作区与固定根目录解析 | Resolve canonical project root_path, stats & folder scan】"
                "Manage Studio Vault universes/workspaces, resolve canonical project root_path (`action='resolve_workspace'`), "
                "scan existing local folders, inspect stats (with pending_final_sessions), or offline-import a legacy store."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["list", "create", "get", "update", "archive", "scan",
                                                      "import_design_folder", "stats", "resolve_workspace"]},
                "project_id": {"type": "string"},
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["universe", "workspace", "shared_pool"]},
                "root_path": {"type": "string"},
                "folder_path": {"type": "string"},
                "filename": {"type": "string"},
                "target_kind": {"type": "string", "enum": ["deliverable", "prompt", "asset"]},
                "check_path": {"type": "string"},
                "description": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "register_media": {"type": "boolean"},
                "window_id": {"type": "string"},
                "archived": {"type": "boolean"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            }, ["action"]),
        },
    ),
    "studio_script": (
        _studio_script,
        {
            "name": "studio_script",
            "description": (
                "Manage series, episodes, specials and AUs, bind entities (with per-script default looks) "
                "and zero-copy reusable assets, or fetch a one-call script overview (cast, relations, scenes, "
                "audio, finals and pending_final_sessions)."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["create", "get", "list", "update", "archive", "bind_entity",
                                                      "unbind_entity", "bind_asset", "unbind_asset", "overview"]},
                "script_id": {"type": "string"},
                "project_id": {"type": "string"},
                "parent_id": {"type": "string"},
                "title": {"type": "string"},
                "kind": {"type": "string", "enum": ["series", "season", "episode", "special", "au", "draft", "other"]},
                "season": {"type": "integer"},
                "number": {"type": "integer"},
                "doc_path": {"type": "string"},
                "project_path": {"type": "string"},
                "entity": {"type": "string"},
                "asset": {"type": "string"},
                "role": {"type": "string"},
                "usage_role": {"type": "string"},
                "scene_label": {"type": "string"},
                "default_asset": {"type": "string"},
                "default_version_id": {"type": "string"},
                "pinned_version_id": {"type": "string"},
                "selection_state": {"type": "string", "enum": ["candidate", "selected", "rejected", "final"]},
                "override_persona": {"type": "string"},
                "notes": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "window_id": {"type": "string"},
            }, ["action"]),
        },
    ),
    "studio_entity": (
        _studio_entity,
        {
            "name": "studio_entity",
            "description": (
                "Create, resolve or profile reusable characters, scenes, props, voices and styles with "
                "multilingual aliases (e.g. 小哈 <-> Kaelen <-> Kaelan) and protected origin references."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["upsert", "get", "list", "resolve", "profile", "delete"]},
                "entity": {"type": "string"},
                "entity_id": {"type": "string"},
                "name": {"type": "string"},
                "canonical_name": {"type": "string"},
                "kind": {"type": "string", "enum": ["character", "scene", "prop", "voice", "style", "theme", "group", "other"]},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
                "attributes": {"type": "object"},
                "project_id": {"type": "string"},
                "script_id": {"type": "string"},
                "default_portrait_asset_id": {"type": "string"},
                "default_turnaround_asset_id": {"type": "string"},
                "default_voice_asset_id": {"type": "string"},
                "default_ambience_asset_id": {"type": "string"},
                "theme_asset_id": {"type": "string"},
                "confirm": {"type": "boolean"},
            }, ["action"]),
        },
    ),
    "studio_relation": (
        _studio_relation,
        {
            "name": "studio_relation",
            "description": (
                "Manage multi-entity & evolving relation graphs (character<->character, character->scene/prop/theme) "
                "with asymmetric attitudes, secrets/misunderstandings, pairwise group matrices (between), "
                "1-2 hop networks, and script evolution timelines."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["upsert", "get", "list", "between", "network", "timeline", "delete"]},
                "relation_id": {"type": "string"},
                "source": {"type": "string"},
                "target": {"type": "string"},
                "entity": {"type": "string"},
                "entities": {"type": "array", "items": {"type": "string"}},
                "relation_type": {"type": "string"},
                "direction": {"type": "string", "enum": ["mutual", "one_way"]},
                "source_attitude": {"type": "string"},
                "target_attitude": {"type": "string"},
                "secrets_misunderstandings": {"type": "array", "items": {"type": "string"}},
                "tension_tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "universe_id": {"type": "string"},
                "script_id": {"type": "string"},
                "scene_label": {"type": "string"},
                "phase_order": {"type": "number"},
                "depth": {"type": "integer", "enum": [1, 2]},
            }, ["action"]),
        },
    ),
    "studio_asset": (
        _studio_asset,
        {
            "name": "studio_asset",
            "description": (
                "Register and version visual/document assets with 4 orthogonal dimensions (asset_tier, kind, "
                "category, reuse_scope), immutable v1..vN versions, hybrid zero-copy reference/snapshot storage, "
                "origin master protection, lineage graphs, cross-script usage audits and contact-sheet packing. "
                "Accepts http(s):// URLs and materializes them once into <project root_path>/assets/ (or dest_dir)."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["register", "add_version", "get", "update", "versions",
                                                      "lineage", "origins", "usage", "verify", "set_current",
                                                      "mark", "pack"]},
                "asset": {"type": "string"},
                "assets": {"type": "array", "items": {"type": "string"}},
                "items": {"type": "array", "items": {"type": "object"}},
                "path": {"type": "string"},
                "filename": {"type": "string"},
                "dest_dir": {"type": "string"},
                "title": {"type": "string"},
                "asset_tier": {"type": "string", "enum": ["origin", "variant", "working", "output"]},
                "kind": {"type": "string", "enum": ["image", "video", "audio", "document", "other"]},
                "category": {"type": "string"},
                "reuse_scope": {"type": "string", "enum": ["global", "universe", "script_only"]},
                "storage": {"type": "string", "enum": ["reference", "snapshot"]},
                "project_id": {"type": "string"},
                "script_id": {"type": "string"},
                "entity": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
                "parents": {"type": "array", "items": {"type": "string"}},
                "provenance": {"type": "object"},
                "version_id": {"type": "string"},
                "lifecycle": {"type": "string", "enum": ["active", "archived", "discarded"]},
                "confirm_origin": {"type": "boolean"},
                "force": {"type": "boolean"},
                "deep": {"type": "boolean"},
                "output": {"type": "string"},
                "columns": {"type": "integer"},
                "thumb_width": {"type": "integer"},
            }, ["action"]),
        },
    ),
    "studio_audio": (
        _studio_audio,
        {
            "name": "studio_audio",
            "description": (
                "【剪辑音效SFX/配乐BGM/环境音/声纹库检索与登记 | Search & register editing SFX, lossless BGM, ambience & voiceprints】"
                "Open, extensible editing audio asset library for reusable SFX (ear twitch, blink, kiss, keyboard, "
                "heartbeat, or ANY user-imported custom category/trigger_actions), BGM (multi-version full vs "
                "preview vs lossless grouping, cue points, cross-script anti-collision), ambience beds and "
                "character voiceprints. Isolated from temporary audio-separation stems."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["register", "import_folder", "import_legacy", "update",
                                                      "add_cue", "search", "usage", "check_reuse", "bind_theme"]},
                "asset": {"type": "string"},
                "path": {"type": "string"},
                "folder_path": {"type": "string"},
                "index_path": {"type": "string"},
                "audio_role": {"type": "string", "enum": ["sfx", "bgm", "ambience", "voiceprint"]},
                "title": {"type": "string"},
                "sfx_category": {"type": "string"},
                "trigger_actions": {"type": "array", "items": {"type": "string"}},
                "trigger_action": {"type": "string"},
                "attack_type": {"type": "string", "enum": ["instant", "swell", "sustained"]},
                "loopable": {"type": "boolean"},
                "pack_name": {"type": "string"},
                "artist": {"type": "string"},
                "album": {"type": "string"},
                "has_vocals": {"type": "boolean"},
                "moods": {"type": "array", "items": {"type": "string"}},
                "mood": {"type": "string"},
                "tempo_feel": {"type": "string"},
                "bpm": {"type": "number"},
                "musical_key": {"type": "string"},
                "edition": {"type": "string"},
                "track_completeness": {"type": "string", "enum": ["full_verified", "preview_clip", "excerpt", "unknown"]},
                "license": {"type": "string"},
                "origin_url": {"type": "string"},
                "author": {"type": "string"},
                "notes": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "query": {"type": "string"},
                "is_lossless": {"type": "boolean"},
                "full_only": {"type": "boolean"},
                "min_duration_s": {"type": "number"},
                "max_duration_s": {"type": "number"},
                "label": {"type": "string"},
                "cue_kind": {"type": "string"},
                "start_s": {"type": "number"},
                "end_s": {"type": "number"},
                "script_id": {"type": "string"},
                "project_id": {"type": "string"},
                "entity": {"type": "string"},
                "scene_label": {"type": "string"},
                "record": {"type": "boolean"},
                "in_s": {"type": "number"},
                "out_s": {"type": "number"},
                "gain_db": {"type": "number"},
                "bgm_loudness_group": {"type": "string"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            }, ["action"]),
        },
    ),
    "studio_collection": (
        _studio_collection,
        {
            "name": "studio_collection",
            "description": "Manage ordered moodboards, scene reference packs and character reference collections.",
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["create", "get", "list", "add_items", "remove_items",
                                                      "reorder", "update", "delete"]},
                "collection_id": {"type": "string"},
                "name": {"type": "string"},
                "project_id": {"type": "string"},
                "script_id": {"type": "string"},
                "description": {"type": "string"},
                "assets": {"type": "array"},
            }, ["action"]),
        },
    ),
    "studio_deliverable": (
        _studio_deliverable,
        {
            "name": "studio_deliverable",
            "description": (
                "Seamless Git-like lightweight edit ledger (100% compatible with edit-project.json & "
                "align_edit_timeline), automatic multi-generation root source ('源片的源片') lineage tracking, "
                "final deliverable binding (single or multi-final), unlimited repeatable "
                "defer/snooze across windows, and 4-gate safe cleanup protecting all shared origin/root/BGM/SFX assets."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["start_session", "import_edit_project", "record_commit", "log",
                                                      "diff", "export_recipe", "pending", "defer", "preview_finalize",
                                                      "finalize_and_clean", "abandon_and_clean", "list_finals",
                                                      "lineage"]},
                "session_id": {"type": "string"},
                "deliverable_id": {"type": "string"},
                "path": {"type": "string"},
                "depth": {"type": "integer"},
                "work_dir": {"type": "string"},
                "project_path": {"type": "string"},
                "script_id": {"type": "string"},
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "session_kind": {"type": "string"},
                "message": {"type": "string"},
                "recipe": {"type": "object"},
                "version_label": {"type": "string"},
                "branch": {"type": "string"},
                "tag": {"type": "string"},
                "output_path": {"type": "string"},
                "quality_report": {"type": "object"},
                "intermediates": {"type": "array", "items": {"type": "string"}},
                "sources": {"type": "object"},
                "from_commit": {"type": "string"},
                "to_commit": {"type": "string"},
                "commit_id": {"type": "string"},
                "output": {"type": "string"},
                "window_id": {"type": "string"},
                "include_snoozed": {"type": "boolean"},
                "note": {"type": "string"},
                "finals": {"type": "array", "items": {"type": "string"}},
                "labels": {"type": "array", "items": {"type": "string"}},
                "policy": {"type": "string", "enum": ["final_and_ledger_only", "keep_sources"]},
                "preview_id": {"type": "string"},
                "user_request": {"type": "string"},
                "apply": {"type": "boolean"},
            }, ["action"]),
        },
    ),
    "studio_search": (
        _studio_search,
        {
            "name": "studio_search",
            "description": (
                "Fast read-only FTS5 Trigram + orthogonal faceted search across assets, entities, scripts, "
                "relations and bound prompt documents, with cross-script reuse filters (scope, "
                "exclude_script_id, co_appears_with). scope='prompts' searches only prompt Markdown "
                "documents; scope='asset'|'entity'|'script'|'relation'|'collection'|'project' restricts "
                "full-text hits to that record kind."
            ),
            "inputSchema": _obj({
                "query": {"type": "string"},
                "types": {"type": "array", "items": {"type": "string"}},
                "asset_tier": {"type": "string", "enum": ["origin", "variant", "working", "output"]},
                "kind": {"type": "string", "enum": ["image", "video", "audio", "document", "other"]},
                "category": {"type": "string"},
                "reuse_scope": {"type": "string", "enum": ["global", "universe", "script_only"]},
                "entity": {"type": "string"},
                "script_id": {"type": "string"},
                "scope": {"type": "string", "enum": ["all", "current_script", "universe", "reusable",
                                                   "prompts", "asset", "entity", "script", "relation",
                                                   "collection", "project"]},
                "exclude_script_id": {"type": "string"},
                "co_appears_with": {"type": "array", "items": {"type": "string"}},
                "project_id": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "include_inactive": {"type": "boolean"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            }),
        },
    ),
    "prompt_asset_bindings": (
        _prompt_asset_bindings,
        {
            "name": "prompt_asset_bindings",
            "description": (
                "【提示词素材绑定/下段垫图与声纹推荐/连续性体检 | Prompt @图片/@音频 bindings, next-segment anchor recommend & audit】"
                "Bind, inspect, version-track, recommend next-segment anchors/voice references (action='recommend'), "
                "and run non-blocking continuity self-checks (action='audit') on storyboard/script Markdown files "
                "and Studio Vault assets."
            ),
            "inputSchema": _obj({
                "action": {"type": "string", "enum": ["bind", "snapshot", "mark", "history", "diff",
                                                      "sequence", "get", "list", "pack", "recommend", "audit"]},
                "prompt_path": {"type": "string"},
                "directory": {"type": "string"},
                "assets": {"type": "array"},
                "project_id": {"type": "string"},
                "project_name": {"type": "string"},
                "script_id": {"type": "string"},
                "episode": {"type": "string"},
                "notes": {"type": "string"},
                "updated_by": {"type": "string"},
                "doc_kind": {"type": "string"},
                "lifecycle": {"type": "string"},
                "summary": {"type": "string"},
                "discard_reason": {"type": "string"},
                "superseded_by": {"type": "string"},
                "supersede_paths": {"type": "array", "items": {"type": "string"}},
                "from_rev": {"type": "string"},
                "to_rev": {"type": "string"},
                "compare_path": {"type": "string"},
                "context_lines": {"type": "integer"},
                "mother_path": {"type": "string"},
                "scenes": {"type": "array"},
                "recursive": {"type": "boolean"},
                "include_discarded": {"type": "boolean"},
                "verify_hash": {"type": "boolean"},
                "output_path": {"type": "string"},
                "cols": {"type": "integer"},
                "max_side": {"type": "integer"},
                "prev_prompt_path": {"type": "string"},
                "next_summary": {"type": "string"},
                "characters": {"type": "array", "items": {"type": "string"}},
                "speaking_characters": {"type": "array", "items": {"type": "string"}},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "target_model": {"type": "string", "enum": ["seedance25", "h3"]},
                "max_image_slots": {"type": "integer"},
                "prompt_text": {"type": "string"},
            }, ["action"]),
        },
    ),
    "studio_read_batch": (
        studio_read_batch,
        {
            "name": "studio_read_batch",
            "description": "Execute up to 24 read-only Studio Vault calls in parallel.",
            "inputSchema": _obj({
                "calls": {
                    "type": "array",
                    "items": _obj({"name": {"type": "string"}, "arguments": {"type": "object"}}, ["name"]),
                },
            }, ["calls"], extra=False),
        },
    ),
}


def dispatch(packet: dict[str, Any]) -> dict[str, Any]:
    method = packet.get("method")
    params = packet.get("params") or {}
    maybe_hot_reload()
    if method == "initialize":
        requested = params.get("protocolVersion")
        versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
        return {
            "protocolVersion": requested if requested in versions else "2025-11-25",
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "minimax-design", "version": PLUGIN_VERSION},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [schema for _, schema in STUDIO_TOOLS.values()]}
    if method != "tools/call":
        raise NotImplementedError(method)
    try:
        import call_log

        entry = call_log.timed(source="mcp", server="minimax-design",
                               tool=params.get("name"), args=params.get("arguments"))
    except Exception:
        entry = None
    try:
        name = params["name"]
        if name not in STUDIO_TOOLS:
            raise ValueError(f"Unknown Studio tool {name!r}. Available: {', '.join(sorted(STUDIO_TOOLS))}")
        tool, schema = STUDIO_TOOLS[name]
        args = params.get("arguments") or {}
        import tool_registry
        arg_err = tool_registry.explain_argument_error(schema, args, tool_name=name)
        if arg_err is not None:
            raise ValueError(arg_err)
        result = tool(**args)
        structured = result if isinstance(result, dict) else {"items": result}
        payload = {
            "structuredContent": structured,
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
        }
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


def main() -> None:
    output_lock = threading.Lock()

    def write(reply: dict[str, Any]) -> None:
        with output_lock:
            sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=True).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()

    def respond(packet: dict[str, Any]) -> None:
        try:
            result = dispatch(packet)
            reply = {"jsonrpc": "2.0", "id": packet["id"], "result": result}
        except NotImplementedError as error:
            reply = {"jsonrpc": "2.0", "id": packet["id"], "error": {"code": -32601, "message": str(error)}}
        except (TypeError, ValueError, AttributeError) as error:
            reply = {"jsonrpc": "2.0", "id": packet["id"], "error": {"code": -32600, "message": str(error)}}
        write(reply)

    read_workers = min(6, max(4, os.cpu_count() or 4))
    try:
        for line in sys.stdin.buffer:
            try:
                packet = json.loads(line)
                if not isinstance(packet, dict):
                    raise ValueError("MCP messages must be objects")
            except ValueError as error:
                write({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": str(error)}})
                continue
            if "id" not in packet:
                continue
            if packet.get("method") != "tools/call":
                respond(packet)
                continue
            params = packet.get("params") or {}
            name = params.get("name") if isinstance(params, dict) else None
            args = params.get("arguments") if isinstance(params, dict) and isinstance(params.get("arguments"), dict) else {}
            if name == "studio_read_batch":
                LIFECYCLE.submit("studio_batches", 2, respond, packet)
            elif name and _is_read_call(name, args):
                LIFECYCLE.submit("studio_reads", read_workers, respond, packet)
            else:
                LIFECYCLE.submit("studio_writes", 1, respond, packet)
    finally:
        LIFECYCLE.shutdown()


if __name__ == "__main__":
    main()
