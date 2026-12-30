"""Join or trim a take using the approved local plan and downloaded originals."""

from hashlib import sha256 as hash_bytes
import json
import os
from pathlib import Path
import tempfile

import controller
import media_tools
from model_cards import SHA256, read_json, sha256


def approved_plan(job):
    path = job / "plan.json"
    if not path.is_file() or not (job / "started").is_file():
        raise ValueError("The job has no approved, started video plan")
    raw = path.read_bytes()
    digest = hash_bytes(raw).hexdigest()
    approved = (job / "started").read_text(encoding="utf-8").strip()
    plan = json.loads(raw)
    if not isinstance(plan, dict) or approved != digest or plan.get("job_id") != job.name:
        raise ValueError("The frozen video plan does not match the started job")
    return plan, digest


def take_segments(plan, take):
    entries = plan.get("segments", [])
    if not entries or not all(isinstance(item, dict) and type(item.get("edit_frames")) is int
                              and type(item.get("frames")) is int
                              and 0 < item["edit_frames"] <= item["frames"] for item in entries):
        raise ValueError("Exact H3 edits require a segmented plan with edit_frames")
    takes = {item.get("take", 1) for item in entries}
    if take is None and len(takes) == 1:
        take = next(iter(takes))
    if type(take) is not int or take not in takes:
        raise ValueError("Select one take from the frozen H3 plan")
    return take, [item for item in entries if item.get("take", 1) == take]


def verified_segment(job, item, receipts, take):
    receipt = receipts.get(item["id"])
    if not receipt:
        raise ValueError(f"No download receipt for segment {item['id']}")
    path = Path(receipt["video_path"])
    if path.resolve() != (job / f"video-{item['id']}.mp4").resolve() or path.is_symlink():
        raise ValueError("The receipt must refer to the original H3 download in this job")
    source_hash = receipt.get("sha256")
    size = receipt.get("size_bytes")
    if not isinstance(source_hash, str) or not SHA256.fullmatch(source_hash) or type(size) is not int or size < 1:
        raise ValueError("The original H3 download lacks an integrity receipt")
    segment = {"id": item["id"], "segment_id": item.get("segment_id", item["id"]), "take": take,
               "source": str(path), "source_sha256": source_hash, "source_size_bytes": size,
               "frames": item["frames"], "edit_frames": item["edit_frames"],
               "overlap_frames": int(item.get("overlap_frames", 0))}
    check_source(segment)
    return segment


def check_source(segment):
    path = Path(segment["source"])
    if path.is_symlink() or not path.is_file() or path.stat().st_size != segment["source_size_bytes"] or (
            sha256(path) != segment["source_sha256"]):
        raise ValueError(f"Original H3 download changed: {segment['id']}")


def publish_new(staged, destination):
    if os.name == "nt":
        os.rename(staged, destination)  # Windows refuses an existing destination.
    else:
        os.link(staged, destination)


def render_edit(job, digest, operation, segments, output, *, crossfade_ms=None, preserve_duration=False,
                codec="hevc", encoder="auto", quality_mode="high"):
    target = Path(output)
    if not target.is_absolute() or target.suffix.lower() != ".mp4":
        raise ValueError("Supply an absolute output path ending in .mp4")
    receipt = target.with_suffix(".mp4.edit.json")
    if target.exists() or target.is_symlink() or receipt.exists() or receipt.is_symlink():
        raise ValueError("Choose a new output path; the existing edit and original are kept")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".h3-edit-", dir=target.parent) as work:
        staged = Path(work) / "output.mp4"
        request = staged.with_suffix(".input.json")
        request.write_text(json.dumps(segments), encoding="utf-8")
        crossfade_arg = (
            (25 if any(s.get("overlap_frames", 0) > 0 for s in segments) else 0)
            if crossfade_ms is None else crossfade_ms
        )
        arguments = [operation, str(request), str(staged), str(crossfade_arg)]
        if preserve_duration:
            arguments.append("--preserve-duration")
        if codec != "hevc":
            arguments.extend(["--codec", str(codec)])
        if encoder != "auto":
            arguments.extend(["--encoder", str(encoder)])
        if quality_mode != "high":
            arguments.extend(["--quality-mode", str(quality_mode)])
        report = media_tools.run_media_tool("h3_edit_cli.py", arguments, timeout=110)
        for segment in segments:
            check_source(segment)
        if approved_plan(job)[1] != digest:
            raise ValueError("The frozen H3 plan changed during the edit")
        if not staged.is_file() or report.get("frames", 0) < 1:
            raise ValueError("The local media tool did not verify an MP4")
        report = {**report, "video_path": str(target), "receipt_path": str(receipt), "job_id": job.name,
                  "plan_sha256": digest, "originals": segments, "sha256": sha256(staged),
                  "size_bytes": staged.stat().st_size}
        report.pop("output", None)
        draft = staged.with_suffix(".edit.json")
        draft.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        publish_new(staged, target)
        try:
            publish_new(draft, receipt)
        except OSError:
            if target.is_file() and sha256(target) == report["sha256"]:
                target.unlink()
            raise
    return report


def _selection(job_id, take):
    job = controller.directory(job_id)
    plan, digest = approved_plan(job)
    take, entries = take_segments(plan, take)
    path = job / "segment-outputs.json"
    receipts = read_json(path) if path.is_file() else []
    by_id = {entry["id"]: entry for entry in receipts}
    if len(by_id) != len(receipts):
        raise ValueError("Duplicate segment download receipt")
    return job, plan, digest, take, entries, by_id


def trim_segment_to_edit_frames(job_id, segment_id, output, take=None, codec="hevc", encoder="auto", quality_mode="high"):
    job, _, digest, take, entries, receipts = _selection(job_id, take)
    matches = [item for item in entries if segment_id in (item["id"], item.get("segment_id"))]
    if len(matches) != 1:
        raise ValueError("Select one segment from the chosen take")
    return render_edit(job, digest, "trim", [verified_segment(job, matches[0], receipts, take)], output,
                       codec=codec, encoder=encoder, quality_mode=quality_mode)


def concat_segments(job_id, output, take=None, order=None, crossfade_ms=None, codec="hevc", encoder="auto", quality_mode="high"):
    job, plan, digest, take, entries, receipts = _selection(job_id, take)
    predecessors = {entries[i]["id"]: entries[i - 1]["id"] for i in range(1, len(entries))}
    if order is not None:
        aliases = {item.get("segment_id", item["id"]): item for item in entries}
        aliases.update({item["id"]: item for item in entries})
        if not isinstance(order, list) or any(not isinstance(key, str) or key not in aliases for key in order):
            raise ValueError("Join order must contain only segment IDs from one take")
        entries = [aliases[key] for key in order]
    if len(entries) < 2 or len({item["id"] for item in entries}) != len(entries):
        raise ValueError("Choose at least two distinct segments from one take")
    if crossfade_ms is not None and (type(crossfade_ms) is not int or not 0 <= crossfade_ms <= 100):
        raise ValueError("Choose an optional crossfade from 0 to 100 ms")
    segments = [verified_segment(job, item, receipts, take) for item in entries]
    # Only drop overlap frames when a segment still follows its actual frozen continuation predecessor.
    for index, segment in enumerate(segments):
        if index == 0 or predecessors.get(segment["id"]) != segments[index - 1]["id"]:
            segment["overlap_frames"] = 0
    return render_edit(job, digest, "concat", segments, output, crossfade_ms=crossfade_ms,
                       preserve_duration=plan.get("preserve_edit_duration", False),
                       codec=codec, encoder=encoder, quality_mode=quality_mode)
