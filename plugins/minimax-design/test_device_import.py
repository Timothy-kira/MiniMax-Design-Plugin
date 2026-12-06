from datetime import datetime
import json
import os
from pathlib import Path
from threading import Event

import pytest

import device_import
import server


@pytest.fixture(autouse=True)
def temporary_import_home(monkeypatch, tmp_path):
    monkeypatch.setenv("MINIMAX_DESIGN_IMPORT_HOME", str(tmp_path / "import-jobs"))
    monkeypatch.setenv("MINIMAX_SOURCE_CACHE", str(tmp_path / "source-cache"))


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _call(source, destination, **options):
    response = server.dispatch({
        "method": "tools/call",
        "params": {"name": "import_device_media", "arguments": {
            "source": str(source), "destination": str(destination), **options,
        }},
    })
    assert not response.get("isError"), response
    return response["structuredContent"]


@pytest.mark.parametrize("pipeline", [False, True])
def test_import_reuses_existing_and_same_batch_duplicates_with_real_copies(tmp_path, pipeline):
    device = tmp_path / "camera" / "DCIM"
    local = tmp_path / "project" / "originals"
    common = b"x" * device_import.PREFIX_SIZE
    old = _write(local / "backups" / "earlier.mov", common + b"0001")
    existing_copy = _write(device / "100MEDIA" / "renamed.MP4", old.read_bytes())
    first = _write(device / "100MEDIA" / "DJI_0001.MP4", common + b"0002")
    second = _write(device / "101MEDIA" / "DJI_0001.MP4", common + b"0003")
    same_batch = _write(device / "101MEDIA" / "DJI_0002.MP4", second.read_bytes())
    proxy = _write(device / "101MEDIA" / "DJI_0002.LRF", b"preview")

    initial = _call(device, local, pipeline=pipeline)
    assert (initial["copied"], initial["duplicates"], initial["errors"]) == (2, 2, 0), initial
    items = {Path(item["source"]): item for item in initial["items"]}
    a = local / "DJI_0001.MP4"
    b = local / "DJI_0001 (2).MP4"
    assert a.read_bytes() == first.read_bytes()
    assert b.read_bytes() == second.read_bytes()
    assert Path(items[existing_copy]["destination"]) == old
    assert Path(items[same_batch]["destination"]) == b
    assert proxy.is_file() and not (local / proxy.name).exists()

    repeated = _call(device, local, pipeline=pipeline)
    assert (repeated["copied"], repeated["duplicates"], repeated["errors"]) == (0, 4, 0)
    assert repeated["bytes_copied"] == 0
    assert repeated["bytes_not_written"] == 4 * (len(common) + 4)
    assert {p.relative_to(local) for p in local.rglob("*") if p.suffix.lower() in {".mp4", ".mov"}} == {
        a.relative_to(local), b.relative_to(local), old.relative_to(local),
    }


def test_changed_source_never_publishes_partial_file(tmp_path, monkeypatch):
    device, local = tmp_path / "camera", tmp_path / "project"
    source = _write(device / "clip.mp4", b"original")
    copy = device_import.shutil.copyfileobj

    def interrupted(stream, output, length):
        copy(stream, output, length)
        source.write_bytes(b"replaced during copy")

    with monkeypatch.context() as patch:
        patch.setattr(device_import.shutil, "copyfileobj", interrupted)
        failed = _call(device, local)
    assert failed["errors"] == 1 and failed["copied"] == 0
    assert not (local / source.name).exists()
    assert not list(local.glob("*.part"))

    result = _call(device, local)
    assert result["copied"] == 1 and result["errors"] == 0, result
    assert (local / source.name).read_bytes() == source.read_bytes()


def test_missing_local_candidate_does_not_block_import(tmp_path, monkeypatch):
    device, local = tmp_path / "device", tmp_path / "originals"
    source = _write(device / "clip.mov", b"media")
    candidate = _write(local / "previous.mov", source.read_bytes())
    real_open = device_import._open_checked

    def remove_candidate(path, info):
        if path == candidate:
            path.unlink()
        return real_open(path, info)

    monkeypatch.setattr(device_import, "_open_checked", remove_candidate)
    result = _call(device, local)
    assert (result["copied"], result["duplicates"], result["errors"]) == (1, 0, 0), result
    assert (local / source.name).read_bytes() == source.read_bytes()


def test_device_dates_use_dji_recording_date_and_reuse_across_date_folders(tmp_path):
    device, local = tmp_path / "card", tmp_path / "videos"
    first = _write(device / "DJI_20261205115452_0098_D.MP4", b"one clip")
    second = _write(device / "DJI_20261206115452_0099_D.MP4", b"another clip")
    duplicate = _write(device / "DJI_20261206115552_0100_D.MP4", first.read_bytes())
    result = _call(device, local, device="Pocket 4")
    media = local / "Pocket 4" / "原片"
    stored_first = media / "2026-12-05" / first.name
    assert stored_first.read_bytes() == first.read_bytes()
    assert (media / "2026-12-06" / second.name).read_bytes() == second.read_bytes()
    assert Path(result["edits_directory"]) == local / "Pocket 4" / "剪辑"
    reused = next(item for item in result["items"] if Path(item["source"]) == duplicate)
    assert reused["recording_date"] == "2026-12-06"
    assert reused["date_basis"] == "recording_filename"
    assert Path(reused["destination"]) == stored_first



def test_scan_and_import_cli_use_the_same_recording_date_selection(tmp_path, capsys):
    card, local = tmp_path / "memory", tmp_path / "videos"
    dji = _write(card / "DCIM" / "DJI_20250501120000_0001_D.MP4", b"first")
    other = _write(card / "PRIVATE" / "other.MOV", b"second")
    omitted = _write(card / "DCIM" / "DJI_20250503120000_0002_D.MP4", b"omitted")
    _write(card / "DCIM" / "DJI_20250501120000_0001_D.LRF", b"proxy")
    fallback_time = datetime(2025, 5, 2, 12).timestamp()
    for file in (dji, other):
        os.utime(file, (fallback_time, fallback_time))
    dates = ["--date", "2025-05-01", "--date", "2025-05-02"]

    assert device_import.main(["scan", str(card), *dates]) == 0
    scan = json.loads(capsys.readouterr().out)
    assert scan["days"] == {"2025-05-01": {"count": 1, "bytes": 5},
                            "2025-05-02": {"count": 1, "bytes": 6}}
    assert scan["count"] == 2 and scan["bytes"] == 11
    assert [(Path(item["source"]), item["relative_path"], item["date_basis"]) for item in scan["files"]] == [
        (dji, f"DCIM/{dji.name}", "recording_filename"),
        (other, "PRIVATE/other.MOV", "last_modified"),
    ]
    assert not local.exists()

    assert device_import.main(["import", str(card), str(local), "--device", "Camera", *dates]) == 0
    imported = json.loads(capsys.readouterr().out)
    assert (imported["copied"], imported["errors"]) == (2, 0)
    assert [Path(item["source"]) for item in imported["items"]] == [dji, other]
    originals = local / "Camera" / "原片"
    assert (originals / "2025-05-01" / dji.name).read_bytes() == b"first"
    assert (originals / "2025-05-02" / other.name).read_bytes() == b"second"
    assert not list(local.rglob(omitted.name))


def test_filtered_import_rejects_empty_or_invalid_selection_before_copy(tmp_path):
    media, target = tmp_path / "card", tmp_path / "copy"
    source = _write(media / "DJI_20250501120000_0001_D.MP4", b"media")
    assert device_import.scan_device_media(str(media), ["2025-05-02"])["count"] == 0
    with pytest.raises(ValueError, match="No supported originals"):
        device_import.import_device_media(str(media), str(target), dates=["2025-05-02"])
    with pytest.raises(ValueError, match="Invalid recording date"):
        device_import.import_device_media(str(media), str(target), dates=["2025-05-33"])
    with pytest.raises(ValueError, match="outside the requested recording dates"):
        device_import.import_device_media(str(media), str(target), allowed_paths=[source], dates=["2025-05-02"])
    with pytest.raises(ValueError, match="device label"):
        device_import.import_device_media(str(media), str(target), device="CON")
    assert not target.exists()


def test_pipeline_overlaps_read_with_durability_barrier_and_keeps_progress_order(tmp_path, monkeypatch):
    source, target = tmp_path / "card", tmp_path / "originals"
    incoming = [_write(source / f"{i}.mov", b"x" * (i + 1)) for i in range(8)]
    next_batch_is_staging = Event()
    sync, stage, publish = device_import._sync_copy, device_import._stage_copy, device_import._publish
    synced = set()
    completed = []

    def stage_next(stream, path, *args, **kwargs):
        if path == incoming[4]:
            next_batch_is_staging.set()
        return stage(stream, path, *args, **kwargs)

    def sync_batch(staged):
        if staged.source == incoming[0]:
            assert next_batch_is_staging.wait(timeout=5), "reader was blocked by writer"
        sync(staged)
        synced.add(staged.source)

    def check_publication(temp, directory, name):
        batch_start = 0 if name < "4.mov" else 4
        assert set(incoming[batch_start:batch_start + 4]) <= synced
        return publish(temp, directory, name)

    monkeypatch.setattr(device_import, "_stage_copy", stage_next)
    monkeypatch.setattr(device_import, "_sync_copy", sync_batch)
    monkeypatch.setattr(device_import, "_publish", check_publication)
    result = device_import.import_device_media(
        str(source), str(target), pipeline=True,
        on_item=lambda item, report: completed.append((item["source"], report["copied"])),
    )
    assert result["copied"] == len(incoming)
    assert completed == [(str(path), i) for i, path in enumerate(incoming, 1)]


def test_pipeline_failed_flush_and_source_mutation_do_not_publish(tmp_path, monkeypatch):
    source, target = tmp_path / "card", tmp_path / "originals"
    failed_flush = _write(source / "a.mov", b"x")
    mutated = _write(source / "b.mov", b"xy")
    good = _write(source / "c.mov", b"xyz")
    sync = device_import._sync_copy

    def fail_or_mutate(staged):
        if staged.source == failed_flush:
            raise OSError("synthetic sync failure")
        sync(staged)
        if staged.source == mutated:
            mutated.write_bytes(b"changed while its staged copy was being flushed")

    monkeypatch.setattr(device_import, "_sync_copy", fail_or_mutate)
    result = _call(source, target, pipeline=True)
    assert (result["copied"], result["errors"]) == (1, 2), result
    assert [p.name for p in target.iterdir() if p.is_file() and p.suffix != ".lock"] == [good.name]
    assert (target / good.name).read_bytes() == good.read_bytes()


def test_mcp_allowed_paths_selects_only_explicit_originals(tmp_path):
    source, target = tmp_path / "card", tmp_path / "originals"
    excluded = _write(source / "a.mov", b"original")
    selected = _write(source / "b.mov", b"selected")
    result = _call(source, target, allowed_paths=[str(selected)])
    assert [item["source"] for item in result["items"]] == [str(selected)]
    assert not (target / excluded.name).exists()
    assert (target / selected.name).read_bytes() == selected.read_bytes()
