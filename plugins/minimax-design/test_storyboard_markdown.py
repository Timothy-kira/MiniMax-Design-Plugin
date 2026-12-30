import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import editorial_tools
import storyboard_markdown


HEADER = "| 时间 | 动作与切镜 |\n|---|---|\n"


class MarkdownStoryboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.mother, self.first, self.second = (
            self.directory / name for name in ("母稿.md", "前段.md", "后段.md")
        )
        self.mother.write_text(
            "30 秒\n\n- @图片8　原稿戒指盒\n\n" + HEADER
            + "| 0–15 秒 | Kaelan 递出 @图片8，说 “It’s for you.” |\n"
            + "| 15–30 秒 | Vaughn 说 “…Was for you.” |\n",
            encoding="utf-8",
        )
        self.first.write_bytes(
            ("前段的开场\r\n\r\n- @图片6　原稿戒指盒\r\n\r\n"
             + HEADER.replace("\n", "\r\n")
             + "| 0–15 秒 | Kaelan 递出 @图片6，说 “It’s for you.” |\r\n").encode("utf-8")
        )
        self.second.write_text(
            "后段的开场\n\n" + HEADER + "| 0–15 秒 | Vaughn 低着头，说 “…Was for you.” |\n",
            encoding="utf-8",
        )
        self.parts = [
            {"path": str(self.first), "section": 0, "start_ms": 0},
            {"path": str(self.second), "section": 0, "start_ms": 15000},
        ]
        self.edits = [
            {"section": 0, "start_ms": 0, "before": "递出 @图片8", "after": "捧着 @图片8"},
            {"section": 0, "start_ms": 15000, "before": "说 “…Was for you.”", "after": "说 “…Was for you.” 然后抬眼。"},
        ]
        root = patch.object(storyboard_markdown.controller, "ROOT", self.directory / "state")
        root.start()
        self.addCleanup(root.stop)

    def sync(self, edits=None, preview=None):
        return editorial_tools.sync_markdown_storyboard(str(self.mother), self.parts, edits, preview)

    def test_edits_keep_local_words_assets_and_newlines(self):
        original = [path.read_bytes() for path in (self.mother, self.first, self.second)]
        inspection = self.sync()
        self.assertEqual(inspection["mode"], "verified")
        self.assertEqual(
            [(item["path"], item["start_ms"]) for item in inspection["different_rows"]], [(str(self.second), 0)]
        )
        preview = self.sync(self.edits)
        self.assertEqual(len(preview["changes"]), 4)
        self.assertEqual(original, [path.read_bytes() for path in (self.mother, self.first, self.second)])
        report = self.sync(self.edits, preview["preview_sha256"])
        self.assertEqual(report["mode"], "applied")
        self.assertIn("捧着 @图片8，说 “It’s for you.”", self.mother.read_text(encoding="utf-8"))
        self.assertEqual(
            self.first.read_bytes(),
            original[1].replace("递出 @图片6".encode("utf-8"), "捧着 @图片6".encode("utf-8")),
        )
        self.assertEqual(
            self.second.read_bytes(),
            original[2].replace("说 “…Was for you.”".encode("utf-8"), "说 “…Was for you.” 然后抬眼。".encode("utf-8")),
        )

    def test_rejects_stale_preview_even_for_an_intro_change(self):
        preview = self.sync(self.edits)
        mother = self.mother.read_bytes()
        self.first.write_bytes(self.first.read_bytes().replace("前段的开场".encode("utf-8"), "本段开场".encode("utf-8")))
        with self.assertRaisesRegex(ValueError, "Preview again"):
            self.sync(self.edits, preview["preview_sha256"])
        self.assertEqual(self.mother.read_bytes(), mother)

    def test_segment_without_the_asset_role_or_exact_time_fails(self):
        self.first.write_bytes(self.first.read_bytes().replace("原稿戒指盒".encode("utf-8"), "不同的戒指盒".encode("utf-8")))
        with self.assertRaisesRegex(ValueError, "unique matching asset role"):
            self.sync(self.edits)
        self.parts[1]["start_ms"] -= 10
        with self.assertRaisesRegex(ValueError, "crosses a mother shot"):
            self.sync()

    def test_group_rollback_restores_previous_files(self):
        preview = self.sync(self.edits)
        paths = (self.mother, self.first, self.second)
        original = [path.read_bytes() for path in paths]
        replace = os.replace

        def fail_middle(source, target):
            if target == self.first and source.name == "edited.md":
                raise OSError("sample replacement failed")
            replace(source, target)

        with patch.object(storyboard_markdown.os, "replace", side_effect=fail_middle):
            with self.assertRaisesRegex(OSError, "sample replacement failed"):
                self.sync(self.edits, preview["preview_sha256"])
        self.assertEqual([path.read_bytes() for path in paths], original)
        self.assertEqual(list(self.directory.glob(".storyboard-sync-*")), [])
