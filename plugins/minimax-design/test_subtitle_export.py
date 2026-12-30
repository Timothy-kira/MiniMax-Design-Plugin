"""Check one-pass caption export against real MP4 frames and audio packets."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from editorial_tools import approve_subtitle_export
from media_tools import export_subtitles
from test_fast_media import FFMPEG, av


SCRIPT = Path(__file__).parent / "skills/edit-from-source/scripts/burn_subtitles.py"
BUNDLED_MUSIC_ICON = SCRIPT.parents[1] / "assets/outlined-music-note.png"
ASS = r"""[Script Info]
ScriptType: v4.00+
PlayResX: 160
PlayResY: 96
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,16,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,2,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.60,0:00:01.00,Default,,0,0,0,,{\p1}m 0 0 l 96 0 96 24 0 24
"""


@unittest.skipUnless(FFMPEG and av, "Real FFmpeg and PyAV are required")
class SubtitleExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.source = self.folder / "previous.mp4"
        self.ass = self.folder / "caption file.ass"
        self.ass.write_text(ASS, encoding="utf8")
        self.output = self.folder / "captioned.mp4"

    def ff(self, *args):
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
            cwd=self.folder,
            capture_output=True,
            check=True,
            timeout=20,
        )

    def cli(self, output=None, ok=True, extra=()):
        result = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(SCRIPT),
                str(self.source),
                str(self.ass),
                str(output or self.output),
                "--encoder",
                "libx264",
                *extra,
            ],
            env={**os.environ, "FFMPEG_BINARY": FFMPEG},
            capture_output=True,
            encoding="utf8",
            timeout=20,
        )
        if not ok:
            self.assertNotEqual(result.returncode, 0)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def create_input(self, audio_offset, video_offset, filtergraph="null", size="160x96"):
        self.ff(
            "-itsoffset",
            audio_offset,
            "-f",
            "lavfi",
            "-i",
            "sine=r=48000:d=2",
            "-itsoffset",
            video_offset,
            "-f",
            "lavfi",
            "-i",
            f"color=black:s={size}:r=24:d=1.5",
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "aac",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-bf",
            "0",
            "-vf",
            filtergraph,
            "-fps_mode",
            "passthrough",
            "-color_range",
            "tv",
            "-colorspace",
            "bt709",
            "-color_trc",
            "bt709",
            "-color_primaries",
            "bt709",
            "-video_track_timescale",
            "24000",
            "-bsf:v",
            "h264_metadata=colour_primaries=1:transfer_characteristics=1",
            self.source,
        )

    def audio(self, path):
        with av.open(str(path)) as box:
            stream = box.streams.audio[0]
            duration = stream.duration * stream.time_base
            packets = [
                (bytes(p), p.pts * p.time_base, p.duration * p.time_base)
                for p in box.demux(stream)
                if p.size
            ]
            return duration, packets

    def video(self, path):
        with av.open(str(path)) as box:
            stream = box.streams.video[0]
            codec = stream.codec_context
            tags = (
                codec.color_range,
                codec.colorspace,
                codec.color_trc,
                codec.color_primaries,
            )
            frames = {}
            for frame in box.decode(stream):
                pts = frame.pts * frame.time_base
                # Inspect a center pixel inside the bottom-center ASS vector caption.
                frames[pts] = frame.to_image().getpixel((80, 80))[0]
            return box.start_time, stream.duration * stream.time_base, tags, frames

    def test_audio_first_preserves_aac_and_timing_with_vfr_picture(self):
        self.create_input("0", "0.25", r"setpts=PTS+gte(N\,15)*3")
        with av.open(str(self.source)) as box:
            self.assertEqual(box.streams.audio[0].index, 0)
            self.assertEqual(box.streams.video[0].index, 1)

        report = self.cli()
        self.assertEqual(report["encoder"], "libx264")
        self.assertEqual(report["audio"], "stream copy")
        self.assertEqual(self.audio(self.source), self.audio(self.output))
        source = self.video(self.source)
        result = self.video(self.output)
        # With delayed VFR tracks the MP4 stream-duration estimate may differ
        # by one frame. Compare actual decoded PTS rather than the estimate.
        self.assertEqual(source[0], result[0])
        self.assertEqual(source[2], (1, 1, 1, 1))
        self.assertEqual(source[2], result[2])
        self.assertGreater(self.audio(self.output)[0], result[1])
        self.assertEqual(list(source[3]), list(result[3]))
        self.assertGreater(
            len({b - a for a, b in zip(source[3], list(source[3])[1:])}), 1
        )
        for pts, luma in result[3].items():
            with self.subTest(pts=pts):
                self.assertEqual(luma > 200, 0.60 <= float(pts) < 1.00)

    def test_managed_export_pins_approved_subtitle_bytes_and_preserves_aac(self):
        self.create_input("0", "0.25")
        approval = self.folder / "approval.json"
        approve_subtitle_export(str(self.source), str(self.ass), "Approved this ASS export.", str(approval))
        original = self.ass.read_bytes()
        self.ass.write_bytes(original + b"\n; changed after review\n")
        self.assertIn("changed after export approval", self.cli(ok=False, extra=("--approval", str(approval))))
        self.assertFalse(self.output.exists())
        self.ass.write_bytes(original)
        result = self.cli(extra=("--approval", str(approval)))
        self.assertEqual(result["approval"], str(approval))
        self.assertEqual(self.audio(self.source), self.audio(self.output))
        self.assertIn("requires a new output path", self.cli(ok=False, extra=("--approval", str(approval))))

    def test_direct_native_export_has_its_own_provenance_and_preserves_aac(self):
        self.create_input("0", "0.25")
        inputs = str(self.source), str(self.ass), str(self.output)
        report = export_subtitles(*inputs, "添加字幕", encoder="libx264", video_stream=1)
        self.assertEqual(report["authorization"], "direct_local_request")
        self.assertEqual(report["user_request"], "添加字幕")
        self.assertNotIn("approval", report)
        self.assertEqual(report["ass_sha256"], hashlib.sha256(self.ass.read_bytes()).hexdigest())
        self.assertEqual(report["source_sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(self.audio(self.source), self.audio(self.output))
        self.assertTrue(any(luma > 200 for luma in self.video(self.output)[3].values()))
        result = self.output.read_bytes()
        with self.assertRaisesRegex(ValueError, "requires a new output path"):
            export_subtitles(*inputs, "添加字幕", encoder="libx264")
        self.assertEqual(self.output.read_bytes(), result)

    def test_native_export_reports_ass_failure_and_can_retry_to_same_destination(self):
        self.create_input("0", "0")
        self.ass.write_text("Invalid subtitle document", encoding="utf8")
        inputs = str(self.source), str(self.ass), str(self.output), "Add subtitles."
        with self.assertRaisesRegex(ValueError, r"(?s)burn_subtitles\.py exited with code 1.*Could not create a libass track"):
            export_subtitles(*inputs, encoder="libx264")
        self.assertFalse(self.output.exists())
        self.ass.write_text(ASS, encoding="utf8")
        export_subtitles(*inputs, encoder="libx264")
        self.assertEqual(self.audio(self.source), self.audio(self.output))

    def test_different_length_subtitle_lines_center_independently_at_output_size(self):
        self.create_input("0", "0")
        # Use tangible glyphs at two positions. Alignment is authored in ASS;
        # sampling the output verifies it survives supersampling and encoding.
        ass = ASS.replace("Arial,16", "Arial,12").replace(
            r"{\p1}m 0 0 l 96 0 96 24 0 24",
            r"{\an2\pos(80,94)}汉字居中\NEnglish with more words",
        )
        ass += r"Dialogue: 1,0:00:00.60,0:00:01.00,Default,,0,0,0,,{\an8\pos(80,4)}Lyrics test"
        self.ass.write_text(ass + "\n", encoding="utf8")
        self.cli()
        with av.open(str(self.output)) as box:
            frame = next(
                frame for frame in box.decode(video=0)
                if 0.70 <= float(frame.pts * frame.time_base) < 0.75
            )
        image = frame.to_image().convert("L")
        self.assertEqual(image.size, (160, 96))
        widths = []
        for top, bottom in ((0, 26), (63, 83), (83, 96)):
            row = image.crop((0, top, 160, bottom))
            box = row.point(lambda value: 255 if value > 115 else 0).getbbox()
            self.assertIsNotNone(box)
            left, _, right, _ = box
            self.assertAlmostEqual((left + right) / 2, 80, delta=2)
            widths.append(right - left)
            self.assertGreater(sum(32 < value < 224 for value in row.tobytes()), 6)
        self.assertGreater(widths[2], widths[1] * 1.6)

        direct = "ass=filename='caption file.ass'"
        rendered = []
        for scaling in (direct, f"scale=4*iw:4*ih:flags=neighbor,{direct},scale=iw/4:ih/4:flags=area"):
            sample = self.folder / "caption-sample.mp4"
            self.ff(
                "-copyts", "-ss", "0.7", "-i", self.source, "-vf", scaling, "-frames:v", "1",
                "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "14", sample,
            )
            with av.open(str(sample)) as box:
                rendered.append(next(box.decode(video=0)).to_image().convert("L").tobytes())
        native, reference = rendered
        active = [index for index, value in enumerate(reference) if value > 20]
        native_error = sum(abs(native[index] - reference[index]) for index in active)
        high_quality = image.tobytes()
        high_quality_error = sum(abs(high_quality[index] - reference[index]) for index in active)
        self.assertLess(high_quality_error, native_error)

    def test_music_note_covers_only_its_windows_on_delayed_vfr_video(self):
        self.create_input("0.5", "0.5", r"setpts=PTS+gte(N\,15)*3")
        music_icon = {"intervals": [[0.25, 0.5], [0.75, 1.0]], "x": 6, "y": 4, "width": 24}
        report = export_subtitles(
            str(self.source), str(self.ass), str(self.output), "Add subtitles and the music note.",
            encoder="libx264", music_icon=music_icon,
        )
        self.assertEqual(report["music_icon"]["sha256"], hashlib.sha256(BUNDLED_MUSIC_ICON.read_bytes()).hexdigest())
        self.assertEqual(self.audio(self.source), self.audio(self.output))
        source_pts = list(self.video(self.source)[3])
        with av.open(str(self.output)) as box:
            origin = box.start_time / av.time_base
            result_pts = []
            for frame in box.decode(video=0):
                pts = frame.pts * frame.time_base
                result_pts.append(pts)
                seconds = float(pts) - origin
                pixels = frame.to_image().convert("L").crop((6, 4, 30, 28))
                visible = any(value > 150 for value in pixels.tobytes())
                expected = any(start <= seconds < end for start, end in music_icon["intervals"])
                with self.subTest(pts=pts):
                    self.assertEqual(visible, expected)
                    # The asset's transparent top-left pixel must keep its background.
                    self.assertLess(pixels.getpixel((0, 0)), 20)
            self.assertEqual(source_pts, result_pts)

    def test_small_music_note_renders_above_lyric_center_with_or_without_approval(self):
        self.create_input("0", "0", size="1920x1080")
        approval = self.folder / "music-approval.json"
        music_icon = {"intervals": [[0.25, 0.5]], "x": 28, "lyric_center_y": 80}
        inputs = str(self.source), str(self.ass)
        direct = export_subtitles(
            *inputs, str(self.output), "Add the small music note.", encoder="libx264", music_icon=music_icon,
        )
        receipt = approve_subtitle_export(
            *inputs, "Approved the small music note.", str(approval), music_icon=music_icon,
        )
        self.assertEqual(receipt["music_icon"], {
            **music_icon, "sha256": hashlib.sha256(BUNDLED_MUSIC_ICON.read_bytes()).hexdigest(),
        })
        approved_output = self.folder / "approved.mp4"
        approved = self.cli(approved_output, extra=("--approval", str(approval)))
        expected = {**receipt["music_icon"], "path": str(BUNDLED_MUSIC_ICON.resolve()),
                    "width": 27, "height": 32, "y": 60}
        self.assertEqual(direct["music_icon"], expected)
        self.assertEqual(approved["music_icon"], expected)
        for output in (self.output, approved_output):
            self.assertEqual(self.audio(self.source), self.audio(output))
            with av.open(str(output)) as box:
                frame = next(frame for frame in box.decode(video=0) if float(frame.time) >= 0.35)
            pixels = frame.to_image().convert("L").crop((0, 0, 80, 120))
            left, top, right, bottom = pixels.point(lambda value: 255 if value > 128 else 0).getbbox()
            self.assertGreaterEqual(left, 28)
            self.assertLessEqual(right, 55)
            self.assertGreaterEqual(top, 60)
            self.assertLess(top, 64)
            self.assertGreater(bottom, 86)
            self.assertLessEqual(bottom, 92)
            self.assertAlmostEqual((top + bottom) / 2, 76, delta=1)

    def test_approved_music_note_pins_custom_png(self):
        self.create_input("0", "0")
        approval = self.folder / "music-approval.json"
        icon = self.folder / "my note.png"
        data = BUNDLED_MUSIC_ICON.read_bytes()
        icon.write_bytes(data)
        music_icon = {
            "path": str(icon), "intervals": [[0.25, 0.5]], "x": 6, "y": 4, "width": 24,
        }
        approve_subtitle_export(
            str(self.source), str(self.ass), "Approved subtitles and the music note.", str(approval),
            music_icon=music_icon,
        )
        icon.write_bytes(data + b"changed after review")
        error = self.cli(ok=False, extra=("--approval", str(approval)))
        self.assertIn("music icon changed after export approval", error)
        self.assertFalse(self.output.exists())
        icon.write_bytes(data)
        result = self.cli(extra=("--approval", str(approval)))
        self.assertEqual(result["music_icon"], {**music_icon, "sha256": hashlib.sha256(data).hexdigest()})

    def test_caption_times_are_relative_to_nonzero_source_origin(self):
        self.create_input("0.5", "0.5")
        self.cli()
        self.assertEqual(self.audio(self.source), self.audio(self.output))
        source = self.video(self.source)
        result = self.video(self.output)
        self.assertGreater(source[0], 0)
        self.assertEqual(source[:3], result[:3])
        self.assertEqual(list(source[3]), list(result[3]))
        start = source[0] / av.time_base
        for pts, luma in result[3].items():
            with self.subTest(pts=pts):
                self.assertEqual(luma > 200, 0.60 <= float(pts) - start < 1.00)

    def test_rejects_output_path_that_is_the_source(self):
        self.create_input("0", "0")
        data = self.source.read_bytes()
        self.assertIn("separate from input", self.cli(self.source, ok=False))
        self.assertEqual(self.source.read_bytes(), data)

    def test_subtitle_export_wrappers_allow_long_render_timeout(self):
        from unittest.mock import patch
        import editorial_tools
        import media_tools

        with patch.object(media_tools, "run_media_tool", return_value={"output": str(self.output)}) as mock_run:
            media_tools.export_subtitles(str(self.source), str(self.ass), str(self.output), "添加字幕")
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 600)
            editorial_tools.burn_approved_subtitles(
                str(self.source), str(self.ass), str(self.folder / "approval.json"), str(self.output)
            )
            self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 600)
