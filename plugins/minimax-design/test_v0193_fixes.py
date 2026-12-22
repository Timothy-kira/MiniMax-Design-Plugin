"""Regression tests for v0.1.93 fixes across runtime lifecycle, audio BGM alignment,
anti-bloat encoding, color=0 sanitization, smart heterogeneous concat, 59fps/VFR frame extraction,
Design closed-project recovery/delivery, Colab H3/LoRA diagnostics, and headless macOS install.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
import pytest

PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parents[1]
EDIT_SCRIPTS = PLUGIN_DIR / "skills" / "edit-from-source" / "scripts"
AUDIO_SCRIPTS = PLUGIN_DIR / "skills" / "audio-separation" / "scripts"
for extra in (str(PLUGIN_DIR), str(EDIT_SCRIPTS), str(AUDIO_SCRIPTS)):
    if extra not in sys.path:
        sys.path.insert(0, extra)


def _ffmpeg():
    from fast_media import ffmpeg
    return ffmpeg()


def _run_ff(*args):
    proc = subprocess.run(
        [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *map(str, args)],
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")


def _write_wav(path: Path, samples: np.ndarray, sr: int = 44100):
    import wave

    pcm = np.clip(samples, -1.0, 1.0)
    int16 = (pcm * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(int16.shape[1] if int16.ndim == 2 else 1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(int16.tobytes())


# ---------------------------------------------------------------------------
# 1. Runtime Smart-Wake, Idle Auto-Release & Cache Pruning
# ---------------------------------------------------------------------------


def test_mcp_startup_and_tools_list_import_zero_feature_modules():
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(PLUGIN_DIR)!r})\n"
        "import runtime_lifecycle as rl\n"
        "import server\n"
        "reply = server.dispatch({'method': 'tools/list', 'params': {}})\n"
        "names = {t['name'] for t in reply['tools']}\n"
        "loaded = sorted(m for m in rl.FEATURE_MODULES if m in sys.modules)\n"
        "print(json.dumps({'count': len(names), 'has_concat': 'concat_edit_videos' in names, "
        "'loaded': loaded, 'pools': list(rl.LIFECYCLE.status()['active_pools'])}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-c", code],
        capture_output=True, text=True, check=True, timeout=20,
    )
    data = json.loads(proc.stdout)
    assert data["count"] >= 45
    assert data["has_concat"] is True
    assert data["loaded"] == [], f"Feature modules eagerly imported on tools/list: {data['loaded']}"
    assert data["pools"] == []


def test_lifecycle_reap_idle_closes_pools_and_prunes_cache(tmp_path):
    import runtime_lifecycle as rl

    mgr = rl.RuntimeLifecycle()
    fut = mgr.submit("local_reads", 2, lambda: 42)
    assert fut.result(timeout=5) == 42
    assert "local_reads" in mgr.status()["active_pools"]

    mgr.mark_group_begin("vault")
    mgr.mark_group_end("vault")

    report = mgr.reap_idle(force=True, prune_disk_cache=False)

    assert "local_reads" in report["released_pools"]
    assert "vault" in report["released_groups"]
    assert mgr.status()["active_pools"] == {}

    cache = tmp_path / "source-cache"
    cache.mkdir()
    old_file = cache / ("g-" + "a" * 24 + ".pngc")
    new_file = cache / ("g-" + "b" * 24 + ".pngc")
    old_file.write_bytes(b"x" * 4096)
    new_file.write_bytes(b"y" * 4096)
    old_ts = time.time() - 30 * 86400
    os.utime(old_file, (old_ts, old_ts))

    pruned = rl.prune_source_cache(cache, max_bytes=5000, max_age_days=14)
    assert pruned["removed_files"] >= 1
    assert not old_file.exists()
    assert new_file.exists()


# ---------------------------------------------------------------------------
# 2. BGM Loudness Ceiling (Never Louder Than Vocals) & Multi-Segment Alignment
# ---------------------------------------------------------------------------


def test_bgm_auto_ceiling_below_vocals_and_cross_segment_alignment(tmp_path, monkeypatch):
    import audio_separation

    monkeypatch.setenv("MINIMAX_AUDIO_SEPARATION_DIR", str(tmp_path / "audio_state"))

    sr = 44100
    t = np.arange(sr * 2, dtype=np.float32) / sr
    # Speech-like signal at ~ -18 dBFS active
    voice = 0.18 * np.sin(2 * np.pi * 240 * t)
    voice_stereo = np.stack([voice, voice], axis=1)
    # Loud BGM at ~ -6 dBFS (much louder than vocals!)
    loud_bgm = 0.70 * np.sin(2 * np.pi * 440 * t)
    loud_bgm_stereo = np.stack([loud_bgm, loud_bgm], axis=1)
    # Quiet BGM for segment 2 at ~ -28 dBFS
    quiet_bgm = 0.055 * np.sin(2 * np.pi * 520 * t)
    quiet_bgm_stereo = np.stack([quiet_bgm, quiet_bgm], axis=1)

    voice_wav = tmp_path / "clean_voice.wav"
    bgm1_wav = tmp_path / "loud_bgm.wav"
    bgm2_wav = tmp_path / "quiet_bgm.wav"
    _write_wav(voice_wav, voice_stereo, sr)
    _write_wav(bgm1_wav, loud_bgm_stereo, sr)
    _write_wav(bgm2_wav, quiet_bgm_stereo, sr)

    out1 = tmp_path / "seg1_mixed.wav"
    out2 = tmp_path / "seg2_mixed.wav"
    out3 = tmp_path / "seg3_override.wav"

    # Segment 1: auto-aligned strictly below vocals by >= 10 dB via default workflow
    r1 = audio_separation.process_audio_bgm(
        mode="mix_bgm",
        source=str(voice_wav),
        clean_audio=str(voice_wav),
        new_bgm_path=str(bgm1_wav),
        output=str(out1),
        bgm_loudness_group="ep01",
        execution="sync",
    )
    a1 = r1["bgm_mix"]["loudness_alignment"]
    assert a1["enabled"] is True
    assert a1["target_bgm_db"] <= a1["voice_active_db"] - 9.8
    assert a1["applied_gain_db"] < -15.0

    # Segment 2: different quieter BGM source auto-aligns to Segment 1's effective BGM loudness!
    r2 = audio_separation.process_audio_bgm(
        mode="mix_bgm",
        source=str(voice_wav),
        clean_audio=str(voice_wav),
        new_bgm_path=str(bgm2_wav),
        output=str(out2),
        bgm_loudness_group="ep01",
        execution="sync",
    )
    a2 = r2["bgm_mix"]["loudness_alignment"]
    assert a2["alignment_source"] == "previous_segment_baseline"
    assert abs(a2["target_bgm_db"] - a1["target_bgm_db"]) < 0.35
    assert a2["target_bgm_db"] <= a2["voice_active_db"] - 9.8

    # Segment 3: explicit user bgm_gain_db overrides auto alignment
    r3 = audio_separation.process_audio_bgm(
        mode="mix_bgm",
        source=str(voice_wav),
        clean_audio=str(voice_wav),
        new_bgm_path=str(bgm1_wav),
        output=str(out3),
        bgm_gain_db=-3.0,
        execution="sync",
    )
    assert r3["bgm_mix"]["loudness_alignment"]["enabled"] is False
    assert r3["bgm_mix"]["bgm_gain_db"] == -3.0


# ---------------------------------------------------------------------------
# 3. color=0 Sanitization, Anti-Bloat Rate Control & Smart Heterogeneous Concat
# ---------------------------------------------------------------------------


def test_color_args_sanitizes_zero_and_reserved_values():
    from fast_media import _color_args

    bad = {
        "width": 1280, "height": 720, "pix_fmt": "yuv420p",
        "color_range": 0, "color_space": 0, "color_transfer": 0, "color_primaries": 0, "chroma_location": 0,
    }
    assert _color_args(bad) == []
    assert _color_args(bad, default_hd_bt709=True) == [
        "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
    ]
    good = {
        "width": 1280, "height": 720, "pix_fmt": "yuv420p",
        "color_range": "tv", "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709",
    }
    assert _color_args(good) == [
        "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
    ]


def test_smart_concat_handles_main42_color0_plus_high40_bt709_without_bloat(tmp_path):
    from fast_media import concat, metadata
    from types import SimpleNamespace

    clip1 = tmp_path / "clip1_main42_color0.mp4"
    clip2 = tmp_path / "clip2_high40_bt709.mp4"
    clip2_dup = tmp_path / "clip2_dup.mp4"

    # Clip 1: H.264 Main@4.2, ~1.5 Mbps, unset color (0/2), 24 frames @ 24fps, AAC 48k stereo
    _run_ff(
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
        "-c:v", "libx264", "-profile:v", "main", "-level:v", "4.2", "-b:v", "1500k", "-maxrate", "1800k",
        "-bufsize", "3600k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        clip1,
    )
    # Clip 2: H.264 High@4.0, bt709 explicit color, 24 frames @ 24fps, AAC 48k stereo
    _run_ff(
        "-f", "lavfi", "-i", "smptehdbars=size=1280x720:rate=24:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=1",
        "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.0", "-b:v", "1500k", "-maxrate", "1800k",
        "-bufsize", "3600k", "-pix_fmt", "yuv420p",
        "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        clip2,
    )
    clip2_dup.write_bytes(clip2.read_bytes())

    # 1. Heterogeneous concat: ONLY clip1 re-encoded to match High@4.0 bt709 anchor; clip2 stream-copied!
    out_mixed = tmp_path / "joined_mixed.mp4"
    rep = concat(SimpleNamespace(output=out_mixed, sources=[clip1, clip2], anchor=None, encoder="libx264", quality_mode="balanced"))
    assert rep["mode"] == "minimal_reencode"
    assert rep["anchor_index"] == 1
    assert rep["reencoded_clips"] == 1
    assert rep["stream_copied_clips"] == 1
    assert rep["clips"][0]["action"] == "reencoded"
    assert rep["clips"][1]["action"] == "stream_copy"
    assert rep["total_frames"] == 48
    # Anti-bloat guarantee: joined output must not explode 3-4x over inputs!
    assert rep["size_bytes"] < rep["input_total_bytes"] * 2.0

    # 2. Homogeneous concat: pure lossless stream copy (0 clips re-encoded!)
    out_same = tmp_path / "joined_same.mp4"
    rep_same = concat(SimpleNamespace(output=out_same, sources=[clip2, clip2_dup], anchor=None, encoder="libx264"))
    assert rep_same["mode"] == "stream_copy"
    assert rep_same["reencoded_clips"] == 0
    assert rep_same["stream_copied_clips"] == 2
    assert rep_same["total_frames"] == 48

    # 3. Anti-bloat check on segment trim of a compressed 1280x720 source in balanced mode
    from fast_media import segment
    out_seg = tmp_path / "trimmed_seg.mp4"
    segment(SimpleNamespace(
        source=clip1, output=out_seg, start=0.0, duration=0.8, ass=None, cues=None, fps=None,
        cache=None, encoder="libx264", no_faststart=False, fingerprint="strict", quality_mode="balanced",
    ))
    assert out_seg.stat().st_size < clip1.stat().st_size * 2.2
    # Confirm metadata includes enriched fields
    info = metadata(clip2, use_cache=False)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert abs(v["fps"] - 24.0) < 0.01
    assert v["nb_frames"] == 24
    assert v["bit_rate"] > 0


# ---------------------------------------------------------------------------
# 4. 59 fps Screen Recording Metadata & Exact Time/Window Frame Extraction
# ---------------------------------------------------------------------------


def test_59fps_metadata_and_time_window_frame_extraction(tmp_path):
    from fast_media import extract_frames, metadata, overview
    from types import SimpleNamespace

    src = tmp_path / "screen_59fps.mp4"
    _run_ff(
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=59:duration=2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        src,
    )
    info = metadata(src, use_cache=False)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert abs(v["fps"] - 59.0) < 0.05
    assert v["nb_frames"] == 118

    # Extract by --time 1.0 -> must pick frame #59 (NOT #25!)
    from fractions import Fraction
    out_dir = tmp_path / "frames_time"
    res = extract_frames(SimpleNamespace(
        source=src, directory=out_dir, frame=[], times=[Fraction(1, 1)], window=None, step=None,
        width=320, index=None, fingerprint="strict",
    ))
    assert res["frame_indices"] == [59]
    assert abs(res["fps"] - 59.0) < 0.05
    assert abs(res["frame_seconds"][59] - 1.0) < 0.02

    # Extract by --window 0.5 0.6 --step 0.05
    win_dir = tmp_path / "frames_win"
    res_w = extract_frames(SimpleNamespace(
        source=src, directory=win_dir, frame=[], times=None,
        window=[Fraction(1, 2), Fraction(3, 5)], step=Fraction(1, 20),
        width=320, index=None, fingerprint="strict",
    ))
    assert len(res_w["frame_indices"]) == 3
    assert min(res_w["frame_indices"]) >= 28 and max(res_w["frame_indices"]) <= 36

    # overview reports real 59 fps and estimated_frame
    ov_dir = tmp_path / "ov"
    ov = overview(SimpleNamespace(source=src, directory=ov_dir, count=4, width=160))
    assert abs(ov["fps"] - 59.0) < 0.05
    assert ov["nb_frames"] == 118
    assert ov["samples"][-1]["estimated_frame"] > 90


# ---------------------------------------------------------------------------
# 6. Colab H3 Sampling Controls, Warnings, LoRA Audio Inspection & comfy.log Audit
# ---------------------------------------------------------------------------


def test_h3_sampling_controls_warnings_lora_inspection_and_log_diagnostics(tmp_path):
    import model_cards
    import runtime_remote

    # 1. Local safetensors with audio_patch_proj + adaln triggers inspection warnings
    lora_path = tmp_path / "audio_nsfw.safetensors"
    hdr = json.dumps({
        "diffusion_model.blocks.0.adaln_proj.lora_A.weight": {"dtype": "F16", "shape": [16, 64], "data_offsets": [0, 4]},
        "diffusion_model.audio_patch_proj.lora_A.weight": {"dtype": "F16", "shape": [16, 32], "data_offsets": [4, 8]},
    }).encode()
    hdr += b" " * (-len(hdr) % 8)
    lora_path.write_bytes(struct.pack("<Q", len(hdr)) + hdr + bytes(8))

    reg = model_cards.build_lora(tmp_path, card_id="h3-r2v", lora_id="test-lora",
                                 variants=["full-bf16"], local_path=str(lora_path))
    assert reg["inspection"]["patches_audio_heads"] is True
    assert reg["inspection"]["patches_adaln"] is True
    assert reg["inspection"]["ranks"] == [16]
    assert len(reg["inspection"]["warnings"]) == 2
    reg_file = tmp_path / "loras" / "h3-r2v" / "test-lora.json"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(json.dumps(reg), encoding="utf-8")

    # 2. Plan with H3 R2V custom sampler/scheduler/ref_image_size/shift_video + Seedance tag & markdown noise
    ref_img = tmp_path / "ref.png"
    ref_img.write_bytes(b"png")
    plan = model_cards.make_plan(tmp_path, {
        "card": "h3-r2v",
        "takes": 1,
        "prompt": "【场景】\n@图片1 stands quietly by a window.",
        "references": {"image_1": str(ref_img)},
        "loras": {"test-lora": 0.7},
        "sampler": "euler",
        "scheduler": "beta",
        "ref_image_size": "max",
        "shift_video": 12,
        "shift_audio": 3,
        "gpus": ["H100"],
    }, {})
    assert plan["sampling"] == {
        "sampler": "euler", "scheduler": "beta", "ref_image_size": "max",
        "shift_video": 12.0, "shift_audio": 3.0,
    }
    graph = plan["candidates"][0]["graph"]
    by_type = {node["class_type"]: node["inputs"] for node in graph.values()}
    assert by_type["KSamplerSelect"]["sampler_name"] == "euler"
    assert by_type["BasicScheduler"]["scheduler"] == "beta"
    assert by_type["MiniMaxH3ReferenceToVideo"]["ref_image_size"] == "max"
    assert by_type["MiniMaxH3SigmaShift"]["shift_video"] == 12.0
    assert by_type["MiniMaxH3SigmaShift"]["shift_audio"] == 3.0

    warnings_text = "\n".join(plan["warnings"])
    assert "<Picture N>" in warnings_text
    assert "CFG=1.0" in warnings_text
    assert "Markdown" in warnings_text
    assert "audio_patch_proj" in warnings_text

    # 3. comfy.log unloaded LoRA key diagnostics
    comfy_log = tmp_path / "comfy.log"
    comfy_log.write_text(
        "loading model...\n"
        "lora key not loaded: diffusion_model.blocks.0.adaln_proj.lora_A.weight\n"
        "lora key not loaded: diffusion_model.audio_patch_proj.lora_B.weight\n",
        encoding="utf-8",
    )
    diag = runtime_remote.parse_lora_log_diagnostics(comfy_log)
    assert diag["unloaded_key_count"] == 2
    assert diag["has_audio_head_keys"] is True


# ---------------------------------------------------------------------------
# 7. Headless macOS Zero-CLT Installation Contracts
# ---------------------------------------------------------------------------


def test_macos_clt_free_install_manifests_and_bootstrap_script():
    for rel in (".mcp.json", "mcp_config.json"):
        raw = (PLUGIN_DIR / rel).read_text(encoding="utf-8")
        assert "--no-python-downloads" not in raw, f"{rel} still blocks uv standalone Python downloads"

    script_path = REPO_ROOT / "install.sh"
    assert script_path.is_file()
    raw_bytes = script_path.read_bytes()
    assert b"\r\n" not in raw_bytes, "install.sh must use pure LF line endings for macOS/Linux sh"
    text = raw_bytes.decode("utf-8")
    assert "astral.sh/uv/install.sh" in text
    assert "uv run --no-project --python 3.12" in text or '"$UV_BIN" run --no-project --python 3.12' in text
    assert "/usr/bin/python3" not in text.splitlines()[4:]  # never invokes Apple's CLT python3 stub
