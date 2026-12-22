# -*- coding: utf-8 -*-
"""Tests for studio_audio: open extensible editing SFX, sibling credit parser, BGM multi-version & reuse."""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import wave

import asset_vault as vault
import studio_audio as sa


def _write_wav(path: Path, duration_s: float = 0.5, sample_rate: int = 48000, channels: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = int(duration_s * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * nframes * channels)
    return path


def _write_fake_flac(path: Path, duration_s: float = 180.0, sample_rate: int = 48000, channels: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    total_samples = int(duration_s * sample_rate)
    packed = ((sample_rate & 0xFFFFF) << 44) | (((channels - 1) & 0x7) << 41) | ((23 & 0x1F) << 36) | (total_samples & 0xFFFFFFFFF)
    streaminfo = b"\x00" * 10 + packed.to_bytes(8, "big") + b"\x00" * 16
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + streaminfo + b"\x00" * 64)
    return path


class StudioAudioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {"MINIMAX_STUDIO_VAULT": str(self.root / "vault")})
        self._env.start()
        self.addCleanup(self._env.stop)
        vault._INITIALIZED.clear()

    def test_open_extensible_sfx_and_sibling_credits_txt(self):
        # 1. Ear-twitch SFX
        ear_wav = _write_wav(self.root / "sfx" / "对视_耳朵轻抖.wav", duration_s=0.35)
        ear = sa.studio_audio(
            "register", path=str(ear_wav), audio_role="sfx",
            sfx_category="微动作/反应",
            trigger_actions=["动耳朵", "弹耳朵", "狼耳轻抖", "对视"],
            attack_type="instant",
        )
        self.assertEqual(ear["asset_tier"], "origin")
        self.assertAlmostEqual(ear["audio"]["duration_s"], 0.35, places=2)
        self.assertTrue(ear["audio"]["is_lossless"])

        # 2. Kiss SFX with sibling 音效来源.txt (auto-parsed author, Freesound URL, CC0 1.0)
        kiss_dir = self.root / "video_kiss_selected_vrymaa"
        kiss_wav = _write_wav(kiss_dir / "kiss_polite.wav", duration_s=0.6)
        (kiss_dir / "音效来源.txt").write_text(
            "Kiss - Polite — Vrymaa\nhttps://freesound.org/people/Vrymaa/sounds/12345/\n许可: CC0 1.0\n",
            encoding="utf-8",
        )
        kiss = sa.studio_audio(
            "register", path=str(kiss_wav), audio_role="sfx",
            trigger_actions=["亲嘴", "亲吻", "轻吻", "kiss"],
        )
        self.assertEqual(kiss["title"], "Kiss - Polite")
        self.assertEqual(kiss["audio"]["author"], "Vrymaa")
        self.assertIn("freesound.org", kiss["audio"]["origin_url"])
        self.assertEqual(kiss["audio"]["license"], "CC0 1.0")

        # 3. Brand-new arbitrary user-invented categories (zero closed enum!)
        kb_wav = _write_wav(self.root / "custom_pack" / "键盘打字" / "mech_key.wav", duration_s=1.2)
        hb_wav = _write_wav(self.root / "custom_pack" / "心跳" / "heartbeat_loop.wav", duration_s=2.4)
        imp = sa.studio_audio("import_folder", folder_path=str(self.root / "custom_pack"), audio_role="sfx")
        self.assertEqual(imp["imported_count"], 2)

        # Search by trigger_action / custom category / duration bounds
        self.assertEqual(sa.studio_audio("search", audio_role="sfx", trigger_action="动耳朵")["items"][0]["id"], ear["id"])
        self.assertEqual(sa.studio_audio("search", audio_role="sfx", trigger_action="亲嘴")["items"][0]["id"], kiss["id"])
        kb_hits = sa.studio_audio("search", audio_role="sfx", sfx_category="键盘打字")["items"]
        self.assertEqual(len(kb_hits), 1)
        short_hits = sa.studio_audio("search", audio_role="sfx", max_duration_s=0.5)["items"]
        self.assertEqual([x["id"] for x in short_hits], [ear["id"]])

    def test_bgm_multiversion_grouping_preview_warning_cues_and_reuse_collision(self):
        # Register preview first, then full, then lossless FLAC of the same track
        p_prev = self.root / "bgm" / "Top of the World（官方试听）.mp3"
        p_prev.parent.mkdir(parents=True, exist_ok=True)
        p_prev.write_bytes(b"ID3" + b"\x00" * 128)
        p_full = self.root / "bgm" / "Top of the World（2018 管弦乐完整版）.m4a"
        p_full.write_bytes(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 256)
        p_flac = _write_fake_flac(self.root / "bgm" / "Top of the World（无损）.flac", duration_s=185.0)

        r1 = sa.studio_audio("register", path=str(p_prev), audio_role="bgm", has_vocals=False, moods=["浪漫"])
        self.assertEqual(r1["audio"]["track_completeness"], "preview_clip")
        self.assertTrue(r1.get("warnings"))

        # Registering full version groups onto the SAME asset_id and promotes it automatically
        r2 = sa.studio_audio("register", path=str(p_full), audio_role="bgm")
        self.assertEqual(r2["id"], r1["id"])
        self.assertTrue(r2["grouped_into_existing"])
        self.assertTrue(r2["promoted_to_current"])
        self.assertEqual(r2["audio"]["track_completeness"], "full_verified")

        # Registering lossless FLAC promotes to lossless full version; all 3 versions kept!
        r3 = sa.studio_audio("register", path=str(p_flac), audio_role="bgm")
        self.assertEqual(r3["id"], r1["id"])
        self.assertEqual(len(r3["versions"]), 3)
        self.assertTrue(r3["audio"]["is_lossless"])
        self.assertTrue(r3["current_version"]["path"].endswith(".flac"))

        # Add cue markers & check cross-script anti-collision
        sa.studio_audio("add_cue", asset=r1["id"], label="副歌高潮", cue_kind="chorus", start_s=52.5, end_s=78.0)
        s1 = vault.studio_script("create", title="第1集")["script"]
        s2 = vault.studio_script("create", title="第2集")["script"]
        sa.studio_audio("usage", asset=r1["id"], script_id=s1["id"], scene_label="摩天轮", gain_db=-10.0, record=True)
        chk = sa.studio_audio("check_reuse", asset=r1["id"], script_id=s2["id"])
        self.assertTrue(chk["collision"])
        self.assertEqual(chk["other_script_usages"][0]["script_title"], "第1集")

        # Bind theme to character entity
        vaughn = vault.studio_entity("upsert", canonical_name="Vaughn", kind="character")["entity"]
        sa.studio_audio("bind_theme", asset=r1["id"], entity=vaughn["id"])
        self.assertEqual(vault.studio_entity("get", entity=vaughn["id"])["entity"]["theme_asset_id"], r1["id"])

    def test_import_legacy_edit_audio_library_json(self):
        wav = _write_wav(self.root / "legacy" / "theme.wav", duration_s=1.0)
        lib = self.root / "legacy" / "edit-audio-library.json"
        lib.write_text(json.dumps({
            "version": 1,
            "assets": [{
                "id": "audio-legacy-1", "kind": "bgm", "path": "theme.wav",
                "title": "Legacy Theme", "artist": "Composer X", "tags": ["温暖"], "origin": "CC-BY 4.0",
            }],
        }), encoding="utf-8")
        res = sa.studio_audio("import_legacy", index_path=str(lib))
        self.assertEqual(res["imported_count"], 1)
        hits = sa.studio_audio("search", query="Legacy Theme")["items"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["audio"]["artist"], "Composer X")


if __name__ == "__main__":
    unittest.main()
