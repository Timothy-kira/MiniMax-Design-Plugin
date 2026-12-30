"""Check real subtitle review frames and external-clip alignment."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_fast_media import FFMPEG, HAS_PROBE

SCRIPTS = Path(__file__).parent / "skills/edit-from-source/scripts"


@unittest.skipUnless(FFMPEG and HAS_PROBE, "FFmpeg and media metadata required")
class SubtitleReviewAndMatchTests(unittest.TestCase):
    def setUp(self):
        stage = TemporaryDirectory()
        self.addCleanup(stage.cleanup)
        self.stage = Path(stage.name)
        self.original = self.stage / "original.mp4"
        self.ff(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=120x96:r=24:d=7",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=r=8000:d=7:c=pink:a=0.55:seed=891",
            "-af",
            "volume='0.56+0.22*sin(4*t)+0.20*cos(9*t)':eval=frame",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            self.original,
        )

    def ff(self, *args):
        subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-nostdin", *map(str, args)],
            capture_output=True,
            check=True,
            timeout=20,
        )

    def cli(self, tool, *args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPTS / tool), *map(str, args)],
            env={**os.environ, "FFMPEG_BINARY": FFMPEG},
            capture_output=True,
            encoding="utf-8",
            timeout=25,
        )

    @unittest.skipUnless(
        importlib.util.find_spec("numpy"), "NumPy required for audio matching"
    )
    def test_matches_trim_reuses_receipt_and_refuses_changed_audio(self):
        clip = self.stage / "exported cut.mp4"
        self.ff(
            "-ss",
            "1.5",
            "-i",
            self.original,
            "-t",
            "4",
            "-vf",
            "scale=96:80",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            clip,
        )
        receipt = self.stage / "match.json"
        cmd = ["locate_source_clip.py", self.original, clip, "--receipt", receipt]
        first = self.cli(*cmd)
        self.assertEqual(first.returncode, 0, first.stderr)
        match = json.loads(first.stdout)
        self.assertAlmostEqual(match["source_in"], 1.5, delta=0.015)
        self.assertAlmostEqual(match["source_out"], 5.5, delta=0.015)
        self.assertFalse(match["reused"])
        self.assertTrue(json.loads(self.cli(*cmd).stdout)["reused"])

        changed = self.stage / "changed.mp4"
        self.ff("-i", clip, "-af", "volume=0", "-c:v", "copy", changed)
        changed.replace(clip)
        self.assertNotEqual(self.cli(*cmd).returncode, 0)

    @unittest.skipUnless(
        importlib.util.find_spec("av") and importlib.util.find_spec("PIL"),
        "PyAV and Pillow required for contact sheet",
    )
    def test_reviews_boundary_frames_and_flags_changed_audio(self):
        from PIL import Image

        ass = self.stage / "captions.ass"
        ass.write_text(
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n",
            encoding="utf-8",
        )
        target = self.stage / "match.mp4"
        shot = self.stage / "contact.png"
        self.ff("-i", self.original, "-c", "copy", target)
        options = [
            "subtitle_review.py",
            self.original,
            shot,
            "--export",
            target,
            "--ass",
            ass,
        ]
        done = self.cli(*options)
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual(
            [round(row["actual"] * 24) for row in result["samples"]], [23, 24, 47, 48]
        )
        self.assertTrue(result["audit"]["picture_matches"])
        self.assertTrue(result["audit"]["audio_packets_and_timestamps_match"])
        with Image.open(shot) as preview:
            self.assertEqual(preview.size, (480, 114))

        target.unlink()
        self.ff("-i", self.original, "-af", "volume=0", "-c:v", "copy", target)
        done = self.cli(*options)
        self.assertEqual(done.returncode, 1, done.stderr)
        changed = json.loads(done.stdout)
        self.assertTrue(changed["audit"]["picture_matches"])
        self.assertFalse(changed["audit"]["audio_packets_and_timestamps_match"])
