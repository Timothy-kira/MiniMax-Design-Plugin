"""Compile local model cards into explicit, immutable Colab inputs."""
import copy
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import struct
import time
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

from runtime_remote import (
    ALLOWED_MODEL_SUFFIXES, CUSTOM_NODE_NAME, SEGMENT_ID, NoRedirect, RuntimeFailure, validate_safetensors,
)

HERE = Path(__file__).resolve().parent
KEY = re.compile(r"[a-z][a-z0-9_-]{0,63}")
SHA256 = re.compile(r"[a-f0-9]{64}")
REVISION = "afcb984e76fe9f870bf7746cf394766e1f690563"
# Conservative usable memory estimates, followed by a runtime hardware probe.
GPU_MEMORY = {"G4": 95, "H100": 78, "A100": 39, "L4": 22, "T4": 14}
PRECISION = {"fp32": 80, "bf16": 70, "fp16": 70, "fp8": 50, "int8": 50,
             "w6a8": 40, "int4": 30, "nvfp4": 30}
ASSET_DIRS = {"diffusion_models", "checkpoints", "text_encoders", "vae", "loras",
              "embeddings", "model_patches", "controlnet", "clip_vision", "upscale_models"}
MEDIA_TYPES = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".webm",
               ".mp3", ".wav", ".flac", ".m4a"}
IMAGE_TYPES = {".png", ".jpeg", ".jpg", ".webp"}
AUDIO_TYPES = {".mp3", ".wav", ".flac", ".m4a"}
VIDEO_TYPES = {".mp4", ".mov", ".webm"}
H3_REFERENCE_MODES = {"r2v-images", "r2v-1080"}
H3_SAMPLERS = {
    "res_multistep", "euler", "euler_ancestral", "uni_pc",
    "dpmpp_2m", "dpmpp_2m_sde", "dpmpp_sde", "heun", "lcm",
}
H3_SCHEDULERS = {
    "simple", "beta", "normal", "sgm_uniform",
    "karras", "exponential", "ddim_uniform", "bong_tangent", "kl_optimal",
}
H3_REF_IMAGE_SIZES = {"match", "max"}
UNET_WEIGHT_DTYPES = {"default", "fp8_e4m3fn", "fp8_e4m3fn_fast", "fp8_e5m2"}
CLIP_DEVICES = {"default", "cpu"}
COMFY_PREVIEW_METHODS = {"latent2rgb", "taesd", "auto", "none"}
COMFY_VRAM_MODES = {"auto", "gpu_only", "highvram", "normalvram", "lowvram", "novram", "cpu"}
COMFY_ATTENTION_MODES = {"auto", "pytorch", "flash", "sage", "quad", "split"}
COMFY_FAST_TOKENS = {"fp16_accumulation", "fp8_matrix_mult", "cublas_ops", "autotune", "pinned_memory", "dynamic_vram"}
MAX_TAKES = 12
H3_1080_OUTPUT = (1920, 1080)
H3_1080_CANVAS = (1920, 1088)
H3_1080_PORTRAIT_OUTPUT = (1080, 1920)
H3_1080_PORTRAIT_CANVAS = (1088, 1920)
H3_1080_CANVAS_MAP = {
    H3_1080_OUTPUT: H3_1080_CANVAS,
    H3_1080_PORTRAIT_OUTPUT: H3_1080_PORTRAIT_CANVAS,
}
H3_OFFICIAL_RESOLUTIONS = {
    "480p": {
        "16:9": (864, 480),
        "9:16": (480, 864),
        "1:1": (640, 640),
        "4:3": (640, 480),
        "3:4": (480, 640),
        "21:9": (1024, 448),
    },
    "768p": {
        "16:9": (1344, 768),
        "9:16": (768, 1344),
        "1:1": (1024, 1024),
        "4:3": (1024, 768),
        "3:4": (768, 1024),
        "21:9": (1536, 672),
    },
    "1080p": {
        "16:9": H3_1080_OUTPUT,
        "9:16": H3_1080_PORTRAIT_OUTPUT,
    },
}


def official_resolutions_for_card(card):
    """Return the official MiniMax H3 resolution presets supported by a model card."""
    if not card.get("native_h3"):
        return None
    if card.get("mode") == "r2v-1080":
        return {"1080p": {ar: list(dim) for ar, dim in H3_OFFICIAL_RESOLUTIONS["1080p"].items()}}
    return {
        tier: {ar: list(dim) for ar, dim in ratios.items()}
        for tier in ("480p", "768p")
        for ratios in (H3_OFFICIAL_RESOLUTIONS[tier],)
    }


def _nearest_official_resolution(card, width, height):
    presets = official_resolutions_for_card(card) or {}
    target_ar = width / max(1, height)
    target_px = width * height
    best = None
    for tier, ratios in presets.items():
        for ar, (pw, ph) in ratios.items():
            if (pw, ph) == (width, height):
                return {"tier": tier, "aspect_ratio": ar, "width": pw, "height": ph, "exact": True}
            score = abs(math.log(max(1e-6, (pw / ph) / target_ar))) * 3.0 + abs(math.log(max(1e-6, (pw * ph) / max(1, target_px))))
            if best is None or score < best[0]:
                best = (score, {"tier": tier, "aspect_ratio": ar, "width": pw, "height": ph, "exact": False})
    return best[1] if best else None
SEEDANCE_TAG_RE = re.compile(r"@(?:图片|图|视频|音频|image|video|audio)\s*\d+", re.IGNORECASE)
AUDIO_DISCIPLINE_RE = re.compile(
    r"(?:no dialogue|no speech|silent|silence|mute|ambient|room tone|soundscape|dialogue|says|speaks|voice|whisper|laugh|"
    r"无对白|无人声|无台词|不说话|静音|安静|环境音|底噪|台词|对白|说话|开口|轻声|笑声|心声|喘息|音效)",
    re.IGNORECASE,
)
MARKDOWN_NOISE_RE = re.compile(r"(?:^|\n)\s*(?:#{1,4}\s|【[^】]{2,32}】|\*\*[^*\n]{2,40}\*\*\s*(?:$|\n))")


if os.name == "nt":
    import _winapi
    import msvcrt

    def _open_reader(path, flags):
        # Windows CRT readers otherwise prevent atomic replacement of a live status file.
        share_read_write_delete = 0x1 | 0x2 | 0x4
        handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, share_read_write_delete,
                                    0, _winapi.OPEN_EXISTING, 0x80, 0)
        try:
            return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
else:
    _open_reader = None


def read_json(path):
    for attempt in range(4):
        try:
            with open(path, encoding="utf-8-sig", opener=_open_reader) as stream:
                return json.load(stream)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (32, 33) or attempt == 3:
                raise
            time.sleep(0.005 * 2 ** attempt)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_comfy_options(raw):
    """Validate optional ComfyUI engine/performance/preview settings shared by controller and model_cards."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("comfy_options must be an object")
    allowed = {
        "preview_method", "vram_mode", "reserve_vram_gib", "async_offload", "cache_lru",
        "fast", "attention", "force_fp8_unet", "force_fp8_text_enc",
        "weight_dtype", "clip_device", "vae_decode_tiled", "tile_size", "tile_overlap",
        "temporal_size", "temporal_overlap", "free_memory_before_render",
    }
    extra = raw.keys() - allowed
    if extra:
        raise ValueError("Unsupported comfy_options key(s): " + ", ".join(sorted(extra)))
    out = {}
    if "preview_method" in raw:
        val = str(raw["preview_method"]).lower()
        if val not in COMFY_PREVIEW_METHODS:
            raise ValueError("preview_method must be one of: " + ", ".join(sorted(COMFY_PREVIEW_METHODS)))
        out["preview_method"] = val
    if "vram_mode" in raw:
        val = str(raw["vram_mode"]).lower()
        if val not in COMFY_VRAM_MODES:
            raise ValueError("vram_mode must be one of: " + ", ".join(sorted(COMFY_VRAM_MODES)))
        out["vram_mode"] = val
    if "reserve_vram_gib" in raw:
        val = raw["reserve_vram_gib"]
        if type(val) not in (int, float) or not 0 <= float(val) <= 64:
            raise ValueError("reserve_vram_gib must be a number between 0 and 64")
        out["reserve_vram_gib"] = float(val)
    for bkey in ("async_offload", "force_fp8_unet", "force_fp8_text_enc", "vae_decode_tiled", "free_memory_before_render"):
        if bkey in raw:
            if type(raw[bkey]) is not bool:
                raise ValueError(f"comfy_options.{bkey} must be a boolean")
            out[bkey] = raw[bkey]
    if "cache_lru" in raw:
        val = raw["cache_lru"]
        if type(val) is not int or not 0 <= val <= 256:
            raise ValueError("cache_lru must be an integer from 0 to 256")
        out["cache_lru"] = val
    if "fast" in raw:
        val = raw["fast"]
        if type(val) is bool:
            out["fast"] = val
        elif isinstance(val, list) and all(isinstance(t, str) and t in COMFY_FAST_TOKENS for t in val):
            out["fast"] = list(dict.fromkeys(val))
        else:
            raise ValueError("fast must be a boolean or list of: " + ", ".join(sorted(COMFY_FAST_TOKENS)))
    if "attention" in raw:
        val = str(raw["attention"]).lower()
        if val not in COMFY_ATTENTION_MODES:
            raise ValueError("attention must be one of: " + ", ".join(sorted(COMFY_ATTENTION_MODES)))
        out["attention"] = val
    if "weight_dtype" in raw:
        val = str(raw["weight_dtype"])
        if val not in UNET_WEIGHT_DTYPES:
            raise ValueError("weight_dtype must be one of: " + ", ".join(sorted(UNET_WEIGHT_DTYPES)))
        out["weight_dtype"] = val
    if "clip_device" in raw:
        val = str(raw["clip_device"])
        if val not in CLIP_DEVICES:
            raise ValueError("clip_device must be one of: " + ", ".join(sorted(CLIP_DEVICES)))
        out["clip_device"] = val
    for ikey, lo, hi in (("tile_size", 128, 4096), ("tile_overlap", 16, 1024),
                         ("temporal_size", 8, 256), ("temporal_overlap", 2, 64)):
        if ikey in raw:
            val = raw[ikey]
            if type(val) is not int or not lo <= val <= hi:
                raise ValueError(f"comfy_options.{ikey} must be an integer from {lo} to {hi}")
            out[ikey] = val
    return out


def validate_custom_nodes(nodes):
    if nodes is None:
        return []
    if not isinstance(nodes, list):
        raise ValueError("custom_nodes must be a list of SHA-pinned node repositories")
    cleaned = []
    seen = set()
    for entry in nodes:
        if not isinstance(entry, dict):
            raise ValueError("Each custom_nodes entry must be an object with name, repo and revision")
        name = entry.get("name")
        repo = entry.get("repo")
        revision = entry.get("revision")
        if not isinstance(name, str) or not CUSTOM_NODE_NAME.fullmatch(name) or name.lower() in seen:
            raise ValueError("Each custom node needs a unique path-safe name")
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError(f"Custom node '{name}' must pin a 40-character lowercase Git SHA revision")
        if not isinstance(repo, str):
            raise ValueError(f"Custom node '{name}' repo must be an HTTPS URL")
        parsed = urlsplit(repo)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError(f"Custom node '{name}' repo must be an HTTPS URL without embedded credentials")
        install_req = entry.get("install_requirements", True)
        if type(install_req) is not bool:
            raise ValueError(f"Custom node '{name}' install_requirements must be a boolean")
        seen.add(name.lower())
        cleaned.append({"name": name, "repo": repo, "revision": revision, "install_requirements": install_req})
    return cleaned


def storage_name(asset):
    expect = str(asset["path"])
    target = PurePosixPath(expect)
    if (target.is_absolute() or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", part)
                                       for part in target.parts)
            or len(target.parts) < 2 or target.parts[0] not in ASSET_DIRS
            or target.suffix.lower() not in ALLOWED_MODEL_SUFFIXES or target.as_posix() != expect):
        raise ValueError("Model paths must be relative models/<folder> weight paths (.safetensors/.gguf/.pt/.ckpt)")
    return "/".join(target.parts[1:])


def validate_asset(asset):
    storage_name(asset)
    if not SHA256.fullmatch(str(asset.get("sha256", ""))):
        raise ValueError("Every model and LoRA needs a SHA-256")
    if type(asset.get("size_bytes")) is not int or asset["size_bytes"] <= 0:
        raise ValueError("Every model and LoRA needs its exact byte size")
    if asset.get("url"):
        parsed = urlsplit(asset["url"])
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Model URLs must be HTTPS and contain no username or password")
    if asset.get("url") and asset.get("local_path"):
        raise ValueError("Use one model source per asset")
    if asset.get("local_path") and not Path(asset["local_path"]).is_absolute():
        raise ValueError("Local model paths must be absolute")


def validate_card(card):
    if not KEY.fullmatch(card.get("id", "")) or not card.get("variants"):
        raise ValueError("Model card needs a valid id and at least one variant")
    if not re.fullmatch(r"[a-f0-9]{40}", card.get("comfy_revision", REVISION)):
        raise ValueError("comfy_revision must be a pinned Git SHA")
    if "comfy_repository" in card and card["comfy_repository"] is not None:
        repo_u = str(card["comfy_repository"])
        parsed_r = urlsplit(repo_u)
        if parsed_r.scheme != "https" or not parsed_r.hostname or parsed_r.username or parsed_r.password:
            raise ValueError("comfy_repository must be an HTTPS URL without embedded credentials")
    if "custom_nodes" in card:
        card["custom_nodes"] = validate_custom_nodes(card.get("custom_nodes"))
    if "comfy_options" in card and card["comfy_options"] is not None:
        card["comfy_options"] = validate_comfy_options(card["comfy_options"])
    if not card.get("native_h3"):
        graph = card.get("graph")
        validate_graph(graph, str(card.get("output_node", "")), allow_custom_output=bool(card.get("custom_nodes")))
    if card.get("native_h3") and card.get("mode") not in {"t2v", "i2v", *H3_REFERENCE_MODES}:
        raise ValueError("Unknown native H3 card mode")
    ids = set()
    for variant in card["variants"]:
        name = variant.get("id", "")
        if not KEY.fullmatch(name) or name in ids or variant.get("precision") not in PRECISION:
            raise ValueError("Variant ids must be unique and each precision must be recognized")
        ids.add(name)
        if not variant.get("assets") or not isinstance(variant["assets"], dict):
            raise ValueError("Variant needs an asset map")
        for field in ("min_vram_gib", "min_ram_gib"):
            if type(variant.get(field)) not in (int, float) or not 1 <= variant[field] <= 1024:
                raise ValueError(f"Invalid {field}")
        if any(gpu not in GPU_MEMORY for gpu in variant.get("gpus", [])):
            raise ValueError("Variant contains an unsupported GPU")
        for asset in variant["assets"].values():
            validate_asset(asset)
        if card.get("native_h3") and not {"unet", "clip", "video_vae", "audio_vae"} <= variant["assets"].keys():
            raise ValueError("Native H3 needs the diffusion model, encoder and two VAEs")
    for key, lora in card.get("loras", {}).items():
        if not KEY.fullmatch(key) or not set(lora.get("variants", ids)) <= ids:
            raise ValueError("LoRA points to an unknown variant")
        validate_asset(lora["asset"])
        if not lora["asset"]["path"].startswith("loras/"):
            raise ValueError("LoRA files belong under models/loras")
    return card


def validate_graph(graph, output_node, *, allow_custom_output=False):
    if (not isinstance(graph, dict) or not graph
            or any(not isinstance(node, dict) or not isinstance(node.get("class_type"), str)
                   or not isinstance(node.get("inputs"), dict) for node in graph.values())):
        raise ValueError("Use an exported ComfyUI API-format graph")
    if output_node not in graph:
        raise ValueError("output_node must exist in the ComfyUI graph")
    if not allow_custom_output and graph.get(output_node, {}).get("class_type") != "SaveVideo":
        raise ValueError("output_node must point to a native SaveVideo node")


COMPONENT_KINDS = frozenset({"weight", "custom_node", "workflow", "engine"})


def builtin_card_ids():
    base = {c["id"] for c in read_json(HERE / "default_cards.json")}
    base.add("h3-r2v-1080")
    return base


def _component_path(root, kind, component_id):
    if kind not in COMPONENT_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(sorted(COMPONENT_KINDS)))
    if not isinstance(component_id, str) or not KEY.fullmatch(component_id):
        raise ValueError("component_id must be a valid lowercase identifier")
    return root / "components" / kind / f"{component_id}.json"


def build_component(kind, component_id, spec):
    """Validate and normalize one reusable modular model-card component."""
    if kind not in COMPONENT_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(sorted(COMPONENT_KINDS)))
    if not isinstance(component_id, str) or not KEY.fullmatch(component_id):
        raise ValueError("component_id must be a valid lowercase identifier")
    if not isinstance(spec, dict):
        raise ValueError("Component spec must be a JSON object")
    data = copy.deepcopy(spec)
    if kind == "weight":
        # Allow hf_repo + hf_file resolution or direct asset dict (local_path or url + sha256 + size_bytes).
        if data.get("hf_repo") and data.get("hf_file") and not data.get("url") and not data.get("local_path"):
            meta = hugging_face_lora_metadata(
                data["hf_repo"], data.get("hf_revision") or "main", data["hf_file"],
                hf_token=data.get("hf_token"),
            )
            path_val = data.get("path")
            if not path_val:
                folder = data.get("folder") or "diffusion_models"
                path_val = f"{folder}/{PurePosixPath(data['hf_file']).name}"
            asset = {"path": path_val, **meta}
        elif data.get("local_path") and (not data.get("sha256") or not data.get("size_bytes")):
            lp = Path(data["local_path"])
            if not lp.is_absolute() or not lp.is_file():
                raise ValueError("Local weight path must be an existing absolute file")
            path_val = data.get("path") or f"{data.get('folder') or 'diffusion_models'}/{lp.name}"
            asset = {"path": path_val, "local_path": str(lp.resolve()),
                     "size_bytes": lp.stat().st_size, "sha256": sha256(lp)}
        else:
            asset = {k: data[k] for k in ("path", "url", "local_path", "sha256", "size_bytes") if k in data}
        validate_asset(asset)
        record = {"kind": "weight", "id": component_id, "asset": asset}
        if data.get("role"):
            record["role"] = str(data["role"])
        if data.get("precision") in PRECISION:
            record["precision"] = data["precision"]
        if data.get("description"):
            record["description"] = str(data["description"])[:500]
        return record
    if kind == "custom_node":
        validated = validate_custom_nodes([{"name": data.get("name") or component_id,
                                            "repo": data.get("repo"),
                                            "revision": data.get("revision") or data.get("commit"),
                                            "install_requirements": data.get("install_requirements", True)}])[0]
        return {"kind": "custom_node", "id": component_id, "custom_node": validated}
    if kind == "workflow":
        graph = data.get("graph")
        if graph is None and data.get("graph_path"):
            gp = Path(data["graph_path"])
            if not gp.is_absolute() or not gp.is_file():
                raise ValueError("workflow graph_path must be an existing absolute JSON file")
            graph = read_json(gp)
        output_node = str(data.get("output_node") or "")
        validate_graph(graph, output_node, allow_custom_output=bool(data.get("allow_custom_output", True)))
        return {
            "kind": "workflow", "id": component_id, "graph": graph, "output_node": output_node,
            "bindings": sorted(bindings_used(graph)),
            **({"limits": data["limits"]} if isinstance(data.get("limits"), dict) else {}),
            **({"description": str(data["description"])[:500]} if data.get("description") else {}),
        }
    # engine
    rev = str(data.get("comfy_revision") or REVISION)
    if not re.fullmatch(r"[a-f0-9]{40}", rev):
        raise ValueError("Engine comfy_revision must be a 40-char lowercase Git SHA")
    record = {"kind": "engine", "id": component_id, "comfy_revision": rev}
    if data.get("comfy_repository"):
        repo_u = str(data["comfy_repository"])
        pr = urlsplit(repo_u)
        if pr.scheme != "https" or not pr.hostname or pr.username or pr.password:
            raise ValueError("Engine comfy_repository must be an HTTPS URL without embedded credentials")
        record["comfy_repository"] = repo_u
    if data.get("comfy_options"):
        record["comfy_options"] = validate_comfy_options(data["comfy_options"])
    return record


def list_component_records(root, kind=None):
    kinds = [kind] if kind else sorted(COMPONENT_KINDS)
    items = []
    for k in kinds:
        if k not in COMPONENT_KINDS:
            raise ValueError("kind must be one of: " + ", ".join(sorted(COMPONENT_KINDS)))
        folder = root / "components" / k
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            rec = read_json(path)
            if isinstance(rec, dict) and rec.get("id"):
                items.append({**rec, "path": str(path)})
    return items


def _resolve_component(root, kind, ref):
    if isinstance(ref, str):
        cid = ref.removeprefix("@comp:").removeprefix(f"{kind}:")
        path = _component_path(root, kind, cid)
        if not path.is_file():
            raise ValueError(f"Component {kind}/{cid} is not registered")
        return read_json(path)
    return None


def compose_custom_card(root, *, card_id, workflow, variants, engine=None, custom_nodes=None,
                        loras=None, limits=None, mode=None, native_h3=False):
    """Assemble a full validated model card from registered modular components or inline specs."""
    if not isinstance(card_id, str) or not KEY.fullmatch(card_id):
        raise ValueError("card_id must be a valid lowercase identifier")
    card = {"id": card_id}
    if native_h3:
        card["native_h3"] = True
        card["mode"] = mode or "r2v-images"
    else:
        wf_rec = _resolve_component(root, "workflow", workflow) if isinstance(workflow, str) else None
        if wf_rec is not None:
            card["graph"] = wf_rec["graph"]
            card["output_node"] = wf_rec["output_node"]
            if "limits" in wf_rec and limits is None:
                limits = wf_rec["limits"]
        elif isinstance(workflow, dict):
            wf_built = build_component("workflow", "inline", workflow)
            card["graph"] = wf_built["graph"]
            card["output_node"] = wf_built["output_node"]
        else:
            raise ValueError("Custom card requires a workflow component ID or inline workflow object")
        if mode:
            card["mode"] = str(mode)
    if engine is not None:
        eng_rec = _resolve_component(root, "engine", engine) if isinstance(engine, str) else build_component("engine", "inline", engine)
        card["comfy_revision"] = eng_rec["comfy_revision"]
        if eng_rec.get("comfy_repository"):
            card["comfy_repository"] = eng_rec["comfy_repository"]
        if eng_rec.get("comfy_options"):
            card["comfy_options"] = eng_rec["comfy_options"]
    else:
        card["comfy_revision"] = REVISION
    if custom_nodes:
        resolved_nodes = []
        for item in custom_nodes:
            rec = _resolve_component(root, "custom_node", item) if isinstance(item, str) else None
            resolved_nodes.append(rec["custom_node"] if rec is not None else item)
        card["custom_nodes"] = validate_custom_nodes(resolved_nodes)
    if limits is not None:
        if not isinstance(limits, dict):
            raise ValueError("limits must be an object with max_seconds and max_pixels")
        card["limits"] = limits
    if not isinstance(variants, list) or not variants:
        raise ValueError("Provide at least one variant with assets, precision, min_vram_gib and min_ram_gib")
    built_variants = []
    for v in variants:
        if not isinstance(v, dict) or not isinstance(v.get("assets"), dict):
            raise ValueError("Each variant must be an object containing an assets mapping")
        v_assets = {}
        for slot, ref in v["assets"].items():
            rec = _resolve_component(root, "weight", ref) if isinstance(ref, str) else None
            if rec is not None:
                v_assets[slot] = copy.deepcopy(rec["asset"])
            elif isinstance(ref, dict):
                v_assets[slot] = build_component("weight", "inline", ref)["asset"]
            else:
                raise ValueError(f"Variant asset '{slot}' must be a registered weight ID or inline weight object")
        built_variants.append({**v, "assets": v_assets})
    card["variants"] = built_variants
    if loras:
        resolved_loras = {}
        for lkey, lspec in loras.items():
            if isinstance(lspec, str):
                rec = _resolve_component(root, "weight", lspec)
                if rec is None:
                    raise ValueError(f"LoRA '{lkey}' references unknown weight component '{lspec}'")
                resolved_loras[lkey] = {"asset": copy.deepcopy(rec["asset"])}
            elif isinstance(lspec, dict):
                lcopy = copy.deepcopy(lspec)
                if isinstance(lcopy.get("asset"), str):
                    rec = _resolve_component(root, "weight", lcopy["asset"])
                    if rec is None:
                        raise ValueError(f"LoRA '{lkey}' references unknown weight component '{lcopy['asset']}'")
                    lcopy["asset"] = copy.deepcopy(rec["asset"])
                resolved_loras[lkey] = lcopy
            else:
                raise ValueError(f"Invalid LoRA entry for '{lkey}'")
        card["loras"] = resolved_loras
    return validate_card(card)


def load_model_cards(root):
    cards = {c["id"]: validate_card(c) for c in read_json(HERE / "default_cards.json")}
    base = cards["h3-r2v"]
    h3_1080 = {
        **base,
        "id": "h3-r2v-1080",
        "mode": "r2v-1080",
        "limits": {**base["limits"], "max_pixels": H3_1080_CANVAS[0] * H3_1080_CANVAS[1]},
        "variants": [
            {**variant, "min_vram_gib": 72, "gpus": ["H100", "G4", "A100"]}
            for variant in base["variants"] if variant["id"] in {"full-bf16", "pruned-bf16"}
        ],
        "loras": {},
    }
    cards[h3_1080["id"]] = validate_card(h3_1080)
    for manifest in sorted((root / "cards").glob("*.json")):
        card = validate_card(read_json(manifest))
        cards[card["id"]] = card
    return cards


def check_lora_registration(registration, card_id, lora_id):
    if (not isinstance(registration, dict) or not KEY.fullmatch(card_id) or not KEY.fullmatch(lora_id)
            or registration.get("card_id") != card_id or registration.get("lora_id") != lora_id):
        raise ValueError("LoRA registration IDs must match the registry path")
    variants = registration.get("variants")
    hashes = registration.get("unet_sha256")
    if (not isinstance(variants, list) or not variants
            or any(not isinstance(item, str) or not KEY.fullmatch(item) for item in variants)
            or len(variants) != len(set(variants)) or not isinstance(hashes, dict) or set(hashes) != set(variants)
            or any(not isinstance(value, str) or not SHA256.fullmatch(value) for value in hashes.values())):
        raise ValueError("Every registered variant must be bound to its native H3 diffusion model SHA-256")
    steps = registration.get("steps")
    if steps is not None and (type(steps) is not int or not 1 <= steps <= 100):
        raise ValueError("The LoRA's sampling steps must be an integer from 1 to 100")
    asset = registration.get("asset")
    if (not isinstance(asset, dict) or asset.get("path") != f"loras/{lora_id}.safetensors"
            or not any(asset.get(key) for key in ("url", "local_path"))
            or any(asset.get(key) is not None and not isinstance(asset[key], str) for key in ("url", "local_path"))):
        raise ValueError("A registered LoRA requires an explicit source and its own destination")
    validate_asset(asset)


def lora_registry(root, cards):
    for path in sorted((root / "loras").glob("*/*.json")):
        card_id, lora_id = path.parent.name, path.stem
        record = {"card_id": card_id, "lora_id": lora_id, "path": str(path)}
        try:
            registration = read_json(path)
            check_lora_registration(registration, card_id, lora_id)
        except (OSError, ValueError, TypeError) as error:
            yield record | {"status": "invalid", "active_variants": [], "inactive_variants": {}, "reason": str(error)}
            continue
        card = cards.get(card_id, {})
        targets = ({variant["id"]: variant["assets"] for variant in card["variants"]}
                   if card.get("native_h3") is True else {})
        target = registration["asset"]["path"]
        inline_loras = card.get("loras", {})
        collision = lora_id in inline_loras or any(item["asset"]["path"] == target for item in inline_loras.values())
        active, inactive = [], {}
        for variant in registration["variants"]:
            assets = targets.get(variant)
            if collision or (assets and any(item["path"] == target for item in assets.values())):
                inactive[variant] = "destination_conflict"
            elif not assets:
                inactive[variant] = "base_variant_unavailable"
            elif assets["unet"]["sha256"] != registration["unet_sha256"][variant]:
                inactive[variant] = "base_weight_changed"
            else:
                active.append(variant)
        status = "incompatible" if not active else "partial" if inactive else "ready"
        yield {**registration, **record, "status": status, "active_variants": active, "inactive_variants": inactive}


def list_lora_registrations(root):
    return list(lora_registry(root, load_model_cards(root)))


def load_cards(root):
    cards = load_model_cards(root)
    registrations = list(lora_registry(root, cards))
    for item in registrations:
        if item["active_variants"]:
            selection = {"asset": item["asset"], "variants": item["active_variants"]}
            if item.get("steps") is not None:
                selection["steps"] = item["steps"]
            cards[item["card_id"]].setdefault("loras", {})[item["lora_id"]] = selection
    # h3-r2v-1080 uses the exact same ref2va UNet weights as h3-r2v; mirror compatible registered LoRAs.
    r2v_1080 = cards.get("h3-r2v-1080")
    if r2v_1080 and r2v_1080.get("native_h3"):
        targets_1080 = {v["id"]: v["assets"]["unet"]["sha256"] for v in r2v_1080["variants"]}
        for item in registrations:
            if item.get("card_id") != "h3-r2v" or not item["active_variants"]:
                continue
            if item["lora_id"] in r2v_1080.get("loras", {}):
                continue
            shared_variants = [
                vid for vid in item["active_variants"]
                if targets_1080.get(vid) == (item.get("unet_sha256") or {}).get(vid)
            ]
            if shared_variants:
                selection = {"asset": item["asset"], "variants": shared_variants}
                if item.get("steps") is not None:
                    selection["steps"] = item["steps"]
                r2v_1080.setdefault("loras", {})[item["lora_id"]] = selection
    return cards


def hugging_face_lora_metadata(repo, revision="main", file="", *, hf_token=None):
    """Look up one model file on Hugging Face and pin its downloadable URL to a 40-char commit SHA."""
    repo_part = r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}"
    if not isinstance(repo, str) or not re.fullmatch(f"{repo_part}/{repo_part}", repo):
        raise ValueError("Use a Hugging Face model repository in owner/name form")
    rev = revision if revision is not None else "main"
    if not isinstance(rev, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", rev):
        raise ValueError("Specify a Hugging Face commit, branch or tag")
    if (not isinstance(file, str) or not file.endswith(".safetensors") or "\\" in file
            or any(part in {"", ".", ".."} for part in file.split("/"))
            or any(ord(character) < 32 or ord(character) == 127 for character in file)):
        raise ValueError("Specify an exact repository-relative .safetensors file")
    token = (hf_token if hf_token is not None else os.environ.get("HF_TOKEN") or "").strip()
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    source = f"https://huggingface.co/api/models/{repo}/revision/{quote(rev, safe='')}?blobs=true"
    try:
        with build_opener(NoRedirect()).open(Request(source, headers=headers), timeout=15) as response:
            limit = 8 * 1024 * 1024
            body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("repository metadata is too large")
        metadata = json.loads(body)
    except (OSError, ValueError) as error:
        raise ValueError(f"Could not read Hugging Face model metadata for {repo}@{rev}") from error
    if not isinstance(metadata, dict) or metadata.get("disabled"):
        raise ValueError("The Hugging Face model repository is unavailable")
    if (metadata.get("gated") or metadata.get("private")) and not token:
        raise ValueError("The Hugging Face model repository is gated or private; set HF_TOKEN to access it")
    commit = metadata.get("sha", "")
    siblings = metadata.get("siblings")
    if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit) or not isinstance(siblings, list):
        raise ValueError("Hugging Face did not return a commit and file list")
    asset = next((item for item in siblings if isinstance(item, dict) and item.get("rfilename") == file), None)
    if asset is None:
        raise ValueError("The exact LoRA file was not found at the selected revision")
    lfs = asset.get("lfs")
    asset_sha = lfs.get("sha256") if isinstance(lfs, dict) else None
    size = asset.get("size")
    if not isinstance(asset_sha, str) or not SHA256.fullmatch(asset_sha) or type(size) is not int or size < 1:
        raise ValueError("Hugging Face did not publish the LoRA file's SHA-256 and exact size")
    return {"url": f"https://huggingface.co/{repo}/resolve/{commit}/{quote(file, safe='/')}",
            "size_bytes": size, "sha256": asset_sha}


def inspect_safetensors_lora(path):
    """Read a local LoRA safetensors header to report key structure and audio-head patches."""
    with Path(path).open("rb") as stream:
        raw_size = stream.read(8)
        if len(raw_size) != 8:
            return None
        header_size = struct.unpack("<Q", raw_size)[0]
        if not 2 <= header_size <= min(64 * 1024 * 1024, Path(path).stat().st_size - 8):
            return None
        header = json.loads(stream.read(header_size))
    if not isinstance(header, dict):
        return None
    tensors = {k: v for k, v in header.items() if k != "__metadata__" and isinstance(v, dict)}
    keys = list(tensors)
    ranks = set()
    for name, info in tensors.items():
        shape = info.get("shape")
        if (isinstance(shape, list) and len(shape) >= 2
                and any(tag in name for tag in (".lora_A.", ".lora_down.", ".lora_up.", ".lora_B."))):
            dim = min(int(d) for d in shape if isinstance(d, int) and d > 0)
            if 1 <= dim <= 1024:
                ranks.add(dim)
    patches_audio = any(
        "audio_patch_proj" in key or "final_layer.audio_out" in key or ".audio_out." in key
        for key in keys
    )
    patches_adaln = any("adaln" in key.lower() for key in keys)
    if any(key.startswith("diffusion_model.") for key in keys):
        key_format = "diffusion_model"
    elif any(key.startswith("lora_unet_") for key in keys):
        key_format = "lora_unet"
    else:
        key_format = "other"
    warnings = []
    if patches_audio:
        warnings.append(
            "This LoRA patches H3 audio projection heads (audio_patch_proj/audio_out), which can alter speech "
            "or vocalizations. Use audio_mode='mute' for silent clips or reduce LoRA strength."
        )
    if patches_adaln:
        warnings.append(
            "This LoRA contains adaln weights; prefer full-* H3 variants over pruned-* variants so all LoRA layers load."
        )
    return {
        "tensor_count": len(keys),
        "ranks": sorted(ranks)[:8],
        "key_format": key_format,
        "patches_audio_heads": patches_audio,
        "patches_adaln": patches_adaln,
        "warnings": warnings,
    }


def build_lora(root, *, card_id, lora_id, variants=None, local_path=None, hf_repo=None, hf_revision=None,
               hf_file=None, url=None, sha256_hex=None, size_bytes=None, steps=None, hf_token=None):
    """Build a standalone LoRA registration pinned to compatible native H3 weights."""
    cards = load_model_cards(root)
    base = cards.get(card_id) if isinstance(card_id, str) else None
    if not base or base.get("native_h3") is not True:
        raise ValueError("Select an existing native H3 model card")
    if not isinstance(lora_id, str) or not KEY.fullmatch(lora_id) or lora_id in base.get("loras", {}):
        raise ValueError("Give the LoRA a new, valid ID on the base card")
    known = {variant["id"]: variant for variant in base["variants"]}
    if steps is not None and (type(steps) is not int or not 1 <= steps <= 100):
        raise ValueError("The LoRA's documented sampling steps must be an integer from 1 to 100")
    target = f"loras/{lora_id}.safetensors"
    if any(item["asset"]["path"] == target for item in base.get("loras", {}).values()):
        raise ValueError("The new LoRA destination collides with an existing LoRA")
    inspection = None
    has_local = local_path is not None
    has_hf = any(item is not None for item in (hf_repo, hf_revision, hf_file))
    has_url = url is not None
    if sum(bool(x) for x in (has_local, has_hf, has_url)) != 1:
        raise ValueError("Provide exactly one source: local_path, (hf_repo + hf_file), or (url + sha256 + size_bytes)")
    if has_local:
        path = Path(local_path)
        if not path.is_absolute() or path.suffix.lower() != ".safetensors" or not path.is_file():
            raise ValueError("Provide an existing absolute .safetensors path")
        path = path.resolve()
        try:
            stat = path.stat()
            validate_safetensors(path)
            inspection = inspect_safetensors_lora(path)
            source = {"local_path": str(path), "size_bytes": stat.st_size, "sha256": sha256(path)}
            after = path.stat()
            if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError("The local LoRA changed during validation")
        except (OSError, RuntimeFailure) as error:
            raise ValueError(f"Could not validate local safetensors LoRA: {error}") from error
    elif has_hf:
        if hf_repo is None or hf_file is None:
            raise ValueError("Provide hf_repo and hf_file together (hf_revision defaults to 'main')")
        source = hugging_face_lora_metadata(hf_repo, hf_revision or "main", hf_file, hf_token=hf_token)
    else:
        parsed = urlsplit(str(url))
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Direct LoRA URL must be HTTPS without embedded credentials")
        if not SHA256.fullmatch(str(sha256_hex or "")) or type(size_bytes) is not int or size_bytes < 1:
            raise ValueError("Direct LoRA URL requires exact lowercase sha256 and positive integer size_bytes")
        source = {"url": str(url), "sha256": str(sha256_hex), "size_bytes": size_bytes}
    if variants is None:
        if inspection and inspection.get("patches_adaln"):
            inferred = [vid for vid in known if vid.startswith("full-")] or list(known)
        else:
            inferred = list(known)
        variants = inferred
    if (not isinstance(variants, list) or not variants or any(not isinstance(item, str) or item not in known for item in variants)
            or len(variants) != len(set(variants))):
        raise ValueError("Select one or more unique compatible variants from the base H3 card")
    if any(item["path"] == target for variant in variants for item in known[variant]["assets"].values()):
        raise ValueError("The new LoRA destination collides with a model weight on a selected variant")
    lora = {"card_id": card_id, "lora_id": lora_id, "variants": list(variants), "asset": {"path": target, **source},
            "unet_sha256": {variant: known[variant]["assets"]["unet"]["sha256"] for variant in variants}}
    if steps is not None:
        lora["steps"] = steps
    if inspection is not None:
        lora["inspection"] = inspection
    check_lora_registration(lora, card_id, lora_id)
    return lora


# Native H3 temporal guide overlap on the exact 17k+5 DiT grid (22 frames = 0.917s @ 24fps, 7 video latent tokens).
CONTINUATION_FRAMES = 22


def native_graph(mode, width, height, frames, seed, prompt, names, loras, steps, refs,
                 *, mute=False, tail_file=None, sampler="res_multistep", scheduler=None,
                 ref_image_size="match", shift_video=None, shift_audio=None,
                 output_size=None, weight_dtype="default", clip_device="default",
                 vae_decode_tiled=False, tile_size=512, tile_overlap=64,
                 temporal_size=64, temporal_overlap=8, denoise=1, guide_frame_idx=0):
    """Build a native MiniMax H3 ComfyUI API graph using stable semantic node IDs for DAG caching."""
    graph = {}

    def add(key, node, **inputs):
        graph[key] = {"class_type": node, "inputs": inputs}
        return [key, 0]

    unet = add("unet", "UNETLoader", unet_name=names["unet"], weight_dtype=weight_dtype)
    clip = add("clip", "CLIPLoader", clip_name=names["clip"], type="minimax", device=clip_device)
    video_vae = add("video_vae", "VAELoader", vae_name=names["video_vae"])
    audio_refs = sorted(key for key in refs if key.startswith("audio_"))
    audio_vae = add("audio_vae", "VAELoader", vae_name=names["audio_vae"]) if not mute or audio_refs else None
    for name, strength in loras:
        lora_key = "lora_" + hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:10]
        if lora_key in graph:
            suffix = 2
            while f"{lora_key}_{suffix}" in graph:
                suffix += 1
            lora_key = f"{lora_key}_{suffix}"
        unet = add(lora_key, "LoraLoaderModelOnly", model=unet, lora_name=name, strength_model=strength)
    if shift_video is not None or shift_audio is not None:
        unet = add(
            "sigma_shift",
            "MiniMaxH3SigmaShift",
            model=unet,
            shift_video=float(shift_video if shift_video is not None else 5.0),
            shift_audio=float(shift_audio if shift_audio is not None else 3.0),
        )
    inputs = {}
    if mode == "i2v":
        if not tail_file and "first_frame" in refs:
            inputs["first_frame"] = add("first_frame", "LoadImage", image=refs["first_frame"])
        if "last_frame" in refs:
            inputs["last_frame"] = add("last_frame", "LoadImage", image=refs["last_frame"])
    if mode in H3_REFERENCE_MODES:
        image_refs = sorted(key for key in refs if key.startswith("image_"))
        video_refs = sorted(key for key in refs if key.startswith("video_"))
        for index, key in enumerate(image_refs):
            inputs[f"ref_images.ref_image_{index}"] = add(f"ref_img_{index}", "LoadImage", image=refs[key])
        for index, key in enumerate(video_refs):
            loaded_video = add(f"ref_vid_{index}", "LoadVideo", file=refs[key])
            inputs[f"ref_videos.ref_video_{index}"] = add(f"ref_vid_comp_{index}", "GetVideoComponents", video=loaded_video)
        for index, key in enumerate(audio_refs):
            inputs[f"ref_audios.ref_audio_{index}"] = add(f"ref_aud_{index}", "LoadAudio", audio=refs[key])
        if audio_refs:
            inputs["audio_vae"] = audio_vae
        condition = add("condition", "MiniMaxH3ReferenceToVideo", clip=clip, vae=video_vae,
                        prompt=prompt, width=width, height=height, length=frames,
                        ref_image_size=ref_image_size, **inputs)
    else:
        condition = add("condition", "MiniMaxH3ImageToVideo", clip=clip, vae=video_vae, prompt=prompt, width=width,
                        height=height, length=frames, **inputs)
    conditioning = condition
    if tail_file:
        # Native AV overlap: anchor a lossless 22-frame video clip (+ lossless WAV audio when sound is enabled)
        # onto frame_idx (default 0, supports negative/arbitrary timeline indices) via MiniMaxH3AddGuide.
        tail_video = add("tail_vid", "LoadVideo", file=tail_file)
        tail_components = add("tail_comp", "GetVideoComponents", video=tail_video)
        guide_inputs = {
            "positive": condition,
            "vae": video_vae,
            "latent": [condition[0], 1],
            "image": [tail_components[0], 0],
            "frame_idx": int(guide_frame_idx),
        }
        if not mute:
            tail_audio = add("tail_aud", "LoadAudio", audio=str(PurePosixPath(tail_file).with_suffix(".wav")))
            guide_inputs["audio"] = tail_audio
            guide_inputs["audio_vae"] = audio_vae
        conditioning = add("add_guide", "MiniMaxH3AddGuide", **guide_inputs)
    resolved_scheduler = scheduler or ("beta" if mode in H3_REFERENCE_MODES else "simple")
    guider = add("guider", "BasicGuider", model=unet, conditioning=conditioning)
    sampler_node = add("sampler_select", "KSamplerSelect", sampler_name=sampler)
    sigmas = add("scheduler", "BasicScheduler", model=unet, scheduler=resolved_scheduler, steps=steps, denoise=denoise)
    noise = add("noise", "RandomNoise", noise_seed=seed)
    latent = add("sampler", "SamplerCustomAdvanced", guider=guider, sampler=sampler_node, sigmas=sigmas,
                 noise=noise, latent_image=[condition[0], 1])
    if vae_decode_tiled:
        images = add("vae_decode", "VAEDecodeTiled", samples=latent, vae=video_vae,
                     tile_size=int(tile_size), overlap=int(tile_overlap),
                     temporal_size=int(temporal_size), temporal_overlap=int(temporal_overlap))
    else:
        images = add("vae_decode", "VAEDecode", samples=latent, vae=video_vae)
    if mode == "r2v-1080":
        output_width, output_height = output_size or H3_1080_OUTPUT
        images = add("crop_1080", "ImageCrop", image=images, width=output_width, height=output_height,
                     x=(width - output_width) // 2, y=(height - output_height) // 2)
    video_inputs = {"images": images, "fps": 24}
    if not mute:
        video_inputs["audio"] = add("vae_decode_audio", "VAEDecodeAudio", samples=latent, vae=audio_vae)
    video = add("create_video", "CreateVideo", **video_inputs)
    output = add("save_video", "SaveVideo", video=video, filename_prefix="deliverable", format="mp4", codec="h264")
    return graph, output[0]


def bindings_used(value):
    if isinstance(value, dict):
        if set(value) == {"$bind"}:
            return {value["$bind"]}
        return set().union(*(bindings_used(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(bindings_used(child) for child in value))
    return set()


def bind(value, values):
    if isinstance(value, dict):
        if set(value) == {"$bind"}:
            return values[value["$bind"]]
        return {key: bind(child, values) for key, child in value.items()}
    if isinstance(value, list):
        return [bind(child, values) for child in value]
    return value


def make_plan(root, args, settings):
    card = load_cards(root)[args.get("card", "h3-t2v")]
    ranges = card.get("limits", {"max_seconds": 15, "max_pixels": 1081344})
    is_h3_1080 = card.get("native_h3") and card["mode"] == "r2v-1080"
    res_tier = args.get("resolution")
    aspect_ratio = args.get("aspect_ratio")
    if res_tier is not None or aspect_ratio is not None:
        if not card.get("native_h3"):
            raise ValueError("Official resolution and aspect_ratio presets apply only to native H3 cards")
        tier = str(res_tier or ("1080p" if is_h3_1080 else "768p")).lower()
        if tier not in H3_OFFICIAL_RESOLUTIONS:
            raise ValueError("resolution must be one of: 480p, 768p, 1080p")
        if tier == "1080p" and not is_h3_1080:
            raise ValueError("Use card='h3-r2v-1080' for official 1080p direct generation (1920x1080 or 1080x1920)")
        if is_h3_1080 and tier != "1080p":
            raise ValueError("h3-r2v-1080 delivers 1080p; use card='h3-r2v' for 480p or 768p")
        ar = str(aspect_ratio or "16:9")
        tier_map = H3_OFFICIAL_RESOLUTIONS[tier]
        if ar not in tier_map:
            raise ValueError(f"Unsupported aspect_ratio '{ar}' for {tier}; choose one of: {', '.join(tier_map)}")
        preset_w, preset_h = tier_map[ar]
        if ("width" in args and args["width"] != preset_w) or ("height" in args and args["height"] != preset_h):
            raise ValueError(f"Explicit width/height conflicts with official preset {tier} {ar} ({preset_w}x{preset_h})")
        width, height = preset_w, preset_h
    else:
        default_width, default_height = H3_1080_OUTPUT if is_h3_1080 else (480, 864)
        width, height = args.get("width", default_width), args.get("height", default_height)
    if is_h3_1080:
        if any(type(x) is not int for x in (width, height)) or (width, height) not in H3_1080_CANVAS_MAP:
            raise ValueError("The native 1080p card delivers official 1920x1080 landscape or 1080x1920 portrait video")
        canvas_width, canvas_height = H3_1080_CANVAS_MAP[(width, height)]
    else:
        if any(type(x) is not int or x < 32 or x % 32 for x in (width, height)):
            raise ValueError("Width and height must be positive multiples of 32")
        canvas_width, canvas_height = width, height
    if canvas_width * canvas_height > ranges["max_pixels"]:
        raise ValueError("Duration or resolution exceeds the selected card's limits")
    audio_mode = args.get("audio_mode", "generated")
    if audio_mode not in ("generated", "mute"):
        raise ValueError("audio_mode must be generated or mute")
    comfy_options = validate_comfy_options(args.get("comfy_options"))
    if isinstance(card.get("comfy_options"), dict):
        comfy_options = {**card["comfy_options"], **comfy_options}
    sweep = args.get("sweep")
    is_batch = "segments" in args
    preflight = args.get("preflight_only", False)
    takes = args.get("takes", 3 if card.get("native_h3") and not preflight else 1)
    if type(takes) is not int or not 1 <= takes <= MAX_TAKES:
        raise ValueError(f"Takes must be an integer from 1 to {MAX_TAKES}")
    if takes != 1 and (preflight or not card.get("native_h3")):
        raise ValueError("Multiple takes require a native H3 generation")
    native_reference = card.get("native_h3") and card["mode"] in H3_REFERENCE_MODES
    if sweep is not None:
        if is_batch or preflight:
            raise ValueError("sweep cannot be combined with segments or preflight_only")
        if not isinstance(sweep, dict) or not sweep:
            raise ValueError("sweep must be a non-empty object of parameter lists")
        base_prompt = args.get("prompt", "")
        base_seconds = args.get("seconds", 5)
        base_seed = args.get("seed", 1)
        base_loras = dict(args.get("loras", {}))
        sweep_seeds = sweep.get("seeds") or sweep.get("seed") or [base_seed]
        sweep_samplers = sweep.get("samplers") or sweep.get("sampler") or [args.get("sampler", "res_multistep")]
        sweep_schedulers = sweep.get("schedulers") or sweep.get("scheduler") or ([args["scheduler"]] if args.get("scheduler") is not None else [None])
        sweep_steps = sweep.get("steps") or ([args["steps"]] if args.get("steps") is not None else [None])
        sweep_shifts = sweep.get("shift_video") or ([args["shift_video"]] if args.get("shift_video") is not None else [None])
        lora_sweep = sweep.get("lora_strengths") or {}
        if lora_sweep and (not isinstance(lora_sweep, dict) or len(lora_sweep) != 1):
            raise ValueError("sweep.lora_strengths expects a single-key mapping of {lora_id: [strength1, strength2, ...]}")
        lora_variants = [None]
        if lora_sweep:
            lname, lvals = next(iter(lora_sweep.items()))
            if not isinstance(lvals, list) or not lvals:
                raise ValueError("sweep.lora_strengths values must be a non-empty list")
            lora_variants = [{**base_loras, lname: v} for v in lvals]
        entries = []
        idx_sw = 0
        for sd in sweep_seeds:
            for smp in sweep_samplers:
                for sch in sweep_schedulers:
                    for st in sweep_steps:
                        for shv in sweep_shifts:
                            for lv in lora_variants:
                                idx_sw += 1
                                seg_item = {"id": f"sw{idx_sw}", "prompt": base_prompt, "seconds": base_seconds,
                                            "seed": sd, "continuation": "independent", "sampler": smp}
                                if sch is not None:
                                    seg_item["scheduler"] = sch
                                if st is not None:
                                    seg_item["steps"] = st
                                if shv is not None:
                                    seg_item["shift_video"] = shv
                                if lv is not None:
                                    seg_item["loras"] = lv
                                entries.append(seg_item)
        if not 2 <= len(entries) <= 16:
            raise ValueError(f"sweep expanded to {len(entries)} combinations; must be between 2 and 16")
        is_batch = True
        takes = 1
    elif is_batch:
        if {"prompt", "seconds"}.intersection(args):
            raise ValueError("Use segment prompts and durations for a batch")
        if args.get("preflight_only"):
            raise ValueError("Use a single plan for a hardware-only preflight")
        entries = args["segments"]
        if not isinstance(entries, list) or not 2 <= len(entries) <= 16:
            raise ValueError("A video batch must contain 2 to 16 segments")
    else:
        entries = [{"prompt": args.get("prompt", ""), "seconds": args.get("seconds", 5)}]
    # Automatically enable native 22-frame AV-overlap continuation for multi-segment batches on
    # native H3 reference cards unless continuation='independent' is passed (or overridden per segment).
    can_auto_continue = (
        is_batch and native_reference and sweep is None
        and all(isinstance(entry, dict) and type(entry.get("seconds")) in (int, float)
                and round(entry["seconds"] * 24) >= CONTINUATION_FRAMES
                for entry in entries[:-1])
    )
    continuation = args.get("continuation", "previous_tail" if can_auto_continue else "independent")
    if continuation not in ("independent", "previous_tail"):
        raise ValueError("continuation must be independent or previous_tail")
    if continuation == "previous_tail" and not (is_batch and card.get("native_h3")):
        raise ValueError("previous_tail requires a multi-segment batch on a native H3 model card")

    # Content-addressed reference uploads: reference-<sha256[:16]><ext> preserves ComfyUI LoadImage/LoadVideo
    # cache hits across rounds and prevents slot-shift re-uploads when adding/removing another reference.
    uploads = {}
    upload_by_digest = {}

    def _register_file(source_path, allowed_exts=MEDIA_TYPES):
        if not isinstance(source_path, str):
            raise ValueError("References must map slot names to existing local media paths")
        path = Path(source_path)
        if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in allowed_exts:
            raise ValueError("References must be existing local media files with absolute paths")
        ext = path.suffix.lower()
        digest = sha256(path)
        dedup_key = (digest, ext)
        name = upload_by_digest.get(dedup_key)
        if name is None:
            name = f"reference-{digest[:16]}{ext}"
            upload_by_digest[dedup_key] = name
            uploads[name] = {"local_path": str(path.resolve()), "sha256": digest, "name": name}
        return name

    def _register_refs(ref_map):
        if not isinstance(ref_map, dict):
            raise ValueError("References must be a mapping of slot name to existing local absolute path")
        bound = {}
        for key, source in ref_map.items():
            if not isinstance(key, str) or not key or not isinstance(source, str):
                raise ValueError("References must map slot names to existing local media paths")
            bound[key] = _register_file(source)
        return bound

    def _validate_native_refs(bound):
        if not card.get("native_h3"):
            return
        if card["mode"] == "t2v" and bound:
            raise ValueError("Choose the native i2v card or a custom reference graph for media")
        if card["mode"] == "i2v" and ("first_frame" not in bound or set(bound) - {"first_frame", "last_frame"}
                or any(PurePosixPath(name).suffix not in IMAGE_TYPES for name in bound.values())):
            raise ValueError("I2V needs first_frame and accepts an optional last_frame image")
        if native_reference:
            images = {key for key in bound if key.startswith("image_")}
            videos = {key for key in bound if key.startswith("video_")}
            audios = {key for key in bound if key.startswith("audio_")}
            unknown = bound.keys() - images - videos - audios
            if unknown:
                raise ValueError(
                    "Reference video accepts image_1..image_9, video_1..video_3 and audio_1..audio_3; "
                    f"unexpected slot(s): {', '.join(sorted(unknown))}"
                )
            max_videos = 3
            if (len(images) + len(videos) < 1 or len(images) > 9
                    or images != {f"image_{i+1}" for i in range(len(images))}
                    or any(PurePosixPath(bound[key]).suffix not in IMAGE_TYPES for key in images)):
                raise ValueError("Reference video requires one to nine images numbered image_1, image_2, … (or a video reference)")
            if (len(videos) > max_videos or videos != {f"video_{i+1}" for i in range(len(videos))}
                    or any(PurePosixPath(bound[key]).suffix not in VIDEO_TYPES for key in videos)):
                raise ValueError(f"Reference video accepts up to {max_videos} video files numbered video_1, video_2, …")
            if (len(audios) > 3 or audios != {f"audio_{i+1}" for i in range(len(audios))}
                    or any(PurePosixPath(bound[key]).suffix not in AUDIO_TYPES for key in audios)):
                raise ValueError("Reference video accepts up to three audio files numbered audio_1, audio_2, …")
            if len(bound) > 12:
                raise ValueError("MiniMax H3 Ref2VA accepts at most 12 reference files in total")

    refs = _register_refs(args.get("references", {}))
    all_have_own_refs = is_batch and all(isinstance(entry, dict) and "references" in entry for entry in entries)
    if not all_have_own_refs:
        _validate_native_refs(refs)

    shots = []
    segment_ids = set()
    shot_by_id = {}
    allowed_seg_keys = {
        "id", "prompt", "seconds", "seed", "continuation", "references",
        "audio_mode", "loras", "steps", "sampler", "scheduler", "ref_image_size",
        "shift_video", "shift_audio", "denoise", "resolution", "aspect_ratio",
        "width", "height", "continue_from", "guide_video", "guide_frame_idx", "priority",
    }
    top_guide_video = args.get("guide_video")
    top_guide_frame_idx = args.get("guide_frame_idx", 0)
    if type(top_guide_frame_idx) is not int:
        raise ValueError("guide_frame_idx must be an integer")
    top_denoise = args.get("denoise", 1)
    if type(top_denoise) not in (int, float) or not 0.05 <= float(top_denoise) <= 1.0:
        raise ValueError("denoise must be a number between 0.05 and 1.0")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.keys() - allowed_seg_keys:
            raise ValueError("Segment contains unsupported field(s): " + ", ".join(sorted(entry.keys() - allowed_seg_keys)) if isinstance(entry, dict) else "Each segment must be an object")
        if is_batch:
            segment_id = entry.get("id")
            if (not isinstance(segment_id, str) or not SEGMENT_ID.fullmatch(segment_id)
                    or segment_id.lower() in segment_ids):
                raise ValueError("Segment IDs must be unique, path-safe strings of 1 to 32 characters")
            segment_ids.add(segment_id.lower())
        seconds = entry.get("seconds")
        if type(seconds) not in (int, float) or not 1 <= seconds <= ranges["max_seconds"]:
            if not is_batch and native_reference and seconds == 30 and ranges["max_seconds"] == 15:
                raise ValueError("For a 30-second H3 film, submit two 15-second prompts in segments in one Colab plan")
            raise ValueError("Duration or resolution exceeds the selected card's limits")
        seed = entry.get("seed", args.get("seed", 1))
        if type(seed) is not int or not 0 <= seed < 2**64:
            raise ValueError("Seed is outside ComfyUI's range")
        prompt = entry.get("prompt")
        if not isinstance(prompt, str) or len(prompt) > 30000 or not prompt.strip():
            raise ValueError("Enter a nonempty video prompt of up to 30000 characters")
        seg_audio_mode = entry.get("audio_mode")
        if seg_audio_mode is not None and seg_audio_mode not in ("generated", "mute"):
            raise ValueError("Segment audio_mode must be generated or mute")
        seg_priority = entry.get("priority", "normal")
        if seg_priority not in ("normal", "front"):
            raise ValueError("Segment priority must be normal or front")
        seg_denoise = entry.get("denoise", top_denoise)
        if type(seg_denoise) not in (int, float) or not 0.05 <= float(seg_denoise) <= 1.0:
            raise ValueError("Segment denoise must be a number between 0.05 and 1.0")
        seg_guide_idx = entry.get("guide_frame_idx", top_guide_frame_idx if index == 0 else 0)
        if type(seg_guide_idx) is not int:
            raise ValueError("Segment guide_frame_idx must be an integer")
        seg_guide_video = entry.get("guide_video", top_guide_video if not is_batch else None)
        seg_continue_from = entry.get("continue_from")
        if seg_guide_video is not None and seg_continue_from is not None:
            raise ValueError("Specify either continue_from or guide_video per segment, not both")
        if (seg_guide_video is not None or seg_continue_from is not None) and not card.get("native_h3"):
            raise ValueError("continue_from and guide_video require a native H3 model card")
        seg_cont = entry.get("continuation")
        if seg_cont is not None:
            if seg_cont not in ("independent", "previous_tail"):
                raise ValueError("Segment continuation must be independent or previous_tail")
            if seg_cont == "previous_tail" and (index == 0 and seg_guide_video is None or not card.get("native_h3")):
                raise ValueError("Segment previous_tail requires index > 0 (or guide_video) on a native H3 model card")
        effective_cont = seg_cont if seg_cont is not None else continuation
        continue_previous = False
        tail_source_spec = None
        tail_end_frame = None
        if seg_guide_video is not None:
            uploaded_guide = _register_file(seg_guide_video, VIDEO_TYPES)
            continue_previous = True
            tail_source_spec = f"input:{uploaded_guide}"
            tail_end_frame = "end"
        elif seg_continue_from is not None:
            if not isinstance(seg_continue_from, str) or seg_continue_from not in shot_by_id:
                raise ValueError(f"Segment continue_from '{seg_continue_from}' must reference an earlier segment ID in this batch")
            prev_shot = shot_by_id[seg_continue_from]
            if prev_shot["net_frames"] < CONTINUATION_FRAMES:
                raise ValueError(f"Segments feeding a continuation need at least {CONTINUATION_FRAMES} requested frames")
            continue_previous = True
            tail_source_spec = f"segment:{seg_continue_from}"
            tail_end_frame = prev_shot["edit_frames"]
        elif effective_cont == "previous_tail" and index > 0:
            if shots[-1]["net_frames"] < CONTINUATION_FRAMES:
                raise ValueError(f"Segments feeding a continuation need at least {CONTINUATION_FRAMES} requested frames")
            continue_previous = True
            tail_end_frame = shots[-1]["edit_frames"]
        net_frames = round(seconds * 24)
        overlap_frames = CONTINUATION_FRAMES if (continue_previous and seg_guide_idx == 0) else 0
        edit_frames = overlap_frames + net_frames
        frames = max(5, edit_frames)
        frames += (5 - frames) % 17
        # Optional per-segment resolution override (non-1080 native H3 or custom cards).
        seg_w, seg_h, seg_cw, seg_ch = width, height, canvas_width, canvas_height
        if any(k in entry for k in ("resolution", "aspect_ratio", "width", "height")):
            if is_h3_1080:
                raise ValueError("Per-segment resolution overrides are not supported on h3-r2v-1080; use h3-r2v")
            s_res = entry.get("resolution")
            s_ar = entry.get("aspect_ratio")
            if s_res is not None or s_ar is not None:
                if not card.get("native_h3"):
                    raise ValueError("Segment resolution presets apply only to native H3 cards")
                s_tier = str(s_res or "768p").lower()
                if s_tier not in ("480p", "768p"):
                    raise ValueError("Segment resolution preset must be 480p or 768p")
                s_armap = H3_OFFICIAL_RESOLUTIONS[s_tier]
                s_ar_key = str(s_ar or "16:9")
                if s_ar_key not in s_armap:
                    raise ValueError(f"Unsupported segment aspect_ratio '{s_ar_key}' for {s_tier}")
                seg_w, seg_h = s_armap[s_ar_key]
            else:
                seg_w = entry.get("width", width)
                seg_h = entry.get("height", height)
                if any(type(x) is not int or x < 32 or x % 32 for x in (seg_w, seg_h)):
                    raise ValueError("Segment width and height must be positive multiples of 32")
            if seg_w * seg_h > ranges["max_pixels"]:
                raise ValueError("Segment resolution exceeds the selected card's max_pixels")
            seg_cw, seg_ch = seg_w, seg_h
        shot_refs = refs
        if "references" in entry:
            shot_refs = _register_refs(entry["references"])
            _validate_native_refs(shot_refs)
        shot_loras = None
        if "loras" in entry:
            if not isinstance(entry["loras"], dict):
                raise ValueError("Segment loras must be a mapping of lora_id to strength")
            shot_loras = entry["loras"]
        shot_rec = {
            "id": entry.get("id"), "prompt": prompt, "frames": frames, "edit_frames": edit_frames,
            "net_frames": net_frames, "overlap_frames": overlap_frames, "seed": seed,
            "continue_previous": continue_previous, "tail_source": tail_source_spec,
            "tail_end_frame": tail_end_frame, "guide_frame_idx": seg_guide_idx,
            "refs": shot_refs, "explicit_continuation": seg_cont,
            "audio_mode": seg_audio_mode, "loras": shot_loras,
            "steps": entry.get("steps"), "sampler": entry.get("sampler"), "scheduler": entry.get("scheduler"),
            "ref_image_size": entry.get("ref_image_size"),
            "shift_video": entry.get("shift_video"), "shift_audio": entry.get("shift_audio"),
            "denoise": float(seg_denoise), "width": seg_w, "height": seg_h,
            "canvas_width": seg_cw, "canvas_height": seg_ch, "priority": seg_priority,
        }
        shots.append(shot_rec)
        if entry.get("id"):
            shot_by_id[entry["id"]] = shot_rec
    if takes > 1:
        # Keep each take's sequence adjacent so previous_tail can only read within that take.
        shots = [
            {**shot, "id": f"t{take}-s{index}-{(shot['id'] or 'clip')[:26]}",
             "segment_id": shot["id"] or "clip", "take": take,
             "seed": (shot["seed"] + take - 1) % (2**64)}
            for take in range(1, takes + 1)
            for index, shot in enumerate(shots, 1)
        ]
        is_batch = True
    gpus = args.get("gpus", settings.get("gpus", ["H100", "G4", "A100", "L4"]))
    if not gpus or len(gpus) != len(set(gpus)) or any(g not in GPU_MEMORY for g in gpus):
        raise ValueError("Provide ordered, unique supported Colab GPU names")
    requested_loras = args.get("loras", {})
    all_lora_maps = [requested_loras] + [s["loras"] for s in shots if s.get("loras") is not None]
    all_requested_lora_names = set().union(*(m.keys() for m in all_lora_maps))
    missing_loras = all_requested_lora_names.difference(card.get("loras", {}))
    if missing_loras:
        stale = missing_loras.intersection(item["lora_id"] for item in list_lora_registrations(root)
                                          if item["card_id"] == card["id"])
        if stale:
            raise ValueError("Registered LoRA has no compatible active variant: " + ", ".join(sorted(stale)))
        raise ValueError("A requested LoRA is not on this model card")
    for lmap in all_lora_maps:
        if any(type(s) not in (int, float) or not -4 <= s <= 4 for s in lmap.values()):
            raise ValueError("LoRA strength must be a number between -4 and 4")
    chosen = args.get("variant")
    if chosen and chosen not in {v["id"] for v in card["variants"]}:
        raise ValueError("Unknown model variant")
    sampler = args.get("sampler", "res_multistep")
    scheduler = args.get("scheduler")
    ref_image_size = args.get("ref_image_size", "match")
    shift_video = args.get("shift_video")
    shift_audio = args.get("shift_audio")
    if any(args.get(k) is not None for k in ("sampler", "scheduler", "ref_image_size", "shift_video", "shift_audio")):
        if not card.get("native_h3"):
            raise ValueError("sampler, scheduler, ref_image_size and sigma shift options apply only to native H3 cards")
    if sampler not in H3_SAMPLERS:
        raise ValueError("sampler must be one of: " + ", ".join(sorted(H3_SAMPLERS)))
    if scheduler is not None and scheduler not in H3_SCHEDULERS:
        raise ValueError("scheduler must be one of: " + ", ".join(sorted(H3_SCHEDULERS)))
    if ref_image_size not in H3_REF_IMAGE_SIZES:
        raise ValueError("ref_image_size must be match or max")
    for field_name, field_value in (("shift_video", shift_video), ("shift_audio", shift_audio)):
        if field_value is not None and (type(field_value) not in (int, float) or not 0.1 <= float(field_value) <= 30.0):
            raise ValueError(f"{field_name} must be a number between 0.1 and 30.0")
    for shot in shots:
        if shot.get("sampler") is not None and shot["sampler"] not in H3_SAMPLERS:
            raise ValueError("Segment sampler must be one of: " + ", ".join(sorted(H3_SAMPLERS)))
        if shot.get("scheduler") is not None and shot["scheduler"] not in H3_SCHEDULERS:
            raise ValueError("Segment scheduler must be one of: " + ", ".join(sorted(H3_SCHEDULERS)))
        if shot.get("ref_image_size") is not None and shot["ref_image_size"] not in H3_REF_IMAGE_SIZES:
            raise ValueError("Segment ref_image_size must be match or max")
        for fn in ("shift_video", "shift_audio"):
            fv = shot.get(fn)
            if fv is not None and (type(fv) not in (int, float) or not 0.1 <= float(fv) <= 30.0):
                raise ValueError(f"Segment {fn} must be a number between 0.1 and 30.0")
        if shot.get("steps") is not None and (type(shot["steps"]) is not int or not 1 <= shot["steps"] <= 100):
            raise ValueError("Segment steps must be an integer from 1 to 100")
    resolved_scheduler = scheduler or ("beta" if native_reference else "simple")

    candidates = []
    # Colab allocates both 80 GiB and 40 GiB A100 GPUs under the same "A100" name.
    # Plan native H3 against the 80 GiB upper bound; the worker checks actual free VRAM on the allocated
    # VM and automatically adapts in-place to the highest-ranked compatible variant if a 40 GiB A100 arrives.
    planning_vram = {**GPU_MEMORY, "A100": 80} if card.get("native_h3") else GPU_MEMORY
    variants = sorted(card["variants"], key=lambda v: (PRECISION[v["precision"]], v.get("quality_rank", 0)), reverse=True)
    allow_custom_out = bool(card.get("custom_nodes"))
    for variant in variants:
        if chosen and chosen != variant["id"]:
            continue
        if any(variant["id"] not in card["loras"][name].get("variants", [variant["id"]]) for name in all_requested_lora_names):
            continue
        eligible = [gpu for gpu in gpus if planning_vram[gpu] >= variant["min_vram_gib"]
                    and gpu in variant.get("gpus", gpus)]
        if not eligible:
            continue
        # Prefer GPUs whose guaranteed VRAM fits the variant before optimistic high-VRAM SKUs (e.g. A100 80G vs 40G).
        eligible.sort(key=lambda gpu: 0 if GPU_MEMORY[gpu] >= variant["min_vram_gib"] else 1)
        assets = copy.deepcopy(variant["assets"])
        for name in sorted(all_requested_lora_names):
            assets[f"lora.{name}"] = copy.deepcopy(card["loras"][name]["asset"])
        names = {key: storage_name(asset) for key, asset in assets.items()}
        if len({a["path"] for a in assets.values()}) != len(assets):
            raise ValueError("Model assets must have distinct target paths")
        values = {**args.get("bindings", {}), "width": width, "height": height}
        values.update({f"asset.{k}": v for k, v in names.items()})
        values.update({f"ref.{k}": v for k, v in refs.items()})
        values.update({f"strength.{k}": v for k, v in requested_loras.items()})
        configured_steps = {card["loras"][name]["steps"] for name in requested_loras
                            if "steps" in card["loras"][name]}
        if len(configured_steps) > 1:
            raise ValueError("Selected LoRAs require conflicting sampling schedules")
        preset_steps = next(iter(configured_steps), variant.get("steps", 20))
        steps = args.get("steps", preset_steps)
        if configured_steps and steps != preset_steps:
            raise ValueError("Selected LoRA requires its preset sampling steps")
        if type(steps) is not int or not 1 <= steps <= 100:
            raise ValueError("Sampling steps must be an integer from 1 to 100")
        values["steps"] = steps
        graphs = []
        for index, shot in enumerate(shots):
            tail_file = f"continuation-tail-{index}.mp4" if shot["continue_previous"] else None
            shot_refs = shot.get("refs", refs)
            shot_loras = requested_loras if shot.get("loras") is None else shot["loras"]
            shot_audio = shot.get("audio_mode") or audio_mode
            shot_sampler = shot.get("sampler") or sampler
            shot_scheduler = shot.get("scheduler") or resolved_scheduler
            shot_ref_size = shot.get("ref_image_size") or ref_image_size
            shot_sv = shot["shift_video"] if shot.get("shift_video") is not None else shift_video
            shot_sa = shot["shift_audio"] if shot.get("shift_audio") is not None else shift_audio
            shot_lora_steps = {card["loras"][n]["steps"] for n in shot_loras if "steps" in card["loras"][n]}
            if len(shot_lora_steps) > 1:
                raise ValueError("Segment LoRAs require conflicting sampling schedules")
            shot_steps = shot["steps"] if shot.get("steps") is not None else next(iter(shot_lora_steps), steps)
            if shot_lora_steps and shot_steps != next(iter(shot_lora_steps)):
                raise ValueError("Segment LoRA requires its preset sampling steps")
            inputs = {k: v for k, v in values.items() if not k.startswith(("ref.", "strength."))}
            inputs.update({f"ref.{k}": v for k, v in shot_refs.items()})
            inputs.update({f"strength.{k}": v for k, v in shot_loras.items()})
            inputs.update({key: shot[key] for key in ("prompt", "frames", "seed")})
            inputs["width"], inputs["height"], inputs["steps"] = shot["width"], shot["height"], shot_steps
            if card.get("native_h3"):
                if args.get("bindings"):
                    raise ValueError("Custom graph bindings require a custom card")
                graph, output_node = native_graph(
                    card["mode"], shot["canvas_width"], shot["canvas_height"], shot["frames"], shot["seed"], shot["prompt"], names,
                    [(names[f"lora.{k}"], s) for k, s in shot_loras.items()], shot_steps, shot_refs,
                    mute=shot_audio == "mute", tail_file=tail_file,
                    sampler=shot_sampler, scheduler=shot_scheduler, ref_image_size=shot_ref_size,
                    shift_video=shot_sv, shift_audio=shot_sa,
                    output_size=(shot["width"], shot["height"]) if is_h3_1080 else None,
                    weight_dtype=comfy_options.get("weight_dtype", "default"),
                    clip_device=comfy_options.get("clip_device", "default"),
                    vae_decode_tiled=bool(comfy_options.get("vae_decode_tiled", False)),
                    tile_size=int(comfy_options.get("tile_size", 512)),
                    tile_overlap=int(comfy_options.get("tile_overlap", 64)),
                    temporal_size=int(comfy_options.get("temporal_size", 64)),
                    temporal_overlap=int(comfy_options.get("temporal_overlap", 8)),
                    denoise=shot["denoise"],
                    guide_frame_idx=shot["guide_frame_idx"],
                )
            else:
                template = card["graph"]
                declared = bindings_used(template)
                unused = ({f"ref.{k}" for k in refs} | {f"asset.lora.{k}" for k in requested_loras}
                          | set(args.get("bindings", {}))) - declared
                if unused:
                    raise ValueError("Inputs without graph bindings: " + ", ".join(sorted(unused)))
                missing = declared - inputs.keys()
                if missing:
                    raise ValueError("Missing graph bindings: " + ", ".join(sorted(missing)))
                graph, output_node = bind(template, inputs), str(card["output_node"])
            validate_graph(graph, output_node, allow_custom_output=allow_custom_out)
            prefix = f"deliverable-{shot['id']}" if is_batch else "deliverable"
            if graph[output_node].get("class_type") == "SaveVideo":
                graph[output_node]["inputs"].update(filename_prefix=prefix, format="mp4", codec="h264")
            elif "filename_prefix" in graph[output_node]["inputs"]:
                graph[output_node]["inputs"]["filename_prefix"] = prefix
            graph_entry = {"id": shot["id"], "graph": graph, "output_node": output_node}
            if shot.get("audio_mode") is not None:
                graph_entry["audio_mode"] = shot["audio_mode"]
            if shot.get("priority") == "front":
                graph_entry["priority"] = "front"
            if tail_file:
                tail_spec = {"file": tail_file, "frames": CONTINUATION_FRAMES,
                             "end_frame": shot["tail_end_frame"],
                             "include_audio": shot_audio != "mute"}
                if shot.get("tail_source"):
                    tail_spec["source"] = shot["tail_source"]
                graph_entry["previous_tail"] = tail_spec
            graphs.append(graph_entry)
        workflows = {"segments": graphs} if is_batch else {k: graphs[0][k] for k in ("graph", "output_node")}
        model_uploads = dict(uploads)
        for asset in assets.values():
            if local := asset.pop("local_path", None):
                path = Path(local)
                if not path.is_file() or path.stat().st_size != asset["size_bytes"]:
                    raise ValueError(f"Local model file is missing or has the wrong size: {path}")
                ext = PurePosixPath(asset["path"]).suffix.lower() or ".safetensors"
                name = f"model-{asset['sha256']}{ext}"
                asset["upload_name"] = name
                model_uploads[name] = {"name": name, "local_path": str(path.resolve()), "sha256": asset["sha256"]}
        for gpu in eligible:
            candidates.append({"variant": variant["id"], "precision": variant["precision"], "gpu": gpu,
                               "min_vram_gib": variant["min_vram_gib"], "min_ram_gib": variant["min_ram_gib"],
                               "assets": list(assets.values()), "uploads": list(model_uploads.values()), **workflows})
    if not candidates:
        raise ValueError("No selected GPU fits the compatible model and LoRA variants")
    frame_count = sum(shot["frames"] for shot in shots)
    plan = {"card": card["id"], "frames": frame_count,
            "comfy_revision": card.get("comfy_revision", REVISION), "seconds": frame_count / 24,
            "width": width, "height": height, "candidates": candidates,
            "audio_mode": audio_mode, "continuation": continuation, "takes": takes}
    if card.get("comfy_repository"):
        plan["comfy_repository"] = card["comfy_repository"]
    if card.get("custom_nodes"):
        plan["custom_nodes"] = card["custom_nodes"]
    if comfy_options:
        plan["comfy_options"] = comfy_options
    if card.get("native_h3"):
        nearest_res = _nearest_official_resolution(card, width, height)
        if nearest_res and nearest_res["exact"]:
            plan["official_resolution"] = {"tier": nearest_res["tier"], "aspect_ratio": nearest_res["aspect_ratio"]}
        plan["sampling"] = {
            "sampler": sampler,
            "scheduler": resolved_scheduler,
            "ref_image_size": ref_image_size,
            **({"shift_video": float(shift_video)} if shift_video is not None else {}),
            **({"shift_audio": float(shift_audio)} if shift_audio is not None else {}),
        }
        warnings = []
        if nearest_res and not nearest_res["exact"]:
            warnings.append(
                f"Resolution {width}x{height} is non-standard for MiniMax H3; nearest official preset is "
                f"{nearest_res['tier']} {nearest_res['aspect_ratio']} ({nearest_res['width']}x{nearest_res['height']}). "
                "Prefer passing resolution='480p'|'768p'|'1080p' and aspect_ratio='16:9'|'9:16'|'1:1'|'4:3'|'3:4'|'21:9'."
            )
        if native_reference and any(
            SEEDANCE_TAG_RE.search(shot["prompt"]) and not re.search(r"<(?:Picture|Video|Audio)\s+\d+>", shot["prompt"])
            for shot in shots
        ):
            warnings.append(
                "Prompt uses Seedance-style '@图片N' reference syntax instead of native MiniMax H3 '<Picture N>' "
                "('<Video N>', '<Audio N>'). Replace '@图片N' with '<Picture N>' so H3 binds reference images accurately."
            )
        if audio_mode == "generated" and any(not AUDIO_DISCIPLINE_RE.search(shot["prompt"]) for shot in shots):
            warnings.append(
                "MiniMax H3 jointly generates audio with CFG=1.0 (no negative prompt). If no speech is wanted, "
                "set audio_mode='mute' or explicitly state 'No dialogue, no speech; quiet ambient sound only' "
                "to prevent hallucinated gibberish speech."
            )
        if any(MARKDOWN_NOISE_RE.search(shot["prompt"]) for shot in shots):
            warnings.append(
                "Prompt contains Markdown/storyboard headers ('【...】' or '**...**'), which can distract Qwen3-VL "
                "and trigger unprompted speech or drift; prefer clean visual prose."
            )
        if requested_loras:
            reg_map = {
                item["lora_id"]: item for item in list_lora_registrations(root)
                if item.get("card_id") == card["id"]
            }
            for lora_name in requested_loras:
                insp = (reg_map.get(lora_name) or {}).get("inspection") or {}
                if insp.get("patches_audio_heads") and audio_mode == "generated":
                    warnings.append(
                        f"LoRA '{lora_name}' patches H3 audio projection heads (audio_patch_proj/audio_out), which "
                        "can introduce unintended vocalizations; use audio_mode='mute' or lower strength if unwanted."
                    )
            if any(c["variant"].startswith("pruned-") for c in candidates) and any(
                not c["variant"].startswith("pruned-") for c in candidates
            ):
                pass
            elif all(c["variant"].startswith("pruned-") for c in candidates):
                warnings.append(
                    "All planned LoRA candidates use pruned-* H3 weights (missing adaln_proj); verify the LoRA matches "
                    "the card base (fl2va for h3-t2v/h3-i2v vs ref2va for h3-r2v) and consider full-bf16 for anatomy fidelity."
                )
            elif native_reference:
                warnings.append(
                    "Verify LoRA base-model match: LoRAs trained on fl2va (T2V/I2V) distort details/anatomy when "
                    "loaded onto ref2va (h3-r2v). Match the LoRA's trained base, sampler, scheduler and shift_video."
                )
        if warnings:
            plan["warnings"] = warnings
    if is_batch:
        plan["segments"] = [{"id": shot["id"], "frames": shot["frames"], "seconds": shot["frames"] / 24,
                             "edit_frames": shot["edit_frames"],
                             **({"overlap_frames": shot["overlap_frames"]} if shot["overlap_frames"] else {}),
                             **({"continuation": shot["explicit_continuation"]} if shot.get("explicit_continuation") else {}),
                             **({"segment_id": shot["segment_id"], "take": shot["take"]} if takes > 1 else {})}
                            for shot in shots]
    return plan
