# -*- coding: utf-8 -*-
"""Unit tests for deterministic local Pillow character-sheet compositing (no AI generation)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

SCRIPT = (
    Path(__file__).resolve().parent
    / "skills"
    / "design-character-lookup"
    / "scripts"
    / "compose_character_sheet.py"
)
sys.path.insert(0, str(SCRIPT.parent))
import compose_character_sheet as compositor


def _make_mock_portrait(path: Path, size: int = 1024, bg=(252, 252, 252), wide_head: bool = False) -> Path:
    img = Image.new("RGB", (size, size), bg)
    draw = ImageDraw.Draw(img)
    # Draw head/ears in upper 70% and shoulders extending to bottom edges
    if wide_head:
        draw.ellipse((int(size * 0.03), int(size * 0.04), int(size * 0.97), int(size * 0.68)), fill=(60, 50, 45))
    else:
        # Ears + head cleanly within central 70%
        draw.polygon([(int(size * 0.18), int(size * 0.04)), (int(size * 0.30), int(size * 0.25)), (int(size * 0.22), int(size * 0.30))], fill=(40, 40, 40))
        draw.polygon([(int(size * 0.82), int(size * 0.04)), (int(size * 0.70), int(size * 0.25)), (int(size * 0.78), int(size * 0.30))], fill=(40, 40, 40))
        draw.ellipse((int(size * 0.22), int(size * 0.10), int(size * 0.78), int(size * 0.70)), fill=(220, 185, 165))
    # Neck + collar + upper shoulders touching bottom corners
    draw.rectangle((int(size * 0.38), int(size * 0.68), int(size * 0.62), int(size * 0.85)), fill=(210, 175, 155))
    draw.polygon([(0, size), (int(size * 0.12), int(size * 0.78)), (int(size * 0.88), int(size * 0.78)), (size, size)], fill=(50, 70, 90))
    img.save(path, format="PNG")
    return path


def _make_mock_turnaround(path: Path, size=(1440, 1080), bg=(236, 235, 232)) -> Path:
    w, h = size
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    # 3 equally spaced full-body silhouettes with generous outer white margins
    for cx_ratio in (0.24, 0.50, 0.76):
        cx = int(w * cx_ratio)
        draw.ellipse((cx - 48, int(h * 0.06), cx + 48, int(h * 0.18)), fill=(55, 45, 40))
        draw.rectangle((cx - 70, int(h * 0.18), cx + 70, int(h * 0.58)), fill=(50, 70, 90))
        draw.rectangle((cx - 58, int(h * 0.58), cx + 58, int(h * 0.94)), fill=(35, 38, 45))
    img.save(path, format="PNG")
    return path


class ComposeCharacterSheetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_compose_16x9_feather_aligns_studio_backgrounds_and_keeps_full_height_portrait(self):
        portrait = _make_mock_portrait(self.root / "portrait.png", size=1024, bg=(252, 252, 252))
        turnaround = _make_mock_turnaround(self.root / "turnaround.png", size=(1440, 1080), bg=(236, 235, 232))
        out = self.root / "sheet_16x9.png"

        info = compositor.compose_character_sheet(portrait, turnaround, out, aspect="16:9", seam="feather")
        self.assertTrue(out.is_file())
        self.assertAlmostEqual(info["aspect_ratio"], 16 / 9, places=2)
        # Portrait fills full vertical height (p_y == 0) because head/ears sit safely inside 70% width
        self.assertEqual(info["portrait_box"][1], 0)
        self.assertEqual(info["portrait_box"][3], info["height"])
        self.assertGreater(info["split_x"], int(info["width"] * 0.35))
        self.assertLess(info["split_x"], int(info["width"] * 0.50))

        # Verify background around seam is smoothly normalized (no sharp 16-level brightness cliff!)
        with Image.open(out) as saved:
            self.assertEqual(saved.size, (info["width"], info["height"]))
            px_left_top = saved.getpixel((4, 4))
            px_seam_top = saved.getpixel((info["split_x"], 4))
            px_right_top = saved.getpixel((info["width"] - 5, 4))
            self.assertLessEqual(max(abs(a - b) for a, b in zip(px_left_top, px_seam_top)), 4)
            self.assertLessEqual(max(abs(a - b) for a, b in zip(px_seam_top, px_right_top)), 4)

    def test_wide_head_portrait_is_never_clipped_in_16x9(self):
        portrait = _make_mock_portrait(self.root / "wide_portrait.png", size=1024, wide_head=True)
        turnaround = _make_mock_turnaround(self.root / "turnaround.png", size=(1440, 1080))
        out = self.root / "sheet_wide.png"

        info = compositor.compose_character_sheet(portrait, turnaround, out, aspect="16:9", seam="clean")
        p_w = info["portrait_box"][2] - info["portrait_box"][0]
        p_h = info["portrait_box"][3] - info["portrait_box"][1]
        # Preserves exact 1:1 aspect ratio intact when head spans near full width
        self.assertAlmostEqual(p_w / p_h, 1.0, places=2)

    def test_auto_aspect_and_cli_json_output_refuses_accidental_overwrite(self):
        portrait = _make_mock_portrait(self.root / "p.png", size=1024)
        turnaround = _make_mock_turnaround(self.root / "t.png", size=(1440, 1080))
        out = self.root / "sheet_auto.png"

        proc = subprocess.run(
            [sys.executable, str(SCRIPT), str(portrait), str(turnaround), str(out), "--aspect", "auto", "--seam", "exact"],
            capture_output=True, text=True, check=True,
        )
        receipt = json.loads(proc.stdout)
        self.assertEqual(receipt["output"], str(out.resolve()))
        self.assertEqual(receipt["seam"], "exact")
        self.assertEqual(receipt["portrait_box"][1], 0)
        self.assertEqual(receipt["portrait_box"][3], receipt["height"])

        # Refuses overwrite without --overwrite
        with self.assertRaises(FileExistsError):
            compositor.compose_character_sheet(portrait, turnaround, out)


if __name__ == "__main__":
    unittest.main()
