import json
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "plugins"
    / "minimax-design"
    / "skills"
    / "audio-separation"
    / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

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


def test_mix_cinematic_stems_ducking_is_nan_safe_with_silent_speech(tmp_path):
    sr = 48000
    n = sr * 2
    # Pure zeros in speech stem previously triggered sqrt(-1e-18) -> NaN with uniform_filter1d
    sp = np.zeros((n, 2), dtype=np.float32)
    t = np.linspace(0.0, 2.0, n, endpoint=False, dtype=np.float32)
    sfx = np.stack([0.05 * np.sin(2.0 * np.pi * 220.0 * t)] * 2, axis=1).astype(np.float32)
    bgm = np.stack([0.3 * np.sin(2.0 * np.pi * 660.0 * t)] * 2, axis=1).astype(np.float32)

    sp_p = tmp_path / "sp.wav"
    sfx_p = tmp_path / "sfx.wav"
    bgm_p = tmp_path / "bgm.wav"
    out_p = tmp_path / "out.wav"
    sf.write(str(sp_p), sp, sr, subtype="PCM_24")
    sf.write(str(sfx_p), sfx, sr, subtype="PCM_24")
    sf.write(str(bgm_p), bgm, sr, subtype="PCM_24")

    res = ccs.mix_cinematic_stems(
        speech_path=str(sp_p),
        sfx_path=str(sfx_p),
        bgm_path=str(bgm_p),
        output_wav=str(out_p),
        duck_db=-3.5,
    )
    assert res["status"] == "completed"
    assert np.isfinite(res["rms_dbfs"])
    assert np.isfinite(res["peak_dbfs"])
    mixed, out_sr = sf.read(str(out_p))
    assert out_sr == sr
    assert np.isfinite(mixed).all()


def test_probe_and_run_local_requires_authorization_when_models_missing(tmp_path):
    empty_models = tmp_path / "empty_models"
    empty_models.mkdir()
    probe = ccs.probe_local_cinematic_readiness(models_dir=str(empty_models))
    assert probe["status"] == "setup_required"
    assert probe["quality_tier"] == "high"
    assert probe["execution_target"] == "local"
    assert ccs.BANDIT_CKPT_NAME in probe["missing_models"]

    res = ccs.run_local_cinematic_separation(
        source="dummy.wav",
        output_dir=str(tmp_path / "out"),
        models_dir=str(empty_models),
        authorized=False,
    )
    assert res["status"] == "setup_required"
