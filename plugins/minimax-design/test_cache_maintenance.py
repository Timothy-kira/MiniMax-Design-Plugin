"""Verify cache_maintenance planning, conservative reference checks, and explicit-apply deletion."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

import cache_maintenance


MODULE = Path(__file__).resolve().parent / "cache_maintenance.py"


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    binary = tmp_path / "fake-ffmpeg.exe"
    binary.write_bytes(b"fake ffmpeg binary for deterministic cache keys")
    fast_media = cache_maintenance._load_fast_media()
    monkeypatch.setattr(fast_media, "ffmpeg", lambda: str(binary))
    return binary


def _write(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _set_times(path: Path, stamp: float) -> None:
    os.utime(path, (stamp, stamp))


def _render_record(source_name="clip.mp4", **overrides):
    record = {
        "source": source_name,
        "start": 0.0,
        "duration": 1.0,
        "fps": None,
        "assets": [],
        "cues": None,
        "ass": None,
        "quality_mode": "high",
        "faststart": True,
        "fingerprint": "strict",
        "routes": [
            {
                "name": "libx265",
                "output_args": ["-c:v", "libx265", "-crf", "16"],
                "input_args": [],
                "video_filter": "",
            }
        ],
    }
    record.update(overrides)
    return record


def _make_project(
    root: Path,
    renders=None,
    *,
    assemble_segment_cache=False,
    with_manifest=True,
    ledger=True,
    ledger_doc=None,
    source=True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if with_manifest:
        (root / "edit-project.json").write_text(
            json.dumps({"sources": {}, "timeline": {}}), encoding="utf-8"
        )
    if source:
        _write(root / "clip.mp4", b"source clip bytes")
    if ledger:
        doc = (
            ledger_doc
            if ledger_doc is not None
            else {
                "version": 1,
                "assemble_segment_cache": assemble_segment_cache,
                "renders": renders if renders is not None else [_render_record()],
            }
        )
        (root / "segment-cache-refs.json").write_text(json.dumps(doc), encoding="utf-8")
    return root


def _cache_keys(project: Path, cache_root: Path):
    result = cache_maintenance.derive_project_references(project, cache_root=cache_root)
    assert result["status"] == "resolved", result
    return result["keys"]


def test_inventory_counts_subdirectories_read_only(tmp_path):
    cache = tmp_path / "cache"
    _write(cache / "segments" / "a.mp4", b"12345")
    _write(cache / "segments" / "b.mp4", b"123")
    _write(cache / "shot_index" / "x.json", b"{}")
    _write(cache / "asr" / "nested" / "y.json", b"[]")
    _write(cache / "top.txt", b"top")
    before = {p: p.read_bytes() for p in cache.rglob("*") if p.is_file()}
    inv = cache_maintenance.inventory(cache)
    assert inv["exists"] is True
    by_name = {item["name"]: item for item in inv["subdirectories"]}
    assert by_name["segments"]["files"] == 2
    assert by_name["segments"]["bytes"] == 8
    assert by_name["shot_index"]["files"] == 1
    assert by_name["shot_index"]["bytes"] == 2
    assert by_name["asr"]["files"] == 1
    assert by_name["asr"]["bytes"] == 2
    assert inv["top_level_files"] == {"files": 1, "bytes": 3}
    assert inv["total_files"] == 5
    assert inv["total_bytes"] == 8 + 2 + 2 + 3
    after = {p: p.read_bytes() for p in cache.rglob("*") if p.is_file()}
    assert before == after
    json.dumps(inv)


def test_inventory_missing_root_is_read_only_and_graceful(tmp_path):
    inv = cache_maintenance.inventory(tmp_path / "missing")
    assert inv["exists"] is False
    assert inv["subdirectories"] == []
    assert inv["total_files"] == 0
    assert inv["total_bytes"] == 0
    assert not (tmp_path / "missing").exists()


def test_plan_without_project_roots_is_conservative(tmp_path):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    stale = _write(segments / (("ab" * 32) + ".mp4"), b"old entry")
    now = 1_800_000_000.0
    _set_times(stale, now - 40 * 86400)
    plan = cache_maintenance.plan_prune(cache, days=14, now=now)
    assert plan["candidates"] == []
    assert plan["total_bytes_freed_if_applied"] == 0
    assert plan["blocked_reasons"] == ["no_known_project_roots"]
    assert plan["skipped"].get("reference_determination_incomplete") == 1
    assert any("No known project roots" in note for note in plan["notes"])
    assert stale.exists()
    json.dumps(plan)


def test_plan_with_resolved_project_obeys_age_access_and_reference_rules(tmp_path, fake_ffmpeg):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    project = _make_project(tmp_path / "proj")
    keys = _cache_keys(project, cache)
    assert len(keys) == 1
    referenced_key = keys[0]
    assert len(referenced_key) == 64

    now = 1_800_000_000.0
    old = now - 30 * 86400
    recent = now - 1 * 86400

    stale_unreferenced = _write(segments / (("ab" * 32) + ".mp4"), b"old free")
    _set_times(stale_unreferenced, old)
    stale_32hex = _write(segments / (("cd" * 16) + ".mp4"), b"old assemble")
    _set_times(stale_32hex, old)
    stale_referenced = _write(segments / f"{referenced_key}.mp4", b"old referenced")
    _set_times(stale_referenced, old)
    new_mtime = _write(segments / (("ef" * 32) + ".mp4"), b"new entry")
    _set_times(new_mtime, recent)
    old_mtime_new_atime = _write(segments / (("12" * 32) + ".mp4"), b"recent atime")
    os.utime(old_mtime_new_atime, (recent, old))  # atime recent, mtime old
    non_key = _write(segments / "readme.txt", b"note")
    _set_times(non_key, old)
    shot_file = _write(cache / "shot_index" / (("aa" * 32) + ".mp4"), b"shot")
    _set_times(shot_file, old)
    asr_file = _write(cache / "asr" / "dialogue.json", b"[]")
    _set_times(asr_file, old)
    snapshot = {p: p.stat().st_mtime_ns for p in cache.rglob("*") if p.is_file()}

    plan = cache_maintenance.plan_prune(cache, days=14, project_roots=[project], now=now)
    candidate_paths = [Path(item["path"]).resolve() for item in plan["candidates"]]
    assert candidate_paths == sorted(
        [stale_unreferenced.resolve(), stale_32hex.resolve()], key=str
    ) or candidate_paths == [stale_32hex.resolve(), stale_unreferenced.resolve()]
    assert {p.name for p in candidate_paths} == {stale_unreferenced.name, stale_32hex.name}
    candidate = next(c for c in plan["candidates"] if c["key"] == "ab" * 32)
    assert candidate["bytes"] == len(b"old free")
    assert candidate["age_days"] == pytest.approx(30.0, abs=0.01)
    assert {"path", "bytes", "mtime", "atime", "age_days"} <= set(candidate)
    assert plan["total_bytes_freed_if_applied"] == len(b"old free") + len(b"old assemble")

    skipped = plan["skipped"]
    assert skipped["recently_modified"] == 1
    assert skipped["recently_accessed"] == 1
    assert skipped["referenced_by_current_project"] == 1
    assert skipped["not_cache_key_entry"] == 1
    assert skipped["shot_index_protected"] == 1
    assert skipped["unsupported_subdirectory:asr"] == 1
    assert plan["current_project"] == str(project.resolve())
    assert referenced_key in plan["referenced_keys"]
    assert plan["blocked_reasons"] == []

    # shot_index is never proposed and nothing was deleted or modified while planning.
    assert all("shot_index" not in item["path"] for item in plan["candidates"])
    for path, mtime_ns in snapshot.items():
        assert path.exists()
        assert path.stat().st_mtime_ns == mtime_ns
    json.dumps(plan)


def test_apply_prune_removes_only_planned_candidates(tmp_path, fake_ffmpeg):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    project = _make_project(tmp_path / "proj")
    referenced_key = _cache_keys(project, cache)[0]
    now = 1_800_000_000.0
    old = now - 30 * 86400
    candidate = _write(segments / (("ab" * 32) + ".mp4"), b"candidate bytes")
    _set_times(candidate, old)
    referenced = _write(segments / f"{referenced_key}.mp4", b"referenced")
    _set_times(referenced, old)
    recent = _write(segments / (("cd" * 32) + ".mp4"), b"recent")
    _set_times(recent, now - 3600)

    plan = cache_maintenance.plan_prune(cache, days=14, project_roots=[project], now=now)
    assert len(plan["candidates"]) == 1
    assert candidate.exists()
    report = cache_maintenance.apply_prune(plan)
    assert report["removed_count"] == 1
    assert report["skipped_count"] == 0
    assert report["failed_count"] == 0
    assert report["freed_bytes"] == len(b"candidate bytes")
    assert report["results"][0]["status"] == "removed"
    assert not candidate.exists()
    assert referenced.exists()
    assert recent.exists()


def test_apply_prune_rejects_outside_shot_index_tampered_and_missing(tmp_path):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    shot = _write(cache / "shot_index" / (("aa" * 32) + ".mp4"), b"shot")
    outside = _write(tmp_path / "outside.mp4", b"outside")
    inside_ok = _write(segments / (("bb" * 32) + ".mp4"), b"ok")
    tampered = _write(segments / (("cc" * 32) + ".mp4"), b"original")
    missing = segments / (("dd" * 32) + ".mp4")
    planned = [shot, outside, inside_ok, tampered, missing]
    candidates = []
    for path in planned:
        if path.exists():
            st = path.stat()
            candidates.append({"path": str(path), "bytes": st.st_size, "mtime_ns": st.st_mtime_ns})
        else:
            candidates.append({"path": str(path), "bytes": 1, "mtime_ns": 1})
    tampered.write_bytes(b"changed after planning")
    report = cache_maintenance.apply_prune({"cache_root": str(cache), "candidates": candidates})
    statuses = {r["path"]: (r["status"], r["detail"]) for r in report["results"]}
    assert statuses[str(shot)] == ("skipped", "shot_index_protected")
    assert statuses[str(outside)][0] == "skipped"
    assert "escapes cache_root" in statuses[str(outside)][1]
    assert statuses[str(inside_ok)][0] == "removed"
    assert statuses[str(tampered)] == ("skipped", "size changed since plan")
    assert statuses[str(missing)] == ("skipped", "missing since plan")
    assert shot.exists()
    assert outside.exists()
    assert tampered.exists()
    assert not inside_ok.exists()
    assert not missing.exists()
    assert report["removed_count"] == 1
    assert report["skipped_count"] == 4
    assert report["failed_count"] == 0


@pytest.mark.parametrize(
    "case,expected_reason",
    [
        ("missing_edit_project", "missing_edit_project"),
        ("missing_ledger", "missing_ledger"),
        ("assemble_unverifiable", "assemble_cache_unverifiable"),
        ("bad_ledger_json", "ledger_unreadable"),
        ("incomplete_render", "incomplete_params"),
    ],
)
def test_unresolved_project_returns_zero_candidates_with_reason(
    tmp_path, fake_ffmpeg, case, expected_reason
):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    now = 1_800_000_000.0
    stale = _write(segments / (("ab" * 32) + ".mp4"), b"old entry")
    _set_times(stale, now - 40 * 86400)
    project = tmp_path / "proj"
    project.mkdir()
    if case == "missing_edit_project":
        pass
    elif case == "missing_ledger":
        (project / "edit-project.json").write_text("{}", encoding="utf-8")
    elif case == "assemble_unverifiable":
        _make_project(project, assemble_segment_cache=True)
    elif case == "bad_ledger_json":
        (project / "edit-project.json").write_text("{}", encoding="utf-8")
        (project / "segment-cache-refs.json").write_text("{not json", encoding="utf-8")
    elif case == "incomplete_render":
        _make_project(project, renders=[{"source": "clip.mp4"}])

    plan = cache_maintenance.plan_prune(cache, days=14, project_roots=[project], now=now)
    assert plan["candidates"] == []
    assert plan["total_bytes_freed_if_applied"] == 0
    assert plan["blocked_reasons"]
    assert plan["projects"][0]["status"] == "unresolved"
    assert plan["projects"][0]["reason"] == expected_reason
    assert any("Cannot complete reference determination" in note for note in plan["notes"])
    assert any(expected_reason in note for note in plan["notes"])
    assert plan["skipped"].get("reference_determination_incomplete") == 1
    assert stale.exists()


def test_fast_media_import_failure_blocks_all_candidates(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    now = 1_800_000_000.0
    stale = _write(segments / (("ab" * 32) + ".mp4"), b"old entry")
    _set_times(stale, now - 40 * 86400)
    project = _make_project(tmp_path / "proj")

    def broken():
        raise ImportError("fast_media import blocked for test")

    monkeypatch.setattr(cache_maintenance, "_load_fast_media", broken)
    plan = cache_maintenance.plan_prune(cache, days=14, project_roots=[project], now=now)
    assert plan["candidates"] == []
    assert plan["projects"][0]["reason"] == "fast_media_import_failed"
    assert any("fast_media_import_failed" in note for note in plan["notes"])
    assert stale.exists()


def test_current_project_is_newest_manifest_and_all_its_keys_stay_protected(tmp_path, fake_ffmpeg):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    older = _make_project(
        tmp_path / "proj-old", source=False, renders=[_render_record("a.mp4", duration=1.0)]
    )
    newer = _make_project(
        tmp_path / "proj-new", source=False, renders=[_render_record("b.mp4", duration=2.0)]
    )
    _write(older / "a.mp4", b"source a")
    _write(newer / "b.mp4", b"source b")
    os.utime(older / "edit-project.json", (1_700_000_000, 1_700_000_000))
    os.utime(newer / "edit-project.json", (1_750_000_000, 1_750_000_000))
    older_keys = _cache_keys(older, cache)
    newer_keys = _cache_keys(newer, cache)
    assert older_keys and newer_keys and older_keys != newer_keys
    now = 1_800_000_000.0
    old = now - 30 * 86400
    old_file = _write(segments / f"{older_keys[0]}.mp4", b"old project file")
    _set_times(old_file, old)
    new_file = _write(segments / f"{newer_keys[0]}.mp4", b"current project file")
    _set_times(new_file, old)

    plan = cache_maintenance.plan_prune(cache, days=14, project_roots=[older, newer], now=now)
    assert plan["current_project"] == str(newer.resolve())
    assert plan["candidates"] == []
    assert plan["skipped"]["referenced_by_current_project"] == 1
    assert plan["skipped"]["referenced_by_project"] == 1
    assert plan["referenced_key_count"] == 2
    assert old_file.exists() and new_file.exists()


def test_ledger_ass_render_references_no_cache_key(tmp_path, fake_ffmpeg):
    cache = tmp_path / "cache"
    (cache / "segments").mkdir(parents=True)
    project = _make_project(tmp_path / "proj", renders=[_render_record(ass="sub.ass")])
    _write(project / "sub.ass", b"[Script Info]")
    result = cache_maintenance.derive_project_references(project, cache_root=cache)
    assert result["status"] == "resolved", result
    assert result["keys"] == []


def test_missing_referenced_input_marks_project_unresolved(tmp_path, fake_ffmpeg):
    cache = tmp_path / "cache"
    (cache / "segments").mkdir(parents=True)
    project = _make_project(
        tmp_path / "proj", renders=[_render_record("missing.mp4")], source=False
    )
    result = cache_maintenance.derive_project_references(project, cache_root=cache)
    assert result["status"] == "unresolved"
    assert result["reason"] == "incomplete_params"


def test_module_has_no_implicit_delete_helpers():
    source = MODULE.read_text(encoding="utf-8")
    assert "shutil.rmtree" not in source
    assert "os.remove" not in source
    assert "os.unlink" not in source
    assert source.count(".unlink(") == 1


def test_cli_dry_run_then_explicit_apply(tmp_path):
    cache = tmp_path / "cache"
    segments = cache / "segments"
    segments.mkdir(parents=True)
    project = _make_project(tmp_path / "proj", renders=[], assemble_segment_cache=False)
    now = time.time()
    old = now - 40 * 86400
    candidate = _write(segments / (("ab" * 32) + ".mp4"), b"candidate bytes")
    _set_times(candidate, old)
    keeper = _write(segments / (("cd" * 32) + ".mp4"), b"new entry")
    _set_times(keeper, now - 3600)
    shot = _write(cache / "shot_index" / (("ef" * 32) + ".mp4"), b"shot")
    _set_times(shot, old)
    base_cmd = [
        sys.executable,
        str(MODULE),
        "--cache-root",
        str(cache),
        "--days",
        "14",
        "--project-root",
        str(project),
    ]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    dry = subprocess.run(base_cmd, capture_output=True, timeout=120, env=env)
    assert dry.returncode == 0, dry.stderr.decode("utf-8", "replace")
    plan = json.loads(dry.stdout.decode("utf-8"))
    assert [Path(item["path"]).resolve() for item in plan["candidates"]] == [candidate.resolve()]
    assert candidate.exists() and keeper.exists() and shot.exists()

    applied = subprocess.run(base_cmd + ["--apply"], capture_output=True, timeout=120, env=env)
    assert applied.returncode == 0, applied.stderr.decode("utf-8", "replace")
    report = json.loads(applied.stdout.decode("utf-8"))
    assert report["mode"] == "apply"
    assert report["apply"]["removed_count"] == 1
    assert not candidate.exists()
    assert keeper.exists() and shot.exists()
