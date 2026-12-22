# -*- coding: utf-8 -*-
"""Tests for studio_deliverables: edit-project-A..O seamless import, Git ledger, repeatable defer & 4-gate cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

import asset_vault as vault
import studio_audio as sa
import studio_deliverables as sd


def _write_file(path: Path, data: bytes = b"dummy-video-bytes") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _write_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\x00\x00" * 4800)
    return path


class StudioDeliverablesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {"MINIMAX_STUDIO_VAULT": str(self.root / "vault")})
        self._env.start()
        self.addCleanup(self._env.stop)
        vault._INITIALIZED.clear()

    def test_seamless_edit_project_history_import_repeatable_defer_and_4gate_cleanup(self):
        scr = vault.studio_script("create", title="下一集·长椅求婚")["script"]
        ep_dir = self.root / "长椅求婚_剪辑"
        ep_dir.mkdir()

        # Disposable single-use source inside work_dir + shared protected SFX inside work_dir + shared external BGM
        raw_src = _write_file(ep_dir / "disposable_raw.mp4", b"R" * 4096)
        shared_sfx = _write_wav(ep_dir / "对视_耳朵轻抖.wav")
        sa.studio_audio("register", path=str(shared_sfx), audio_role="sfx", trigger_actions=["动耳朵"])
        shared_bgm = _write_wav(self.root / "shared_bgm" / "love_theme.wav")
        sa.studio_audio("register", path=str(shared_bgm), audio_role="bgm")

        cand_a = _write_file(ep_dir / "out_A.mp4", b"A" * 1024)
        cand_b = _write_file(ep_dir / "out_B.mp4", b"B" * 2048)
        cand_c = _write_file(ep_dir / "out_C_clean.mp4", b"C" * 2048)
        inter_wav = _write_file(ep_dir / "temp_stem.wav", b"T" * 512)

        def _proj(ver: str, out_name: str, clips: int) -> dict:
            return {
                "version": ver,
                "sources": {
                    "raw": {"path": raw_src.name, "sha256": vault.file_sha256(raw_src)},
                    "sfx_ear": {"path": shared_sfx.name, "sha256": vault.file_sha256(shared_sfx)},
                    "bgm_main": {"path": str(shared_bgm), "sha256": vault.file_sha256(shared_bgm)},
                },
                "timeline": {"video": [{"src": "raw", "in": 0, "out": clips}], "audio": [], "subtitles": []},
                "output": {"path": out_name},
                "cleanup": {
                    "exports": [cand_a.name, cand_b.name, cand_c.name],
                    "intermediates": [inter_wav.name],
                    "snapshots": ["edit-project-A.json", "edit-project-B.json"],
                },
            }

        (ep_dir / "edit-project-A.json").write_text(json.dumps(_proj("A", cand_a.name, 5)), encoding="utf-8")
        (ep_dir / "edit-project-B.json").write_text(json.dumps(_proj("B", cand_b.name, 8)), encoding="utf-8")
        (ep_dir / "edit-project.json").write_text(json.dumps(_proj("C", cand_c.name, 10)), encoding="utf-8")

        # 1. Import existing edit-project-A..B + edit-project.json seamlessly
        imp = sd.studio_deliverable("import_edit_project", project_path=str(ep_dir / "edit-project.json"),
                                    script_id=scr["id"])
        sess_id = imp["session"]["id"]
        self.assertEqual(len(imp["imported_commits"]), 3)
        self.assertEqual(imp["session"]["status"], "pending_final")
        self.assertTrue(Path(imp["ledger_path"]).is_file())

        # Log & Diff work on imported Git chain
        log = sd.studio_deliverable("log", session_id=sess_id)["commits"]
        self.assertEqual([c["version_label"] for c in log], ["A", "B", "C"])
        diff = sd.studio_deliverable("diff", from_commit=log[0]["id"], to_commit=log[2]["id"])["diff"]
        self.assertTrue(diff.get("video_changed"))

        # Record a new commit D — updates edit-project.json HEAD cleanly without creating edit-project-D.json!
        cand_d = _write_file(ep_dir / "out_D_sub.mp4", b"D" * 2048)
        rec = sd.studio_deliverable(
            "record_commit", session_id=sess_id, message="Add bilingual subtitles",
            output_path=str(cand_d), quality_report={"quality_mode": "high", "encoder": "libx264"},
        )
        self.assertEqual(rec["version_label"], "D")
        self.assertFalse((ep_dir / "edit-project-D.json").exists())
        head_doc = json.loads((ep_dir / "edit-project.json").read_text(encoding="utf-8"))
        # 100% compatible with align_edit_timeline!
        self.assertIn("sources", head_doc)
        self.assertIn("timeline", head_doc)
        self.assertEqual(head_doc["version"], "D")
        self.assertEqual(head_doc["ledger"]["head_commit_id"], rec["commit_id"])

        # 2. Cross-window repeatable defer:
        # Window B sees it -> defers -> Window B is NO LONGER nagged!
        self.assertEqual(sd.studio_deliverable("pending", window_id="win-B")["pending_count"], 1)
        d1 = sd.studio_deliverable("defer", session_id=sess_id, window_id="win-B", note="先忙别的剧本")
        self.assertEqual(d1["deferred_count"], 1)
        self.assertEqual(sd.studio_deliverable("pending", window_id="win-B")["pending_count"], 0)

        # Window C opens -> gently reminded with deferred_count=1 -> can defer AGAIN (no cap!)
        win_c = sd.studio_deliverable("pending", window_id="win-C")
        self.assertEqual(win_c["pending_count"], 1)
        self.assertEqual(win_c["sessions"][0]["deferred_count"], 1)
        d2 = sd.studio_deliverable("defer", session_id=sess_id, window_id="win-C", note="下次再定")
        self.assertEqual(d2["deferred_count"], 2)
        self.assertEqual(sd.studio_deliverable("pending", window_id="win-C")["pending_count"], 0)

        # 3. Window D selects 2 finals (clean + subtitled) and runs preview -> finalize_and_clean
        win_d = sd.studio_deliverable("pending", window_id="win-D")
        self.assertEqual(win_d["sessions"][0]["deferred_count"], 2)
        preview = sd.studio_deliverable(
            "preview_finalize", session_id=sess_id,
            finals=[str(cand_d), str(cand_c)], policy="final_and_ledger_only",
        )
        del_paths = {d["path"] for d in preview["delete"]}
        kept_paths = {k["path"] for k in preview["protected_kept"]}
        # Unselected candidates, intermediates, flat snapshots & disposable raw source scheduled for cleanup
        self.assertIn(str(cand_a.resolve()), del_paths)
        self.assertIn(str(cand_b.resolve()), del_paths)
        self.assertIn(str(inter_wav.resolve()), del_paths)
        self.assertIn(str(raw_src.resolve()), del_paths)
        self.assertIn(str((ep_dir / "edit-project-A.json").resolve()), del_paths)
        # Shared SFX (even inside work_dir!) & external BGM MUST BE PROTECTED!
        self.assertNotIn(str(shared_sfx.resolve()), del_paths)
        self.assertIn(str(shared_sfx.resolve()), kept_paths)
        self.assertNotIn(str(shared_bgm.resolve()), del_paths)

        # Wrong preview_id rejected
        with self.assertRaisesRegex(ValueError, "Preview mismatch"):
            sd.studio_deliverable(
                "finalize_and_clean", session_id=sess_id, finals=[str(cand_d), str(cand_c)],
                preview_id="prev-wrong", user_request="确认定稿",
            )

        # Valid finalize_and_clean executes atomically!
        fin = sd.studio_deliverable(
            "finalize_and_clean", session_id=sess_id, finals=[str(cand_d), str(cand_c)],
            labels=["主成片(带字幕)", "无字幕母版"],
            preview_id=preview["preview_id"], user_request="选定 C 和 D 作为成片并清理其余废稿",
        )
        self.assertEqual(fin["status"], "finalized_cleaned")
        self.assertEqual(len(fin["finals"]), 2)
        # Finals, ledger, HEAD edit-project.json, shared SFX & shared BGM all intact on disk!
        self.assertTrue(cand_c.is_file() and cand_d.is_file())
        self.assertTrue((ep_dir / "edit-project.json").is_file())
        self.assertTrue((ep_dir / ".edit-ledger" / "ledger.json").is_file())
        self.assertTrue(shared_sfx.is_file() and shared_bgm.is_file())
        # Disposable & unselected files removed!
        self.assertFalse(cand_a.exists() or cand_b.exists() or inter_wav.exists() or raw_src.exists())
        self.assertFalse((ep_dir / "edit-project-A.json").exists())
        # Pending is now empty and list_finals returns both bound finals!
        self.assertEqual(sd.studio_deliverable("pending")["pending_count"], 0)
        self.assertEqual(len(sd.studio_deliverable("list_finals", script_id=scr["id"])["finals"]), 2)


if __name__ == "__main__":
    unittest.main()
