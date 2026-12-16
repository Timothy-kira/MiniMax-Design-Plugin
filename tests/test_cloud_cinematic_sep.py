import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "minimax-design"
SCRIPTS_DIR = PLUGIN_DIR / "skills" / "audio-separation" / "scripts"
for p in (str(PLUGIN_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import audio_separation as asep
import cloud_cinematic_sep as ccs


def test_prepare_kaggle_kernel_generates_valid_nobom_notebook(tmp_path):
    sr = 48000
    t = np.linspace(0.0, 2.0, sr * 2, endpoint=False, dtype=np.float32)
    tone = 0.2 * np.sin(2.0 * np.pi * 440.0 * t)
    stereo = np.stack([tone, tone], axis=1)
    src_wav = tmp_path / "sample.wav"
    sf.write(str(src_wav), stereo, sr, subtype="PCM_24")

    kdir = tmp_path / "kernel"
    res = ccs.prepare_kaggle_kernel(
        source=str(src_wav),
        output_dir=str(kdir),
        slug="tester/minimax-cinematic-sep-test",
    )

    assert res["status"] == "prepared"
    assert res["chunked"] is False
    assert res["notebook_bytes"] < ccs.KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES
    assert abs(res["duration_seconds"] - 2.0) < 0.05

    meta_bytes = (kdir / "kernel-metadata.json").read_bytes()
    assert not meta_bytes.startswith(b"\xef\xbb\xbf"), "kernel-metadata.json must not contain UTF-8 BOM"
    meta = json.loads(meta_bytes.decode("utf-8"))
    assert meta["id"] == "tester/minimax-cinematic-sep-test"
    assert meta["is_private"] is True
    assert meta["enable_gpu"] is True
    assert meta["enable_internet"] is True

    nb = json.loads((kdir / "notebook.ipynb").read_text(encoding="utf-8"))
    assert len(nb["cells"]) == 4
    joined = "\n".join("".join(c["source"]) for c in nb["cells"])
    assert "onnxruntime audio-separator" in joined
    assert "bandit_v2_multi.ckpt" in joined
    assert "model_bs_roformer_ep_317_sdr_12.9755.ckpt" in joined
    assert "finally:" in joined
    assert "torch.cuda.empty_cache()" in joined


def test_long_audio_auto_chunks_and_stitches_seamlessly(tmp_path):
    sr = 48000
    dur = 9.0
    t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
    wave = np.stack([0.25 * np.sin(2.0 * np.pi * 330.0 * t)] * 2, axis=1).astype(np.float32)
    src_wav = tmp_path / "long_sample.wav"
    sf.write(str(src_wav), wave, sr, subtype="PCM_24")

    kdir = tmp_path / "chunked_kernels"
    res = ccs.prepare_kaggle_kernel(
        source=str(src_wav),
        output_dir=str(kdir),
        slug="tester/minimax-long",
        chunk_seconds=5.0,
        overlap_seconds=1.0,
    )
    assert res["status"] == "prepared"
    assert res["chunked"] is True
    assert res["chunk_count"] == 2
    manifest = Path(res["manifest"])
    assert manifest.is_file()

    # Simulate pulled chunk stem outputs matching exact chunk boundaries
    mdata = json.loads(manifest.read_text(encoding="utf-8"))
    pull_dirs = []
    for cm in mdata["chunks"]:
        pdir = tmp_path / f"pull_{cm['chunk_index']}" / "final_stems"
        pdir.mkdir(parents=True)
        seg = wave[cm["start_sample"] : cm["end_sample"]]
        sf.write(str(pdir / "speech_roformer.wav"), seg, sr, subtype="PCM_24")
        sf.write(str(pdir / "sfx_bandit.wav"), seg * 0.5, sr, subtype="PCM_24")
        pull_dirs.append(str(pdir.parent))

    stitched_dir = tmp_path / "stitched"
    sres = ccs.stitch_chunked_stems(str(manifest), pull_dirs, str(stitched_dir))
    assert sres["status"] == "completed"
    out_sp, out_sr = sf.read(sres["outputs"]["speech_roformer.wav"])
    assert out_sr == sr
    assert len(out_sp) == len(wave)
    assert np.allclose(out_sp, wave, atol=1e-4)


def test_mix_cinematic_stems_ducking_and_generic_automation_are_nan_safe(tmp_path):
    sr = 48000
    n = sr * 4
    # Silent speech exercises sqrt(max(0, uniform_filter1d(...))) NaN safety
    sp = np.zeros((n, 2), dtype=np.float32)
    t = np.linspace(0.0, 4.0, n, endpoint=False, dtype=np.float32)
    sfx = np.stack([0.15 * np.sin(2.0 * np.pi * 400.0 * t)] * 2, axis=1).astype(np.float32)
    bgm = np.stack([0.25 * (np.sin(2.0 * np.pi * 200.0 * t) + np.sin(2.0 * np.pi * 4000.0 * t))] * 2, axis=1).astype(np.float32)

    sp_p, sfx_p, bgm_p, out_p = tmp_path / "sp.wav", tmp_path / "sfx.wav", tmp_path / "bgm.wav", tmp_path / "out.wav"
    sf.write(str(sp_p), sp, sr, subtype="PCM_24")
    sf.write(str(sfx_p), sfx, sr, subtype="PCM_24")
    sf.write(str(bgm_p), bgm, sr, subtype="PCM_24")

    automation = {
        "acoustic_filters": [{"start": 2.0, "end": 4.0, "type": "glass", "lowpass_hz": 900.0, "stereo_width": 0.5}],
        "spatial_pan": [{"target": "sfx", "start": 0.0, "end": 2.0, "pan_start": -0.9, "pan_end": 0.9, "center_swell_db": 2.0}],
        "vertical_eq": [{"start": 0.5, "end": 1.5, "low_shelf_boost": 0.4, "width_delta": 0.3}],
        "bgm_gain_segments": [{"start": 2.0, "end": 4.0, "gain_delta_db": -4.0}],
    }
    res = ccs.mix_cinematic_stems(
        speech_path=str(sp_p),
        sfx_path=str(sfx_p),
        bgm_path=str(bgm_p),
        output_wav=str(out_p),
        duck_db=-3.5,
        automation=automation,
    )
    assert res["status"] == "completed"
    assert res["automation_applied"] is True
    assert np.isfinite(res["rms_dbfs"])
    assert np.isfinite(res["peak_dbfs"])
    mixed, out_sr = sf.read(str(out_p))
    assert out_sr == sr
    assert np.isfinite(mixed).all()
    # Verify Left-to-Right SFX pan actually shifted energy Left in first 0.5s vs Right in 1.5-2.0s
    l_early = float(np.sqrt(np.mean(mixed[: int(0.4 * sr), 0] ** 2)))
    r_early = float(np.sqrt(np.mean(mixed[: int(0.4 * sr), 1] ** 2)))
    assert l_early > r_early


def test_cross_platform_probe_release_and_mcp_routing(tmp_path):
    # Cross-platform memory trim helper must never throw
    ccs.trim_process_memory()
    ccs.release_torch_memory()

    empty_models = tmp_path / "empty_models"
    empty_models.mkdir()
    probe = ccs.probe_local_cinematic_readiness(models_dir=str(empty_models))
    assert probe["status"] == "setup_required"
    assert probe["quality_tier"] == "high"
    assert probe["backend"] in {"cuda", "rocm", "mps", "cpu"}
    assert "platform" in probe
    assert ccs.BANDIT_CKPT_NAME in probe["missing_models"]

    # Unauthorized local high-quality run must never download
    res = ccs.run_local_cinematic_separation(
        source="dummy.wav",
        output_dir=str(tmp_path / "out"),
        models_dir=str(empty_models),
        authorized=False,
    )
    assert res["status"] == "setup_required"

    # MCP process_audio_bgm(quality='high', compute_target='kaggle') routes cleanly via isolated subprocess
    sr = 48000
    t = np.linspace(0.0, 1.5, int(sr * 1.5), endpoint=False, dtype=np.float32)
    src_wav = tmp_path / "mcp_in.wav"
    sf.write(str(src_wav), np.stack([0.2 * np.sin(2 * np.pi * 440 * t)] * 2, axis=1), sr, subtype="PCM_24")
    kout = tmp_path / "mcp_kaggle_out"
    mcp_res = asep.process_audio_bgm(
        mode="separate",
        quality="high",
        compute_target="kaggle",
        kaggle_slug="tester/mcp-cinematic-sep",
        source=str(src_wav),
        output=str(kout),
    )
    assert mcp_res["status"] == "prepared"
    assert mcp_res["quality"] == "high"
    assert mcp_res["compute_target"] == "kaggle"
    assert (kout / "notebook.ipynb").is_file()
    assert (kout / "kernel-metadata.json").is_file()
