"""Exercise the on-disk episode registry through its production entry points."""

import json

import pytest

from episode_index import read_series, series_entries, series_index, series_lock, timeline_entries, upsert_series_episode


def create_index(root, entries, **metadata):
    path = root / "edit-series.json"
    path.write_text(json.dumps({**metadata, "episodes": entries}, ensure_ascii=False), encoding="utf-8")
    return path


def ids(entries):
    return [entry["id"] for entry in entries]


def test_historical_edit_series_order_and_relative_project_paths_are_untouched(tmp_path):
    rows = [{"episode": "第一集", "project": "01\\edit-project.json"},
            {"episode": "第二集", "project": "02/edit-project.json"},
            {"episode": "第三集", "project": "03/edit-project.json"}]
    path = create_index(tmp_path, rows)
    saved = path.read_bytes()
    result = series_index(str(tmp_path), episode="02/edit-project.json")
    assert result["status"] == "ok"
    assert result["episode"]["title"] == "第二集"
    assert result["episode"]["project"] == str(tmp_path / "02/edit-project.json")
    assert result["episode"]["season"] is None
    assert [row["title"] for row in result["previous"]] == ["第一集"]
    assert [row["title"] for row in result["next"]] == ["第三集"]
    assert path.read_bytes() == saved


def test_confirmed_chronology_and_adjacent_season_file_lookup(tmp_path):
    path = create_index(tmp_path, [
        {"id": "s3e1", "title": "末站", "season": 3, "number": 1, "script": "第三季/01.md"},
        {"id": "unplaced", "title": "早市早餐", "script": "市场.md", "position_confirmed": False,
         "tags": ["早市"], "notes": "明确在第三集之后，准确位置待确认"},
        {"id": "bonus", "title": "番外", "season": 1, "kind": "special", "files": {"storyboard": ["番外.md"]}},
        {"id": "s1e2", "title": "旅馆", "season": 1, "number": 2, "files": {"storyboard": ["01/02分镜.md"]}},
        {"id": "s2e1", "title": "早餐", "season": 2, "number": 1, "script": "02/01.md",
         "files": {"storyboard": ["02/01分镜.md"], "edit_project": ["02/edit-project.json"]}},
        {"id": "s1e1", "title": "出发", "season": 1, "number": 1, "files": {"storyboard": ["01/01分镜.md"]}},
    ], title="旅行")
    index_path, raw = read_series(str(path))
    assert ids(timeline_entries(series_entries(index_path, raw))) == ["s1e1", "s1e2", "s2e1", "s3e1"]
    result = series_index(str(path), episode="02/01.md", before=2, after=2, kind="regular", file_kind="storyboard")
    assert result["series_title"] == "旅行"
    assert ids(result["previous"]) == ["s1e1", "s1e2"] and ids(result["next"]) == ["s3e1"]
    assert result["previous_season"]["season"] == 1
    assert ids(result["previous_season"]["episodes"]) == ["s1e1", "s1e2"]
    assert result["next_season"] == {"season": 3, "episodes": []}
    assert result["episode"]["matching_files"] == [str(tmp_path / "02/01分镜.md")]
    unplaced = series_index(str(path), episode="unplaced", query="早市")
    assert unplaced["episode"]["notes"].startswith("明确在第三集之后")
    assert unplaced["previous"] == unplaced["next"] == []
    assert ids(unplaced["episodes"]) == ["unplaced"]
    assert series_index(str(path), season=9)["status"] == "season_not_found"


def test_duplicate_titles_are_not_guessed_and_can_be_filtered_by_season(tmp_path):
    path = create_index(tmp_path, [
        {"id": "first", "title": "重逢:咖啡", "season": 1, "number": 1},
        {"id": "second", "title": "重逢:咖啡", "season": 2, "number": 1},
    ])
    result = series_index(str(path), episode="重逢:咖啡")
    assert result["status"] == "ambiguous" and ids(result["matches"]) == ["first", "second"]
    assert series_index(str(path), episode="重逢:咖啡", season=2)["episode"]["id"] == "second"
    assert series_index(str(path), episode="未登记：项目")["status"] == "episode_not_found"


def test_explicit_numbers_sort_without_inventing_a_season(tmp_path):
    path = create_index(tmp_path, [
        {"id": "fourth", "title": "第四集", "number": 4},
        {"id": "categorized", "title": "季终", "season": 1, "number": 8},
        {"id": "second", "title": "第二集", "number": 2},
        {"id": "third", "title": "第三集", "number": 3, "notes": "餐桌分镜"},
    ])
    result = series_index(str(path), episode="third", query="餐桌")
    assert ids(result["episodes"]) == ["third"]
    assert result["episode"]["season"] is None
    assert result["previous_season"] is result["next_season"] is None
    assert ids(result["previous"]) == ["categorized"] and ids(result["next"]) == ["fourth"]


def test_upsert_changes_only_requested_metadata_and_preserves_unknown_document_fields(tmp_path):
    path = create_index(tmp_path, [{"episode": "旧名称", "project": "01/edit-project.json", "reference_note": "保留"}],
                        cleanup_policy={"after_episodes": 3})
    legacy = series_index(str(path))["episodes"][0]
    updated = upsert_series_episode(str(path), {"id": legacy["id"], "title": "新名称", "script": "01/剧本.md"})
    assert updated["status"] == "updated" and updated["episode"]["id"] == legacy["id"]
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["cleanup_policy"] == {"after_episodes": 3}
    assert raw["episodes"][0]["reference_note"] == "保留"
    assert updated["episode"]["project"] == str(tmp_path / "01/edit-project.json")
    assert updated["episode"]["script"] == str(tmp_path / "01/剧本.md")


def test_first_episode_creates_index_and_invalid_or_concurrent_add_never_changes_it(tmp_path):
    data = {"id": "s01e01", "title": "第一集", "season": 1, "number": 1}
    created = upsert_series_episode(str(tmp_path), data)
    assert created["status"] == "created"
    path, _ = read_series(str(tmp_path))
    original = path.read_bytes()
    with pytest.raises(ValueError, match="unique season and episode numbers"):
        upsert_series_episode(str(path), {**data, "id": "duplicate"})
    assert path.read_bytes() == original
    with series_lock(path), pytest.raises(ValueError, match="Another operation"):
        upsert_series_episode(str(path), {**data, "id": "conflicting", "number": 2})
    assert path.read_bytes() == original
