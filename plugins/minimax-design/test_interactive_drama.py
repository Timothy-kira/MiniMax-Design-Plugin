"""Regression tests for interactive_drama_edit and skill boundary decomposition (v0.5.0)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

PLUGIN_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = PLUGIN_DIR / "skills" / "edit-from-source" / "scripts"
for p in (str(PLUGIN_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import fast_media
import interactive_drama
import media_tools
import tool_registry


def _make_two_shot_video(path: Path, *, fps: int = 24, total_s: float = 4.0) -> None:
    """Generate a deterministic 2-shot 320x180 24fps MP4 with a hard visual cut at 2.0s (frame 48)
    and an audio burst right after 2.0s to exercise cut detection and tail audio audit."""
    half = total_s / 2.0
    ff = fast_media.ffmpeg()
    cmd = [
        ff, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x102040:s=320x180:r={fps}:d={half}",
        "-f", "lavfi", "-i", f"color=c=0xE8D080:s=320x180:r={fps}:d={half}",
        "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={half}",
        "-f", "lavfi", "-i", f"sine=f=660:r=48000:d={half}",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v];[2:a][3:a]concat=n=2:v=0:a=1[a]",
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-g", "120", "-sc_threshold", "0",  # deliberately avoid keyframe at frame 48!
        "-c:a", "aac", "-b:a", "96k",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


class InteractiveDramaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_analyze_cuts_detects_exact_gate_audio_tail_and_exports_png(self):
        vid = self.root / "shots.mp4"
        _make_two_shot_video(vid)
        shot_dir = self.root / "gate_pngs"

        res = interactive_drama.analyze_cuts(
            str(vid),
            threshold=20.0,
            tail_sec=0.5,
            export_gate_frames_dir=str(shot_dir),
            include_audio_audit=True,
        )

        self.assertEqual(len(res["cuts"]), 1)
        cut = res["cuts"][0]
        self.assertEqual(cut["frame"], 48)
        self.assertAlmostEqual(cut["time_s"], 2.0, places=3)
        self.assertFalse(cut["is_keyframe"])

        cand = res["gate_candidates"][0]
        self.assertEqual(cand["gate_frame"], 47)
        self.assertEqual(cand["jump_frame"], 48)
        self.assertIn(48, res["missing_keyframe_jumps"])
        self.assertIsNotNone(cand["tail_audio"]["warning"])
        self.assertTrue(any(shot_dir.glob("*.png")))

    def test_export_cues_clamps_before_cut_and_preserves_names_and_thought_tag(self):
        cues_in = [
            {"start": 1.40, "end": 1.85, "speaker": "Kaelan", "en": "Huh?", "zh": "嗯？"},
            {"start": 2.20, "end": 3.00, "speaker": "Vaughn", "kind": "thought", "en": "Wait.", "zh": "等等。"},
        ]
        out_json = self.root / "lines.json"
        res = interactive_drama.export_cues(
            cues_in,
            cuts=[2.0],
            lead_s=0.05,
            hold_s=0.35,
            cut_margin_s=0.02,
            output=str(out_json),
        )
        self.assertTrue(out_json.is_file())
        self.assertEqual(res["clamped_count"], 1)
        ln1, ln2 = res["cues"]
        self.assertAlmostEqual(ln1["start"], 1.35, places=3)
        # Raw end + hold (1.85 + 0.35 = 2.20) must clamp strictly before cut 2.0 - 0.02 = 1.98!
        self.assertAlmostEqual(ln1["end"], 1.98, places=3)
        self.assertEqual(ln1["speaker"], "Kaelan")
        self.assertEqual(ln2["speaker"], "Vaughn")
        self.assertEqual(ln2["tag"], "心声")
        self.assertIn("var LINES = [", res["js_lines_snippet"])

    def test_encode_media_pins_closed_gop_keyframes_for_general_h264_and_xhs_hevc(self):
        src = self.root / "src.mp4"
        _make_two_shot_video(src)

        out_gen = self.root / "gen_h264.mp4"
        rep_gen = interactive_drama.encode_media(
            str(src),
            str(out_gen),
            distribution="general",
            codec="h264",
            preset="veryfast",
            gate_jump_frames=[48],
            measure_quality=True,
        )
        self.assertTrue(rep_gen["gate_keyframes_verified"])
        self.assertIn(48, rep_gen["keyframes"])
        self.assertTrue(rep_gen["faststart"])
        self.assertTrue(rep_gen["frames_match_source"])
        self.assertGreater(rep_gen["quality"]["ssim"], 0.99)

        out_hevc = self.root / "xhs_hevc.mp4"
        rep_hevc = interactive_drama.encode_media(
            str(src),
            str(out_hevc),
            distribution="xiaohongshu_minitool",
            codec="hevc",
            crf=26,
            preset="ultrafast",
            gate_jump_frames=[48],
            measure_quality=True,
        )
        self.assertEqual(rep_hevc["codec"], "hevc")
        self.assertEqual(rep_hevc["codec_tag"], "hvc1")
        self.assertTrue(rep_hevc["gate_keyframes_verified"])
        self.assertIn(48, rep_hevc["keyframes"])
        self.assertTrue(rep_hevc["faststart"])
        self.assertTrue(rep_hevc["frames_match_source"])
        self.assertIsNotNone(rep_hevc["quality"]["ssim"])
        self.assertIsNotNone(rep_hevc["quality"]["psnr_avg_db"])

        # Quality-first 2-pass HEVC with uncompressed audio stream copy
        out_2p = self.root / "xhs_hevc_2pass.mp4"
        rep_2p = interactive_drama.encode_media(
            str(src),
            str(out_2p),
            distribution="xiaohongshu_minitool",
            codec="hevc",
            two_pass=True,
            target_video_kbps=350,
            quality_first=True,
            audio_copy=True,
            preset="ultrafast",
            gate_jump_frames=[48],
            measure_quality=True,
        )
        self.assertTrue(rep_2p["two_pass"])
        self.assertTrue(rep_2p["audio_copy"])
        self.assertEqual(rep_2p["audio_bitrate_kbps"], "copy")
        self.assertEqual(rep_2p["codec_tag"], "hvc1")
        self.assertTrue(rep_2p["gate_keyframes_verified"])
        self.assertIn(48, rep_2p["keyframes"])
        self.assertTrue(rep_2p["frames_match_source"])

    def test_audit_package_supports_per_clip_gate_keyframe_map(self):
        pkg = self.root / "multi_clip"
        (pkg / "assets").mkdir(parents=True)
        src = self.root / "src_multi.mp4"
        _make_two_shot_video(src)
        interactive_drama.encode_media(
            str(src), str(pkg / "assets" / "clip.mp4"),
            distribution="xiaohongshu_minitool", codec="hevc", preset="ultrafast",
            gate_jump_frames=[48], measure_quality=False,
        )
        interactive_drama.encode_media(
            str(src), str(pkg / "assets" / "clip2.mp4"),
            distribution="xiaohongshu_minitool", codec="hevc", preset="ultrafast",
            gate_jump_frames=[24], measure_quality=False,
        )
        (pkg / "index.html").write_text(
            '<!DOCTYPE html><html><head><style>#a{top:0;}</style></head>'
            '<body><video src="./assets/clip.mp4"></video><video src="./assets/clip2.mp4"></video>'
            '<script src="./assets/main.js"></script></body></html>',
            encoding="utf-8",
        )
        (pkg / "assets" / "main.js").write_text("var CUE1_JUMP_TO = 2.0;\nvar SEG2_START_AT = 1.0;\n", encoding="utf-8")

        rep = interactive_drama.audit_package(
            str(pkg),
            distribution="xiaohongshu_minitool",
            gate_jump_frames={"clip.mp4": [48], "clip2.mp4": [24]},
        )
        self.assertTrue(rep["ok"], rep)

    def test_audit_isolates_xiaohongshu_rules_from_general_distribution(self):
        pkg = self.root / "drama_web"
        (pkg / "assets").mkdir(parents=True)
        src = self.root / "clip_src.mp4"
        _make_two_shot_video(src)
        # Encode cleanly WITH keyframe 48 so general distribution passes 100%
        interactive_drama.encode_media(
            str(src),
            str(pkg / "assets" / "clip.mp4"),
            distribution="general",
            codec="h264",
            preset="veryfast",
            gate_jump_frames=[48],
            measure_quality=False,
        )
        (pkg / "index.html").write_text(
            "<!DOCTYPE html><html><head><style>#box{inset:0;display:flex;gap:12px;}</style></head>"
            '<body><video src="./assets/clip.mp4"></video><script src="./assets/main.js"></script></body></html>',
            encoding="utf-8",
        )
        (pkg / "assets" / "main.js").write_text(
            'var CUE1_JUMP_TO = 2.0;\n// 普通 Web 版允许 fetch 与全屏\nfetch("https://example.com/save");\n',
            encoding="utf-8",
        )

        # General distribution MUST pass (no Xiaohongshu inset/gap/fetch/offline restrictions!)
        gen_audit = interactive_drama.audit_package(str(pkg), distribution="general")
        self.assertTrue(gen_audit["ok"], gen_audit)
        self.assertIsNone(gen_audit["xiaohongshu_checks"])

        # Xiaohongshu distribution MUST catch inset:, gap:, fetch(, and https://
        xhs_audit = interactive_drama.audit_package(str(pkg), distribution="xiaohongshu_minitool")
        self.assertFalse(xhs_audit["ok"])
        self.assertIsNotNone(xhs_audit["xiaohongshu_checks"])
        self.assertEqual(xhs_audit["xiaohongshu_checks"]["chrome61_inset_hits"], 1)
        self.assertEqual(xhs_audit["xiaohongshu_checks"]["chrome61_gap_hits"], 1)
        self.assertIn("fetch(", xhs_audit["xiaohongshu_checks"]["banned_hits"])
        self.assertIn("https://", xhs_audit["xiaohongshu_checks"]["banned_hits"])

    def test_optimize_package_fixes_missing_keyframe_strips_comments_and_packs_smart_zip(self):
        pkg = self.root / "xhs_in"
        (pkg / "assets").mkdir(parents=True)
        _make_two_shot_video(pkg / "assets" / "clip.mp4")  # missing keyframe at frame 48!
        (pkg / "index.html").write_text(
            "<!DOCTYPE html><html><head><style>/* 注释 */ #a { top: 0; clip-path: inset(0px); }</style></head>"
            '<body><!-- 注释 --><video src="./assets/clip.mp4"></video><script src="./assets/main.js"></script></body></html>',
            encoding="utf-8",
        )
        (pkg / "assets" / "main.js").write_text(
            "/* 这里是不会进入运行态的注释 https://ignored.example */\n"
            "var CUE1_JUMP_TO = 2.0;\n"
            'var label = "Hello"; // 尾注释\n',
            encoding="utf-8",
        )

        out_zip = self.root / "xhs_out.zip"
        rep = media_tools.interactive_drama_edit(
            action="optimize_package",
            package_path=str(pkg),
            output_zip=str(out_zip),
            distribution="xiaohongshu_minitool",
            codec="hevc",
            crf=28,
            preset="ultrafast",
            measure_quality=False,
        )
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(out_zip.is_file())
        self.assertEqual(rep["videos"][0]["codec_tag"], "hvc1")
        self.assertTrue(rep["videos"][0]["gate_keyframes_verified"])

        with zipfile.ZipFile(out_zip) as zf:
            infos = {i.filename: i for i in zf.infolist()}
            self.assertEqual(infos["assets/clip.mp4"].compress_type, zipfile.ZIP_STORED)
            self.assertEqual(infos["index.html"].compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(infos["assets/main.js"].compress_type, zipfile.ZIP_DEFLATED)
            self.assertNotIn("ignored.example", zf.read("assets/main.js").decode("utf-8"))

    def test_mcp_tool_registration_and_skill_boundaries(self):
        self.assertIn("interactive_drama_edit", tool_registry.TOOLS)
        _, schema = tool_registry.TOOLS["interactive_drama_edit"]
        self.assertTrue(
            tool_registry.valid_arguments(schema, {"action": "audit_package", "package_path": "/tmp/a.zip"})
        )

        # Verify v0.5.0 skill split & manifests
        vault_skill = PLUGIN_DIR / "skills" / "studio-vault" / "SKILL.md"
        colab_skill = PLUGIN_DIR / "skills" / "minimax-design-colab" / "SKILL.md"
        edit_skill = PLUGIN_DIR / "skills" / "edit-from-source" / "SKILL.md"
        self.assertTrue(vault_skill.is_file())
        self.assertFalse((PLUGIN_DIR / "skills" / "minimax-h3-design").exists())
        colab_text = colab_skill.read_text(encoding="utf-8")
        colab_frontmatter = colab_text.split("---", 2)[1]
        self.assertNotIn("vault_references", colab_frontmatter)
        self.assertIn("studio-vault", colab_frontmatter)
        self.assertIn("H3", colab_frontmatter)
        self.assertIn("interactive_drama_edit", edit_skill.read_text(encoding="utf-8"))

        minimax_manifest = json.loads((PLUGIN_DIR / ".minimax-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertIn("skills/studio-vault/SKILL.md", minimax_manifest["skills"])

    def test_xhs_hevc_uses_mobile_low_latency_sps_and_audit_warns_sync_footguns(self):
        import re

        src = self.root / "src_lowlat.mp4"
        _make_two_shot_video(src)
        out_hevc = self.root / "xhs_lowlat.mp4"
        interactive_drama.encode_media(
            str(src),
            str(out_hevc),
            distribution="xiaohongshu_minitool",
            codec="hevc",
            preset="medium",
            gate_jump_frames=[48],
            measure_quality=False,
        )
        tr = subprocess.run(
            [
                fast_media.ffmpeg(), "-hide_banner", "-i", str(out_hevc),
                "-c:v", "copy", "-bsf:v", "trace_headers", "-frames:v", "1", "-f", "null", "-",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )
        dpb_m = re.search(r"sps_max_dec_pic_buffering_minus1\[0\].*?=\s*(\d+)", tr.stderr)
        reord_m = re.search(r"sps_max_num_reorder_pics\[0\].*?=\s*(\d+)", tr.stderr)
        prim_m = re.search(r"colour_primaries.*?=\s*(\d+)", tr.stderr)
        self.assertIsNotNone(dpb_m)
        self.assertIsNotNone(reord_m)
        self.assertIsNotNone(prim_m)
        self.assertLessEqual(int(dpb_m.group(1)) + 1, 4)
        self.assertLessEqual(int(reord_m.group(1)), 1)
        self.assertEqual(int(prim_m.group(1)), 1)

        pkg = self.root / "sync_warn_pkg"
        (pkg / "assets").mkdir(parents=True)
        (pkg / "assets" / "clip.mp4").write_bytes(out_hevc.read_bytes())
        (pkg / "index.html").write_text(
            '<!DOCTYPE html><html><body><video src="./assets/clip.mp4"></video>'
            '<script src="./assets/main.js"></script></body></html>',
            encoding="utf-8",
        )
        (pkg / "assets" / "main.js").write_text(
            "var CUE1_JUMP_TO = 2.0;\n"
            "var s = ctx.createMediaElementSource(video);\n"
            "video.playbackRate = 0.9;\n",
            encoding="utf-8",
        )
        rep = interactive_drama.audit_package(str(pkg), distribution="xiaohongshu_minitool")
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(rep["xiaohongshu_checks"]["webaudio_video_hijack"])
        self.assertEqual(rep["xiaohongshu_checks"]["dynamic_playback_rate_hits"], 1)
        self.assertGreaterEqual(len(rep["warnings"]), 2)


if __name__ == "__main__":
    unittest.main()
