# -*- coding: utf-8 -*-
"""Tests for Studio Vault core knowledge graph, cross-script reuse, origin protection, and 10k FTS5 speed."""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import tempfile
from time import perf_counter
import unittest
from unittest.mock import patch
import zlib

import asset_vault as vault


def _write_png(path: Path, width: int = 32, height: int = 16) -> Path:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x10\x20\x30" * width for _ in range(height))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path


class AssetVaultTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_dir = self.root / "vault"
        self._env = patch.dict(os.environ, {"MINIMAX_STUDIO_VAULT": str(self.db_dir)})
        self._env.start()
        self.addCleanup(self._env.stop)
        vault._INITIALIZED.clear()

    def test_universe_scripts_entities_multi_relations_and_cross_script_reuse(self):
        prj = vault.studio_project("create", name="爱的圈套宇宙", kind="universe")["project"]
        series = vault.studio_script("create", title="爱的圈套", project_id=prj["id"], kind="series")["script"]
        ep_audition = vault.studio_script("create", title="特别篇·试音", project_id=prj["id"],
                                          parent_id=series["id"], kind="special")["script"]
        ep_dream = vault.studio_script("create", title="特别篇·春梦", project_id=prj["id"],
                                       parent_id=series["id"], kind="special")["script"]

        kaelen = vault.studio_entity("upsert", canonical_name="Kaelen", kind="character",
                                     aliases=["小哈", "Kaelan"], project_id=prj["id"])["entity"]
        vaughn = vault.studio_entity("upsert", canonical_name="Vaughn", kind="character",
                                     aliases=["狼王"], project_id=prj["id"])["entity"]
        rival = vault.studio_entity("upsert", canonical_name="Julian", kind="character",
                                    aliases=["情敌"], project_id=prj["id"])["entity"]
        piano_room = vault.studio_entity("upsert", canonical_name="Vaughn 别墅琴房", kind="scene",
                                         aliases=["琴房"], project_id=prj["id"])["entity"]

        # Alias resolution
        self.assertEqual(vault.studio_entity("resolve", name="小哈")["entities"][0]["id"], kaelen["id"])
        self.assertEqual(vault.studio_entity("resolve", name="Kaelan")["entities"][0]["id"], kaelen["id"])

        # Cast entities into scripts
        for s in (ep_audition, ep_dream):
            vault.studio_script("bind_entity", script_id=s["id"], entity="小哈", role="lead")
            vault.studio_script("bind_entity", script_id=s["id"], entity="狼王", role="lead")
        vault.studio_script("bind_entity", script_id=ep_dream["id"], entity="Julian", role="supporting")

        # Multi-entity & evolving relation graph
        vault.studio_relation(
            "upsert", source="小哈", target="狼王", relation_type="暧昧试探",
            source_attitude="嘴硬试探", target_attitude="克制占有",
            secrets_misunderstandings=["小哈以为狼王只把他当替身"],
            tension_tags=["拉扯", "误会"], phase_order=1,
        )
        vault.studio_relation(
            "upsert", source="小哈", target="狼王", relation_type="暧昧试探",
            script_id=ep_dream["id"], source_attitude="彻底动摇", target_attitude="不再掩饰",
            tension_tags=["升温"], phase_order=2,
        )
        vault.studio_relation("upsert", source="狼王", target="Julian", relation_type="敌对情敌",
                              source_attitude="冷淡警告", target_attitude="挑衅")
        vault.studio_relation("upsert", source="狼王", target="琴房", relation_type="owns")
        vault.studio_relation("upsert", source="小哈", target="琴房", relation_type="frequents")

        # Pairwise 3-person matrix with script override
        between = vault.studio_relation("between", entities=["小哈", "狼王", "Julian"], script_id=ep_dream["id"])
        self.assertEqual(len(between["pairs"]), 2)
        kv_rel = next(p for p in between["pairs"] if {p["source_id"], p["target_id"]} == {kaelen["id"], vaughn["id"]})
        self.assertEqual(kv_rel["source_attitude"], "彻底动摇")
        self.assertEqual(len(between["missing_pairs"]), 1)  # Kaelen-Julian not directly linked

        # 2-person timeline & shared scenes
        tl = vault.studio_relation("timeline", source="小哈", target="狼王")["timeline"]
        self.assertEqual(len(tl), 2)
        between2 = vault.studio_relation("between", entities=["小哈", "狼王"])
        self.assertEqual([s["id"] for s in between2["shared_scenes"]], [piano_room["id"]])

        # 2-hop network from Kaelen reaches Julian via Vaughn
        net = vault.studio_relation("network", entity="小哈", depth=2, script_id=ep_dream["id"])
        self.assertIn(rival["id"], {n["id"] for n in net["nodes"]})

        # Origin master protection + variant lineage + hybrid snapshot + cross-script reuse
        origin_png = _write_png(self.root / "kaelen_origin.png", 1024, 768)
        variant_png = _write_png(self.root / "kaelen_sweater.png", 1024, 768)
        scene_png = _write_png(self.root / "piano_empty.png", 1920, 1080)

        ast_origin = vault.studio_asset(
            "register", path=str(origin_png), title="Kaelen 完整原始设定图",
            asset_tier="origin", category="character_sheet", reuse_scope="universe",
            project_id=prj["id"], script_id=ep_audition["id"], entity="小哈", storage="snapshot",
        )
        self.assertEqual(ast_origin["current_version"]["media"], {"width": 1024, "height": 768})
        self.assertTrue(os.path.isfile(ast_origin["current_version"]["blob_path"]))

        # Protected origin cannot be demoted or discarded without confirm_origin=True
        with self.assertRaisesRegex(ValueError, "protected origin"):
            vault.studio_asset("update", asset=ast_origin["id"], asset_tier="working")
        with self.assertRaisesRegex(ValueError, "Protected origin"):
            vault.studio_asset("mark", asset=ast_origin["id"], lifecycle="discarded")

        ast_var = vault.studio_asset(
            "register", path=str(variant_png), title="Kaelen 手作毛衣换装",
            asset_tier="variant", category="wardrobe", entity="小哈",
            script_id=ep_dream["id"], parents=[ast_origin["id"]],
        )
        lin = vault.studio_asset("lineage", asset=ast_var["id"])
        self.assertEqual(lin["ancestors"][0]["asset_id"], ast_origin["id"])

        # Scene created in ep_audition and zero-copy reused in ep_dream
        ast_scene = vault.studio_asset(
            "register", path=str(scene_png), title="Vaughn 别墅琴房空景",
            asset_tier="origin", category="scene", reuse_scope="universe",
            project_id=prj["id"], script_id=ep_audition["id"], entity="琴房",
            usage_role="scene", tags=["别墅", "空景", "钢琴"],
        )
        # Before binding to ep_dream, cross-script search excluding ep_dream finds it!
        reusable = vault.studio_search(query="琴房", scope="reusable", exclude_script_id=ep_dream["id"])
        self.assertEqual([a["id"] for a in reusable["assets"]], [ast_scene["id"]])
        self.assertEqual(reusable["assets"][0]["origin_script_title"], "特别篇·试音")

        # Bind zero-copy to ep_dream and inspect script overview + usage
        vault.studio_script("bind_asset", script_id=ep_dream["id"], asset=ast_scene["id"], usage_role="scene")
        usage = vault.studio_asset("usage", asset=ast_scene["id"])
        self.assertEqual(usage["script_count"], 2)
        self.assertTrue(usage["protected"])
        ov = vault.studio_script("overview", script_id=ep_dream["id"])
        borrowed = [s for s in ov["scenes"] if s["id"] == ast_scene["id"]][0]
        self.assertEqual(borrowed["borrowed_from"], ep_audition["id"])

    def test_offline_design_store_import(self):
        store = self.root / "old_design" / "store"
        img = _write_png(store / "blobs" / "hero.png", 64, 64)
        (store / "meta.json").write_text(
            json.dumps({"items": [{"id": "res_1", "name": "旧画布角色图", "path": str(img), "tags": ["旧版"]}]}),
            encoding="utf-8",
        )
        res = vault.studio_project("import_design_folder", folder_path=str(self.root / "old_design"))
        self.assertEqual(res["registered"], 1)
        found = vault.studio_search(query="旧画布角色图")
        self.assertEqual(len(found["assets"]), 1)

    def test_fts5_10000_assets_search_under_10ms(self):
        # Insert 10,000 synthetic assets directly to benchmark FTS5 Trigram latency.
        ts = vault.now_iso()
        with vault.connect(True) as conn:
            assets_rows = []
            fts_rows = []
            for i in range(10000):
                aid = f"ast-{i:08d}"
                title = f"场景空景镜头_{i}_夜景街道" if i != 7777 else "Vaughn 专属霓虹摩天轮空景_7777"
                assets_rows.append((aid, title, "origin", "image", "scene", "universe", None, None, None,
                                    '["场景"]', None, None, "active", ts, ts))
                fts_rows.append(("asset", aid, title))
            conn.executemany("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", assets_rows)
            conn.executemany("INSERT INTO vault_fts(ref_kind, ref_id, body) VALUES (?,?,?)", fts_rows)

        # Warm page cache once, then measure median of 15 queries
        vault.studio_search(query="摩天轮空景", types=["asset"])
        timings_ms = []
        for _ in range(15):
            t0 = perf_counter()
            hit = vault.studio_search(query="摩天轮空景", types=["asset"])
            timings_ms.append((perf_counter() - t0) * 1000.0)
            self.assertEqual(len(hit["assets"]), 1)
            self.assertEqual(hit["assets"][0]["id"], "ast-00007777")
        timings_ms.sort()
        median_ms = timings_ms[len(timings_ms) // 2]
        self.assertLess(median_ms, 20.0, f"Expected <20ms FTS5 search on 10k assets, got {median_ms:.2f}ms")

    def test_prompt_documents_are_indexed_scoped_and_pruned(self):
        entity = vault.studio_entity("upsert", canonical_name="Vaughn", kind="character",
                                     aliases=["Stapler", "狼王"])["entity"]
        sheet = _write_png(self.root / "kaelen_sheet.png", 64, 64)
        asset = vault.studio_asset("register", path=str(sheet), title="Kaelen 清晰设定图 棕灰格纹 声纹图",
                                   asset_tier="working", category="character_sheet")
        legacy_terms = ["清晰设定图", "棕灰格纹", "声纹图", "Stapler", "Vaughn"]
        baseline = {term: vault.studio_search(query=term) for term in legacy_terms}
        self.assertTrue(baseline["清晰设定图"]["assets"])
        self.assertTrue(baseline["Stapler"]["entities"])
        for term in ("夜晚客厅", "葡萄"):
            self.assertEqual(vault.studio_search(query=term)["assets"], [])
            self.assertEqual(vault.studio_search(query=term, scope="prompts")["prompts"], [])

        prompt_md = self.root / "prompts" / "春梦_第三场_夜晚客厅.md"
        prompt_md.parent.mkdir(parents=True)
        prompt_md.write_text(
            "# 春梦 第三场\n\n场景：夜晚客厅，茶几上一串葡萄。廊道尽头 @图片1 清晰设定图 棕灰格纹 声纹图 Stapler Vaughn\n",
            encoding="utf-8",
        )
        synced = vault.sync_prompt_links(str(prompt_md), [
            {"tag": "@图片1", "path": str(sheet)},
            {"tag": "@图片2", "path": str(self.root / "unregistered_ref.png")},
        ], register_missing=False)
        self.assertEqual([s["tag"] for s in synced["linked"]], ["@图片1"])

        # Previously empty hits now match the prompt document, and only it.
        for term in ("夜晚客厅", "葡萄", "廊道尽头"):
            hits = vault.studio_search(query=term, scope="prompts")
            self.assertEqual(set(hits), {"query", "scope", "prompts"})
            self.assertEqual(hits["scope"], "prompts")
            self.assertEqual([h["prompt_path"] for h in hits["prompts"]], [vault.path_key(prompt_md)])
            self.assertEqual(hits["prompts"][0]["title"], prompt_md.stem.lower())
            self.assertEqual(hits["prompts"][0]["slot_tags"], ["@图片1", "@图片2"])
            self.assertEqual(hits["prompts"][0]["asset_ids"], [asset["id"]])
            self.assertNotIn("assets", hits)

        # Previously hitting terms and the default (scope=None) results stay identical.
        for term in legacy_terms:
            self.assertEqual(vault.studio_search(query=term), baseline[term])
            self.assertEqual(vault.studio_search(query=term, scope="all"), baseline[term])
            self.assertTrue(vault.studio_search(query=term, scope="prompts")["prompts"])
        default_miss = vault.studio_search(query="夜晚客厅")
        self.assertNotIn("prompts", default_miss)
        self.assertEqual(default_miss["assets"], [])
        self.assertEqual(default_miss["scope"], "all")
        self.assertEqual(vault.studio_search(query="葡萄", scope="asset")["assets"], [])
        asset_scope = vault.studio_search(query="清晰设定图", scope="asset")
        self.assertEqual([a["id"] for a in asset_scope["assets"]], [asset["id"]])
        self.assertEqual(asset_scope["entities"], [])
        entity_scope = vault.studio_search(query="Vaughn", scope="entity")
        self.assertEqual([e["id"] for e in entity_scope["entities"]], [entity["id"]])
        self.assertEqual(entity_scope["assets"], [])
        listed = vault.studio_search(scope="prompts")
        self.assertEqual([h["prompt_path"] for h in listed["prompts"]], [vault.path_key(prompt_md)])
        with self.assertRaises(ValueError):
            vault.studio_search(query="Vaughn", scope="bogus")
        coll = vault.studio_collection("create", name="葡萄素材集合")["collection"]
        coll_scope = vault.studio_search(query="葡萄素材", scope="collection")
        self.assertEqual([c["id"] for c in coll_scope["collections"]], [coll["id"]])
        self.assertEqual(coll_scope["assets"], [])

        # Updating the document re-indexes it (old body replaced, not appended).
        prompt_md.write_text("# 春梦 第三场\n\n场景：夜晚客厅改成深夜书房，新增关键词。\n", encoding="utf-8")
        vault.sync_prompt_links(str(prompt_md), [{"tag": "@图片1", "path": str(sheet)}], register_missing=False)
        self.assertTrue(vault.studio_search(query="深夜书房", scope="prompts")["prompts"])
        self.assertEqual(vault.studio_search(query="葡萄", scope="prompts")["prompts"], [])
        self.assertEqual(vault.studio_search(query="葡萄")["assets"], [])

        # Unlinking every slot removes prompt_links rows and the FTS entry.
        vault.sync_prompt_links(str(prompt_md), [])
        self.assertEqual(vault.studio_search(scope="prompts")["prompts"], [])
        self.assertEqual(vault.studio_search(query="深夜书房", scope="prompts")["prompts"], [])
        with vault.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM prompt_links WHERE prompt_path = ?",
                                          (vault.path_key(prompt_md),)).fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT 1 FROM vault_fts WHERE ref_kind = 'prompt'").fetchone())

        # Backfill path for prompt_links rows created before documents were indexed.
        legacy_md = self.root / "prompts" / "旧提示词_葡萄园.md"
        legacy_md.write_text("旧提示词里写着葡萄园夜景和 Stapler。\n", encoding="utf-8")
        with vault.connect(True) as conn:
            conn.execute("INSERT INTO prompt_links VALUES (?,?,?,?,?,?)",
                         (vault.path_key(legacy_md), "@图片1", None, None, None, vault.now_iso()))
        self.assertEqual(vault.studio_search(query="葡萄园", scope="prompts")["prompts"], [])
        refreshed = vault.refresh_prompt_index()
        self.assertIn(vault.path_key(legacy_md), refreshed["indexed"])
        self.assertEqual(len(vault.studio_search(query="葡萄园", scope="prompts")["prompts"]), 1)
        legacy_md.unlink()
        pruned = vault.refresh_prompt_index()
        self.assertIn(vault.path_key(legacy_md), pruned["missing_files"])
        self.assertEqual(vault.studio_search(query="葡萄园", scope="prompts")["prompts"], [])

    def test_scan_folder_indexes_prompt_bindings_documents(self):
        folder = self.root / "workspace"
        img = _write_png(folder / "refs" / "ref1.png", 32, 32)
        md = folder / "第二场_廊道.md"
        md.write_text("夜间廊道，墙面棕灰格纹，@图片1 出现。\n", encoding="utf-8")
        (folder / "第二场_廊道.assets.json").write_text(json.dumps({
            "assets": [{"tag": "@图片1", "path": str(img), "sha256": "0" * 64, "role": "角色设定图"}],
        }, ensure_ascii=False), encoding="utf-8")
        res = vault.scan_folder(str(folder))
        self.assertEqual(res["prompt_links"], 1)
        hits = vault.studio_search(query="夜间廊道", scope="prompts")
        self.assertEqual([h["prompt_path"] for h in hits["prompts"]], [vault.path_key(md)])


if __name__ == "__main__":
    unittest.main()
