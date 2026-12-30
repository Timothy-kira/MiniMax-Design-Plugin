"""Exercise deterministic editorial timing and durable approvals at real files."""

import copy
import hashlib
import json

import pytest

import editorial_tools as editorial


def test_storyboard_timing_preserves_payload_and_rejects_a_split_spoken_line():
    mother = {
        "duration_ms": 3000,
        "setting": "Kaelan holds the paper box.",
        "shots": [{
            "id": "box", "start_ms": 500, "end_ms": 2500, "camera": "Camera on Kaelan's left.",
            "events": [
                {"id": "room", "kind": "ambience", "start_ms": 700, "end_ms": 2000, "text": "room tone"},
                {"id": "line", "kind": "dialogue", "start_ms": 1500, "end_ms": 2400, "text": "I found it."},
            ],
        }],
    }
    result = editorial.split_storyboard(mother, [1250])
    first, second = result["segments"]
    assert result["continuity_review"] == [{"shot_id": "box", "at_ms": 1250}]
    assert first["shots"][0]["events"] == [{
        "id": "room", "kind": "ambience", "start_ms": 700, "end_ms": 1250, "text": "room tone",
    }]
    assert second["shots"][0]["events"][-1] == {
        "id": "line", "kind": "dialogue", "start_ms": 250, "end_ms": 1150, "text": "I found it.",
    }
    assert second["metadata"] == {"setting": mother["setting"]}
    assert editorial.verify_split(mother, [1250], result["segments"])["valid"]
    shifted = copy.deepcopy(result["segments"])
    shifted[1]["shots"][0]["events"][-1]["start_ms"] += 1
    assert editorial.verify_split(mother, [1250], shifted)["mismatched_segments"] == [2]
    with pytest.raises(ValueError, match="Crosses spoken|crosses spoken"):
        editorial.split_storyboard(mother, [1750])
    revised = copy.deepcopy(mother)
    revised["shots"][0]["events"][1]["text"] = "There it is."
    synced = editorial.sync_storyboard_splits(revised, {"two-segments": [1250], "three-segments": [700, 1250]})
    assert synced["mother_sha256"] != result["mother_sha256"]
    for name, segments_total in (("two-segments", 2), ("three-segments", 3)):
        parts = synced["layouts"][name]["segments"]
        assert len(parts) == segments_total
        assert parts[-1]["shots"][0]["events"][-1]["text"] == "There it is."


def test_prompt_apply_preserves_unapproved_bytes_and_fails_stale_review(tmp_path, monkeypatch):
    monkeypatch.setattr(editorial.controller, "ROOT", tmp_path / "plugin-state")
    base = "\ufeffNo timing changes.\r\nKaelan hesitates.\r\nVaughn listens.\r\n".encode()
    source = tmp_path / "prompt.md"
    source.write_bytes(base)
    output = tmp_path / "approved.md"
    result = editorial.propose_prompt_patches(str(source), [
        {"before": "hesitates", "after": "pauses before looking up", "reason": "Specify the visible reaction"},
        {"before": "listens", "after": "tilts his head", "reason": "Clarify the reaction"},
    ])
    key = result["proposal_id"]
    with pytest.raises(ValueError, match="Record user approval"):
        editorial.apply_prompt_patches(key, str(output))
    assert not output.exists()
    editorial.approve_prompt_patches(key, ["patch-1"], "仅使用第一条，请改成抬眼前停顿。")
    result = editorial.apply_prompt_patches(key, str(output))
    assert result["applied_ids"] == ["patch-1"]
    assert source.read_bytes() == base
    assert output.read_bytes() == base.replace(b"hesitates", b"pauses before looking up")
    with pytest.raises(FileExistsError):
        editorial.apply_prompt_patches(key, str(output))
    source.write_bytes(base + b"v2")
    with pytest.raises(ValueError, match="source prompt changed"):
        editorial.apply_prompt_patches(key, str(tmp_path / "stale.md"))


def test_dialogue_decisions_pin_every_discrepancy_and_reject_changed_draft(tmp_path):
    draft = tmp_path / "draft.json"
    output = tmp_path / "approved.json"
    source = tmp_path / "original.mp4"
    source.write_bytes(b"source media bytes")
    original = {
        "status": "draft", "source": str(source), "audio_stream": 0,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "script_alignment": {
            "dialogue": [
                {"status": "matched", "text": "Look.", "start": 0.1, "end": 0.4},
                {"status": "differs", "text": "Here?", "observed": "there", "start": 0.7, "end": 1.0},
                {"status": "missing", "text": "Maybe."},
            ],
            "unmapped_audio": [{"text": "Wait!", "start": 1.1, "end": 1.5}],
        },
    }
    draft.write_text(json.dumps(original), encoding="utf-8")
    review = editorial.review_dialogue_draft(str(draft))
    assert review["matched_count"] == 1
    assert [item["id"] for item in review["decisions_required"]] == ["script-2", "script-3", "audio-1"]
    sha = review["review_sha256"]
    decisions = [
        {"id": "script-2", "action": "replace", "text": "There?"},
        {"id": "script-3", "action": "omit"},
        {"id": "audio-1", "action": "keep"},
    ]
    with pytest.raises(ValueError, match="Review every"):
        editorial.approve_dialogue_draft(str(draft), sha, decisions[:2], "Approve these.", str(output))
    assert not output.exists()
    result = editorial.approve_dialogue_draft(str(draft), sha, decisions, "Approve these.", str(output))
    assert [row["text"] for row in result["subtitles"]] == ["Look.", "There?", "Wait!"]
    assert json.loads(output.read_bytes())["source_sha256"] == original["source_sha256"]
    with draft.open("ab") as edited:
        edited.write(b"\n")
    with pytest.raises(ValueError, match="draft changed"):
        editorial.approve_dialogue_draft(str(draft), sha, decisions, "Approve these.", str(output))
