# -*- coding: utf-8 -*-
"""Regression tests for cross-agent prompt <-> asset JSON bindings & Design local_path enrichment."""

from contextlib import contextmanager
from PIL import Image
import pytest

import controller
import design_bridge
import prompt_bindings
import server
import tool_registry


def _write_sample_prompt(path, tags=("@图片1", "@图片2")):
    lines = [
        "# 第三场测试分镜",
        "",
        "素材职责：",
        *(f"- {tag} 测试角色参考 {i + 1}" for i, tag in enumerate(tags)),
        "",
        "| 时间 | 动作与切镜 |",
        "| --- | --- |",
        f"| 0–5 秒 | {' 与 '.join(tags)} 入画对话。 |",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_bind_get_list_drift_and_pack(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "ROOT", tmp_path / ".state")
    img1 = tmp_path / "ver_aaa111.jpg"
    img2 = tmp_path / "ver_bbb222.png"
    Image.new("RGB", (640, 360), (200, 60, 60)).save(img1, format="JPEG")
    Image.new("RGB", (480, 720), (60, 120, 200)).save(img2, format="PNG")

    prompt_md = tmp_path / "SR_第三场_定稿.md"
    _write_sample_prompt(prompt_md, ("@图片1", "@图片2"))

    # 1. Unbound prompt still parses expected tags and roles
    unbound = prompt_bindings.prompt_asset_bindings(action="get", prompt_path=str(prompt_md))
    assert unbound["status"] == "unbound"
    assert unbound["parsed_prompt_tags"] == ["@图片1", "@图片2"]
    assert unbound["parsed_prompt_roles"]["@图片1"] == "测试角色参考 1"

    # 2. Bind ordered assets -> writes sibling .assets.json with checksums & stdlib dimensions
    bound = prompt_bindings.prompt_asset_bindings(
        action="bind",
        prompt_path=str(prompt_md),
        project_id="p_sr",
        project_name="SR",
        episode="第三场",
        updated_by="antigravity",
        assets=[
            {
                "path": str(img1),
                "character": "Spencer",
                "design_project_id": "p_sr",
                "composition_id": "cmp_1",
                "resource_id": "res_1",
                "version_id": "ver_aaa111",
            },
            {
                "path": str(img2),
                "character": "Ryan",
                "role": "自定义 Ryan 角色图",
                "design_project_id": "p_sr",
                "version_id": "ver_bbb222",
            },
        ],
    )
    assert bound["status"] == "bound"
    assert bound["sync_check"]["in_sync"] is True
    assert bound["binding_path"].endswith("SR_第三场_定稿.assets.json")

    manifest_assets = bound["manifest"]["assets"]
    assert [a["tag"] for a in manifest_assets] == ["@图片1", "@图片2"]
    assert manifest_assets[0]["role"] == "测试角色参考 1"  # auto-inherited from prompt
    assert (manifest_assets[0]["width"], manifest_assets[0]["height"]) == (640, 360)
    assert (manifest_assets[1]["width"], manifest_assets[1]["height"]) == (480, 720)
    assert manifest_assets[1]["role"] == "自定义 Ryan 角色图"

    # 3. Cross-agent get + verify_hash
    fetched = prompt_bindings.prompt_asset_bindings(action="get", prompt_path=str(prompt_md), verify_hash=True)
    assert fetched["status"] == "bound"
    assert fetched["prompt_in_sync"] is True
    assert all(a["exists"] and a["sha256_match"] for a in fetched["assets"])

    # 4. Pack bound images into one <=1800px contact sheet
    packed = prompt_bindings.prompt_asset_bindings(action="pack", prompt_path=str(prompt_md), cols=2, max_side=1200)
    assert packed["count"] == 2
    assert packed["width"] <= 1200 and packed["height"] <= 1200
    assert (tmp_path / ".asset_check_SR_第三场_定稿.jpg").is_file()

    # 5. Directory list finds bound + unbound prompts
    other_md = tmp_path / "SR_第四场_定稿.md"
    _write_sample_prompt(other_md, ("@图片1",))
    listing = prompt_bindings.prompt_asset_bindings(action="list", directory=str(tmp_path))
    by_name = {item["prompt_path"]: item for item in listing["items"]}
    assert by_name[str(prompt_md)]["status"] == "bound"
    assert by_name[str(other_md)]["status"] == "unbound"

    # 6. Drift detection when prompt adds @图片3 or a file disappears
    _write_sample_prompt(prompt_md, ("@图片1", "@图片2", "@图片3"))
    img2.unlink()
    drifted = prompt_bindings.prompt_asset_bindings(action="get", prompt_path=str(prompt_md))
    assert drifted["status"] == "out_of_sync"
    assert drifted["prompt_in_sync"] is False
    assert drifted["sync_check"]["missing_in_binding"] == ["@图片3"]
    assert drifted["missing_files"] == ["@图片2"]


def test_mcp_schema_and_local_read_lane_routing():
    assert "prompt_asset_bindings" in tool_registry.TOOLS
    _, schema = tool_registry.TOOLS["prompt_asset_bindings"]
    assert tool_registry.valid_arguments(schema, {"action": "get", "prompt_path": "/abs/a.md"})
    assert tool_registry.valid_arguments(schema, {"action": "diff", "prompt_path": "/abs/a.md", "from_rev": "v1", "to_rev": "v2"})
    assert tool_registry.valid_arguments(schema, {"action": "sequence", "directory": "/abs/dir"})
    assert not tool_registry.valid_arguments(schema, {"action": "get", "unknown_field": 1})

    for read_args in (
        {"action": "get", "prompt_path": "/a.md"},
        {"action": "list", "directory": "/d"},
        {"action": "history", "prompt_path": "/a.md"},
        {"action": "diff", "prompt_path": "/a.md"},
        {"action": "sequence", "directory": "/d"},
    ):
        assert server.is_local_read({"method": "tools/call", "params": {"name": "prompt_asset_bindings", "arguments": read_args}})

    for write_args in (
        {"action": "bind", "prompt_path": "/a.md", "assets": []},
        {"action": "snapshot", "prompt_path": "/a.md"},
        {"action": "mark", "prompt_path": "/a.md", "lifecycle": "discarded"},
        {"action": "sequence", "directory": "/d", "scenes": [{"segments": [{"path": "/a.md"}]}]},
    ):
        assert not server.is_local_read({"method": "tools/call", "params": {"name": "prompt_asset_bindings", "arguments": write_args}})


def test_lifecycle_discard_revision_history_and_fast_diff(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "ROOT", tmp_path / ".state")
    img1 = tmp_path / "a.jpg"
    img2 = tmp_path / "b.jpg"
    Image.new("RGB", (320, 180), (180, 40, 40)).save(img1, format="JPEG")
    Image.new("RGB", (320, 180), (40, 180, 40)).save(img2, format="JPEG")

    # 1. Script version snapshots + history + diff
    script_md = tmp_path / "剧本二_生日惊喜.md"
    script_md.write_text("# 剧本二\n\n### 第三场：客厅\n\nSpencer 坐在沙发上。\n", encoding="utf-8")
    s1 = prompt_bindings.prompt_asset_bindings(
        action="snapshot", prompt_path=str(script_md), doc_kind="script", summary="初稿定版"
    )
    assert s1["current_rev"] == "v1" and s1["doc_kind"] == "script"

    script_md.write_text("# 剧本二\n\n### 第三场：客厅\n\nSpencer 与 Ryan 并排打游戏，窗帘后小哈打喷嚏被捂嘴。\n", encoding="utf-8")
    hist_dirty = prompt_bindings.prompt_asset_bindings(action="history", prompt_path=str(script_md))
    assert hist_dirty["has_unrecorded_changes"] is True

    # Default diff compares latest saved snapshot (v1) vs live disk file
    live_diff = prompt_bindings.prompt_asset_bindings(action="diff", prompt_path=str(script_md))
    assert live_diff["identical"] is False
    assert "第三场：客厅" in live_diff["changed_sections"]
    assert "+Spencer 与 Ryan" in live_diff["unified_diff"]

    s2 = prompt_bindings.prompt_asset_bindings(
        action="snapshot", prompt_path=str(script_md), doc_kind="script", summary="新增窗帘后打喷嚏桥段"
    )
    assert s2["current_rev"] == "v2" and s2["revision_count"] == 2
    rev_diff = prompt_bindings.prompt_asset_bindings(
        action="diff", prompt_path=str(script_md), from_rev="v1", to_rev="v2"
    )
    assert rev_diff["added_lines"] == 1 and rev_diff["removed_lines"] == 1

    # 2. Prompt discard/superseded filtering & cross-file diff with shot row & asset changes
    old_p = tmp_path / "第四场_旧版.md"
    new_p = tmp_path / "第四场_新版.md"
    old_p.write_text("- @图片1 角色旧图\n\n| 时间 | 动作与切镜 |\n| --- | --- |\n| 0–5 秒 | 全程 POV 捧蛋糕。 |\n", encoding="utf-8")
    new_p.write_text("- @图片1 角色新图\n\n| 时间 | 动作与切镜 |\n| --- | --- |\n| 0–5 秒 | 8 秒后切过肩双人与抹奶油。 |\n", encoding="utf-8")

    prompt_bindings.prompt_asset_bindings(
        action="bind", prompt_path=str(old_p), assets=[{"path": str(img1)}]
    )
    res_new = prompt_bindings.prompt_asset_bindings(
        action="bind",
        prompt_path=str(new_p),
        assets=[{"path": str(img2)}],
        supersede_paths=[str(old_p)],
        discard_reason="改为烛光告白与奶油恶作剧版",
    )
    assert res_new["superseded"][0]["lifecycle"] == "superseded"

    # Explicit discard on an unbound legacy prompt works without assets
    junk_p = tmp_path / "第四场_废弃试稿.md"
    junk_p.write_text("- @图片1 废弃试稿\n", encoding="utf-8")
    marked = prompt_bindings.prompt_asset_bindings(
        action="mark", prompt_path=str(junk_p), lifecycle="discarded", discard_reason="节奏太散，丢弃"
    )
    assert marked["lifecycle"] == "discarded" and marked["usable"] is False

    # get() loudly warns on discarded/superseded prompt and points to replacement
    got_old = prompt_bindings.prompt_asset_bindings(action="get", prompt_path=str(old_p))
    assert got_old["usable"] is False and got_old["superseded_by"] == str(new_p)
    assert "DO NOT USE" in got_old["warning"]

    # list() hides discarded & superseded by default, shows all when include_discarded=True
    active_list = prompt_bindings.prompt_asset_bindings(action="list", directory=str(tmp_path))
    active_paths = {item["prompt_path"] for item in active_list["items"]}
    assert str(new_p) in active_paths
    assert str(old_p) not in active_paths and str(junk_p) not in active_paths
    assert active_list["excluded_inactive_count"] == 2

    all_list = prompt_bindings.prompt_asset_bindings(action="list", directory=str(tmp_path), include_discarded=True)
    assert len(all_list["items"]) >= 3

    # Cross-file diff shows changed timed shot row & swapped @图片1 asset path
    file_diff = prompt_bindings.prompt_asset_bindings(
        action="diff", prompt_path=str(new_p), compare_path=str(old_p)
    )
    assert "镜头 0–5 秒" in file_diff["changed_sections"]
    assert file_diff["asset_changes"]["changed"][0]["tag"] == "@图片1"


def test_scene_and_multisegment_sequence_binding_and_warnings(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "ROOT", tmp_path / ".state")
    mother = tmp_path / "剧本.md"
    mother.write_text("# 剧本\n", encoding="utf-8")
    s1_a = tmp_path / "第一场_段1_15s.md"
    s1_b = tmp_path / "第一场_段2_15s.md"
    s2_a = tmp_path / "第二场_整段_30s.md"
    for p in (s1_a, s1_b, s2_a):
        _write_sample_prompt(p, ("@图片1",))

    seq = prompt_bindings.prompt_asset_bindings(
        action="sequence",
        directory=str(tmp_path),
        episode="骑士的生日奖励",
        mother_path=str(mother),
        scenes=[
            {
                "scene": 1,
                "title": "城堡露台",
                "segments": [
                    {"path": str(s1_a), "label": "前半段", "duration_s": 15},
                    {"path": str(s1_b), "label": "后半段", "duration_s": 15},
                ],
            },
            {
                "scene": 2,
                "title": "巨龙袭击",
                "segments": [
                    {"path": str(s2_a), "label": "完整段", "duration_s": 30},
                ],
            },
        ],
    )
    assert seq["status"] == "ok"
    assert seq["scene_count"] == 2 and seq["segment_count"] == 3 and seq["total_duration_s"] == 60.0

    # Verify automatic back-links in each segment's .assets.json
    g1b = prompt_bindings.prompt_asset_bindings(action="get", prompt_path=str(s1_b))
    assert g1b["sequence"]["scene"] == 1
    assert g1b["sequence"]["segment_index"] == 2 and g1b["sequence"]["segment_total"] == 2
    assert g1b["sequence"]["scene_offset_s"] == 15.0 and g1b["sequence"]["episode_offset_s"] == 15.0
    assert g1b["sequence"]["prev_path"] == str(s1_a)
    assert g1b["sequence"]["next_path"] == str(s2_a)
    assert g1b["sequence"]["mother_path"] == str(mother)

    # list() sorts in narrative scene/segment order
    listed = prompt_bindings.prompt_asset_bindings(action="list", directory=str(tmp_path))
    assert [it["prompt_path"] for it in listed["items"]] == [str(s1_a), str(s1_b), str(s2_a)]

    # If a segment inside the sequence gets marked discarded, sequence read flags a warning!
    prompt_bindings.prompt_asset_bindings(action="mark", prompt_path=str(s1_b), lifecycle="discarded", discard_reason="重拆为新段")
    seq_warn = prompt_bindings.prompt_asset_bindings(action="sequence", directory=str(tmp_path))
    assert seq_warn["status"] == "needs_attention"
    assert any("discarded" in w for w in seq_warn["warnings"])


def test_design_asset_members_attaches_local_path_when_store_file_exists(tmp_path, monkeypatch):
    proj_dir = tmp_path / "SR"
    store_dir = proj_dir / "store"
    store_dir.mkdir(parents=True)
    asset_file = store_dir / "ver_e882b80b015d.jpg"
    asset_file.write_bytes(b"\xff\xd8\xff\xd9")

    @contextmanager
    def fake_connect(**_options):
        def invoke(name, **arguments):
            if name == "list_projects":
                return {"projects": [{"projectId": "p_sr", "name": "SR", "folderPath": str(proj_dir)}]}
            if name == "open_project":
                return {"project": {"projectId": "p_sr", "folderPath": str(proj_dir)}}
            if name == "composition_get":
                return {
                    "items": [
                        {
                            "id": "cmp_1",
                            "revision": 2,
                            "members": [
                                {
                                    "id": "mem_1",
                                    "role": "角色参考",
                                    "resource": {
                                        "resourceId": "res_1",
                                        "resource": {"name": "蛋糕", "kind": "image", "currentVersionId": "ver_e882b80b015d"},
                                    },
                                },
                                {
                                    "id": "mem_2",
                                    "role": "未落地版本",
                                    "resource": {
                                        "resourceId": "res_2",
                                        "resource": {"name": "缺失", "kind": "image", "currentVersionId": "ver_missing"},
                                    },
                                },
                            ],
                        }
                    ]
                }
            raise AssertionError(f"Unexpected call {name}")
        yield invoke

    monkeypatch.setattr(design_bridge, "connect", fake_connect)
    monkeypatch.setattr(design_bridge, "READS", design_bridge.ReadSession())
    try:
        res = design_bridge.design_asset_members("p_sr", ["cmp_1"])
        members = res["items"][0]["members"]
        assert members[0]["local_path"] == str(asset_file)
        assert "local_path" not in members[1]
    finally:
        design_bridge.READS.close()
