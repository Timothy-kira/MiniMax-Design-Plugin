"""Freeze local trim/join provenance and prevent overwriting original footage."""

from hashlib import sha256
import json
from pathlib import Path

import pytest

import controller
import h3_posts


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "ROOT", tmp_path)
    job_id = "h3-" + "a" * 24
    folder = controller.directory(job_id)
    folder.mkdir(parents=True)
    segments, receipts = [], []
    for take in (1, 2):
        for segment in ("A", "B"):
            identity = f"t{take}-{segment}"
            src = folder / f"video-{identity}.mp4"
            payload = identity.encode()
            src.write_bytes(payload)
            receipts.append({"id": identity, "video_path": str(src), "size_bytes": len(payload),
                             "sha256": sha256(payload).hexdigest()})
            segments.append({"id": identity, "segment_id": segment, "take": take, "frames": 362, "edit_frames": 360})
    plan = json.dumps({"job_id": job_id, "segments": segments}).encode()
    (folder / "plan.json").write_bytes(plan)
    (folder / "started").write_text(sha256(plan).hexdigest(), encoding="utf-8")
    (folder / "segment-outputs.json").write_text(json.dumps(receipts), encoding="utf-8")
    return folder


def test_two_takes_never_mix_and_both_output_and_receipt_are_new(job, tmp_path, monkeypatch):
    calls = []

    def render(_, args, timeout):
        _, input_path, output_path, _ = args
        calls.append([segment["id"] for segment in json.loads(Path(input_path).read_bytes())])
        Path(output_path).write_bytes(b"verified staged video")
        return {"frames": 720, "fps": 24, "seams": [{"at_frame": 360}]}

    monkeypatch.setattr(h3_posts.media_tools, "run_media_tool", render)
    target = tmp_path / "joined.mp4"
    with pytest.raises(ValueError, match="Select one take"):
        h3_posts.concat_segments(job.name, str(target))
    with pytest.raises(ValueError, match="from one take"):
        h3_posts.concat_segments(job.name, str(target), take=2, order=["t1-A", "B"])
    report = h3_posts.concat_segments(job.name, str(target), take=2, order=["B", "A"])
    assert calls == [["t2-B", "t2-A"]]
    assert report == json.loads(Path(report["receipt_path"]).read_bytes())
    assert report["sha256"] == sha256(target.read_bytes()).hexdigest()
    assert (job / "video-t2-A.mp4").read_bytes() == b"t2-A"
    with pytest.raises(ValueError, match="new output"):
        h3_posts.concat_segments(job.name, str(target), take=2)
    assert calls == [["t2-B", "t2-A"]]


def test_join_passes_the_approved_duration_to_the_media_renderer(job, tmp_path, monkeypatch):
    plan_path = job / "plan.json"
    plan = json.loads(plan_path.read_bytes())
    plan["preserve_edit_duration"] = True
    raw = json.dumps(plan).encode()
    plan_path.write_bytes(raw)
    (job / "started").write_text(sha256(raw).hexdigest(), encoding="utf-8")

    def render(_, args, timeout):
        operation, _, output, crossfade, mode = args
        assert (operation, crossfade, mode) == ("concat", "0", "--preserve-duration")
        Path(output).write_bytes(b"verified staged video")
        return {"frames": 720, "fps": 24}

    monkeypatch.setattr(h3_posts.media_tools, "run_media_tool", render)
    result = h3_posts.concat_segments(job.name, str(tmp_path / "exact.mp4"), take=1)
    assert result["frames"] == 720


def test_refuses_changed_source_and_unapproved_timing(job, tmp_path, monkeypatch):
    def fail_if_rendered(*args, **options):
        pytest.fail("Unapproved footage reached rendering")

    monkeypatch.setattr(h3_posts.media_tools, "run_media_tool", fail_if_rendered)
    target = tmp_path / "trim.mp4"
    (job / "video-t1-A.mp4").write_bytes(b"edit")
    with pytest.raises(ValueError, match="Original H3 download changed"):
        h3_posts.trim_segment_to_edit_frames(job.name, "A", str(target), take=1)
    (job / "plan.json").write_text(json.dumps({"job_id": job.name, "segments": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="frozen video plan"):
        h3_posts.trim_segment_to_edit_frames(job.name, "A", str(target), take=1)
    assert not target.exists()


def test_overlap_plan_defaults_to_25ms_crossfade_and_clears_overlap_when_reordered(job, tmp_path, monkeypatch):
    plan_path = job / "plan.json"
    plan = json.loads(plan_path.read_bytes())
    for seg in plan["segments"]:
        if seg["segment_id"] == "B":
            seg["overlap_frames"] = 22
    raw = json.dumps(plan).encode()
    plan_path.write_bytes(raw)
    (job / "started").write_text(sha256(raw).hexdigest(), encoding="utf-8")

    seen = []

    def render(_, args, timeout):
        operation, input_path, output_path, crossfade = args
        seen.append((operation, crossfade, json.loads(Path(input_path).read_bytes())))
        Path(output_path).write_bytes(b"verified staged video")
        return {"frames": 720, "fps": 24}

    monkeypatch.setattr(h3_posts.media_tools, "run_media_tool", render)
    h3_posts.concat_segments(job.name, str(tmp_path / "ordered.mp4"), take=1)
    assert seen[-1][1] == "25"
    assert [s["overlap_frames"] for s in seen[-1][2]] == [0, 22]

    # Reversing order disables overlap trimming on the reordered segment and reverts default crossfade to 0
    h3_posts.concat_segments(job.name, str(tmp_path / "reversed.mp4"), take=1, order=["B", "A"])
    assert seen[-1][1] == "0"
    assert [s["overlap_frames"] for s in seen[-1][2]] == [0, 0]

