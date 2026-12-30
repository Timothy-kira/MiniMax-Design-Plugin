"""Deterministic storyboard timing and approval-bound local editorial decisions."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile

import controller
import media_tools


SHA256 = re.compile(r"[0-9a-f]{64}")
SPEECH = {"dialogue", "voiceover", "voice_over", "thought", "monologue", "speech"}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _identity(value):
    return _sha(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode())


def _absolute(value):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("Provide an absolute local file path")
    return Path(value)


def _new_file(path, data):
    """Publish a complete file without replacing any existing output."""
    target = _absolute(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        staged = Path(directory) / "result"
        staged.write_bytes(data)
        os.link(staged, target)
    return str(target.resolve())


def _new_json(path, value):
    return _new_file(path, (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode())


def _user_grant(user_request):
    if not isinstance(user_request, str) or not user_request.strip():
        raise ValueError("Record the user's explicit approval in user_request")
    return user_request


def _timeline_rows(values, start, end, label, *, ordered=False):
    if not isinstance(values, list):
        raise ValueError(f"{label} must be an array")
    identifiers = set()
    previous_end = start
    for row in values:
        if not isinstance(row, dict):
            raise ValueError(f"Each {label} entry must be an object")
        identifier = row.get("id")
        lo, hi = row.get("start_ms"), row.get("end_ms")
        if not isinstance(identifier, str) or not identifier.strip() or identifier in identifiers:
            raise ValueError(f"Each {label} entry needs a unique nonempty id")
        if type(lo) is not int or type(hi) is not int or not start <= lo < hi <= end:
            raise ValueError(f"Invalid {label} interval in {identifier}")
        if ordered and lo < previous_end:
            raise ValueError(f"Overlapping or unordered shots at {identifier}")
        previous_end = hi
        identifiers.add(identifier)
    return values


def _slice_row(row, begin, end):
    lo, hi = row["start_ms"], row["end_ms"]
    return {**row, "start_ms": max(lo, begin) - begin, "end_ms": min(hi, end) - begin}


def split_storyboard(mother, cuts):
    """Split a structured storyboard at exact integer millisecond boundaries."""
    duration = mother.get("duration_ms") if isinstance(mother, dict) else None
    if type(duration) is not int or duration <= 0:
        raise ValueError("The mother storyboard needs a positive duration_ms")
    if not isinstance(cuts, list) or any(type(cut) is not int for cut in cuts):
        raise ValueError("Cuts must be an array of integer millisecond offsets")
    boundaries = [0, *cuts, duration]
    if any(a >= b for a, b in zip(boundaries, boundaries[1:])):
        raise ValueError("Cuts must be distinct, increasing and inside duration_ms")
    shots = _timeline_rows(mother.get("shots"), 0, duration, "shots", ordered=True)
    if not shots:
        raise ValueError("The storyboard needs at least one shot")
    crossings = []
    for shot in shots:
        lo, hi = shot["start_ms"], shot["end_ms"]
        events = _timeline_rows(shot.get("events", []), lo, hi, "events")
        for event in events:
            kind = event.get("kind")
            if not isinstance(kind, str) or not kind.strip():
                raise ValueError(f"Timed event {event['id']} needs a kind")
            if kind in SPEECH and any(event["start_ms"] < cut < event["end_ms"] for cut in cuts):
                raise ValueError(f"Cut crosses spoken event {shot['id']}/{event['id']}; mark the exact phrase boundary first")
        crossings.extend({"shot_id": shot["id"], "at_ms": cut} for cut in cuts if lo < cut < hi)

    metadata = {key: value for key, value in mother.items() if key not in {"duration_ms", "shots"}}
    segments = []
    for index, (begin, end) in enumerate(zip(boundaries, boundaries[1:]), 1):
        local = []
        for shot in shots:
            if shot["start_ms"] >= end or shot["end_ms"] <= begin:
                continue
            piece = _slice_row(shot, begin, end)
            if "events" in shot:
                piece["events"] = [_slice_row(event, begin, end) for event in shot["events"]
                                   if event["start_ms"] < end and event["end_ms"] > begin]
            local.append(piece)
        segments.append({"index": index, "source_start_ms": begin, "source_end_ms": end,
                         "duration_ms": end - begin, "metadata": metadata, "shots": local})
    return {"mother_sha256": _identity(mother), "segments": segments, "continuity_review": crossings}


def verify_split(mother, cuts, segments):
    """Recompute the canonical split and identify any parts with timing/content drift."""
    original = split_storyboard(mother, cuts)
    expected = original["segments"]
    if not isinstance(segments, list):
        raise ValueError("Segments must be the array produced by split_storyboard")
    mismatches = [index + 1 for index in range(max(len(expected), len(segments)))
                  if index >= min(len(expected), len(segments)) or segments[index] != expected[index]]
    return {"valid": not mismatches, "mismatched_segments": mismatches,
            "mother_sha256": original["mother_sha256"], "continuity_review": original["continuity_review"]}


def sync_storyboard_splits(mother, layouts):
    """Regenerate every named timing layout from one current mother revision."""
    if not isinstance(layouts, dict) or not layouts or not all(
            isinstance(name, str) and name.strip() for name in layouts):
        raise ValueError("Provide at least one named layout with its exact mother-time cuts")
    derived = {}
    for name, cuts in layouts.items():
        result = split_storyboard(mother, cuts)
        derived[name] = {key: result[key] for key in ("segments", "continuity_review")}
    return {"mother_sha256": result["mother_sha256"], "layouts": derived}


def sync_markdown_storyboard(mother, segments, edits=None, preview_sha256=None):
    from storyboard_markdown import synchronize

    return synchronize(mother, segments, edits, preview_sha256)


def _patch_dir(proposal_id):
    if not isinstance(proposal_id, str) or not SHA256.fullmatch(proposal_id):
        raise ValueError("Invalid prompt patch proposal ID")
    return controller.ROOT / "editorial" / "prompt-patches" / proposal_id


def _proposal(proposal_id):
    record = controller.read_json(_patch_dir(proposal_id) / "proposal.json")
    if _identity(record) != proposal_id:
        raise ValueError("The recorded prompt proposal has changed")
    return record


def _base_prompt(record):
    data = Path(record["source"]).read_bytes()
    if _sha(data) != record["source_sha256"]:
        raise ValueError("The source prompt changed after review; create a new proposal")
    return data


def propose_prompt_patches(source, proposals):
    """Anchor proposed wording changes to a single immutable UTF-8 source revision."""
    path = _absolute(source).resolve(strict=True)
    data = path.read_bytes()
    text = data.decode("utf-8")
    if not isinstance(proposals, list) or not proposals:
        raise ValueError("Provide at least one proposed replacement")
    edits = []
    for index, proposal in enumerate(proposals, 1):
        if not isinstance(proposal, dict) or set(proposal) != {"before", "after", "reason"}:
            raise ValueError("Each proposed replacement needs before, after and reason")
        before, after, reason = (proposal[key] for key in ("before", "after", "reason"))
        if (not all(isinstance(item, str) for item in (before, after, reason))
                or not before.strip() or not reason.strip() or before == after):
            raise ValueError("Provide the original wording, a real replacement and its reason")
        position = text.find(before)
        if position < 0 or text.find(before, position + 1) >= 0:
            raise ValueError(f"Proposal {index} does not identify exactly one span")
        edits.append({**proposal, "id": f"patch-{index}", "start": position, "end": position + len(before)})
    ordered = sorted(edits, key=lambda edit: edit["start"])
    if any(a["end"] > b["start"] for a, b in zip(ordered, ordered[1:])):
        raise ValueError("Proposed prompt replacements overlap")
    record = {"source": str(path), "source_sha256": _sha(data), "patches": edits}
    proposal_id = _identity(record)
    folder = _patch_dir(proposal_id)
    folder.mkdir(parents=True, exist_ok=True)
    with controller.exclusive_file_lock(folder / "review.lock", "This prompt proposal is being edited"):
        if not (folder / "proposal.json").exists():
            controller.save(folder / "proposal.json", record)
        else:
            _proposal(proposal_id)
    return {"proposal_id": proposal_id, **record}


def approve_prompt_patches(proposal_id, approved_ids, user_request):
    """Record which exact patch IDs the user expressly chose."""
    user_request = _user_grant(user_request)
    folder = _patch_dir(proposal_id)
    with controller.exclusive_file_lock(folder / "review.lock", "This prompt proposal is being edited"):
        record = _proposal(proposal_id)
        _base_prompt(record)
        known = {patch["id"] for patch in record["patches"]}
        if (not isinstance(approved_ids, list) or not approved_ids
                or not all(isinstance(item, str) and item in known for item in approved_ids)
                or len(set(approved_ids)) != len(approved_ids)):
            raise ValueError("Approve distinct IDs from this exact prompt proposal")
        receipt = {"proposal_id": proposal_id, "approved_ids": approved_ids, "user_request": user_request}
        controller.save(folder / "approval.json", receipt)
    return receipt


def apply_prompt_patches(proposal_id, output):
    """Write a new version containing only the recorded, approved replacements."""
    folder = _patch_dir(proposal_id)
    with controller.exclusive_file_lock(folder / "review.lock", "This prompt proposal is being edited"):
        record = _proposal(proposal_id)
        try:
            receipt = controller.read_json(folder / "approval.json")
        except FileNotFoundError:
            raise ValueError("Record user approval for this exact prompt proposal first") from None
        approved = receipt.get("approved_ids")
        known = {patch["id"] for patch in record["patches"]}
        if (receipt.get("proposal_id") != proposal_id or not isinstance(approved, list)
                or not approved or not all(isinstance(item, str) and item in known for item in approved)):
            raise ValueError("The approval does not match the recorded prompt proposal")
        _user_grant(receipt.get("user_request"))
        text = _base_prompt(record).decode("utf-8")
        chosen = [patch for patch in record["patches"] if patch["id"] in approved]
        for patch in sorted(chosen, key=lambda value: value["start"], reverse=True):
            lo, hi = patch["start"], patch["end"]
            text = text[:lo] + patch["after"] + text[hi:]
        target = _new_file(output, text.encode("utf-8"))
    return {"proposal_id": proposal_id, "output": target, "applied_ids": [item["id"] for item in chosen]}


def _read_dialogue(draft):
    data = _absolute(draft).read_bytes()
    document = json.loads(data.decode("utf-8-sig"))
    if not isinstance(document, dict) or document.get("status") != "draft":
        raise ValueError("Provide a dialogue draft from extract_edit_dialogue")
    review_sha256 = _sha(data)
    script = document.get("script_alignment")
    matched, review = [], []
    if script is not None:
        for index, row in enumerate(script["dialogue"], 1):
            if row["status"] == "matched":
                matched.append(_caption(row["text"], row["start"], row["end"]))
            else:
                review.append({**row, "id": f"script-{index}"})
        source = script["unmapped_audio"]
    else:
        source = document["full"]["segments"]
    for index, row in enumerate(source, 1):
        review.append({**row, "observed": row["text"], "status": "unreviewed_audio", "id": f"audio-{index}"})
    return document, review_sha256, matched, review


def _caption(text, start, end):
    if (not isinstance(text, str) or not text.strip()
            or any(type(value) not in {int, float} or not math.isfinite(value) for value in (start, end))
            or not 0 <= start < end):
        raise ValueError("A retained caption requires exact wording and valid source start/end times")
    return {"text": text, "start": start, "end": end}


def review_dialogue_draft(draft):
    _, review_sha256, matched, review = _read_dialogue(draft)
    return {"review_sha256": review_sha256, "matched_count": len(matched), "decisions_required": review}


def approve_dialogue_draft(draft, review_sha256, decisions, user_request, output):
    """Produce a source-time caption file from an exact, explicitly reviewed draft."""
    user_request = _user_grant(user_request)
    document, current, captions, review = _read_dialogue(draft)
    if review_sha256 != current:
        raise ValueError("The dialogue draft changed after review")
    required = {row["id"]: row for row in review}
    if not isinstance(decisions, list):
        raise ValueError("Supply the user's decisions for the reviewed items")
    decided = set()
    for decision in decisions:
        if not isinstance(decision, dict) or set(decision) - {"id", "action", "text", "start", "end"}:
            raise ValueError("A dialogue review decision has unknown fields")
        key, action = decision.get("id"), decision.get("action")
        if not isinstance(key, str) or key not in required or key in decided:
            raise ValueError("Give one decision per known review ID")
        row = required[key]
        if action == "replace":
            captions.append(_caption(decision.get("text"), decision.get("start", row.get("start")),
                                     decision.get("end", row.get("end"))))
        elif action in {"keep", "omit"} and set(decision) == {"id", "action"}:
            if action == "keep":
                captions.append(_caption(row.get("observed"), row.get("start"), row.get("end")))
        else:
            raise ValueError("Choose keep, omit or replace for each reviewed item")
        decided.add(key)
    if decided != set(required):
        raise ValueError("Review every differing, missing or unmapped item before approving subtitles")
    if not captions:
        raise ValueError("The review contains no captions to export")
    approved = {"schema": "minimax-dialogue-approval-v1", "status": "approved",
                "draft_sha256": current, "user_request": user_request, "decisions": decisions,
                "subtitles": sorted(captions, key=lambda row: (row["start"], row["end"]))}
    for key in ("source", "source_sha256", "audio_stream"):
        if key in document:
            approved[key] = document[key]
    return {**approved, "output": _new_json(output, approved)}


def _file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def approve_subtitle_export(source, ass, user_request, output, dialogue_approval=None, music_icon=None):
    """Capture approval for the exact source media, final ASS and optional music icon."""
    from media_input import resolve_media_input

    user_request = _user_grant(user_request)
    source_path = resolve_media_input(source, label="source").resolve(strict=True)
    captions_path = resolve_media_input(ass, label="ass").resolve(strict=True)
    if captions_path.suffix.lower() not in {".ass", ".ssa"}:
        raise ValueError("Choose the final ASS or SSA reviewed by the user")
    receipt = {"schema": "minimax-subtitle-export-v1", "user_request": user_request,
               "source_path": str(source_path), "source_sha256": _file_sha(source_path),
               "ass_path": str(captions_path), "ass_sha256": _file_sha(captions_path)}
    if dialogue_approval is not None:
        dialogue_path = resolve_media_input(dialogue_approval, label="dialogue_approval").resolve(strict=True)
        data = dialogue_path.read_bytes()
        dialogue = json.loads(data)
        if (not isinstance(dialogue, dict) or dialogue.get("schema") != "minimax-dialogue-approval-v1"
                or dialogue.get("status") != "approved" or not dialogue.get("draft_sha256")):
            raise ValueError("Choose the approved dialogue file, not the draft or its review list")
        receipt["dialogue_approval"] = {"path": str(dialogue_path), "sha256": _sha(data)}
    if music_icon is not None:
        if not isinstance(music_icon, dict):
            raise ValueError("Provide the reviewed music icon settings")
        icon = music_icon.copy()
        if "path" in icon:
            icon_path = _absolute(icon["path"]).resolve(strict=True)
            icon["path"] = str(icon_path)
        else:
            icon_path = media_tools.SCRIPTS.parent / "assets/outlined-music-note.png"
        receipt["music_icon"] = {**icon, "sha256": _file_sha(icon_path)}
    return {**receipt, "output": _new_json(output, receipt)}


def burn_approved_subtitles(source, ass, approval, output, encoder="auto", video_stream=None, quality_mode="high", codec="hevc"):
    """Render only the subtitle bytes bound to the user's final export approval."""
    from media_input import resolve_media_input

    resolved_src = str(resolve_media_input(source, label="source", must_exist=False))
    resolved_ass = str(resolve_media_input(ass, label="ass", must_exist=False))
    resolved_app = str(resolve_media_input(approval, label="approval", must_exist=False))
    out_p = str(_absolute(output))
    args = [resolved_src, resolved_ass, out_p, "--approval", resolved_app, "--encoder", encoder, "--quality-mode", quality_mode, "--codec", codec]
    if video_stream is not None:
        args.extend(["--video-stream", str(video_stream)])
    return media_tools.run_media_tool("burn_subtitles.py", args, timeout=600)
