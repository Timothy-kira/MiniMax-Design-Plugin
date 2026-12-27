# -*- coding: utf-8 -*-
"""Unit tests for automatic next-segment anchor/voice recommendation and advisory continuity audit."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import asset_vault
import prompt_bindings
import studio_audio
import studio_server
import tool_registry


def _make_png(path: Path, w: int = 320, h: int = 180) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII5B", 13, b"IHDR", w, h, 8, 2, 0, 0, 0) + b"\x00\x00\x00\x00"
    path.write_bytes(header)
    return path


def _make_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal valid 16-bit mono 16kHz PCM WAV header + 160 samples
    data = b"\x00\x00" * 160
    riff = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
    chunk = b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(riff + fmt + chunk)
    return path


class PromptContinuityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.vault_dir = self.root / "vault"
        self.project_dir = self.root / "drama_proj"
        self.assets_dir = self.project_dir / "assets"
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.env_patch = patch.dict(os.environ, {"MINIMAX_STUDIO_VAULT": str(self.vault_dir)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        asset_vault._INITIALIZED.clear()

        # Create a generic project with 4 characters covering all voice-reference modes:
        #   - Alice: has BOTH voiceprint image AND audio file (voiceprint image must win; audio as alternate)
        #   - Bob: has ONLY audio file (no voiceprint image -> audio auto-attached as @音频1)
        #   - Guard: has ONLY text voice description in entity attributes (no file -> voice_text_profiles)
        #   - SilentPropGuy: has NO audio reference at all (must be silently skipped with zero warning)
        prj = asset_vault.studio_project("create", name="demo-drama", kind="universe", root_path=str(self.project_dir))
        self.project_id = prj["project"]["id"]

        self.alice_old = _make_png(self.assets_dir / "Alice_旧造型_设定图.png")
        self.alice_cur = _make_png(self.assets_dir / "Alice_当前造型_三视图.png")
        self.alice_vp = _make_png(self.assets_dir / "Alice 声纹图.png")
        self.alice_mp3 = _make_wav(self.assets_dir / "Alice 声音参考.wav")

        self.bob_cur = _make_png(self.assets_dir / "Bob_三视图.png")
        self.bob_wav = _make_wav(self.assets_dir / "Bob 声音参考.wav")

        self.guard_img = _make_png(self.assets_dir / "护卫_角色参考.png")
        self.silent_img = _make_png(self.assets_dir / "路人_角色参考.png")
        self.prop_img = _make_png(self.assets_dir / "怀表_道具垫图.png")
        self.scene_dirty = _make_png(self.assets_dir / "旧大厅_场景参考.png")

        self.ent_alice = asset_vault.studio_entity("upsert", kind="character", canonical_name="Alice", project_id=self.project_id)["entity"]["id"]
        self.ent_bob = asset_vault.studio_entity("upsert", kind="character", canonical_name="Bob", project_id=self.project_id)["entity"]["id"]
        self.ent_guard = asset_vault.studio_entity(
            "upsert", kind="character", canonical_name="护卫", project_id=self.project_id,
            attributes={"voice_description": "低沉沙哑、略带克制的成年男声"},
        )["entity"]["id"]
        self.ent_silent = asset_vault.studio_entity("upsert", kind="character", canonical_name="路人", project_id=self.project_id)["entity"]["id"]

        def _aid(res):
            return res.get("id") or res.get("asset_id") or res["asset"]["id"]

        self.a_alice_old = _aid(asset_vault.studio_asset("register", path=str(self.alice_old), title="Alice｜旧造型设定图", category="character_sheet", asset_tier="origin", project_id=self.project_id, entity=self.ent_alice))
        self.a_alice_cur = _aid(asset_vault.studio_asset("register", path=str(self.alice_cur), title="Alice｜当前造型三视图", category="character_sheet", asset_tier="variant", project_id=self.project_id, entity=self.ent_alice))
        self.a_alice_vp = _aid(asset_vault.studio_asset("register", path=str(self.alice_vp), title="Alice 声纹图", category="voiceprint", asset_tier="origin", project_id=self.project_id, entity=self.ent_alice))
        self.a_alice_wav = _aid(studio_audio.studio_audio("register", path=str(self.alice_mp3), title="Alice 声音参考", audio_role="voiceprint", project_id=self.project_id, entity=self.ent_alice))
        asset_vault.studio_entity("upsert", entity_id=self.ent_alice, canonical_name="Alice", kind="character", project_id=self.project_id, default_voice_asset_id=self.a_alice_vp)

        self.a_bob_cur = _aid(asset_vault.studio_asset("register", path=str(self.bob_cur), title="Bob｜三视图", category="character_sheet", asset_tier="origin", project_id=self.project_id, entity=self.ent_bob))
        self.a_bob_wav = _aid(studio_audio.studio_audio("register", path=str(self.bob_wav), title="Bob 声音参考", audio_role="voiceprint", project_id=self.project_id, entity=self.ent_bob))

        self.a_guard = _aid(asset_vault.studio_asset("register", path=str(self.guard_img), title="护卫｜角色参考", category="character_sheet", asset_tier="origin", project_id=self.project_id, entity=self.ent_guard))
        self.a_silent = _aid(asset_vault.studio_asset("register", path=str(self.silent_img), title="路人｜角色参考", category="character_sheet", asset_tier="origin", project_id=self.project_id, entity=self.ent_silent))
        self.a_prop = _aid(asset_vault.studio_asset("register", path=str(self.prop_img), title="怀表｜铜质道具垫图", category="prop", asset_tier="origin", project_id=self.project_id))
        self.a_scene = _aid(asset_vault.studio_asset("register", path=str(self.scene_dirty), title="旧大厅｜场景参考", category="scene", asset_tier="working", project_id=self.project_id))

        # Create Segment 1 prompt & binding (silent segment, uses Alice's current costume + dirty scene + distinct prev element "银色吊灯")
        self.seg1_md = self.project_dir / "seg1.md"
        self.seg1_md.write_text(
            "## 完整 Prompt\n\n"
            "@图片1 用于 Alice 的外貌与服装。\n"
            "@图片2 用于旧大厅的空间结构，不采用原图的彩色霓虹、强反光地面、白天窗光、红色地毯。\n\n"
            "开场镜头拍向高悬的银色吊灯，银色吊灯轻轻摇晃，随后摇下拍到 Alice 站在长桌旁整理文件，全程无对白。\n",
            encoding="utf-8",
        )
        prompt_bindings.prompt_asset_bindings(
            action="bind",
            prompt_path=str(self.seg1_md),
            project_id=self.project_id,
            assets=[
                {"slot": 1, "tag": "@图片1", "kind": "image", "character": "Alice", "asset_id": self.a_alice_cur, "path": str(self.alice_cur), "role": "Alice 当前造型"},
                {"slot": 2, "tag": "@图片2", "kind": "image", "character": "场景", "asset_id": self.a_scene, "path": str(self.scene_dirty), "role": "旧大厅空间结构，不采用原图的彩色霓虹、强反光地面、白天窗光、红色地毯"},
            ],
        )
        prompt_bindings.prompt_asset_bindings(
            action="sequence",
            directory=str(self.project_dir),
            scenes=[{"scene": 1, "title": "第一场", "segments": [{"path": str(self.seg1_md), "duration_s": 15.0}]}],
        )

        # Register a brand-new continuity tail frame AFTER Segment 1
        time.sleep(1.1)
        self.fresh_tail = _make_png(self.assets_dir / "最后一帧_大厅对峙_垫图.png")
        self.a_fresh_tail = _aid(asset_vault.studio_asset(
            "register", path=str(self.fresh_tail), title="最后一帧｜大厅对峙｜垫图", category="垫图",
            asset_tier="working", project_id=self.project_id,
        ))

    def test_recommend_anchors_costume_lock_and_three_voice_modes(self):
        rec = prompt_bindings.prompt_asset_bindings(
            action="recommend",
            directory=str(self.project_dir),
            next_summary="Alice 和 Bob 拿着怀表交谈，Alice 说「时间到了」，Bob 轻声回答「走吧」，护卫低声提醒，路人在一旁静静观看。",
            keywords=["怀表"],
        )
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["context"]["project_id"], self.project_id)

        # 1) Fresh continuity anchor ranked first
        self.assertTrue(rec["continuity_anchors"])
        self.assertEqual(rec["continuity_anchors"][0]["asset_id"], self.a_fresh_tail)
        self.assertTrue(rec["continuity_anchors"][0]["fresh_after_prev"])

        # 2) Alice locked to current costume (NOT old costume)
        char_map = {c["character"]: c for c in rec["character_anchors"]}
        self.assertEqual(char_map["Alice"]["asset_id"], self.a_alice_cur)
        self.assertEqual(char_map["Bob"]["asset_id"], self.a_bob_cur)

        # 3) Voice references: Alice -> voiceprint image (with alternate_audio); Bob -> audio fallback;
        #    Guard -> voice_text_profiles; Silent character -> omitted cleanly (no warning!)
        v_map = {v["character"]: v for v in rec["voice_references"]}
        self.assertEqual(v_map["Alice"]["mode"], "voiceprint_image")
        self.assertEqual(v_map["Alice"]["asset_id"], self.a_alice_vp)
        self.assertEqual(v_map["Alice"]["alternate_audio"]["asset_id"], self.a_alice_wav)
        self.assertEqual(v_map["Bob"]["mode"], "audio_file")
        self.assertEqual(v_map["Bob"]["asset_id"], self.a_bob_wav)
        self.assertNotIn("护卫", v_map)
        self.assertNotIn("路人", v_map)

        vt_map = {v["character"]: v for v in rec.get("voice_text_profiles", [])}
        self.assertIn("护卫", vt_map)
        self.assertIn("低沉沙哑", vt_map["护卫"]["description"])
        self.assertNotIn("路人", vt_map)

        # 4) Prop retrieved and dirty scene carries cleanliness_note
        prop_ids = {p["asset_id"] for p in rec["prop_and_scene_anchors"]}
        self.assertIn(self.a_prop, prop_ids)
        dirty_entry = next((p for p in rec["prop_and_scene_anchors"] if p["asset_id"] == self.a_scene), None)
        self.assertIsNotNone(dirty_entry)
        self.assertIn("cleanliness_note", dirty_entry)

        # 5) Recommended slots include Alice voiceprint image (@图片N) and Bob audio (@音频1)
        slot_ids = {s.get("asset_id") for s in rec["recommended_slots"]}
        self.assertIn(self.a_fresh_tail, slot_ids)
        self.assertIn(self.a_alice_cur, slot_ids)
        self.assertIn(self.a_alice_vp, slot_ids)
        self.assertIn(self.a_bob_wav, slot_ids)
        bob_slot = next(s for s in rec["recommended_slots"] if s.get("asset_id") == self.a_bob_wav)
        self.assertEqual(bob_slot["tag"], "@音频1")

    def test_audit_catches_unattached_voice_prev_negatives_and_is_non_blocking_on_bind(self):
        seg2_md = self.project_dir / "seg2.md"
        seg2_md.write_text(
            "## 完整 Prompt\n\n"
            "@图片1 用于 Alice 的外貌与服装，纯像素裁掉右侧边缘。\n"
            "@图片2 用于路人的外观。\n\n"
            "镜头1：Alice 站在走廊里开口说「我们出发吧」，护卫说「好的」，路人站在门边点头。画幅 16:9，24fps。\n\n"
            "【负面约束】\n"
            "不出现银色吊灯。\n",
            encoding="utf-8",
        )
        # Bind without attaching Alice's voiceprint — bind MUST succeed (non-blocking!) and return advisory_notes
        res = prompt_bindings.prompt_asset_bindings(
            action="bind",
            prompt_path=str(seg2_md),
            project_id=self.project_id,
            assets=[
                {"slot": 1, "tag": "@图片1", "kind": "image", "character": "Alice", "asset_id": self.a_alice_cur, "path": str(self.alice_cur), "role": "Alice 外观"},
                {"slot": 2, "tag": "@图片2", "kind": "image", "character": "路人", "asset_id": self.a_silent, "path": str(self.silent_img), "role": "路人外观"},
            ],
        )
        self.assertEqual(res["status"], "bound")
        notes = res.get("advisory_notes") or []
        codes = {n["code"] for n in notes}
        self.assertIn("available_voice_not_attached", codes)
        self.assertIn("standalone_negative_section", codes)
        self.assertIn("prev_segment_negative_carryover", codes)
        self.assertIn("process_or_param_note_in_body", codes)

        # Ensure ONLY Alice (who has a Vault voice asset) is flagged — NOT 护卫 or 路人!
        voice_notes = [n for n in notes if n["code"] == "available_voice_not_attached"]
        self.assertEqual([n["character"] for n in voice_notes], ["Alice"])

        # Data-driven cross-segment check caught "银色吊灯" purely from seg1 vs seg2!
        carry_note = next(n for n in notes if n["code"] == "prev_segment_negative_carryover")
        self.assertTrue(any("银色吊灯" in t or "吊灯" in t for t in carry_note["terms"]))

    def test_audit_clean_prompt_and_video_extension_have_zero_false_positives(self):
        # Clean standalone continuation with voiceprint attached
        clean_text = (
            "@图片1 用于 Alice 的外貌与服装，不采用白底、排版与脸部马赛克。\n"
            "@图片2 用于 Alice 的声纹参考，只取声线音色，不当作画面内容。\n\n"
            "走廊中景，暖黄壁灯照亮木门。Alice 推开门走进走廊，神情克制，开口说「现在开始」。全片无背景音乐。\n"
        )
        audit_clean = prompt_bindings.prompt_asset_bindings(
            action="audit",
            prompt_text=clean_text,
            directory=str(self.project_dir),
            prev_prompt_path=str(self.seg1_md),
            project_id=self.project_id,
            assets=[
                {"slot": 1, "tag": "@图片1", "kind": "image", "character": "Alice", "asset_id": self.a_alice_cur, "path": str(self.alice_cur), "role": "Alice 外观"},
                {"slot": 2, "tag": "@图片2", "kind": "image", "character": "Alice", "asset_id": self.a_alice_vp, "path": str(self.alice_vp), "role": "Alice 声纹图"},
            ],
        )
        self.assertEqual(audit_clean["status"], "clean")
        self.assertEqual(audit_clean["advisory_notes"], [])

        # True @视频1 video-extension mode should not trigger cross-segment negative carryover hints
        ext_text = (
            "@视频1 是需要向后延长的原视频。\n"
            "向后延长@视频1，承接尾帧画面继续推进，镜头离开大厅后不出现银色吊灯。\n"
        )
        audit_ext = prompt_bindings.prompt_asset_bindings(
            action="audit",
            prompt_text=ext_text,
            directory=str(self.project_dir),
            prev_prompt_path=str(self.seg1_md),
            project_id=self.project_id,
        )
        self.assertEqual(audit_ext["mode"], "video_extension")
        self.assertNotIn("prev_segment_negative_carryover", {n["code"] for n in audit_ext["advisory_notes"]})

    def test_mcp_schemas_expose_recommend_and_audit_on_both_servers(self):
        _, compute_schema = tool_registry.TOOLS["prompt_asset_bindings"]
        self.assertIn("recommend", compute_schema["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("audit", compute_schema["inputSchema"]["properties"]["action"]["enum"])
        self.assertTrue(tool_registry.valid_arguments(compute_schema, {"action": "recommend", "directory": str(self.project_dir), "next_summary": "test"}))
        self.assertTrue(tool_registry.valid_arguments(compute_schema, {"action": "audit", "prompt_text": "hello"}))

        _, studio_schema = studio_server.STUDIO_TOOLS["prompt_asset_bindings"]
        self.assertIn("recommend", studio_schema["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("audit", studio_schema["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("recommend", studio_server.READ_ACTIONS["prompt_asset_bindings"])
        self.assertIn("audit", studio_server.READ_ACTIONS["prompt_asset_bindings"])


if __name__ == "__main__":
    unittest.main()
