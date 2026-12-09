"""Exercise the local editing helpers with actual packets and decoded pixels."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).parent / "skills/edit-from-source/scripts/fast_media.py"
try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None
FFMPEG = (
    os.environ.get("FFMPEG_BINARY")
    or shutil.which("ffmpeg")
    or (imageio_ffmpeg.get_ffmpeg_exe() if imageio_ffmpeg else None)
)
try:
    import av
except ImportError:
    av = None
HAS_PROBE = bool(os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe") or av)


@unittest.skipUnless(av, "PyAV needed for the metadata fallback")
class MediaProbeToolTests(unittest.TestCase):
    def test_reads_unicode_video_without_ffprobe_on_path(self):
        import media_tools
        import server

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "琴房_全量.mp4"
            with av.open(str(source), "w") as output:
                video = output.add_stream("mpeg4", rate=24)
                video.width = 64
                video.height = 48
                video.pix_fmt = "yuv420p"
                for _ in range(6):
                    frame = av.VideoFrame(video.width, video.height, video.pix_fmt)
                    for plane in frame.planes:
                        plane.update(bytes(plane.buffer_size))
                    output.mux(video.encode(frame))
                output.mux(video.encode())

            packet = {
                "method": "tools/call",
                "params": {"name": "probe_edit_media", "arguments": {"source": str(source)}},
            }
            self.assertTrue(server.is_local_read(packet))
            media_tools.media_python.cache_clear()
            self.addCleanup(media_tools.media_python.cache_clear)
            with patch.dict(os.environ, {
                "PATH": folder,
                "FFMPEG_BINARY": str(Path(folder) / "absent-ffmpeg"),
                "MINIMAX_MEDIA_PYTHON": sys.executable,
            }):
                os.environ.pop("FFPROBE_BINARY", None)
                result = server.dispatch(packet)

        self.assertFalse(result.get("isError"), result)
        info = result["structuredContent"]
        self.assertEqual(info["format"]["duration"], 0.25)
        self.assertEqual(info["format"]["start_time"], 0)
        self.assertEqual(len(info["streams"]), 1)
        stream = info["streams"][0]
        self.assertEqual(stream["start_time"], 0)
        self.assertEqual(
            (stream["index"], stream["codec_name"], stream["width"], stream["height"]),
            (0, "mpeg4", 64, 48),
        )
        self.assertEqual(stream["avg_frame_rate"], "24/1")
        self.assertEqual(stream["r_frame_rate"], "24/1")
        self.assertNotIn("sample_rate", stream)


@unittest.skipUnless(FFMPEG, "FFmpeg required for packet and pixel comparisons")
class FastMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.video = self.base / "source video.mp4"
        self.ff(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x96:r=24:d=2",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            self.video,
        )

    def ff(self, *args):
        return subprocess.check_output(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
            timeout=20,
        )

    def cli(self, *args, ok=True):
        ret = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPT), *map(str, args)],
            capture_output=True,
            timeout=35,
            encoding="utf8",
            env={**os.environ, "FFMPEG_BINARY": FFMPEG},
        )
        if ok:
            self.assertEqual(ret.returncode, 0, ret.stderr)
            return json.loads(ret.stdout)
        self.assertNotEqual(ret.returncode, 0)
        return ret.stderr

    def test_audio_window_matches_decoded_aac_on_fractional_picture_boundary(self):
        music = self.base / "music.m4a"
        output = self.base / "window.wav"
        self.ff(
            "-f", "lavfi", "-i", "sine=frequency=413:sample_rate=44100:duration=53",
            "-c:a", "aac", music,
        )
        start = 20 * 44100
        count = 1398338  # 761 frames at 24 fps on a 44.1 kHz mix grid.
        report = self.cli(
            "audio-window", music, output, "--start", 20, "--duration", "761/24",
            "--sample-rate", 44100, "--channels", 1,
        )
        self.assertEqual(report["start_sample"], start)
        self.assertEqual(report["sample_frames"], count)
        result = self.ff("-i", output, "-c:a", "pcm_f32le", "-f", "f32le", "-")
        full = self.ff("-i", music, "-c:a", "pcm_f32le", "-f", "f32le", "-")
        self.assertEqual(len(result), count * 4)
        self.assertEqual(result, full[start * 4:(start + count) * 4])

    def test_audio_window_reports_real_source_shortfall_and_keeps_previous_file(self):
        source = self.base / "cue.wav"
        output = self.base / "window.wav"
        self.ff(
            "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=0.5",
            "-c:a", "pcm_f32le", source,
        )
        report = self.cli(
            "audio-window", source, output, "--start", "0.25", "--samples", 11025,
            "--sample-rate", 44100,
        )
        self.assertEqual(report["sample_frames"], 11025)
        self.assertEqual(report["channels"], 2)
        previous = output.read_bytes()
        error = self.cli(
            "audio-window", source, output, "--start", "0.25", "--samples", 11026,
            "--sample-rate", 44100, ok=False,
        )
        self.assertIn("requested 11026 sample frames, got 11025", error)
        self.assertEqual(output.read_bytes(), previous)

    def test_benchmark_runs_once_and_reuses_device_and_tool_profile(self):
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(
                os.environ, {"MINIMAX_MEDIA_CACHE": str(self.base / "profiles")}
            ),
        ):
            from fast_media import ENCODERS, cpu_threads
            from media_acceleration import (
                build_routes,
                calibrated_routes,
                mark_route_failed,
            )

            threads = cpu_threads()
            cpu = build_routes("libx264", "picture", ENCODERS, threads)[0]
            rejected = build_routes("h264_nvenc", "picture", ENCODERS, threads)[0]
            rejected = type(rejected)(
                rejected.name,
                ("-hwaccel", "not-an-ffmpeg-decoder"),
                rejected.output_args,
                rejected.video_filter,
            )
            stream = {"index": 0, "width": 160, "height": 96, "codec_name": "h264"}

            def calibrate():
                return calibrated_routes(
                    FFMPEG,
                    self.video,
                    [cpu, rejected],
                    stream,
                    "picture",
                    threads,
                    0,
                    2,
                )

            selected, first = calibrate()
            self.assertEqual(selected, [cpu])
            self.assertEqual(first["status"], "measured")
            self.assertIsInstance(first["results"][0]["seconds"], float)
            self.assertIn(first["results"][1]["status"], {"failed", "not-advertised"})

            with patch(
                "media_acceleration._hardware", return_value={"driver": "changed"}
            ):
                _, changed = calibrate()
                self.assertEqual(changed["status"], "measured")
                self.assertNotEqual(changed["profile_id"], first["profile_id"])

            # Calibration need not open the media at all on a profile hit.
            self.video.unlink()
            selected, second = calibrate()
            self.assertEqual(selected, [cpu])
            self.assertEqual(second["status"], "cached")
            self.assertEqual(first["results"], second["results"])
            mark_route_failed(cpu, second, RuntimeError("No capable devices found"))
            self.assertEqual(calibrate()[1]["status"], "cached")

    @unittest.skipUnless(av, "PyAV needed to check the encoded calibration sample")
    def test_calibration_profiles_time_verified_lut_and_output_layout(self):
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(os.environ, {"MINIMAX_MEDIA_CACHE": str(self.base / "profiles")}),
        ):
            from capture_color_lut import resolve_lut
            from fast_media import ENCODERS
            from media_acceleration import build_routes, calibrated_routes

            source = self.base / "Ten-bit calibration.mp4"
            self.ff(
                "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=24:duration=1.1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p10le", source,
            )
            with av.open(str(source)) as container:
                self.assertEqual(container.streams.video[0].codec_context.format.name, "yuv420p10le")
            stream = {
                "index": 0, "width": 160, "height": 96,
                "codec_name": "h264", "pix_fmt": "yuv420p10le",
            }
            routes = build_routes("libx264", "picture", ENCODERS, 1)
            lut_file = self.base / "Explicit look's space.cube"
            lut_file.write_bytes(b"LUT_3D_SIZE 2\n" + b"0 0 1\n" * 8)
            lut, _ = resolve_lut({"profile": "unknown"}, str(lut_file))
            samples = []
            run = subprocess.run

            def inspect_sample(command, **options):
                result = run(command, **options)
                if command[-1] != "sample.mp4" or result.returncode:
                    return result
                sample_path = options["cwd"] / "sample.mp4"
                data = sample_path.read_bytes()
                with av.open(str(sample_path)) as container:
                    context = container.streams.video[0].codec_context
                    frame = next(container.decode(video=0)).reformat(format="rgb24")
                    plane = frame.planes[0]
                    rows = bytes(plane)
                    rgb = b"".join(
                        rows[y * plane.line_size:y * plane.line_size + 3 * frame.width]
                        for y in range(frame.height)
                    )
                    tags = (context.colorspace, context.color_primaries, context.color_trc, context.color_range)
                means = [sum(rgb[index::3]) / (frame.width * frame.height) for index in range(3)]
                samples.append((means, tags, data.index(b"moov") < data.index(b"mdat")))
                return result

            def measure(**options):
                return calibrated_routes(
                    FFMPEG, source, routes, stream, "picture", 1, 0, 0.8, **options,
                )[1]

            with patch("media_acceleration.subprocess.run", side_effect=inspect_sample):
                plain = measure()
                graded = measure(lut=lut)
                mdat_first = measure(lut=lut, faststart=False)
                self.assertEqual(measure(lut=lut)["status"], "cached")
                lut_file.write_bytes(b"LUT_3D_SIZE 2\n" + b"1 0 0\n" * 8)
                changed_lut, _ = resolve_lut({"profile": "unknown"}, str(lut_file))
                changed = measure(lut=changed_lut)
            profiles = [plain, graded, mdat_first, changed]
            self.assertTrue(all(profile["status"] == "measured" for profile in profiles))
            self.assertEqual(len({profile["profile_id"] for profile in profiles}), 4)
            self.assertEqual(graded["lut_sha256"], lut["sha256"])
            self.assertEqual(len(samples), 4)
            self.assertTrue(samples[1][0][2] > 245 and max(samples[1][0][:2]) < 8)
            self.assertTrue(samples[3][0][0] > 245 and max(samples[3][0][1:]) < 8)
            self.assertEqual(samples[1][1], (1, 1, 1, 1))
            self.assertEqual(samples[2][1], (1, 1, 1, 1))
            self.assertEqual([sample[2] for sample in samples], [True, True, False, True])

    def test_windows_auto_omits_qsv_only_for_known_non_intel_devices(self):
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(
                os.environ, {"MINIMAX_MEDIA_CACHE": str(self.base / "profiles")}
            ),
        ):
            from fast_media import ENCODERS
            from media_acceleration import build_routes, calibrated_routes

            with patch.object(sys, "platform", "win32"):
                routes = build_routes("auto", "picture", ENCODERS, 1)
                explicit = build_routes("h264_qsv", "picture", ENCODERS, 1)
            self.assertEqual([r.name for r in explicit], ["h264_qsv", "libx264"])
            stream = {"index": 0, "width": 160, "height": 96, "codec_name": "h264"}

            def measure(_ffmpeg, _source, candidates, *_, **_options):
                return [{"id": r.id, "seconds": 1.0} for r in candidates]

            cases = [
                (["1002", "10DE"], {}, True),
                (["8086", "1002"], {}, False),
                (["1002", "1414"], {}, False),
                ([], {}, False),
                (["10DE"], {"ONEVPL_SEARCH_PATH": "custom"}, False),
            ]
            for vendors, override, excluded in cases:
                with self.subTest(vendors=vendors, override=override):
                    hardware = {
                        "graphics": {"present_pci_vendors": vendors},
                        "accelerator_env": override,
                    }
                    with (
                        patch.object(sys, "platform", "win32"),
                        patch("media_acceleration._hardware", return_value=hardware),
                        patch("media_acceleration._measure", side_effect=measure),
                    ):
                        selected, profile = calibrated_routes(
                            FFMPEG, self.video, routes, stream, "picture", 1, 0, 2
                        )
                        cached, reused = calibrated_routes(
                            FFMPEG, self.video, routes, stream, "picture", 1, 0, 2
                        )
                    self.assertEqual(reused["status"], "cached")
                    self.assertEqual(selected, cached)
                    self.assertEqual(
                        "h264_qsv" not in {r.name for r in selected}, excluded
                    )
                    self.assertEqual(
                        [r["id"] for r in profile["excluded_routes"]],
                        [r.id for r in routes if r.name == "h264_qsv"]
                        if excluded
                        else [],
                    )

    @unittest.skipUnless(av, "PyAV needed for metadata fallback")
    def test_metadata_uses_pyav_when_neither_executable_is_available(self):
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(os.environ),
            patch("shutil.which", return_value=None),
        ):
            os.environ.pop("FFPROBE_BINARY", None)
            import fast_media

            with patch.object(
                fast_media, "ffmpeg", side_effect=ValueError("FFmpeg unavailable")
            ):
                result = fast_media.metadata(self.video)

        self.assertAlmostEqual(result["format"]["duration"], 2, delta=0.01)
        stream = result["streams"][0]
        self.assertEqual(
            (stream["codec_name"], stream["width"], stream["height"]), ("h264", 160, 96)
        )

    def test_preview_orders_original_indices_and_rejects_partial_result(self):
        directory = self.base / "preview"
        self.assertEqual(
            self.cli("frames", self.video, directory, 13, 3, 13, "--width", 160)[
                "frame_indices"
            ],
            [3, 13],
        )
        for frame in (3, 13):
            p = directory / f"frame-{frame:08d}.png"
            self.assertEqual(
                self.ff("-i", p, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"),
                self.ff(
                    "-i",
                    self.video,
                    "-vf",
                    f"select=eq(n\\,{frame})",
                    "-frames:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ),
            )
        bad = self.base / "out of range"
        self.cli("frames", self.video, bad, 5, 300, ok=False)
        self.assertEqual(list(bad.glob("*.png")), [])

    def test_decoded_index_matches_presentation_order_on_vfr_b_frames(self):
        video = self.base / "vfr nonzero start.mp4"
        self.ff(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=24:d=5",
            "-vf",
            "setpts=PTS+50+gte(N\\,21)*9",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-g",
            "18",
            "-bf",
            "3",
            "-threads",
            "1",
            video,
        )
        frames = [1, 21, 80, 119]
        cache = self.base / "PTS"
        reference = self.cli(
            "frames", video, self.base / "reference", *frames, "--width", 127
        )
        for i in range(2):
            indexed = self.cli(
                "frames",
                video,
                self.base / f"indexed-{i}",
                *frames,
                "--width",
                127,
                "--index",
                cache,
            )
            self.assertEqual(indexed["route"], "decoded-index")
            for old, new in zip(reference["files"], indexed["files"]):
                self.assertEqual(Path(old).read_bytes(), Path(new).read_bytes())
        out = self.base / "past end"
        self.cli("frames", video, out, 0, 999, "--index", cache, ok=False)
        self.assertFalse(list(out.glob("*.png")))

    @unittest.skipUnless(HAS_PROBE, "ffprobe or PyAV needed for timeline sampling")
    def test_overview_and_proxy_are_separate_working_files(self):
        source = self.base / "with sound.mp4"
        self.ff(
            "-i",
            self.video,
            "-f",
            "lavfi",
            "-i",
            "sine=d=2",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            source,
        )
        result = self.cli(
            "overview", source, self.base / "overview", "--count", 3, "--width", 80
        )
        folder = Path(result["directory"])
        self.assertEqual(len(result["samples"]), 3)
        self.assertEqual(
            result["samples"], json.loads((folder / "timeline.json").read_text())
        )
        self.assertTrue((folder / "overview.jpg").stat().st_size > 0)
        for sample in result["samples"]:
            self.assertTrue((folder / sample["file"]).stat().st_size > 0)
        proxy = self.base / "preview.mp4"
        self.cli("proxy", source, proxy)
        streams = self.cli("metadata", proxy)["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio"])
        self.assertAlmostEqual(float(streams[0]["duration"]), 2, delta=0.05)
        self.cli("proxy", source, source, ok=False)

    @unittest.skipUnless(
        av and hasattr(av.Packet, "has_sidedata"), "PyAV packet metadata is optional"
    )
    def test_fast_avc_samples_and_edit_list_preroll(self):
        cfr = self.base / "plain.mp4"
        self.ff(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=24:d=4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-threads",
            "1",
            "-g",
            "24",
            "-bf",
            "0",
            cfr,
        )
        trimmed = self.base / "with edit list.mp4"
        self.ff("-ss", "0.375", "-i", cfr, "-c:v", "copy", trimmed)
        for source, route in [(cfr, "packet-index"), (trimmed, "decoded-index")]:
            with self.subTest(source=source.name):
                wanted = [0, 1, 41, 69]
                cache = self.base / (source.stem + "-cache")
                report = self.cli(
                    "frames",
                    source,
                    self.base / (source.stem + "-fast"),
                    *wanted,
                    "--index",
                    cache,
                )
                self.assertEqual(report["route"], route)
                baseline = self.cli(
                    "frames", source, self.base / (source.stem + "-seq"), *wanted
                )
                for actual, expected in zip(report["files"], baseline["files"]):
                    self.assertEqual(
                        Path(actual).read_bytes(), Path(expected).read_bytes()
                    )
                self.assertEqual(len(list(cache.glob("*.pts.z"))), 1)

    def test_trusted_local_cache_detects_middle_edit_with_original_size_and_mtime(self):
        source = self.base / "padded source.mp4"
        shutil.copyfile(self.video, source)
        # Padding is a valid MP4 free box and makes the input large enough for the local memo.
        with source.open("ab") as f:
            size = 10 * 1024**2
            f.write(size.to_bytes(4, "big") + b"free" + bytes(size - 8))
        cache = self.base / "clips"

        def run(mode):
            return self.cli(
                "segment",
                source,
                self.base / "cut.mp4",
                "--start",
                0,
                "--duration",
                0.25,
                "--cache",
                cache,
                "--encoder",
                "libx264",
                "--fingerprint",
                mode,
            )["cache"]

        self.assertEqual(run("trusted-local"), "stored")
        self.assertEqual(run("trusted-local"), "hit")
        before = source.stat()
        with source.open("r+b") as f:
            f.seek(2 * 1024**2)
            f.write(b"new content")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(source.stat().st_size, before.st_size)
        self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(run("trusted-local"), "stored")
        self.assertEqual(run("strict"), "hit")

    def test_clean_segment_reuse_and_edit_invalidation(self):
        target = self.base / "cut.mp4"
        cache = self.base / "cache"

        def render(start, *options):
            return self.cli(
                "segment",
                self.video,
                target,
                "--encoder",
                "libx264",
                "--start",
                start,
                "--duration",
                "0.5",
                "--cache",
                cache,
                *options,
            )

        self.assertEqual(render(0)["cache"], "stored")
        first = target.read_bytes()
        self.assertLess(first.index(b"moov"), first.index(b"mdat"))
        target.write_bytes(b"edited export")
        self.assertEqual(render(0)["cache"], "hit")
        self.assertEqual(target.read_bytes(), first)
        target.write_bytes(b"edited cache-hit export")
        self.assertEqual(render(0)["cache"], "hit")
        self.assertEqual(target.read_bytes(), first)
        self.assertEqual(render(0, "--no-faststart")["cache"], "stored")
        local = target.read_bytes()
        self.assertLess(local.index(b"mdat"), local.index(b"moov"))
        self.assertEqual(render(0, "--no-faststart")["cache"], "hit")
        self.assertEqual(target.read_bytes(), local)
        self.assertEqual(render("0.5")["cache"], "stored")
        self.assertNotEqual(target.read_bytes(), first)
        previous = target.read_bytes()
        self.cli(
            "segment",
            self.video,
            target,
            "--encoder",
            "libx264",
            "--start",
            "9",
            ok=False,
        )
        self.assertEqual(target.read_bytes(), previous)
        self.cli("segment", self.video, self.video, ok=False)

    def test_segment_grades_source_before_overlay_and_keys_cache_by_lut_content(self):
        output = self.base / "segment.mp4"
        cache = self.base / "cache"
        lut = self.base / "测试 look's (blue).cube"
        blue_lut = b"LUT_3D_SIZE 2\n" + b"0 0 1\n" * 8
        lut.write_bytes(blue_lut)

        def render(*options):
            return self.cli(
                "segment", self.video, output, "--encoder", "libx264",
                "--duration", "0.4", "--cache", cache, *options,
            )

        def rgb(x, y):
            samples = self.ff(
                "-i", output, "-vf", f"crop=4:4:{x}:{y}", "-frames:v", "1",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
            )
            return tuple(sum(samples[i::3]) // 16 for i in range(3))

        normal = render()
        self.assertEqual((normal["cache"], normal["color_action"], normal["dlog_lut"]),
                         ("stored", "unchanged", None))
        ungraded_bytes = output.read_bytes()
        self.assertEqual(render("--no-auto-dlog")["cache"], "hit")
        self.assertEqual(output.read_bytes(), ungraded_bytes)
        first = render("--dlog-lut", lut)
        self.assertEqual((first["cache"], first["color_action"]), ("stored", "explicit"))
        self.assertNotEqual(output.read_bytes(), ungraded_bytes)
        r, g, b = rgb(40, 40)
        self.assertLess(max(r, g), 12)
        self.assertGreater(b, 245)
        hit = render("--dlog-lut", lut)
        self.assertEqual(hit["cache"], "hit")
        for key in ("capture_color", "color_action", "dlog_lut"):
            self.assertEqual(hit[key], first[key])

        lut.write_bytes(b"LUT_3D_SIZE 2\n" + b"0 1 0\n" * 8)
        changed = render("--dlog-lut", lut)
        self.assertEqual(changed["cache"], "stored")
        self.assertNotEqual(changed["dlog_lut"]["sha256"], first["dlog_lut"]["sha256"])
        r, g, b = rgb(40, 40)
        self.assertLess(max(r, b), 12)
        self.assertGreater(g, 245)

        lut.write_bytes(blue_lut)
        graphic = self.base / "red.png"
        self.ff("-f", "lavfi", "-i", "color=red:s=20x20", "-frames:v", "1", "-threads", "1", graphic)
        cues = self.base / "cues.json"
        cues.write_text(json.dumps([{"path": graphic.name, "start": 0, "end": 0.4}]), encoding="utf8")
        render("--dlog-lut", lut, "--cues", cues, "--fps", "24")
        r, g, b = rgb(8, 8)
        self.assertGreater(r, 220)
        self.assertLess(max(g, b), 30)
        r, g, b = rgb(40, 40)
        self.assertLess(max(r, g), 12)
        self.assertGreater(b, 245)
        if av is not None:
            with av.open(str(output)) as media:
                codec = media.streams.video[0].codec_context
                self.assertEqual(
                    (codec.format.name, codec.colorspace, codec.color_primaries, codec.color_trc, codec.color_range),
                    ("yuv420p", 1, 1, 1, 1),
                )

    def test_segment_cache_hit_verifies_lut_but_does_not_stage_it(self):
        lut = self.base / "blue.cube"
        lut_bytes = b"LUT_3D_SIZE 2\n" + b"0 0 1\n" * 8
        lut.write_bytes(lut_bytes)
        args = SimpleNamespace(
            source=self.video, output=self.base / "segment.mp4", start=0.0,
            duration=0.4, encoder="libx264", cache=self.base / "cache",
            cues=None, fps=None, ass=None, dlog_lut=lut,
        )
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(os.environ, {"FFMPEG_BINARY": FFMPEG}),
        ):
            import fast_media

            first = fast_media.segment(args)
            self.assertEqual(first["cache"], "stored")
            rendered = args.output.read_bytes()

            with patch.object(shutil, "copyfile", wraps=shutil.copyfile) as copy:
                hit = fast_media.segment(args)
            self.assertEqual((hit["cache"], hit["dlog_lut"]), ("hit", first["dlog_lut"]))
            self.assertEqual([Path(call.args[1]).suffix for call in copy.call_args_list], [".mp4"])

            lut.unlink()
            with self.assertRaisesRegex(ValueError, "existing absolute .cube file"):
                fast_media.segment(args)
            self.assertEqual(args.output.read_bytes(), rendered)

            lut.write_bytes(lut_bytes)
            copyfile = shutil.copyfile

            def change_source_after_copy(cached, target):
                copyfile(cached, target)
                with args.source.open("ab") as stream:
                    stream.write(b"original changed")

            with patch.object(shutil, "copyfile", side_effect=change_source_after_copy):
                with self.assertRaisesRegex(ValueError, "Source changed"):
                    fast_media.segment(args)
            self.assertEqual(args.output.read_bytes(), rendered)

    def test_segment_rejects_overlay_changed_during_render(self):
        graphic = self.base / "red.png"
        self.ff(
            "-f", "lavfi", "-i", "color=red:s=20x20",
            "-frames:v", "1", "-threads", "1", graphic,
        )
        cues = self.base / "cues.json"
        cues.write_text(json.dumps([{"path": graphic.name, "start": 0, "end": 0.4}]), encoding="utf8")
        args = SimpleNamespace(
            source=self.video, output=self.base / "segment.mp4", start=0.0,
            duration=0.4, encoder="libx264", cache=self.base / "cache",
            cues=cues, fps="24", ass=None,
        )
        args.output.write_bytes(b"previous export")

        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(os.environ, {"FFMPEG_BINARY": FFMPEG}),
        ):
            import fast_media

            transcode = fast_media.transcode

            def change_graphic_after_render(options, cwd):
                transcode(options, cwd)
                with graphic.open("ab") as stream:
                    stream.write(b"overlay changed")

            with patch.object(fast_media, "transcode", side_effect=change_graphic_after_render):
                with self.assertRaisesRegex(ValueError, "Segment input changed"):
                    fast_media.segment(args)
        self.assertEqual(args.output.read_bytes(), b"previous export")
        self.assertEqual(list(args.cache.glob("*.mp4")), [])

    def test_ass_revisions_burn_at_their_own_times(self):
        ass = self.base / "replace captions.ass"
        output = self.base / "captioned.mp4"

        def render_at(start, end):
            ass.write_text(
                "[Script Info]\nScriptType: v4.00+\nPlayResX: 160\nPlayResY: 96\n"
                "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
                "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                "Style: Default,Arial,18,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
                "0,0,0,0,100,100,0,0,1,1,0,2,0,0,0,1\n"
                "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                f"Dialogue: 0,{start},{end},Default,,0,0,0,,{{\\p1}}m 0 0 l 90 0 90 24 0 24\n",
                encoding="utf8",
            )
            self.assertEqual(
                self.cli(
                    "segment",
                    self.video,
                    output,
                    "--duration",
                    "1",
                    "--ass",
                    ass,
                    "--encoder",
                    "libx264",
                    "--cache",
                    self.base / "cache",
                )["cache"],
                "off",
            )
            # Count bright pixels in the drawn caption, independent of installed font names.
            frame = self.ff(
                "-i",
                output,
                "-vf",
                "select=eq(n\\,2),crop=80:12:40:78",
                "-frames:v",
                "1",
                "-pix_fmt",
                "gray",
                "-f",
                "rawvideo",
                "-",
            )
            return sum(value > 235 for value in frame)

        self.assertGreater(
            render_at("0:00:00.00", "0:00:00.40"),
            render_at("0:00:00.50", "0:00:00.90") + 300,
        )

    def test_png_applies_only_during_cue_and_pixels_match_looping_reference(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            from fast_media import codec_args

        image = self.base / "coloured overlay.png"
        self.ff(
            "-f",
            "lavfi",
            "-i",
            "color=red:s=20x20",
            "-frames:v",
            "1",
            "-threads",
            "1",
            image,
        )
        cues = self.base / "cues.json"
        cues.write_text(
            json.dumps(
                [
                    dict(
                        path=image.name,
                        start=0.25,
                        end=0.75,
                        fade_in=0.08,
                        fade_out=0.1,
                    )
                ]
            ),
            encoding="utf8",
        )
        output = self.base / "composite.mp4"
        self.cli(
            "segment",
            self.video,
            output,
            "--duration",
            "1",
            "--cues",
            cues,
            "--fps",
            "24",
            "--encoder",
            "libx264",
        )
        reference = self.base / "reference.mp4"
        self.ff(
            "-t",
            "1",
            "-i",
            self.video,
            "-loop",
            "1",
            "-framerate",
            "24",
            "-i",
            image,
            "-filter_complex_threads",
            "4",
            "-filter_complex",
            "[1:v]format=rgba,fade=t=in:st=0.25:d=0.08:alpha=1,fade=t=out:st=0.65:d=0.10:alpha=1[p];[0:v][p]overlay=0:0:enable='between(t,0.25,0.75)'[v]",
            "-map",
            "[v]",
            "-frames:v",
            "24",
            *codec_args("libx264"),
            reference,
        )

        def pixels(file):
            return self.ff("-i", file, "-map", "0:v", "-f", "framemd5", "-")

        self.assertEqual(pixels(output), pixels(reference))

    @unittest.skipUnless(HAS_PROBE, "ffprobe or PyAV needed to inspect source timing")
    def test_audio_remux_preserves_packets_and_picture_end_for_short_and_long_audio(
        self,
    ):
        def packets(path):
            return self.ff("-i", path, "-map", "0:v", "-c:v", "copy", "-f", "hash", "-")

        before = packets(self.video)
        for duration in (0.3, 3):
            with self.subTest(duration=duration):
                sound = self.base / "mix.wav"
                self.ff("-f", "lavfi", "-i", f"sine=d={duration}", sound)
                result = self.base / "delivery.mp4"
                self.cli("remux-audio", self.video, sound, result)
                self.assertEqual(packets(result), before)
                streams = self.cli("metadata", result)["streams"]
                self.assertAlmostEqual(
                    float(
                        next(s for s in streams if s["codec_type"] == "audio")[
                            "duration"
                        ]
                    ),
                    2,
                    delta=0.04,
                )

    @unittest.skipUnless(HAS_PROBE, "ffprobe or PyAV needed to verify assembled output")
    def test_assemble_joins_frame_exact_intervals_with_audio_and_ass_in_native_yuv420p(self):
        second = self.base / "second clip.mp4"
        self.ff(
            "-f", "lavfi", "-i", "color=blue:s=160x96:r=24:d=1",
            "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
            "-color_range", "tv", "-colorspace", "bt709",
            "-color_trc", "bt709", "-color_primaries", "bt709",
            second,
        )
        sound = self.base / "master mix.wav"
        self.ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2", sound)
        ass = self.base / "captions.ass"
        ass.write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 160\nPlayResY: 96\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,16,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,2,0,0,0,1\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            r"Dialogue: 0,0:00:00.50,0:00:01.00,Default,,0,0,0,,{\p1}m 0 0 l 96 0 96 24 0 24" + "\n",
            encoding="utf8",
        )
        plan = self.base / "assemble-plan.json"
        # Excises middle frames 12..23 of self.video and appends frames 0..11 of second -> 36 frames (1.5s)
        plan.write_text(
            json.dumps({
                "clips": [
                    {"source": self.video.name, "start_frame": 0, "end_frame": 12},
                    {"source": self.video.name, "start_frame": 24, "end_frame": 36},
                    {"source": str(second), "start_frame": 0, "end_frame": 12},
                ]
            }),
            encoding="utf8",
        )
        output = self.base / "assembled.mp4"
        report = self.cli(
            "assemble", plan, output,
            "--audio", sound, "--ass", ass, "--encoder", "libx264",
        )
        self.assertEqual(report["pipeline"], "native_yuv420p_filter_complex")
        self.assertEqual(report["clips"], 3)
        self.assertEqual(report["total_frames"], 36)
        self.assertEqual(report["audio"], "aac")
        self.assertEqual(report["encoder"], "libx264")
        if av:
            with av.open(str(output)) as box:
                v_frames = list(box.decode(video=0))
                self.assertEqual(len(v_frames), 36)
                self.assertEqual(box.streams.video[0].codec_context.format.name, "yuv420p")
                self.assertEqual(len(box.streams.audio), 1)
                self.assertAlmostEqual(
                    float(box.streams.audio[0].duration * box.streams.audio[0].time_base),
                    1.5,
                    delta=0.06,
                )
                # Captioned frame at 0.75s (frame 18) should show bright vector subtitle block at bottom-center.
                self.assertGreater(v_frames[18].to_image().getpixel((80, 80))[0], 200)
                # Final clip frame (frame 30, 1.25s) should be blue from `second` and uncaptioned.
                r, g, b = v_frames[30].to_image().getpixel((80, 48))
                self.assertGreater(b, 180)
                self.assertLess(r, 40)

    def test_assemble_rejects_invalid_plan_and_dimension_mismatch(self):
        small = self.base / "small.mp4"
        self.ff(
            "-f", "lavfi", "-i", "color=red:s=128x64:r=24:d=0.5",
            "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
            small,
        )
        plan = self.base / "bad-plan.json"
        plan.write_text(
            json.dumps([
                {"source": str(self.video), "start_frame": 0, "end_frame": 6},
                {"source": str(small), "start_frame": 0, "end_frame": 6},
            ]),
            encoding="utf8",
        )
        error = self.cli("assemble", plan, self.base / "out.mp4", "--encoder", "libx264", ok=False)
        self.assertIn("do not match primary", error)
        plan.write_text(
            json.dumps([{"source": str(self.video), "start_frame": 10, "end_frame": 10}]),
            encoding="utf8",
        )
        error = self.cli("assemble", plan, self.base / "out.mp4", "--encoder", "libx264", ok=False)
        self.assertIn("start_frame < end_frame", error)

    def test_darwin_routes_include_apple_silicon_videotoolbox_hwaccel(self):
        with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
            from fast_media import ENCODERS, _split_route_input_args
            from media_acceleration import build_routes

            with patch("media_acceleration.sys.platform", "darwin"):
                auto_routes = build_routes("auto", "subtitle-export", ENCODERS, 8)
                explicit = build_routes("h264_videotoolbox", "picture", ENCODERS, 8)

            self.assertEqual(
                [r.id for r in auto_routes],
                ["libx264", "h264_videotoolbox", "h264_videotoolbox -hwaccel videotoolbox"],
            )
            self.assertEqual([r.name for r in explicit], ["h264_videotoolbox", "libx264"])
            vt_hw = auto_routes[-1]
            self.assertEqual(_split_route_input_args(vt_hw.input_args), ([], ["-hwaccel", "videotoolbox"]))
            self.assertIn("-allow_sw", vt_hw.output_args)
            self.assertIn("yuv420p", vt_hw.output_args)

    def test_intel_qsv_uses_nv12_and_includes_qsv_hwaccel_across_platforms(self):
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(os.environ, {"MINIMAX_MEDIA_CACHE": str(self.base / "profiles")}),
        ):
            from fast_media import ENCODERS, _split_route_input_args
            from media_acceleration import build_routes, calibrated_routes

            with patch("media_acceleration.sys.platform", "win32"):
                win_routes = build_routes("auto", "subtitle-export", ENCODERS, 8)
            qsv_win = [r for r in win_routes if r.name == "h264_qsv"]
            self.assertEqual(
                [r.id for r in qsv_win],
                ["h264_qsv", "h264_qsv -hwaccel qsv", "h264_qsv -hwaccel d3d11va"],
            )
            for route in qsv_win:
                self.assertEqual(route.output_args[-2:], ("-pix_fmt", "nv12"))
            self.assertEqual(
                _split_route_input_args(qsv_win[1].input_args), ([], ["-hwaccel", "qsv"])
            )

            # Verify calibration picks the fastest measured route per device (Intel, NVIDIA, Apple, CPU).
            stream = {"index": 0, "width": 1920, "height": 1080, "codec_name": "h264"}
            intel_hw = {"graphics": {"present_pci_vendors": ["8086"]}, "accelerator_env": {}}

            def intel_fastest(_ff, _src, candidates, *_, **_kw):
                timings = {"h264_qsv -hwaccel qsv": 1.1, "h264_qsv": 1.5, "libx264": 6.0}
                return [
                    {"id": r.id, "seconds": timings[r.id]}
                    if r.id in timings
                    else {"id": r.id, "status": "failed"}
                    for r in candidates
                ]

            with (
                patch("media_acceleration.sys.platform", "win32"),
                patch("media_acceleration._hardware", return_value=intel_hw),
                patch("media_acceleration._measure", side_effect=intel_fastest),
            ):
                selected, profile = calibrated_routes(
                    FFMPEG, self.video, win_routes, stream, "subtitle-export", 8, 0, 60
                )
            self.assertEqual(selected[0].id, "h264_qsv -hwaccel qsv")
            self.assertEqual(selected[-1].name, "libx264")
            self.assertEqual(profile["excluded_routes"], [])

    @unittest.skipUnless(
        av and hasattr(av.Packet, "has_sidedata"), "PyAV packet metadata is required"
    )
    def test_bframe_cfr_default_packet_index_is_byte_identical_to_sequential(self):
        bframe_cfr = self.base / "bframe_cfr.mp4"
        self.ff(
            "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=24:d=3",
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
            "-g", "24", "-bf", "3", "-pix_fmt", "yuv420p", bframe_cfr,
        )
        wanted = [0, 7, 35, 65]
        # Even without --index, frames uses in-memory packet_index() keyframe seek.
        fast_out = self.base / "fast_bframe"
        report = self.cli("frames", bframe_cfr, fast_out, *wanted, "--width", 160)
        self.assertEqual(report["route"], "packet-index")
        # Compare byte-for-byte against explicit sequential decode from frame 0.
        seq_dir = self.base / "seq_bframe"
        seq_dir.mkdir()
        expr = "+".join(f"eq(n,{n})" for n in wanted)
        self.ff(
            "-i", bframe_cfr, "-map", "0:v:0", "-vf", f"select='{expr}',scale='min(iw,160)':-1",
            "-an", "-fps_mode", "vfr", "-frames:v", str(len(wanted)),
            "-compression_level", "1", seq_dir / "%08d.png",
        )
        for actual, expected in zip(report["files"], sorted(seq_dir.glob("*.png"))):
            self.assertEqual(Path(actual).read_bytes(), expected.read_bytes())

    def test_metadata_cache_reuses_and_invalidates_on_edit(self):
        with (
            patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
            patch.dict(os.environ, {"MINIMAX_SOURCE_CACHE": str(self.base / "scache")}),
        ):
            import fast_media

            probe_calls = 0
            orig_probe = fast_media._probe_metadata

            def counting_probe(path):
                nonlocal probe_calls
                probe_calls += 1
                return orig_probe(path)

            with patch.object(fast_media, "_probe_metadata", side_effect=counting_probe):
                first = fast_media.metadata(self.video)
                second = fast_media.metadata(self.video)
                self.assertEqual(first, second)
                self.assertEqual(probe_calls, 1)
                # Append a valid MP4 free box -> signature changes, cache must invalidate.
                with self.video.open("ab") as f:
                    f.write((16).to_bytes(4, "big") + b"free" + b"\x00" * 8)
                third = fast_media.metadata(self.video)
                self.assertEqual(probe_calls, 2)
                self.assertEqual(third["streams"][0]["width"], 160)
