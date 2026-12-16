#!/usr/bin/env python3
"""Cloud cinematic 3-stem audio separation helper (Kaggle GPU: Bandit-v2 DnR v3 + BS-RoFormer).

Generates a self-contained private Kaggle GPU notebook that runs:
  1. Bandit-v2 Multilingual (DnR v3, 48 kHz) -> native Speech / SFX / Music 3-stem separation
  2. BS-RoFormer (model_bs_roformer_ep_317_sdr_12.9755.ckpt, SDR 12.98 dB) -> vocal cleanup on Speech stem

Also provides a studio-grade 3-stem mixer (`mix-stems`) with NaN-safe automatic speech-triggered
BGM sidechain ducking and optional zero-reencode lossless video remuxing.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES = 1_000_000
TARGET_SAMPLE_RATE = 48_000
DEFAULT_OPUS_BITRATE = 128_000


def _encode_audio_to_opus_b64(
    source: str,
    start: float | None = None,
    end: float | None = None,
    bitrate: int = DEFAULT_OPUS_BITRATE,
) -> tuple[str, int, float]:
    import av
    import numpy as np

    chunks: list[np.ndarray] = []
    with av.open(source) as ic:
        audio_streams = [s for s in ic.streams if s.type == "audio"]
        if not audio_streams:
            raise ValueError(f"No audio stream found in {source}")
        ist = audio_streams[0]
        res = av.AudioResampler(format="fltp", layout="stereo", rate=TARGET_SAMPLE_RATE)
        for frame in ic.decode(ist):
            for r in res.resample(frame):
                chunks.append(r.to_ndarray())

    if not chunks:
        raise ValueError(f"Decoded zero audio samples from {source}")

    full = np.concatenate(chunks, axis=1).T.astype(np.float32)
    s0 = int(round((start or 0.0) * TARGET_SAMPLE_RATE))
    s1 = int(round(end * TARGET_SAMPLE_RATE)) if end is not None else len(full)
    s0 = max(0, min(s0, len(full)))
    s1 = max(s0, min(s1, len(full)))
    sliced = full[s0:s1]
    duration_seconds = len(sliced) / float(TARGET_SAMPLE_RATE)
    if duration_seconds <= 0.0:
        raise ValueError("Selected audio region has zero duration")

    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tf:
        tmp_ogg = tf.name
    try:
        with av.open(tmp_ogg, mode="w", format="ogg") as oc:
            ost = oc.add_stream("libopus", rate=TARGET_SAMPLE_RATE)
            ost.bit_rate = bitrate
            ost.layout = "stereo"
            frame_size = 960
            for offset in range(0, len(sliced), frame_size):
                block = sliced[offset : offset + frame_size]
                if len(block) < frame_size:
                    pad = np.zeros((frame_size - len(block), 2), dtype=np.float32)
                    block = np.vstack([block, pad])
                af = av.AudioFrame.from_ndarray(
                    np.ascontiguousarray(block.T), format="fltp", layout="stereo"
                )
                af.sample_rate = TARGET_SAMPLE_RATE
                af.pts = offset
                for pkt in ost.encode(af):
                    oc.mux(pkt)
            for pkt in ost.encode(None):
                oc.mux(pkt)
        opus_bytes = Path(tmp_ogg).read_bytes()
    finally:
        if os.path.exists(tmp_ogg):
            os.remove(tmp_ogg)

    b64_str = base64.b64encode(opus_bytes).decode("ascii")
    return b64_str, len(opus_bytes), duration_seconds


def build_kaggle_notebook(
    b64_ogg: str,
    model_preset: str = "cinematic_ensemble",
    roformer_checkpoint: str = "model_bs_roformer_ep_317_sdr_12.9755.ckpt",
) -> dict[str, Any]:
    """Build the 4-cell Kaggle GPU notebook dict for Bandit-v2 DnR v3 (+ optional BS-RoFormer)."""
    use_roformer = model_preset != "bandit_v2_only"

    cell1 = (
        "import os, base64, subprocess, sys, time, glob, json, shutil\n"
        "import numpy as np\n\n"
        "t0 = time.time()\n"
        'for d in ["/kaggle/working/bandit_in", "/kaggle/working/bandit_out", '
        '"/kaggle/working/roformer_out", "/kaggle/working/final_stems", "/kaggle/working/models"]:\n'
        "    os.makedirs(d, exist_ok=True)\n\n"
        f'B64_OGG = "{b64_ogg}"\n'
        'in_ogg = "/kaggle/working/input_48k.ogg"\n'
        'with open(in_ogg, "wb") as f:\n'
        "    f.write(base64.b64decode(B64_OGG))\n"
        'print(f"Decoded input OGG: {os.path.getsize(in_ogg)/1024:.1f} KB")\n'
    )

    deps = "soundfile pyyaml ml-collections omegaconf einops rotary-embedding-torch librosa tqdm"
    if use_roformer:
        deps += " onnxruntime audio-separator"

    cell2 = (
        "import torch\n"
        'print("PyTorch:", torch.__version__, "CUDA:", torch.cuda.is_available(), '
        'torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU")\n\n'
        "def run(cmd):\n"
        '    print(">>>", cmd, flush=True)\n'
        "    r = subprocess.run(cmd, shell=True)\n"
        "    if r.returncode != 0:\n"
        '        raise RuntimeError(f"Command failed ({r.returncode}): {cmd}")\n\n'
        f'run("pip install -q {deps}")\n\n'
        'in_wav = "/kaggle/working/bandit_in/input_48k.wav"\n'
        'run(f"ffmpeg -y -v error -i {in_ogg} -ar 48000 -ac 2 -c:a pcm_s24le {in_wav}")\n'
        "import soundfile as sf\n"
        "data, sr = sf.read(in_wav)\n"
        'print(f"Prepared 48kHz WAV: shape={data.shape}, sr={sr}, dur={len(data)/sr:.3f}s")\n'
    )

    cell3 = (
        "# Stage 1: Bandit-v2 Multilingual (DnR v3) 3-Stem Cinematic Separation (Speech / SFX / Music)\n"
        'if not os.path.exists("/kaggle/working/MSST"):\n'
        '    run("git clone --depth 1 https://github.com/ZFTurbo/Music-Source-Separation-Training.git /kaggle/working/MSST")\n\n'
        'bandit_ckpt = "/kaggle/working/models/bandit_v2_multi.ckpt"\n'
        'bandit_cfg = "/kaggle/working/models/bandit_v2_multi_config.yaml"\n\n'
        "if not os.path.exists(bandit_ckpt):\n"
        '    run(f"curl -L --fail --retry 3 -o {bandit_ckpt} '
        "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bandit_v2/bandit_v2_multi.ckpt "
        '|| curl -L --fail --retry 3 -o {bandit_ckpt} '
        'https://zenodo.org/records/12701995/files/checkpoint-multi.ckpt")\n'
        "if not os.path.exists(bandit_cfg):\n"
        '    run(f"curl -L --fail --retry 3 -o {bandit_cfg} '
        "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bandit_v2/bandit_v2_multi_config.yaml "
        '|| curl -L --fail --retry 3 -o {bandit_cfg} '
        'https://huggingface.co/Politrees/UVR_resources/resolve/main/Bandit_models/config_dnr_bandit_v2_mus64.yaml")\n\n'
        'run(f"python /kaggle/working/MSST/inference.py --model_type bandit_v2 '
        "--config_path {bandit_cfg} --start_check_point {bandit_ckpt} "
        '--input_folder /kaggle/working/bandit_in --store_dir /kaggle/working/bandit_out --device_ids 0")\n'
        'print("Bandit outputs:", sorted(glob.glob("/kaggle/working/bandit_out/**/*", recursive=True)))\n'
    )

    roformer_block = (
        "from audio_separator.separator import Separator\n"
        'sep = Separator(output_dir="/kaggle/working/roformer_out", output_format="WAV", model_file_dir="/kaggle/working/models")\n'
        f'sep.load_model(model_filename="{roformer_checkpoint}")\n'
        "roformer_outputs = sep.separate(speech_wav)\n"
        "roformer_vocals = None\n"
        "for p in roformer_outputs:\n"
        '    full_p = p if os.path.isabs(p) else os.path.join("/kaggle/working/roformer_out", p)\n'
        '    if "vocal" in os.path.basename(full_p).lower():\n'
        "        roformer_vocals = full_p\n"
        "        break\n"
        'assert roformer_vocals is not None, f"Could not find vocals in {roformer_outputs}"\n'
        "sp_roformer, sr_r = sf.read(roformer_vocals)\n"
        "sp_r = match_sr_len(sp_roformer, sr_r, sr0, N)\n"
    ) if use_roformer else "sp_r = sp_b.copy()\n"

    cell4 = (
        'all_bandit = glob.glob("/kaggle/working/bandit_out/**/*.wav", recursive=True)\n'
        'speech_files = [p for p in all_bandit if "speech" in os.path.basename(p).lower()]\n'
        'sfx_files = [p for p in all_bandit if ("sfx" in os.path.basename(p).lower() or "effect" in os.path.basename(p).lower())]\n'
        'music_files = [p for p in all_bandit if "music" in os.path.basename(p).lower()]\n'
        'assert speech_files and sfx_files and music_files, f"Missing stems in {all_bandit}"\n'
        "speech_wav, sfx_wav, music_wav = speech_files[0], sfx_files[0], music_files[0]\n\n"
        "orig_data, sr0 = sf.read(in_wav)\n"
        "sp_bandit, sr_b = sf.read(speech_wav)\n"
        "sfx_data, sr_s = sf.read(sfx_wav)\n"
        "mus_data, sr_m = sf.read(music_wav)\n\n"
        "import librosa\n"
        "def match_sr_len(arr, src_sr, dst_sr, n):\n"
        "    if arr.ndim == 1:\n"
        "        arr = np.stack([arr, arr], axis=1)\n"
        "    if src_sr != dst_sr:\n"
        "        arr = librosa.resample(arr.T, orig_sr=src_sr, target_sr=dst_sr).T\n"
        "    if len(arr) > n:\n"
        "        arr = arr[:n]\n"
        "    elif len(arr) < n:\n"
        "        arr = np.vstack([arr, np.zeros((n - len(arr), arr.shape[1]), dtype=arr.dtype)])\n"
        "    return arr.astype(np.float32)\n\n"
        "N = len(orig_data)\n"
        "sp_b = match_sr_len(sp_bandit, sr_b, sr0, N)\n"
        "sfx_a = match_sr_len(sfx_data, sr_s, sr0, N)\n"
        "mus_a = match_sr_len(mus_data, sr_m, sr0, N)\n"
        f"{roformer_block}\n"
        "clean_bandit = np.clip(sp_b + sfx_a, -0.999, 0.999)\n"
        "clean_ensemble = np.clip(sp_r + sfx_a, -0.999, 0.999)\n\n"
        'sf.write("/kaggle/working/final_stems/speech_bandit.wav", sp_b, sr0, subtype="PCM_24")\n'
        'sf.write("/kaggle/working/final_stems/speech_roformer.wav", sp_r, sr0, subtype="PCM_24")\n'
        'sf.write("/kaggle/working/final_stems/sfx_bandit.wav", sfx_a, sr0, subtype="PCM_24")\n'
        'sf.write("/kaggle/working/final_stems/music_removed.wav", mus_a, sr0, subtype="PCM_24")\n'
        'sf.write("/kaggle/working/final_stems/clean_bandit_speech_sfx.wav", clean_bandit, sr0, subtype="PCM_24")\n'
        'sf.write("/kaggle/working/final_stems/clean_ensemble_speech_sfx.wav", clean_ensemble, sr0, subtype="PCM_24")\n\n'
        'for d in ["/kaggle/working/models", "/kaggle/working/MSST", "/kaggle/working/bandit_in", "/kaggle/working/bandit_out", "/kaggle/working/roformer_out"]:\n'
        "    shutil.rmtree(d, ignore_errors=True)\n"
        "if os.path.exists(in_ogg):\n"
        "    os.remove(in_ogg)\n\n"
        "def rms_db(x):\n"
        "    return float(20 * np.log10(np.sqrt(np.mean(x**2)) + 1e-12))\n\n"
        "report = {\n"
        f'    "model_preset": "{model_preset}",\n'
        '    "elapsed_seconds": round(time.time() - t0, 2),\n'
        '    "sample_rate": sr0,\n'
        '    "duration_seconds": round(N / sr0, 3),\n'
        '    "rms_dbfs": {\n'
        '        "original": round(rms_db(orig_data), 2),\n'
        '        "speech_bandit": round(rms_db(sp_b), 2),\n'
        '        "speech_roformer": round(rms_db(sp_r), 2),\n'
        '        "sfx_bandit": round(rms_db(sfx_a), 2),\n'
        '        "music_removed": round(rms_db(mus_a), 2),\n'
        '        "clean_bandit": round(rms_db(clean_bandit), 2),\n'
        '        "clean_ensemble": round(rms_db(clean_ensemble), 2),\n'
        "    },\n"
        "}\n"
        'with open("/kaggle/working/final_stems/report.json", "w", encoding="utf-8") as f:\n'
        "    json.dump(report, f, indent=2)\n"
        'print("DONE!", json.dumps(report, indent=2))\n'
    )

    return {
        "cells": [
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": [cell1]},
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": [cell2]},
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": [cell3]},
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": [cell4]},
        ],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.10.12"},
        },
        "nbformat": 4,
        "nbformat_minor": 4,
    }


def prepare_kaggle_kernel(
    source: str,
    output_dir: str,
    slug: str,
    start: float | None = None,
    end: float | None = None,
    model_preset: str = "cinematic_ensemble",
    bitrate: int = DEFAULT_OPUS_BITRATE,
) -> dict[str, Any]:
    if "/" not in slug:
        raise ValueError(f"Kaggle slug must be 'owner/name', got: {slug!r}")
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    b64_str, opus_bytes, duration_seconds = _encode_audio_to_opus_b64(
        source=source, start=start, end=end, bitrate=bitrate
    )
    nb = build_kaggle_notebook(b64_ogg=b64_str, model_preset=model_preset)
    nb_text = json.dumps(nb, ensure_ascii=False)
    nb_bytes = len(nb_text.encode("utf-8"))
    if nb_bytes >= KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES:
        raise ValueError(
            f"Notebook size {nb_bytes} bytes exceeds Kaggle's {KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES}-byte "
            f"source limit (duration={duration_seconds:.1f}s, bitrate={bitrate}). "
            "Split into <=42s chunks or lower --bitrate (e.g. 96000)."
        )

    nb_file = out_path / "notebook.ipynb"
    nb_file.write_text(nb_text, encoding="utf-8")

    title = slug.split("/", 1)[1]
    meta = {
        "id": slug,
        "title": title,
        "code_file": "notebook.ipynb",
        "language": "python",
        "kernel_type": "notebook",
        "is_private": True,
        "enable_gpu": True,
        "enable_tpu": False,
        "enable_internet": True,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    meta_file = out_path / "kernel-metadata.json"
    # Always write UTF-8 without BOM so Kaggle CLI / json.loads never fails on Windows.
    meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return {
        "status": "prepared",
        "folder": str(out_path),
        "slug": slug,
        "model_preset": model_preset,
        "duration_seconds": round(duration_seconds, 3),
        "opus_bytes": opus_bytes,
        "notebook_bytes": nb_bytes,
        "notebook_limit_bytes": KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES,
        "next_action": f"Push via kaggle_kernels_push(folder={str(out_path)!r}), then pull outputs with kaggle_kernels_output(ref={slug!r}).",
    }


BANDIT_CKPT_NAME = "bandit_v2_multi.ckpt"
BANDIT_CFG_NAME = "bandit_v2_multi_config.yaml"
ROFORMER_CKPT_NAME = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
BANDIT_CKPT_URLS = [
    "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bandit_v2/bandit_v2_multi.ckpt",
    "https://zenodo.org/records/12701995/files/checkpoint-multi.ckpt",
]
BANDIT_CFG_URLS = [
    "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bandit_v2/bandit_v2_multi_config.yaml",
    "https://huggingface.co/Politrees/UVR_resources/resolve/main/Bandit_models/config_dnr_bandit_v2_mus64.yaml",
]


def _default_models_dir() -> Path:
    env_dir = os.environ.get("MINIMAX_DESIGN_AUDIO_MODEL_DIR") or os.environ.get("MINIMAX_DESIGN_MODELS_DIR")
    if env_dir:
        p = Path(env_dir)
        return p if p.name == "audio-separation" else p / "audio-separation"
    return Path.home() / ".minimax-design" / "models" / "audio-separation"


def probe_local_cinematic_readiness(models_dir: str | None = None) -> dict[str, Any]:
    """Check whether local high-quality mode (Bandit-v2 DnR v3 + BS-RoFormer) can run without downloading."""
    import importlib.util

    mdir = Path(models_dir) if models_dir else _default_models_dir()
    required_pkgs = ["torch", "audio_separator", "soundfile", "librosa", "einops", "rotary_embedding_torch", "yaml"]
    missing_pkgs = [p for p in required_pkgs if importlib.util.find_spec(p) is None]

    cuda_available = False
    device_name = "cpu"
    if "torch" not in missing_pkgs:
        try:
            import torch

            cuda_available = bool(torch.cuda.is_available())
            if cuda_available:
                device_name = str(torch.cuda.get_device_name(0))
        except Exception:
            pass

    missing_models: list[str] = []
    for fname in (BANDIT_CKPT_NAME, BANDIT_CFG_NAME, ROFORMER_CKPT_NAME):
        if not (mdir / fname).is_file():
            missing_models.append(fname)

    msst_dir = mdir / "MSST"
    has_msst = (msst_dir / "inference.py").is_file()
    ready = (not missing_pkgs) and (not missing_models) and has_msst
    return {
        "status": "ready" if ready else "setup_required",
        "quality_tier": "high",
        "execution_target": "local",
        "models_dir": str(mdir),
        "cuda_available": cuda_available,
        "device": device_name,
        "missing_packages": missing_pkgs,
        "missing_models": missing_models,
        "msst_ready": has_msst,
        "estimated_download_mb": (2500 if "torch" in missing_pkgs else 0) + (1100 if missing_models else 0),
        "fast_alternative": "Use process_audio_bgm (UVR-MDX-NET-Voc_FT.onnx, ~64 MB) for fast local separation, or cloud_cinematic_sep.py prepare for free Kaggle GPU high-quality separation without local downloads.",
    }


def run_local_cinematic_separation(
    source: str,
    output_dir: str,
    model_preset: str = "cinematic_ensemble",
    models_dir: str | None = None,
    authorized: bool = False,
) -> dict[str, Any]:
    """Run Bandit-v2 DnR v3 (+ BS-RoFormer) locally on GPU/CPU with explicit download authorization & memory release."""
    import gc
    import glob
    import shutil
    import urllib.request

    status = probe_local_cinematic_readiness(models_dir=models_dir)
    if status["status"] != "ready" and not authorized:
        return status

    if status["missing_packages"]:
        return {
            **status,
            "status": "packages_required",
            "install_hint": "Install PyTorch CUDA + dependencies first: pip install torch audio-separator onnxruntime soundfile librosa einops rotary-embedding-torch pyyaml ml-collections omegaconf tqdm",
        }

    mdir = Path(status["models_dir"])
    mdir.mkdir(parents=True, exist_ok=True)
    msst_dir = mdir / "MSST"
    if not (msst_dir / "inference.py").is_file():
        subprocess.run(
            ["git", "clone", "--depth", "1", "https://github.com/ZFTurbo/Music-Source-Separation-Training.git", str(msst_dir)],
            check=True,
        )

    def _download_with_fallback(dest: Path, urls: list[str]) -> None:
        if dest.is_file() and dest.stat().st_size > 0:
            return
        last_err: Exception | None = None
        for u in urls:
            try:
                tmp = dest.with_suffix(dest.suffix + ".part")
                urllib.request.urlretrieve(u, str(tmp))
                tmp.replace(dest)
                return
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Failed to download {dest.name}: {last_err}")

    _download_with_fallback(mdir / BANDIT_CKPT_NAME, BANDIT_CKPT_URLS)
    _download_with_fallback(mdir / BANDIT_CFG_NAME, BANDIT_CFG_URLS)

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    work_in = out_path / "_tmp_bandit_in"
    work_bandit = out_path / "_tmp_bandit_out"
    work_roformer = out_path / "_tmp_roformer_out"
    for d in (work_in, work_bandit, work_roformer):
        d.mkdir(parents=True, exist_ok=True)

    import av
    import librosa
    import numpy as np
    import soundfile as sf
    import torch

    try:
        chunks = []
        with av.open(source) as ic:
            st = next(s for s in ic.streams if s.type == "audio")
            res = av.AudioResampler(format="fltp", layout="stereo", rate=TARGET_SAMPLE_RATE)
            for frame in ic.decode(st):
                for r in res.resample(frame):
                    chunks.append(r.to_ndarray())
        orig = np.concatenate(chunks, axis=1).T.astype(np.float32)
        in_wav = work_in / "input_48k.wav"
        sf.write(str(in_wav), orig, TARGET_SAMPLE_RATE, subtype="PCM_24")

        cmd = [
            sys.executable,
            str(msst_dir / "inference.py"),
            "--model_type",
            "bandit_v2",
            "--config_path",
            str(mdir / BANDIT_CFG_NAME),
            "--start_check_point",
            str(mdir / BANDIT_CKPT_NAME),
            "--input_folder",
            str(work_in),
            "--store_dir",
            str(work_bandit),
        ]
        if torch.cuda.is_available():
            cmd.extend(["--device_ids", "0"])
        else:
            cmd.append("--force_cpu")
        subprocess.run(cmd, check=True)

        all_bandit = glob.glob(str(work_bandit / "**" / "*.wav"), recursive=True)
        speech_wav = next(p for p in all_bandit if "speech" in Path(p).name.lower())
        sfx_wav = next(p for p in all_bandit if ("sfx" in Path(p).name.lower() or "effect" in Path(p).name.lower()))
        music_wav = next(p for p in all_bandit if "music" in Path(p).name.lower())

        def _align(p: str) -> np.ndarray:
            arr, sr_in = sf.read(p, always_2d=True)
            if sr_in != TARGET_SAMPLE_RATE:
                arr = librosa.resample(arr.T, orig_sr=sr_in, target_sr=TARGET_SAMPLE_RATE).T
            if len(arr) > len(orig):
                arr = arr[: len(orig)]
            elif len(arr) < len(orig):
                arr = np.vstack([arr, np.zeros((len(orig) - len(arr), arr.shape[1]), dtype=arr.dtype)])
            return arr.astype(np.float32)

        sp_b = _align(speech_wav)
        sfx_a = _align(sfx_wav)
        mus_a = _align(music_wav)

        if model_preset != "bandit_v2_only":
            from audio_separator.separator import Separator

            sep = Separator(output_dir=str(work_roformer), output_format="WAV", model_file_dir=str(mdir))
            sep.load_model(model_filename=ROFORMER_CKPT_NAME)
            rf_outs = sep.separate(speech_wav)
            rf_voc = next(
                (p if os.path.isabs(p) else str(work_roformer / p))
                for p in rf_outs
                if "vocal" in Path(p).name.lower()
            )
            sp_r = _align(rf_voc)
            del sep
        else:
            sp_r = sp_b.copy()

        stems_dir = out_path / "final_stems"
        stems_dir.mkdir(parents=True, exist_ok=True)
        sf.write(str(stems_dir / "speech_bandit.wav"), sp_b, TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "speech_roformer.wav"), sp_r, TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "sfx_bandit.wav"), sfx_a, TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "music_removed.wav"), mus_a, TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "clean_ensemble_speech_sfx.wav"), np.clip(sp_r + sfx_a, -0.999, 0.999), TARGET_SAMPLE_RATE, subtype="PCM_24")

        return {
            "status": "completed",
            "quality_tier": "high",
            "execution_target": "local",
            "device": status["device"],
            "model_preset": model_preset,
            "stems_dir": str(stems_dir),
            "outputs": {
                "speech": str(stems_dir / "speech_roformer.wav"),
                "sfx": str(stems_dir / "sfx_bandit.wav"),
                "music_removed": str(stems_dir / "music_removed.wav"),
                "clean_ensemble": str(stems_dir / "clean_ensemble_speech_sfx.wav"),
            },
        }
    finally:
        for d in (work_in, work_bandit, work_roformer):
            shutil.rmtree(d, ignore_errors=True)
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()


def mix_cinematic_stems(
    speech_path: str,
    sfx_path: str,
    output_wav: str,
    bgm_path: str | None = None,
    speech_gain_db: float = 6.5,
    sfx_gain_db: float = 1.5,
    bgm_gain_db: float = -10.0,
    bgm_start: float = 0.0,
    bgm_fade_in: float = 0.3,
    bgm_fade_out: float = 1.2,
    duck_db: float = -3.5,
    source_video: str | None = None,
    output_video: str | None = None,
) -> dict[str, Any]:
    import av
    import numpy as np
    import soundfile as sf
    from scipy.ndimage import uniform_filter1d

    sp, sr = sf.read(speech_path, always_2d=True)
    sfx, sr_sfx = sf.read(sfx_path, always_2d=True)
    if sr_sfx != sr:
        raise ValueError(f"Sample rate mismatch: speech={sr}, sfx={sr_sfx}")

    n = len(sp)
    if len(sfx) > n:
        sfx = sfx[:n]
    elif len(sfx) < n:
        sfx = np.vstack([sfx, np.zeros((n - len(sfx), sfx.shape[1]), dtype=sfx.dtype)])

    sp_f = sp.astype(np.float32)
    sfx_f = sfx.astype(np.float32)

    mix = sp_f * (10.0 ** (speech_gain_db / 20.0)) + sfx_f * (10.0 ** (sfx_gain_db / 20.0))

    if bgm_path:
        chunks: list[np.ndarray] = []
        with av.open(bgm_path) as ic:
            st = next(s for s in ic.streams if s.type == "audio")
            res = av.AudioResampler(format="fltp", layout="stereo", rate=sr)
            for frame in ic.decode(st):
                for r in res.resample(frame):
                    chunks.append(r.to_ndarray())
        bgm_full = np.concatenate(chunks, axis=1).T.astype(np.float32)
        start_s = max(0, int(round(bgm_start * sr)))
        bgm = bgm_full[start_s:]
        if len(bgm) == 0:
            raise ValueError(f"bgm_start={bgm_start}s exceeds BGM length")
        if len(bgm) < n:
            reps = (n // len(bgm)) + 1
            bgm = np.tile(bgm, (reps, 1))[:n]
        else:
            bgm = bgm[:n].copy()

        fi = min(n, max(0, int(round(bgm_fade_in * sr))))
        fo = min(n, max(0, int(round(bgm_fade_out * sr))))
        if fi > 0:
            bgm[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
        if fo > 0:
            bgm[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]

        # NaN-safe automatic speech-triggered sidechain ducking
        if duck_db < 0.0:
            win = max(1, int(round(0.25 * sr)))
            sp_pow = uniform_filter1d(np.mean(sp_f * sp_f, axis=1), size=win)
            sp_env = np.sqrt(np.maximum(0.0, sp_pow))
            sp_db = 20.0 * np.log10(sp_env + 1e-9)
            duck_amount = np.clip((sp_db - (-42.0)) / 12.0, 0.0, 1.0)
            duck_gain = (10.0 ** (duck_db * duck_amount / 20.0)).astype(np.float32)[:, None]
        else:
            duck_gain = 1.0

        mix = mix + bgm * (10.0 ** (bgm_gain_db / 20.0)) * duck_gain

    peak = float(np.max(np.abs(mix)))
    if not np.isfinite(peak):
        raise RuntimeError("Non-finite audio sample detected during mix")
    if peak > 0.96:
        mix *= 0.96 / peak

    out_wav_path = Path(output_wav)
    out_wav_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_wav_path), mix, sr, subtype="PCM_24")

    rms_db = float(20.0 * np.log10(np.sqrt(np.mean(mix * mix)) + 1e-12))
    peak_db = float(20.0 * np.log10(float(np.max(np.abs(mix))) + 1e-12))
    result: dict[str, Any] = {
        "status": "completed",
        "output_wav": str(out_wav_path),
        "sample_rate": sr,
        "duration_seconds": round(n / float(sr), 3),
        "rms_dbfs": round(rms_db, 2),
        "peak_dbfs": round(peak_db, 2),
        "speech_gain_db": speech_gain_db,
        "sfx_gain_db": sfx_gain_db,
        "bgm_gain_db": bgm_gain_db if bgm_path else None,
        "duck_db": duck_db if bgm_path else None,
    }

    if source_video and output_video:
        fast_media = (
            Path(__file__).resolve().parents[2]
            / "edit-from-source"
            / "scripts"
            / "fast_media.py"
        )
        cmd = [sys.executable, "-X", "utf8", "-B", str(fast_media), "remux-audio", source_video, str(out_wav_path), output_video]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        result["output_video"] = output_video
        result["video_reencoded"] = False
        result["remux_stdout"] = proc.stdout.strip()

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kaggle GPU cinematic 3-stem audio separation helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="Prepare a private Kaggle GPU notebook for Bandit-v2 + BS-RoFormer")
    p_prep.add_argument("source", help="Source audio or video file")
    p_prep.add_argument("output_dir", help="Directory to write notebook.ipynb and kernel-metadata.json")
    p_prep.add_argument("--slug", required=True, help="Kaggle kernel slug: owner/name")
    p_prep.add_argument("--start", type=float, default=None)
    p_prep.add_argument("--end", type=float, default=None)
    p_prep.add_argument("--model-preset", choices=["cinematic_ensemble", "bandit_v2_only"], default="cinematic_ensemble")
    p_prep.add_argument("--bitrate", type=int, default=DEFAULT_OPUS_BITRATE)

    p_loc = sub.add_parser("run-local", help="Run Bandit-v2 + BS-RoFormer locally on GPU/CPU (high-quality mode)")
    p_loc.add_argument("source", help="Source audio or video file")
    p_loc.add_argument("output_dir", help="Directory to write final_stems/")
    p_loc.add_argument("--model-preset", choices=["cinematic_ensemble", "bandit_v2_only"], default="cinematic_ensemble")
    p_loc.add_argument("--models-dir", default=None)
    p_loc.add_argument("--authorized", action="store_true", help="Authorize downloading missing checkpoints (~1.1 GB)")

    p_probe = sub.add_parser("probe-local", help="Check local high-quality separation readiness without downloading")
    p_probe.add_argument("--models-dir", default=None)

    p_mix = sub.add_parser("mix-stems", help="Mix Bandit-v2/BS-RoFormer speech + sfx + continuous BGM")
    p_mix.add_argument("--speech", required=True)
    p_mix.add_argument("--sfx", required=True)
    p_mix.add_argument("--output-wav", required=True)
    p_mix.add_argument("--bgm", default=None)
    p_mix.add_argument("--speech-gain-db", type=float, default=6.5)
    p_mix.add_argument("--sfx-gain-db", type=float, default=1.5)
    p_mix.add_argument("--bgm-gain-db", type=float, default=-10.0)
    p_mix.add_argument("--bgm-start", type=float, default=0.0)
    p_mix.add_argument("--bgm-fade-in", type=float, default=0.3)
    p_mix.add_argument("--bgm-fade-out", type=float, default=1.2)
    p_mix.add_argument("--duck-db", type=float, default=-3.5)
    p_mix.add_argument("--source-video", default=None)
    p_mix.add_argument("--output-video", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "prepare":
        res = prepare_kaggle_kernel(
            source=args.source,
            output_dir=args.output_dir,
            slug=args.slug,
            start=args.start,
            end=args.end,
            model_preset=args.model_preset,
            bitrate=args.bitrate,
        )
    elif args.cmd == "probe-local":
        res = probe_local_cinematic_readiness(models_dir=args.models_dir)
    elif args.cmd == "run-local":
        res = run_local_cinematic_separation(
            source=args.source,
            output_dir=args.output_dir,
            model_preset=args.model_preset,
            models_dir=args.models_dir,
            authorized=args.authorized,
        )
    else:
        res = mix_cinematic_stems(
            speech_path=args.speech,
            sfx_path=args.sfx,
            output_wav=args.output_wav,
            bgm_path=args.bgm,
            speech_gain_db=args.speech_gain_db,
            sfx_gain_db=args.sfx_gain_db,
            bgm_gain_db=args.bgm_gain_db,
            bgm_start=args.bgm_start,
            bgm_fade_in=args.bgm_fade_in,
            bgm_fade_out=args.bgm_fade_out,
            duck_db=args.duck_db,
            source_video=args.source_video,
            output_video=args.output_video,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
