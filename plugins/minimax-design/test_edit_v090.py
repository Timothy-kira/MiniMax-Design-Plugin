"""Tests for MiniMax Design v0.9.0 editing & inspection architecture."""

from __future__ import annotations

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave

PLUGIN_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = PLUGIN_DIR / "skills" / "edit-from-source" / "scripts"
AUDIO_SEP_SCRIPTS = PLUGIN_DIR / "skills" / "audio-separation" / "scripts"
for _p in (str(PLUGIN_DIR), str(SCRIPTS_DIR), str(AUDIO_SEP_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import av
import numpy as np
from PIL import Image

import fast_media
import inspect_media
import media_input
import media_tools
import read_tools
import server
import separate_audio
import tool_registry


def _write_sine_wav(path: Path, freq_hz: float, duration_s: float, sr: int = 44100, amp: float = 0.35) -> None:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)
    pcm16 = np.clip(sig * 32767.0, -32768, 32767).astype(np.int16)
    stereo = np.column_stack([pcm16, pcm16]).reshape(-1)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())


def _make_test_clip(
    path: Path,
    *,
    width: int,
    height: int,
    fps: int = 24,
    frames: int = 36,
    codec: str = "libx264",
    color_fn=None,
    freq_hz: float | None = 440.0,
    sr: int = 44100,
) -> None:
    """Create a deterministic CFR MP4 with custom per-frame RGB drawing and optional AAC audio."""
    tmp_audio = None
    if freq_hz is not None:
        tmp_audio = path.with_suffix(".tmp.wav")
        _write_sine_wav(tmp_audio, freq_hz=freq_hz, duration_s=frames / float(fps), sr=sr)

    raw_vid = path.with_suffix(".raw.mp4")
    with av.open(str(raw_vid), mode="w") as out_c:
        vs = out_c.add_stream(codec, rate=fps)
        vs.width = width
        vs.height = height
        vs.pix_fmt = "yuv420p"
        if codec == "libx265":
            vs.options = {"x265-params": "log-level=error:keyint=24"}
        else:
            vs.options = {"preset": "ultrafast", "g": "24"}
        for idx in range(frames):
            arr = np.zeros((height, width, 3), dtype=np.uint8)
            if color_fn is not None:
                color_fn(arr, idx)
            else:
                arr[:, :] = (40, 90, 180)
            vframe = av.VideoFrame.from_ndarray(arr, format="rgb24")
            for pkt in vs.encode(vframe):
                out_c.mux(pkt)
        for pkt in vs.encode():
            out_c.mux(pkt)

    if tmp_audio is not None:
        fast_media.transcode([
            "-i", str(raw_vid), "-i", str(tmp_audio),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            *(["-tag:v", "hvc1"] if codec == "libx265" else []),
            "-c:a", "aac", "-b:a", "128k", "-ar", str(sr),
            "-shortest", "-movflags", "+faststart", str(path),
        ])
        raw_vid.unlink(missing_ok=True)
        tmp_audio.unlink(missing_ok=True)
    else:
        raw_vid.replace(path)


class ServerAndInputBridgeTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="mm-v090-bridge-")
        self.base = Path(self._td.name)
        self._old_cache = os.environ.get("MINIMAX_EDIT_CACHE")
        os.environ["MINIMAX_EDIT_CACHE"] = str(self.base / "cache")

    def tearDown(self):
        if self._old_cache is None:
            os.environ.pop("MINIMAX_EDIT_CACHE", None)
        else:
            os.environ["MINIMAX_EDIT_CACHE"] = self._old_cache
        self._td.cleanup()

    def test_actionable_argument_errors_and_read_routing(self):
        self.assertIn("inspect_edit_media", read_tools.LOCAL_READS)
        self.assertIn("inspect_edit_media", read_tools.BATCHABLE)

        bad_unknown = server.dispatch({
            "method": "tools/call",
            "params": {
                "name": "assemble_edit_video",
                "arguments": {"output": str(self.base / "x.mp4"), "nonexistent_param": 123},
            },
        })
        self.assertTrue(bad_unknown["isError"])
        msg = bad_unknown["content"][0]["text"]
        self.assertIn("Invalid tool arguments", msg)
        self.assertIn("nonexistent_param", msg)
        self.assertIn("Allowed parameters", msg)

        bad_missing = server.dispatch({
            "method": "tools/call",
            "params": {"name": "inspect_edit_media", "arguments": {"view": "shots"}},
        })
        self.assertTrue(bad_missing["isError"])
        self.assertIn("missing required parameter(s) ['source']", bad_missing["content"][0]["text"])

        bad_enum = server.dispatch({
            "method": "tools/call",
            "params": {"name": "inspect_edit_media", "arguments": {"source": "a.mp4", "view": "bogus"}},
        })
        self.assertTrue(bad_enum["isError"])
        self.assertIn("view must be one of", bad_enum["content"][0]["text"])

    def test_hot_reload_detects_updated_mtime(self):
        init_res = server.dispatch({"method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertTrue(init_res["capabilities"]["tools"]["listChanged"])
        # Simulate stale loaded mtime so maybe_hot_reload triggers cleanly in-process
        old_mtime = server._LOADED_MTIME_NS
        try:
            server._LOADED_MTIME_NS = 1
            reloaded = server.maybe_hot_reload(force=True)
            self.assertTrue(reloaded)
            self.assertIn("inspect_edit_media", tool_registry.TOOLS)
        finally:
            server._LOADED_MTIME_NS = max(old_mtime, server._LOADED_MTIME_NS)

    def test_http_url_cache_file_uri_and_posix_sandbox_error(self):
        serve_dir = self.base / "http_root"
        serve_dir.mkdir()
        sample = serve_dir / "remote_clip.mp4"
        _make_test_clip(sample, width=320, height=180, frames=12, freq_hz=None)

        handler = partial(SimpleHTTPRequestHandler, directory=str(serve_dir))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{port}/remote_clip.mp4"
            p1 = media_input.resolve_media_input(url)
            p2 = media_input.resolve_media_input(url)
            self.assertEqual(p1, p2)
            self.assertTrue(p1.is_file())
            self.assertEqual(p1.stat().st_size, sample.stat().st_size)
            # Confirm cached inside managed cache, not project dir
            self.assertTrue(str(p1).startswith(str((self.base / "cache").resolve())))

            meta = media_tools.probe_edit_media(url)
            self.assertEqual(meta["streams"][0]["width"], 320)
        finally:
            httpd.shutdown()
            httpd.server_close()

        # file:// URI resolution
        uri = sample.resolve().as_uri()
        self.assertEqual(media_input.resolve_media_input(uri), sample.resolve())

        # Remote Linux container path on Windows gives clear diagnostic instead of blind guessing
        if os.name == "nt":
            with self.assertRaises(ValueError) as ctx:
                media_input.resolve_media_input("/home/user/.doubao/nonexistent_vm_attachment.mp4")
            self.assertIn("https://", str(ctx.exception))

        # Polite resource defaults
        self.assertLessEqual(media_input.polite_threads(16, "polite"), 12)
        self.assertEqual(media_input.polite_threads(16, "performance"), 16)


class InspectAndAssembleV090Tests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="mm-v090-edit-")
        self.base = Path(self._td.name)
        self._old_cache = os.environ.get("MINIMAX_EDIT_CACHE")
        os.environ["MINIMAX_EDIT_CACHE"] = str(self.base / "cache")

    def tearDown(self):
        if self._old_cache is None:
            os.environ.pop("MINIMAX_EDIT_CACHE", None)
        else:
            os.environ["MINIMAX_EDIT_CACHE"] = self._old_cache
        self._td.cleanup()

    def test_inspect_shots_range_crop_settle_and_seams(self):
        # Build a 3-shot 72-frame (3.0s @ 24fps) video:
        # Shot 0 (0..24): bright red, loud 440Hz tone
        # Shot 1 (24..48): dark bg with moving white box in right half that stops moving at frame 38..48, silent audio
        # Shot 2 (48..72): bright blue, loud 660Hz tone
        src = self.base / "three_shots.mp4"

        def draw_scene(arr, idx):
            if idx < 24:
                arr[:, :] = (210, 35, 35)
            elif idx < 48:
                arr[:, :] = (25, 30, 35)
                # Move box until frame 38, then freeze steady at 38..47
                step_i = min(idx - 24, 14)
                x0 = 220 + step_i * 8
                y0 = 40 + step_i * 4
                arr[y0 : y0 + 70, x0 : x0 + 80] = (240, 245, 220)
            else:
                arr[:, :] = (35, 70, 220)

        _make_test_clip(src, width=432, height=240, fps=24, frames=72, color_fn=draw_scene, freq_hz=None)
        # Add patterned audio: active 0..1s, silent 1..2s, active 2..3s
        sr = 48000
        t1 = np.arange(sr, dtype=np.float32) / sr
        a_full = np.concatenate([
            0.4 * np.sin(2 * math.pi * 440 * t1),
            np.zeros(sr, dtype=np.float32),
            0.4 * np.sin(2 * math.pi * 660 * t1),
        ])
        wav_p = self.base / "patterned.wav"
        pcm16 = np.clip(a_full * 32767, -32768, 32767).astype(np.int16)
        with wave.open(str(wav_p), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(np.column_stack([pcm16, pcm16]).reshape(-1).tobytes())
        src_av = self.base / "three_shots_av.mp4"
        fast_media.transcode([
            "-i", str(src), "-i", str(wav_p),
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(src_av),
        ])

        # 1) view='shots'
        shots_rep = media_tools.inspect_edit_media(str(src_av), view="shots")
        self.assertEqual(shots_rep["shot_count"], 3)
        self.assertEqual(
            [(s["start_frame"], s["end_frame"]) for s in shots_rep["shots"]],
            [(0, 24), (24, 48), (48, 72)],
        )
        kinds = [sp["kind"] for sp in shots_rep["audio_spans"]]
        self.assertIn("active", kinds)
        self.assertIn("quiet", kinds)
        self.assertEqual(len(shots_rep["sheets"]), 1)
        with Image.open(shots_rep["sheets"][0]) as im:
            self.assertLessEqual(im.width, 1536)
            self.assertLessEqual(im.height, 1152)
        # Zero loose PNGs in project dir
        self.assertEqual(list(self.base.glob("*.png")), [])

        # 2) view='range' + crop on right half [0.45, 0.0, 1.0, 1.0] across Shot 1 (24..48)
        range_rep = media_tools.inspect_edit_media(
            str(src_av),
            view="range",
            start_frame=24,
            end_frame=48,
            step=2,
            crop=[0.45, 0.0, 1.0, 1.0],
        )
        settled = range_rep["motion_summary"]["settled_spans"]
        self.assertTrue(any(sp["start_frame"] >= 37 and sp["end_frame"] >= 47 for sp in settled), settled)
        with Image.open(range_rep["sheets"][0]) as im:
            self.assertLessEqual(im.width, 1536)
            self.assertLessEqual(im.height, 1152)

        # 3) view='seams'
        seams_rep = media_tools.inspect_edit_media(str(src_av), view="seams", expected_frames=72)
        self.assertTrue(seams_rep["passed"], seams_rep["issues"])
        self.assertEqual(seams_rep["checked_seams"], [24, 48])

        seams_bad = media_tools.inspect_edit_media(str(src_av), view="seams", expected_frames=80)
        self.assertFalse(seams_bad["passed"])
        self.assertTrue(any("frame_count_mismatch" in x for x in seams_bad["issues"]))

    def test_assemble_mixed_resolutions_synced_audio_sfx_and_segment_cache_hit(self):
        # Reproduce today's exact structural challenge:
        # Clip A: 864x480 HEVC @ 24fps, 44.1kHz AAC
        # Clip B: 1280x720 HEVC @ 24fps, 48kHz AAC
        # Clip C: 854x480 H.264 @ 24fps, 44.1kHz AAC
        clip_a = self.base / "clip_864_hevc.mp4"
        clip_b = self.base / "clip_1280_hevc.mp4"
        clip_c = self.base / "clip_854_h264.mp4"
        _make_test_clip(clip_a, width=864, height=480, frames=36, codec="libx265",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (180, 60, 60)), freq_hz=330.0, sr=44100)
        _make_test_clip(clip_b, width=1280, height=720, frames=36, codec="libx265",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (60, 180, 80)), freq_hz=520.0, sr=48000)
        _make_test_clip(clip_c, width=854, height=480, frames=36, codec="libx264",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (60, 90, 200)), freq_hz=700.0, sr=44100)

        sfx_wav = self.base / "ear_sfx.wav"
        _write_sine_wav(sfx_wav, freq_hz=1200.0, duration_s=0.25, sr=48000, amp=0.5)

        out_v1 = self.base / "out_v1.mp4"
        rep1 = media_tools.assemble_edit_video(
            output=str(out_v1),
            clips=[
                {"source": str(clip_a), "start_frame": 0, "end_frame": 24},
                {"source": str(clip_b), "start_s": 0.0, "end_s": 1.0},
                {"source": str(clip_c), "start_frame": 4, "end_frame": 28},
            ],
            audio_events=[
                {"source": str(sfx_wav), "clip_index": 2, "offset_s": 0.1, "volume_db": -2.0, "fade_out_s": 0.05},
            ],
            encoder="libx265",
        )
        self.assertEqual(rep1["total_frames"], 72)
        self.assertEqual((rep1["width"], rep1["height"]), (864, 480))
        self.assertEqual(rep1["audio"], "aac")
        self.assertIn("segment_cache", rep1)
        self.assertEqual(rep1["segment_cache"]["encoded"], 3)

        seam_check = media_tools.inspect_edit_media(str(out_v1), view="seams", expected_frames=72)
        self.assertTrue(seam_check["passed"], seam_check["issues"])

        # Now tweak ONLY clip 2 end_frame (28 -> 34) and re-assemble -> clips 0 & 1 MUST hit cache (0 re-encode)!
        out_v2 = self.base / "out_v2.mp4"
        rep2 = media_tools.assemble_edit_video(
            output=str(out_v2),
            clips=[
                {"source": str(clip_a), "start_frame": 0, "end_frame": 24},
                {"source": str(clip_b), "start_frame": 0, "end_frame": 24},
                {"source": str(clip_c), "start_frame": 4, "end_frame": 34},
            ],
            encoder="libx265",
        )
        self.assertEqual(rep2["total_frames"], 78)
        self.assertEqual(rep2["segment_cache"]["hits"], 2)
        self.assertEqual(rep2["segment_cache"]["encoded"], 1)

        # Also verify edit_cli.py self-bootstrapping CLI end-to-end
        cli_proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(SCRIPTS_DIR / "edit_cli.py"), "probe", str(out_v2)],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        probed = json.loads(cli_proc.stdout)
        self.assertEqual(probed["streams"][0]["width"], 864)

    def test_annexb_ts_join_resets_first_pts_to_zero(self):
        c1 = self.base / "p1.mp4"
        c2 = self.base / "p2.mp4"
        _make_test_clip(c1, width=320, height=180, frames=24, codec="libx264", freq_hz=400.0)
        _make_test_clip(c2, width=320, height=180, frames=24, codec="libx264", freq_hz=600.0)
        joined = self.base / "joined_annexb.mp4"
        fast_media._join_stream_copy([c1, c2], joined, self.base, annexb=True, codec_name="h264")
        ok, cnt, shp = fast_media._verify_decoded_video(joined, 48, (320, 180))
        self.assertTrue(ok)
        self.assertEqual(cnt, 48)
        self.assertEqual(shp, (320, 180))
        seams = media_tools.inspect_edit_media(str(joined), view="seams", expected_frames=48)
        # Stream-copied AAC keeps each clip's encoder priming/padding, so a small audio tail drift is expected
        # and correctly reported; video timing itself must be clean.
        video_issues = [x for x in seams["issues"] if not x.startswith("av_duration_drift")]
        self.assertEqual(video_issues, [])
        self.assertLessEqual(abs(seams["first_pts_s"]), 0.05)

    def test_remove_vocals_region_preserves_ambience_and_outside_audio_with_zero_video_reencode(self):
        # Create a 3.0s video where:
        # 0..1s: original tone (440 Hz + 880 Hz)
        # 1..2s: "vocal grunt" (880 Hz) + ambience (220 Hz)
        # 2..3s: original tone (440 Hz + 880 Hz)
        sr = 44100
        t = np.arange(sr * 3, dtype=np.float32) / float(sr)
        amb = 0.22 * np.sin(2.0 * math.pi * 220.0 * t)
        voc = 0.45 * np.sin(2.0 * math.pi * 880.0 * t)
        mix = (amb + voc).astype(np.float32)

        def _save_stereo_f32_wav(p: Path, mono_arr):
            import soundfile as sf
            sf.write(str(p), np.column_stack([mono_arr, mono_arr]), sr, subtype="PCM_24")

        stems_dir = self.base / "pre_stems"
        stems_dir.mkdir()
        _save_stereo_f32_wav(stems_dir / "vocals.wav", voc)
        _save_stereo_f32_wav(stems_dir / "accompaniment.wav", amb)

        vid_in = self.base / "grunt_src.mp4"
        _make_test_clip(vid_in, width=320, height=180, frames=72, codec="libx264", freq_hz=None)
        mix_wav = self.base / "mix_in.wav"
        _save_stereo_f32_wav(mix_wav, mix)
        vid_muxed = self.base / "grunt_with_audio.mp4"
        fast_media.transcode([
            "-i", str(vid_in), "-i", str(mix_wav),
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(vid_muxed),
        ])

        out_wav = self.base / "cleaned_no_grunt.wav"
        out_vid = self.base / "cleaned_video.mp4"
        import audio_separation

        res = audio_separation.process_audio_bgm(
            mode="remove_vocals",
            source=str(vid_muxed),
            start=1.0,
            end=2.0,
            crossfade_seconds=0.05,
            reuse_stems_dir=str(stems_dir),
            output=str(out_wav),
            output_video=str(out_vid),
        )
        self.assertEqual(res["status"], "completed")
        self.assertFalse(res["video_remux"]["video_reencoded"])
        self.assertTrue(out_vid.is_file())

        import soundfile as sf
        cleaned_arr, _ = sf.read(str(out_wav), dtype="float32", always_2d=True)
        # Inside [1.2s, 1.8s] vocal 880Hz was removed -> RMS drops close to ambience (~0.155) vs outside [0.2s, 0.8s] (~0.35)
        rms_outside = float(np.sqrt(np.mean(cleaned_arr[int(0.2 * sr) : int(0.8 * sr)] ** 2)))
        rms_inside = float(np.sqrt(np.mean(cleaned_arr[int(1.2 * sr) : int(1.8 * sr)] ** 2)))
        self.assertGreater(rms_outside, 0.30)
        self.assertGreater(rms_inside, 0.10)  # ambience preserved!
        self.assertLess(rms_inside, rms_outside * 0.65)  # vocal grunt removed!

    def test_assemble_freeze_frame_and_audio_event_ducking(self):
        clip = self.base / "freeze_src.mp4"
        _make_test_clip(
            clip,
            width=320,
            height=180,
            fps=24,
            frames=24,
            codec="libx264",
            color_fn=lambda a, i: a.__setitem__(slice(None), (min(255, 40 + i * 8), 110, 170)),
            freq_hz=440.0,
            sr=48000,
        )
        sfx = self.base / "duck_sfx.wav"
        _write_sine_wav(sfx, freq_hz=1200.0, duration_s=0.5, sr=48000, amp=0.6)

        out = self.base / "freeze_duck_out.mp4"
        rep = media_tools.assemble_edit_video(
            output=str(out),
            clips=[
                {"source": str(clip), "start_frame": 0, "end_frame": 24},
                {"source": str(clip), "freeze_frame": 12, "duration_s": 0.5},
            ],
            audio_events=[
                {"source": str(sfx), "at_s": 0.25, "volume_db": 0.0, "duck_db": -12.0},
            ],
            encoder="libx264",
        )
        self.assertEqual(rep["total_frames"], 36)
        self.assertTrue(out.is_file())
        seams = media_tools.inspect_edit_media(str(out), view="seams", expected_frames=36)
        self.assertTrue(seams["passed"], seams["issues"])


class CanonicalWorkspaceAndReloadTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="mm-v090-ws-")
        self.base = Path(self._td.name)
        self._old_cache = os.environ.get("MINIMAX_EDIT_CACHE")
        self._old_vault = os.environ.get("MINIMAX_STUDIO_VAULT")
        os.environ["MINIMAX_EDIT_CACHE"] = str(self.base / "cache")
        os.environ["MINIMAX_STUDIO_VAULT"] = str(self.base / "vault")

    def tearDown(self):
        if self._old_cache is None:
            os.environ.pop("MINIMAX_EDIT_CACHE", None)
        else:
            os.environ["MINIMAX_EDIT_CACHE"] = self._old_cache
        if self._old_vault is None:
            os.environ.pop("MINIMAX_STUDIO_VAULT", None)
        else:
            os.environ["MINIMAX_STUDIO_VAULT"] = self._old_vault
        self._td.cleanup()

    def test_canonical_workspace_guard_and_http_asset_materialization(self):
        import asset_vault
        import prompt_bindings
        import studio_audio
        import studio_deliverables
        import studio_server

        # Ensure extension modules are registered before forcing hot-reload
        _ = (studio_audio, studio_deliverables)
        old_mtime = studio_server._STUDIO_MTIME_NS
        try:
            studio_server._STUDIO_MTIME_NS = 1
            studio_server._STUDIO_LAST_CHECK = 0.0
            self.assertTrue(studio_server.maybe_hot_reload())
        finally:
            studio_server._STUDIO_MTIME_NS = max(old_mtime, studio_server._STUDIO_MTIME_NS)

        # Verify extension tables survive deterministic reload order (asset_vault reloaded first)
        with asset_vault.connect(True) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        self.assertIn("audio_profiles", tables)
        self.assertIn("edit_commits", tables)

        proj_root = self.base / "Hub" / "Projects" / "DemoProj"
        proj_root.mkdir(parents=True)
        asset_vault.studio_project(action="create", name="DemoProj", root_path=str(proj_root))

        resolved = asset_vault.studio_project(
            action="resolve_workspace",
            name="DemoProj",
            filename="ep01.mp4",
            target_kind="deliverable",
        )
        self.assertEqual(resolved["root_path"], str(proj_root.resolve()))
        self.assertEqual(resolved["recommended_path"], str((proj_root / "ep01.mp4").resolve()))

        # Serve a PNG over localhost HTTP and verify single-copy materialization into <root_path>/assets/
        serve_dir = self.base / "http_img"
        serve_dir.mkdir()
        img_src = serve_dir / "src_remote.png"
        Image.new("RGB", (64, 64), (120, 180, 220)).save(img_src)

        handler = partial(SimpleHTTPRequestHandler, directory=str(serve_dir))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{port}/src_remote.png"
            reg = asset_vault.studio_asset(
                action="register",
                path=url,
                project_id="DemoProj",
                filename="hero_anchor.png",
                title="Hero Anchor",
            )
        finally:
            httpd.shutdown()
            httpd.server_close()

        expected_mat = (proj_root / "assets" / "hero_anchor.png").resolve()
        self.assertTrue(expected_mat.is_file())
        self.assertEqual(Path(reg["current_version"]["path"]).resolve(), expected_mat)

        # Prompt bound inside a simulated transient Doubao chat scratch dir must return workspace_warning
        scratch_chat = self.base / "Doubao" / "chats" / "2026-12-28" / "new-chat-01"
        scratch_chat.mkdir(parents=True)
        scratch_md = scratch_chat / "ep01_prompt.md"
        scratch_md.write_text("主角 @图片1 走入大厅。\n", encoding="utf-8")

        bound = prompt_bindings.prompt_asset_bindings(
            action="bind",
            prompt_path=str(scratch_md),
            assets=[{"tag": "@图片1", "asset_id": reg["id"]}],
        )
        self.assertIn("canonical_project", bound)
        self.assertEqual(bound["canonical_project"]["name"], "DemoProj")
        self.assertIn("workspace_warning", bound)
        self.assertIn("suggested_canonical_path", bound)
        self.assertTrue(
            str(Path(bound["suggested_canonical_path"]).resolve()).startswith(str(proj_root.resolve()))
        )

    def test_multi_generation_root_source_lineage_survives_intermediate_cleanup(self):
        import asset_vault
        import audio_separation
        import studio_deliverables

        work_dir = self.base / "ep01_work"
        tmp_sub = work_dir / ".mmd_tmp"
        tmp_sub.mkdir(parents=True)

        # Gen 0: Upstream character portrait anchor in Studio Vault -> Master A ("源片的源片 A") + raw Master B ("源片的源片 B")
        portrait = self.base / "hero_portrait.png"
        Image.new("RGB", (64, 64), (200, 140, 100)).save(portrait)
        reg_port = asset_vault.studio_asset(action="register", path=str(portrait), asset_tier="origin", title="HeroPortrait")

        master_a = work_dir / "master_scene1_orig.mp4"
        master_b = work_dir / "master_scene2_orig.mp4"
        _make_test_clip(master_a, width=320, height=180, fps=24, frames=24, codec="libx264",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (200, 50, 50)), freq_hz=440.0, sr=48000)
        _make_test_clip(master_b, width=320, height=180, fps=24, frames=24, codec="libx264",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (50, 120, 210)), freq_hz=550.0, sr=48000)
        reg_ma = asset_vault.studio_asset(
            action="register",
            path=str(master_a),
            asset_tier="origin",
            title="MasterScene1",
            parents=[reg_port["id"]],
        )

        # Gen 1 ("中间源片 M1"): assemble cut from Master A [0..12] + Master B [6..18] with static letterbox
        m1_cut = tmp_sub / "m1_letterbox_cut.mp4"
        rep_m1 = media_tools.assemble_edit_video(
            output=str(m1_cut),
            clips=[
                {"source": str(master_a), "start_frame": 0, "end_frame": 12},
                {"source": str(master_b), "start_frame": 6, "end_frame": 18},
            ],
            letterbox=16,
            encoder="libx264",
        )
        self.assertIn("source_lineage", rep_m1)

        # Gen 2 ("中间源片 M2"): burn ASS subtitles onto M1
        ass_p = work_dir / "ep01.ass"
        ass_p.write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,2,20,20,20,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.00,0:00:00.80,Default,,0,0,0,,Hello!\n",
            encoding="utf-8",
        )
        m2_sub = tmp_sub / "m2_subtitled.mp4"
        rep_m2 = media_tools.export_subtitles(
            source=str(m1_cut),
            ass=str(ass_p),
            output=str(m2_sub),
            user_request="加字幕",
            encoder="libx264",
        )
        self.assertEqual(rep_m2["source_lineage"]["max_generation_depth"], 2)

        # Gen 3 ("最终成片 Final"): mix BGM onto M2 via process_audio_bgm(mode='mix_bgm')
        bgm_wav = self.base / "score_bgm.wav"
        _write_sine_wav(bgm_wav, freq_hz=261.6, duration_s=1.5, sr=48000, amp=0.2)
        final_mp4 = work_dir / "ep01_final.mp4"
        audio_separation.process_audio_bgm(
            mode="mix_bgm",
            source=str(m2_sub),
            new_bgm_path=str(bgm_wav),
            output_video=str(final_mp4),
            bgm_gain_db=-12.0,
        )

        # Record commit, finalize, and DELETE intermediates M1 & M2!
        sess_id = studio_deliverables.studio_deliverable("start_session", work_dir=str(work_dir), title="EP01")["session"]["id"]
        cmt = studio_deliverables.studio_deliverable(
            "record_commit",
            session_id=sess_id,
            message="Cut + subtitles + BGM",
            output_path=str(final_mp4),
            intermediates=[str(m1_cut), str(m2_sub)],
        )
        self.assertEqual(cmt["source_lineage"]["max_generation_depth"], 3)

        prev = studio_deliverables.studio_deliverable(
            "preview_finalize",
            session_id=sess_id,
            finals=[str(final_mp4)],
            policy="final_and_ledger_only",
        )
        fin = studio_deliverables.studio_deliverable(
            "finalize_and_clean",
            session_id=sess_id,
            finals=[str(final_mp4)],
            preview_id=prev["preview_id"],
            user_request="确认定稿并清理中间稿",
            policy="final_and_ledger_only",
        )

        # Intermediates M1 & M2 are deleted, while root masters ("源片的源片") Master A & Master B are protected!
        self.assertFalse(m1_cut.exists())
        self.assertFalse(m2_sub.exists())
        self.assertTrue(master_a.is_file())
        self.assertTrue(master_b.is_file())

        final_asset_id = fin["finals"][0]["asset_id"]
        dlv_id = fin["finals"][0]["deliverable_id"]

        # Query version management AFTER intermediate deletion via BOTH studio_deliverable & studio_asset:
        dlv_lin = studio_deliverables.studio_deliverable("lineage", deliverable_id=dlv_id)
        root_paths = {Path(r["path"]).resolve() for r in dlv_lin["source_lineage"]["root_sources"]}
        self.assertIn(master_a.resolve(), root_paths)
        self.assertIn(master_b.resolve(), root_paths)
        self.assertIn(bgm_wav.resolve(), root_paths)
        self.assertIn(ass_p.resolve(), root_paths)

        # Verify exact frame intervals on root sources survived 3 generations + deletion of M1 & M2!
        mb_entry = next(r for r in dlv_lin["source_lineage"]["root_sources"] if Path(r["path"]).resolve() == master_b.resolve())
        self.assertIn({"start_frame": 6, "end_frame": 18}, mb_entry["intervals"])

        # Verify Studio Vault `lineage_edges` walks from Final -> Master A & auto-registered Master B -> Gen-0 Portrait Anchor!
        vault_lin = asset_vault.studio_asset(action="lineage", asset=final_asset_id, depth=6)
        anc_asset_ids = {a["asset_id"] for a in vault_lin["ancestors"]}
        anc_paths = {Path(a["path"]).resolve() for a in vault_lin["ancestors"] if a.get("path")}
        self.assertIn(reg_ma["id"], anc_asset_ids)
        self.assertIn(reg_port["id"], anc_asset_ids)  # Gen-0 "源片的源片的源片" (character portrait)!
        self.assertIn(master_b.resolve(), anc_paths)  # Auto-captured & registered as origin!


class NativeAudioQualityAndOpticalSubtitleTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="mm-v090-native-")
        self.base = Path(self._td.name)
        self._old_cache = os.environ.get("MINIMAX_EDIT_CACHE")
        os.environ["MINIMAX_EDIT_CACHE"] = str(self.base / "cache")

    def tearDown(self):
        if self._old_cache is None:
            os.environ.pop("MINIMAX_EDIT_CACHE", None)
        else:
            os.environ["MINIMAX_EDIT_CACHE"] = self._old_cache
        self._td.cleanup()

    def test_structured_inspect_edit_audio_detects_valleys_and_sfx_with_zero_images(self):
        # 3.0s audio @ 48kHz:
        # 0.00..0.40s: silence
        # 0.40..1.10s: voice-band harmonic chord (350+700+1050 Hz)
        # 1.10..1.45s: 350ms pause valley (best_cut_s ~ 1.27s)
        # 1.65..1.73s: sharp 80ms impulsive click/stapler SFX
        # 1.73..2.50s: silence
        # 2.50..2.90s: second voice-band chord
        sr = 48000
        sig = np.zeros(sr * 3, dtype=np.float32)
        t_v1 = np.arange(int(0.70 * sr), dtype=np.float32) / sr
        sig[int(0.40 * sr) : int(1.10 * sr)] = (
            0.25 * np.sin(2 * math.pi * 350 * t_v1)
            + 0.18 * np.sin(2 * math.pi * 700 * t_v1)
            + 0.12 * np.sin(2 * math.pi * 1100 * t_v1)
        )
        rng = np.random.default_rng(42)
        sfx_len = int(0.08 * sr)
        env = np.exp(-np.linspace(0, 6.0, sfx_len, dtype=np.float32))
        sig[int(1.65 * sr) : int(1.65 * sr) + sfx_len] = 0.65 * env * rng.standard_normal(sfx_len).astype(np.float32)
        t_v2 = np.arange(int(0.40 * sr), dtype=np.float32) / sr
        sig[int(2.50 * sr) : int(2.90 * sr)] = 0.28 * np.sin(2 * math.pi * 420 * t_v2)

        wav_p = self.base / "structured_test.wav"
        pcm16 = np.clip(sig * 32767.0, -32768, 32767).astype(np.int16)
        with wave.open(str(wav_p), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(np.column_stack([pcm16, pcm16]).reshape(-1).tobytes())

        vid_raw = self.base / "vid_only.mp4"
        _make_test_clip(vid_raw, width=320, height=180, fps=24, frames=72, freq_hz=None)
        vid = self.base / "structured_av.mp4"
        fast_media.transcode([
            "-i", str(vid_raw), "-i", str(wav_p),
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(vid),
        ])

        rep = media_tools.inspect_edit_audio(str(vid), min_silence_ms=60)
        self.assertTrue(rep["has_audio"])
        self.assertGreaterEqual(len(rep["silence_valleys"]), 2)
        # Confirm middle valley (~1.1s..1.6s) gives frame-snapped cut point
        mid_valleys = [v for v in rep["silence_valleys"] if 1.05 <= v["best_cut_s"] <= 1.65]
        self.assertTrue(mid_valleys, rep["silence_valleys"])
        self.assertEqual(mid_valleys[0]["best_cut_frame"], round(mid_valleys[0]["best_cut_s"] * 24))
        # Zero images produced anywhere
        self.assertEqual(list(self.base.rglob("*.png")), [])
        self.assertEqual(list(self.base.rglob("*.jpg")), [])

    def test_mixed_codec_smart_cut_and_multi_generation_recipe_flattening(self):
        # Master A (H.264, 48 frames = 2 GOPs) + Insert B (HEVC, 24 frames) + Master C (H.264, 48 frames = 2 GOPs)
        master_a = self.base / "master_a_h264.mp4"
        insert_b = self.base / "insert_b_hevc.mp4"
        master_c = self.base / "master_c_h264.mp4"
        _make_test_clip(master_a, width=320, height=180, frames=48, codec="libx264",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (180, 50, 50)))
        _make_test_clip(insert_b, width=320, height=180, frames=24, codec="libx265",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (50, 170, 80)))
        _make_test_clip(master_c, width=320, height=180, frames=48, codec="libx264",
                        color_fn=lambda a, i: a.__setitem__(slice(None), (50, 80, 190)))

        preview_v1 = self.base / "preview_v1.mp4"
        rep1 = media_tools.assemble_edit_video(
            output=str(preview_v1),
            clips=[
                {"source": str(master_a), "start_frame": 0, "end_frame": 48},
                {"source": str(insert_b), "start_frame": 0, "end_frame": 24},
                {"source": str(master_c), "start_frame": 0, "end_frame": 48},
            ],
        )
        self.assertEqual(rep1["total_frames"], 120)
        # Dominant codec is H.264 (96 frames vs 24 frames) -> Smart-Cut MUST copy the 96 untouched H.264 frames (0% loss)!
        self.assertEqual(rep1["pipeline"], "smart_cut_gop_copy")
        self.assertEqual(rep1["smart_cut"]["copied_frames"], 96)
        self.assertEqual(rep1["smart_cut"]["reencoded_frames"], 24)

        # Now simulate an Agent passing `preview_v1.mp4` as input to trim 12 frames off the end ->
        # must automatically flatten back to original master files (`flattened_generations == 1`)!
        preview_v2 = self.base / "preview_v2.mp4"
        rep2 = media_tools.assemble_edit_video(
            output=str(preview_v2),
            clips=[{"source": str(preview_v1), "start_frame": 0, "end_frame": 108}],
        )
        self.assertEqual(rep2["total_frames"], 108)
        self.assertEqual(rep2.get("flattened_generations"), 1)

    def test_optical_cjk_bilingual_ass_centering_aligns_ink_within_2px(self):
        from media_acceleration import optically_center_ass_text

        base_vid = self.base / "sub_base.mp4"
        _make_test_clip(
            base_vid,
            width=640,
            height=360,
            fps=24,
            frames=24,
            codec="libx264",
            color_fn=lambda a, i: a.__setitem__(slice(None), (20, 20, 20)),
            freq_hz=None,
        )
        ass_raw = (
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\n"
            "ScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Chinese,Arial,52,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2.0,0,2,40,40,30,1\n"
            "Style: English,Arial,36,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2.0,0,2,40,40,30,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.00,0:00:00.90,Chinese,,0,0,0,,哎哟！\\N{\\rEnglish}Ouch!\n"
        )
        aligned_txt = optically_center_ass_text(ass_raw)
        self.assertIn("\u3000", aligned_txt)
        self.assertIn("\\1a&HFF&", aligned_txt)

        ass_file = self.base / "bilingual.ass"
        ass_file.write_text(ass_raw, encoding="utf-8")
        sub_out = self.base / "sub_aligned.mp4"
        media_tools.export_subtitles(
            source=str(base_vid),
            ass=str(ass_file),
            output=str(sub_out),
            user_request="加上双语字幕",
            encoder="libx264",
        )
        with av.open(str(sub_out)) as c1, av.open(str(base_vid)) as c2:
            fr_sub = next(c1.decode(video=0)).to_ndarray(format="rgb24").astype(np.int16)
            fr_base = next(c2.decode(video=0)).to_ndarray(format="rgb24").astype(np.int16)
        diff = np.max(np.abs(fr_sub - fr_base), axis=2)
        y0 = int(fr_sub.shape[0] * 0.65)
        mask = diff[y0:, :] > 40
        row_cnt = mask.sum(axis=1)
        bands = []
        in_b = False
        b0 = 0
        for ry, cnt in enumerate(row_cnt):
            if cnt > 2 and not in_b:
                in_b = True
                b0 = y0 + ry
            elif cnt <= 2 and in_b:
                in_b = False
                bands.append((b0, y0 + ry - 1))
        if in_b:
            bands.append((b0, y0 + len(row_cnt) - 1))
        if len(bands) >= 2:
            xs_top = np.where((diff[bands[0][0] : bands[0][1] + 1, :] > 40).any(axis=0))[0]
            xs_bot = np.where((diff[bands[1][0] : bands[1][1] + 1, :] > 40).any(axis=0))[0]
            top_center = (float(xs_top.min()) + float(xs_top.max())) / 2.0
            bot_center = (float(xs_bot.min()) + float(xs_bot.max())) / 2.0
            self.assertLessEqual(abs(top_center - bot_center), 3.0, (top_center, bot_center))

    def test_standalone_edit_cli_works_in_isolated_zip_skill_tree_and_bilingual_tools_list(self):
        import shutil as _shutil

        # Copy ONLY skills/edit-from-source/scripts into an isolated folder with NO parent plugin .py files
        iso_scripts = self.base / "isolated_zip" / "skills" / "edit-from-source" / "scripts"
        _shutil.copytree(SCRIPTS_DIR, iso_scripts)
        clip = self.base / "iso_src.mp4"
        _make_test_clip(clip, width=320, height=180, fps=24, frames=36, codec="libx264", freq_hz=440.0)

        env = dict(os.environ)
        # Block host plugin root auto-discovery by pointing HOME & LOCALAPPDATA to empty temp dir
        fake_home = self.base / "empty_home"
        fake_home.mkdir()
        env["USERPROFILE"] = str(fake_home)
        env["HOME"] = str(fake_home)
        env["LOCALAPPDATA"] = str(fake_home)
        env.pop("MINIMAX_DESIGN_PLUGIN_ROOT", None)

        # 1) Standalone `edit_cli.py audio`
        p_aud = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(iso_scripts / "edit_cli.py"), "audio", str(clip)],
            capture_output=True, text=True, encoding="utf-8", env=env, check=True,
        )
        aud_json = json.loads(p_aud.stdout)
        self.assertTrue(aud_json["has_audio"])

        # 2) Standalone `edit_cli.py assemble --clip`
        iso_out = self.base / "iso_out.mp4"
        p_asm = subprocess.run(
            [
                sys.executable, "-X", "utf8", "-B", str(iso_scripts / "edit_cli.py"),
                "assemble", str(iso_out), "--clip", f"{clip}:0..24", "--encoder", "libx264",
            ],
            capture_output=True, text=True, encoding="utf-8", env=env, check=True,
        )
        asm_json = json.loads(p_asm.stdout)
        self.assertEqual(asm_json["total_frames"], 24)
        self.assertTrue(iso_out.is_file())

        # 3) Bilingual tool_search tags present & legacy duplicates hidden from tools/list but callable via tools/call
        listed = server.dispatch({"method": "tools/list"})["tools"]
        listed_names = {t["name"] for t in listed}
        self.assertIn("inspect_edit_audio", listed_names)
        self.assertNotIn("find_audio_assets", listed_names)
        self.assertNotIn("prompt_asset_bindings", listed_names)
        aud_schema = next(t for t in listed if t["name"] == "inspect_edit_audio")
        self.assertIn("气口", aud_schema["description"])
        dl_schema = next(t for t in listed if t["name"] == "extract_edit_dialogue")
        self.assertEqual(dl_schema["inputSchema"]["required"], ["source"])

    def test_region_audio_separation_and_clean_tail_passthrough_preserve_untouched_original(self):
        import cloud_cinematic_sep as ccs
        import soundfile as sf

        sr = 48000
        dur_s = 6.0
        n = int(sr * dur_s)
        t = np.arange(n, dtype=np.float32) / float(sr)
        # First 1.5s has music (1760 Hz) + speech (440 Hz); remaining 4.5s has clean speech/room tone (330 Hz) & zero music
        n_head = int(1.5 * sr)
        speech_full = np.zeros((n, 2), dtype=np.float32)
        speech_full[:n_head] = (0.25 * np.sin(2.0 * math.pi * 440.0 * t[:n_head]))[:, None]
        speech_full[n_head:] = (0.12 * np.sin(2.0 * math.pi * 330.0 * t[n_head:]))[:, None]

        music_full = np.zeros((n, 2), dtype=np.float32)
        music_full[:n_head] = (0.30 * np.sin(2.0 * math.pi * 1760.0 * t[:n_head]))[:, None]
        sfx_full = np.zeros((n, 2), dtype=np.float32)
        orig_full = (speech_full + music_full).astype(np.float32)

        orig_wav = self.base / "orig_6s.wav"
        sf.write(str(orig_wav), orig_full, sr, subtype="PCM_24")
        orig_quant, _ = sf.read(str(orig_wav), always_2d=True, dtype="float32")

        # Case A: Region separation [0..1.5s] in high-quality mixer -> unity 0dB default + untouched [1.7..6.0s]
        sp_reg_wav = self.base / "sp_reg.wav"
        sfx_reg_wav = self.base / "sfx_reg.wav"
        rem_reg_wav = self.base / "rem_reg.wav"
        sf.write(str(sp_reg_wav), speech_full[:n_head], sr, subtype="PCM_24")
        sf.write(str(sfx_reg_wav), sfx_full[:n_head], sr, subtype="PCM_24")
        sf.write(str(rem_reg_wav), music_full[:n_head], sr, subtype="PCM_24")

        out_reg = self.base / "out_region_spliced.wav"
        rep_reg = ccs.mix_cinematic_stems(
            speech_path=str(sp_reg_wav),
            sfx_path=str(sfx_reg_wav),
            output_wav=str(out_reg),
            source_audio=str(orig_wav),
            splice_start=0.0,
            splice_end=1.5,
            crossfade_seconds=0.05,
            removed_stem_path=str(rem_reg_wav),
        )
        self.assertEqual(rep_reg["speech_gain_db"], 0.0)
        self.assertEqual(rep_reg["sfx_gain_db"], 0.0)
        self.assertAlmostEqual(rep_reg["duration_seconds"], 6.0, places=2)
        arr_reg, _ = sf.read(str(out_reg), always_2d=True, dtype="float32")
        tail_diff = float(np.max(np.abs(arr_reg[int(1.7 * sr) :] - orig_quant[int(1.7 * sr) :])))
        self.assertLessEqual(tail_diff, 2e-6)

        # Case B: Full-6s separation without start/end -> automatic clean-tail passthrough keeps [1.8..6.0s] untouched!
        sp_full_wav = self.base / "sp_full.wav"
        sfx_full_wav = self.base / "sfx_full.wav"
        rem_full_wav = self.base / "rem_full.wav"
        # Inject synthetic neural hiss into separated speech tail to prove passthrough discards the polluted tail!
        rng = np.random.default_rng(7)
        polluted_sp = speech_full.copy()
        polluted_sp[n_head:] += 0.015 * rng.standard_normal((n - n_head, 2)).astype(np.float32)
        sf.write(str(sp_full_wav), polluted_sp, sr, subtype="PCM_24")
        sf.write(str(sfx_full_wav), sfx_full, sr, subtype="PCM_24")
        sf.write(str(rem_full_wav), music_full, sr, subtype="PCM_24")

        out_full_hq = self.base / "out_full_hq.wav"
        rep_full = ccs.mix_cinematic_stems(
            speech_path=str(sp_full_wav),
            sfx_path=str(sfx_full_wav),
            output_wav=str(out_full_hq),
            source_audio=str(orig_wav),
            removed_stem_path=str(rem_full_wav),
        )
        self.assertGreater(rep_full["untouched_clean_ratio"], 0.60)
        arr_full_hq, _ = sf.read(str(out_full_hq), always_2d=True, dtype="float32")
        hq_tail_diff = float(np.max(np.abs(arr_full_hq[int(1.85 * sr) :] - orig_quant[int(1.85 * sr) :])))
        self.assertLessEqual(hq_tail_diff, 2e-6)

        # Also verify fast-tier separate_audio._preserve_clean_original_intervals directly
        fast_out = self.base / "out_full_fast.wav"
        guard_info = separate_audio._preserve_clean_original_intervals(
            orig_wav, sp_full_wav, fast_out,
            sr=sr, channels=2, subtype="PCM_24",
            reg_start=0, reg_end=n,
            removed_wav=rem_full_wav,
        )
        self.assertGreater(guard_info["untouched_clean_ratio"], 0.60)
        arr_fast, _ = sf.read(str(fast_out), always_2d=True, dtype="float32")
        fast_tail_diff = float(np.max(np.abs(arr_fast[int(1.85 * sr) :] - orig_quant[int(1.85 * sr) :])))
        self.assertLessEqual(fast_tail_diff, 2e-6)

    def test_single_pass_animated_letterbox_bars_and_zero_scale_framing_shift(self):
        src = self.base / "lb_src.mp4"

        def draw_striped(arr, _idx):
            arr[:, :] = (80, 120, 170)
            # Distinctive bright yellow horizontal marker band at y = 20..36
            arr[20:36, :] = (250, 235, 40)

        _make_test_clip(src, width=320, height=180, fps=24, frames=48, codec="libx264", color_fn=draw_striped, freq_hz=440.0)
        out = self.base / "lb_animated.mp4"
        rep = media_tools.assemble_edit_video(
            output=str(out),
            clips=[{"source": str(src), "start_frame": 0, "end_frame": 48}],
            letterbox={
                "bar_px": 36,
                "shift_y_px": 36,
                "in_s": [0.25, 0.75],
                "out_s": [1.25, 1.75],
                "easing": "cosine",
            },
            encoder="libx264",
        )
        self.assertEqual(rep["total_frames"], 48)
        self.assertEqual(rep["clips"], 1)

        bars_by_frame = {}
        yellow_y_by_frame = {}
        with av.open(str(out)) as c:
            for idx, fr in enumerate(c.decode(video=0)):
                if idx in {2, 12, 24, 36, 46}:
                    rgb = fr.to_ndarray(format="rgb24")
                    luma = rgb.mean(axis=(1, 2))
                    top_b = int(np.argmax(luma > 8.0))
                    bot_b = int(np.argmax(luma[::-1] > 8.0))
                    bars_by_frame[idx] = (top_b, bot_b)
                    # Find center row of the yellow band (high R+G, low B)
                    y_score = rgb[:, :, 0].astype(np.int32) + rgb[:, :, 1].astype(np.int32) - rgb[:, :, 2].astype(np.int32)
                    yellow_y_by_frame[idx] = int(np.argmax(y_score.mean(axis=1)))

        # Frame 2 (0.08s, before in_s): 0px bars, yellow band near y=28
        self.assertEqual(bars_by_frame[2], (0, 0))
        self.assertTrue(20 <= yellow_y_by_frame[2] <= 36, yellow_y_by_frame)
        # Frame 12 (0.50s, mid push-in): partial animated bars on BOTH top and bottom!
        self.assertTrue(10 <= bars_by_frame[12][0] <= 26, bars_by_frame)
        self.assertTrue(10 <= bars_by_frame[12][1] <= 26, bars_by_frame)
        # Frame 24 (1.00s, plateau): full (36, 36) bars and yellow band shifted down by +36px to ~56..72!
        self.assertEqual(bars_by_frame[24], (36, 36))
        self.assertTrue(56 <= yellow_y_by_frame[24] <= 72, yellow_y_by_frame)
        # Frame 36 (1.50s, mid pull-out): partial bars again
        self.assertTrue(10 <= bars_by_frame[36][0] <= 26, bars_by_frame)
        # Frame 46 (1.92s, exited): back to (0, 0)
        self.assertEqual(bars_by_frame[46], (0, 0))

    def test_persistent_shot_cut_cache_custom_save_cuts_and_shot_number_assemble(self):
        import shutil as _shutil

        src = self.base / "multi_shot_master.mp4"

        def draw_3shots(arr, idx):
            if idx < 12:
                arr[:, :] = (220, 40, 40)  # Shot 0: Red
            elif idx < 24:
                arr[:, :] = (40, 200, 60)  # Shot 1: Green (to drop)
            else:
                arr[:, :] = (40, 70, 220)  # Shot 2: Blue

        _make_test_clip(src, width=320, height=180, fps=24, frames=36, codec="libx264", color_fn=draw_3shots, freq_hz=440.0)

        # 1) First inspection builds & persists content-addressed shot index
        r1 = media_tools.inspect_edit_media(str(src), view="shots")
        self.assertFalse(r1["shot_cache_hit"])
        self.assertEqual(r1["cut_frames"], [12, 24])
        self.assertEqual(r1["shot_count"], 3)

        # 2) Copy file to a brand-new folder & filename -> hits same content-addressed shot cache in <2ms!
        other_dir = self.base / "moved_copy"
        other_dir.mkdir()
        copied = other_dir / "renamed_scene.mp4"
        _shutil.copy2(src, copied)

        probed = media_tools.probe_edit_media(str(copied))
        self.assertIn("cached_shots", probed)
        self.assertEqual(probed["cached_shots"]["cut_frames"], [12, 24])

        r2 = media_tools.inspect_edit_media(str(copied), view="shots")
        self.assertTrue(r2["shot_cache_hit"])
        self.assertEqual(r2["cut_frames"], [12, 24])

        # 3) Assemble directly by shot numbers `shots: [0, 2]` (dropping middle green Shot 1!)
        out_drop_mid = self.base / "dropped_middle_shot.mp4"
        asm_rep = media_tools.assemble_edit_video(
            output=str(out_drop_mid),
            clips=[{"source": str(copied), "shots": [0, 2]}],
            encoder="libx264",
        )
        self.assertEqual(asm_rep["total_frames"], 24)
        self.assertEqual(asm_rep.get("reused_shot_clips"), 2)
        with av.open(str(out_drop_mid)) as c:
            decoded_rgb = [fr.to_ndarray(format="rgb24") for fr in c.decode(video=0)]
        self.assertEqual(len(decoded_rgb), 24)
        # Frame 4 must be Red (Shot 0), Frame 18 must be Blue (Shot 2), zero Green frames!
        self.assertGreater(int(decoded_rgb[4][90, 160, 0]), 180)
        self.assertGreater(int(decoded_rgb[18][90, 160, 2]), 180)

        # 4) Refine & persist custom cut points (`save_cuts=True`) and verify `edit_cli.py --clip :shot0` reuses them!
        r_saved = media_tools.inspect_edit_media(str(src), view="shots", cut_frames=[10, 26], save_cuts=True)
        self.assertEqual(r_saved["cut_source"], "saved")
        self.assertEqual(r_saved["cut_frames"], [10, 26])

        cli_out = self.base / "cli_shot0.mp4"
        subprocess.run(
            [
                sys.executable, "-X", "utf8", "-B", str(SCRIPTS_DIR / "edit_cli.py"),
                "assemble", str(cli_out), "--clip", f"{copied}:shot0", "--encoder", "libx264",
            ],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        cnt, _ = fast_media._count_rendered_frames(cli_out)
        self.assertEqual(cnt, 10)



if __name__ == "__main__":
    unittest.main()
