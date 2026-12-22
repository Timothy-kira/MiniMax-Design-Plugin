# -*- coding: utf-8 -*-
"""Verify Phase 2 local video export fidelity, transparent 2x subtitle compositing, 10-bit handling, and SCHEMA=4 quality gate."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_fast_media import FFMPEG, av

SCRIPTS_DIR = Path(__file__).parent / "skills" / "edit-from-source" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


SAMPLE_ASS = r"""[Script Info]
ScriptType: v4.00+
PlayResX: 640
PlayResY: 360
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,24,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,14,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Bottom Caption
"""


@unittest.skipUnless(FFMPEG, "Real FFmpeg is required")
class LocalExportQualityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _ff(self, *args):
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
            cwd=self.root,
            capture_output=True,
            check=True,
            timeout=30,
        )

    def _make_hd_source(self, name="hd.mp4", *, size="1280x720", pix_fmt="yuv420p", crf="12", duration="0.6"):
        out = self.root / name
        self._ff(
            "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=r=48000:d={duration}",
            "-c:v", "libx264", "-preset", "fast", "-crf", crf, "-pix_fmt", pix_fmt,
            "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
            "-c:a", "aac", "-b:a", "192k", "-threads", "1",
            out,
        )
        return out

    def test_high_mode_preserves_visual_fidelity_and_color_tags(self):
        import media_acceleration as ma

        src = self._make_hd_source("src_hd.mp4", size="1280x720", duration="0.5")
        out = self.root / "out_high.mp4"
        proc = subprocess.run(
            [
                sys.executable, "-X", "utf8", str(SCRIPTS_DIR / "fast_media.py"),
                "segment", str(src), str(out),
                "--encoder", "libx264", "--duration", "0.5", "--quality-mode", "high",
            ],
            env={**os.environ, "FFMPEG_BINARY": FFMPEG},
            capture_output=True,
            encoding="utf8",
            timeout=45,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        qrep = report["quality_report"]
        self.assertEqual(qrep["quality_mode"], "high")
        self.assertEqual(qrep["encoder"], "libx264")
        self.assertEqual(qrep["pix_fmt"], "yuv420p")
        tags = qrep.get("color_tags")
        for flag in ("-colorspace", "-color_trc", "-color_primaries"):
            self.assertEqual(tags[tags.index(flag) + 1], "bt709")

        # Measure real SSIM & PSNR against the source
        ssim, psnr = ma.measure_visual_fidelity(FFMPEG, out, src)
        self.assertIsNotNone(ssim)
        self.assertIsNotNone(psnr)
        self.assertGreaterEqual(ssim, 0.985)
        self.assertGreaterEqual(psnr, 42.0)

    def test_master_mode_preserves_10bit_and_high_mode_dithers_cleanly(self):
        src10 = self._make_hd_source("src10.mp4", size="640x360", pix_fmt="yuv420p10le")
        out_master = self.root / "out_master.mp4"
        out_high = self.root / "out_high8.mp4"
        for mode, dst in (("master", out_master), ("high", out_high)):
            proc = subprocess.run(
                [
                    sys.executable, "-X", "utf8", str(SCRIPTS_DIR / "fast_media.py"),
                    "segment", str(src10), str(dst),
                    "--encoder", "libx264", "--duration", "0.4", "--quality-mode", mode,
                ],
                env={**os.environ, "FFMPEG_BINARY": FFMPEG},
                capture_output=True,
                encoding="utf8",
                timeout=45,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rep = json.loads(proc.stdout)
            if mode == "master":
                self.assertEqual(rep["quality_report"]["pix_fmt"], "yuv420p10le")
            else:
                self.assertEqual(rep["quality_report"]["pix_fmt"], "yuv420p")
                self.assertEqual(rep["quality_report"]["source_pix_fmt"], "yuv420p10le")

    def test_transparent_2x_subtitle_overlay_leaves_non_caption_pixels_untouched(self):
        import media_acceleration as ma

        if not ma.ass_supports_alpha(FFMPEG):
            self.skipTest("FFmpeg build lacks ass alpha=1")
        src = self._make_hd_source("colorful.mp4", size="640x360", crf="0", duration="0.4")
        ass = self.root / "cap.ass"
        ass.write_text(SAMPLE_ASS, encoding="utf8")
        out = self.root / "captioned.mp4"

        graph = ma.subtitle_overlay_graph("0:v", "outv", "cap.ass", ffmpeg_exe=FFMPEG)
        self._ff(
            "-i", src, "-filter_complex", graph, "-map", "[outv]", "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "0", "-pix_fmt", "yuv420p",
            out,
        )
        # Crop the top half (y=0..180, well above bottom caption) from both source and captioned output:
        # Because source pixels were NEVER scaled, top half must be 100% bit-exact (PSNR=inf / SSIM=1.0)!
        src_top = self.root / "src_top.mkv"
        out_top = self.root / "out_top.mkv"
        self._ff("-i", src, "-vf", "crop=640:180:0:0", "-c:v", "libx264", "-crf", "0", "-an", src_top)
        self._ff("-i", out, "-vf", "crop=640:180:0:0", "-c:v", "libx264", "-crf", "0", "-an", out_top)
        ssim, psnr = ma.measure_visual_fidelity(FFMPEG, out_top, src_top)
        self.assertEqual(ssim, 1.0)
        self.assertGreaterEqual(psnr, 90.0)

    def test_calibration_quality_gate_rejects_faster_low_fidelity_hardware_route(self):
        import media_acceleration as ma

        src = self._make_hd_source("cal_src.mp4", size="320x180", duration="0.8")
        cpu_route = ma.EncoderRoute("libx264", (), ("-c:v", "libx264", "-preset", "medium", "-crf", "14", "-pix_fmt", "yuv420p"))
        # Simulate a fast but severely degraded encoder (CRF 42 -> low SSIM/PSNR) disguised as a HW route
        bad_hw = ma.EncoderRoute("h264_amf", (), ("-c:v", "libx264", "-preset", "ultrafast", "-crf", "42", "-pix_fmt", "yuv420p"))
        stream = {"index": 0, "width": 320, "height": 180, "codec_name": "h264", "pix_fmt": "yuv420p"}

        with (
            patch.dict(os.environ, {"MINIMAX_MEDIA_CACHE": str(self.root / "cal_cache")}),
            patch.object(ma, "_advertised", return_value={"libx264", "h264_amf"}),
        ):
            selected, profile = ma.calibrated_routes(
                FFMPEG, src, [cpu_route, bad_hw], stream, "picture", 1, 0.0, 0.8, quality_mode="high",
            )
        self.assertEqual(profile["schema"], ma.SCHEMA)
        self.assertEqual(selected[0].name, "libx264")
        self.assertNotIn("h264_amf", [r.name for r in selected])
        rejected = [r for r in profile["results"] if r["name"] == "h264_amf"]
        self.assertEqual(len(rejected), 1)
        self.assertTrue(rejected[0].get("quality_rejected"))
        self.assertTrue(rejected[0].get("rejection_reasons"))

    def test_videotoolbox_options_omit_conflicting_vbv_caps(self):
        import media_acceleration as ma

        opts_high = ma.adapt_codec_options(
            "h264_videotoolbox", ma.HIGH_QUALITY_OPTIONS["h264_videotoolbox"],
            "picture", source_bitrate_bps=8_000_000, width=1920, height=1080, quality_mode="high",
        )
        self.assertIn("-q:v", opts_high)
        self.assertNotIn("-maxrate", opts_high)
        self.assertNotIn("-bufsize", opts_high)

        opts_nv = ma.adapt_codec_options(
            "h264_nvenc", ma.HIGH_QUALITY_OPTIONS["h264_nvenc"],
            "picture", source_bitrate_bps=8_000_000, width=1920, height=1080, quality_mode="high",
        )
        self.assertIn("-spatial-aq", opts_nv)
        self.assertIn("-multipass", opts_nv)
        # Headroom must be wide (>= 28000k) and bufsize = 2x maxrate
        idx = opts_nv.index("-maxrate")
        max_k = int(opts_nv[idx + 1].rstrip("k"))
        buf_k = int(opts_nv[opts_nv.index("-bufsize") + 1].rstrip("k"))
        self.assertGreaterEqual(max_k, 28000)
        self.assertEqual(buf_k, max_k * 2)


if __name__ == "__main__":
    unittest.main()
