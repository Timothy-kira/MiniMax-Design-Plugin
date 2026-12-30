"""Deferred cleanup uses a reviewed intermediate set and the confirmed episode order."""

import json
from pathlib import Path

import pytest

from episode_index import upsert_series_episode
from series_cleanup import QUEUE_NAME, series_cleanup


@pytest.fixture
def series(tmp_path):
    episodes = []
    for offset, (season, number) in enumerate(((1, 1), (1, 2), (1, 3), (2, 1)), 1):
        edition = tmp_path / str(offset)
        edition.mkdir()
        for name in ("original.mp4", "final.mp4", "alternate.mp4", "render.mp4"):
            (edition / name).write_bytes(name.encode())
        (edition / "edit-project.json").write_text(json.dumps({
            "sources": {"camera": {"path": "original.mp4"}}, "output": {"path": "final.mp4"},
            "cleanup": {"exports": ["final.mp4", "alternate.mp4"],
                        "intermediates": ["render.mp4", "alternate.mp4"], "keep": []},
        }), encoding="utf-8")
        episodes.append({"id": f"e{offset}", "episode": f"Episode {offset}", "season": season, "number": number,
                         "project": f"{offset}/edit-project.json"})
    episodes.insert(1, {"id": "special", "episode": "Bonus", "kind": "special"})
    episodes.insert(2, {"id": "unplaced", "episode": "Unplaced", "position_confirmed": False})
    index = tmp_path / "edit-series.json"
    index.write_text(json.dumps({"episodes": episodes}), encoding="utf-8")
    return str(index), tmp_path


def approve(index):
    preview = series_cleanup(index, action="preview", episode="e1", final="final.mp4")
    assert [item["path"] for item in preview["files"]] == ["render.mp4"]
    series_cleanup(index, action="schedule", episode="e1", final="final.mp4", preview_id=preview["preview_id"],
                   user_request="Approve this intermediate cleanup after three episodes", confirm=True)
    return preview


def test_cleanup_after_three_regular_episodes_crosses_season_and_keeps_exports(series):
    index, root = series
    summary = series_cleanup(index, episode="e4")
    assert summary["episodes"][0]["due"] and summary["episodes"][0]["state"] == "not_scheduled"
    assert not (root / QUEUE_NAME).exists()
    approve(index)
    assert (root / "1/render.mp4").exists()
    assert series_cleanup(index, action="advance", episode="e3")["applied"] == []
    assert series_cleanup(index, action="advance", episode="special")["state"] == "not_in_regular_timeline"
    assert (root / "1/render.mp4").exists()
    done = series_cleanup(index, action="advance", episode="e4")
    assert done["episodes"][0]["due"] and done["episodes"][0]["later_regular_episodes"] == 3
    assert done["applied"][0]["state"] == "completed"
    assert not (root / "1/render.mp4").exists()
    assert all((root / "1" / name).exists() for name in ("original.mp4", "final.mp4", "alternate.mp4"))
    assert series_cleanup(index, action="advance", episode="e2")["state"] == "earlier_episode"
    assert series_cleanup(index, action="advance", episode="e4")["applied"] == []


def test_changed_files_require_review_and_do_not_clear_anything(series):
    index, root = series
    preview = approve(index)
    changed = root / "1/render.mp4"
    changed.write_bytes(b"changed after approval")
    report = series_cleanup(index, action="advance", episode="e4")
    assert report["applied"][0]["state"] == "needs_review"
    assert changed.read_bytes() == b"changed after approval"
    with pytest.raises(ValueError, match="preview changed"):
        series_cleanup(index, action="schedule", episode="e1", final="final.mp4", preview_id=preview["preview_id"],
                       user_request="Approve", confirm=True)


def test_scheduling_needs_approval_and_can_be_cancelled(series):
    index, root = series
    file_path = root / "1/render.mp4"
    with pytest.raises(ValueError, match="exact approval"):
        series_cleanup(index, action="schedule", episode="e1", final="final.mp4", preview_id="a" * 64)
    assert not (root / QUEUE_NAME).exists()
    approve(index)
    assert series_cleanup(index, action="cancel", episode="e1")["state"] == "cancelled"
    assert series_cleanup(index, action="advance", episode="e4")["applied"] == []
    assert file_path.exists()


def test_scheduled_preview_survives_new_episode_registration_and_keeps_reviewed_delay(series):
    index, root = series
    document = json.loads(Path(index).read_bytes())
    next_episode = document["episodes"].pop()
    Path(index).write_text(json.dumps(document), encoding="utf-8")
    approve(index)
    document["cleanup_after_episodes"] = 1
    Path(index).write_text(json.dumps(document), encoding="utf-8")
    upsert_series_episode(index, next_episode)
    assert series_cleanup(index, action="advance", episode="e2")["applied"] == []
    assert (root / "1/render.mp4").exists()
    assert series_cleanup(index, action="advance", episode="e4")["applied"][0]["state"] == "completed"
