"""Bind verified native H3 output evidence to an exact LoRA and base variant."""

from hashlib import sha256
import json

from model_cards import read_json, storage_name


def evidence_path(root, card, lora, variant, asset_hash, base_hash):
    key = sha256(json.dumps([card, lora, variant, asset_hash, base_hash], separators=(",", ":")).encode()).hexdigest()
    return root / "lora-gpu-evidence" / f"{key}.json"


def with_gpu_evidence(root, registration):
    evidence = []
    for variant in registration.get("active_variants", []):
        path = evidence_path(root, registration["card_id"], registration["lora_id"], variant,
                             registration["asset"]["sha256"], registration["unet_sha256"][variant])
        try:
            entry = read_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("variant") == variant and entry.get("output_sha256"):
            evidence.append(entry)
    return {**registration, "gpu_load_verified": bool(evidence), "gpu_load_evidence": evidence}


def record_gpu_evidence(root, job_id, active_plan, config, checkpoint, segment_id, receipt, save):
    selected = active_plan.get("loras", {})
    if not selected:
        return
    graph = config.get("graph", {}) if segment_id is None else next((entry["graph"] for entry in config.get("segments", [])
                                                                   if entry["id"] == segment_id), {})
    names = {storage_name(asset): asset["sha256"] for asset in config["assets"]}
    bases = {node["inputs"].get("unet_name") for node in graph.values() if node.get("class_type") == "UNETLoader"}
    if len(bases) != 1 or not (base_hash := names.get(next(iter(bases)))):
        return
    loaded = {node["inputs"].get("lora_name") for node in graph.values()
              if node.get("class_type") == "LoraLoaderModelOnly" and node["inputs"].get("strength_model")}
    for name, strength in selected.items():
        model_name = f"{name}.safetensors"
        if not strength or model_name not in loaded or model_name not in names:
            continue
        variant = checkpoint["variant"]
        path = evidence_path(root, active_plan["card"], name, variant, names[model_name], base_hash)
        save(path, {"kind": "verified_output_with_lora_graph", "job_id": job_id, "segment_id": segment_id,
                    "variant": variant, "gpu": checkpoint["gpu"], "output_sha256": receipt["sha256"]})
