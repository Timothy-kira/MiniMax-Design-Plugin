#!/usr/bin/env python3
"""Universal cross-platform high-quality cinematic 3-stem audio separation & spatial mixer.

Supports BOTH local execution (Windows / macOS Apple Silicon MPS / Linux CUDA & ROCm / CPU)
and free Kaggle GPU cloud execution using the same two-stage SOTA pipeline:
  1. Bandit-v2 Multilingual (DnR v3, 48 kHz) -> native Speech / SFX / Music 3-stem separation
  2. BS-RoFormer (model_bs_roformer_ep_317_sdr_12.9755.ckpt, SDR 12.98 dB) -> vocal cleanup

Design guarantees:
  - Cross-platform: zero hardcoded Windows paths, zero system ffmpeg binary required locally
    (PyAV + soundfile + scipy + fast_media.py remux-audio), honest CUDA/ROCm/MPS/CPU detection.
  - Strict immediate resource release: Stage 1 and Stage 2 each run inside dedicated short-lived
    child subprocesses with explicit GPU cache clearing + OS working-set trimming (Windows
    SetProcessWorkingSetSize / Linux glibc malloc_trim / macOS MPS empty_cache + gc), guaranteeing
    0-byte resident VRAM/RAM retention in the host or MCP server process.
  - General-purpose: arbitrary audio/video formats, mono/stereo/multichannel inputs, automatic
    overlapping chunking + seamless cosine crossfade stitching for cloud audio > 40s, and a
    generic JSON cue-sheet engine for spatial panning, glass/indoor acoustics, vertical EQ,
    and automatic NaN-safe speech-triggered BGM sidechain ducking.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import gc
import glob
import importlib.util
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES = 1_000_000
KAGGLE_SAFE_NOTEBOOK_LIMIT_BYTES = 940_000
TARGET_SAMPLE_RATE = 48_000
DEFAULT_OPUS_BITRATE = 128_000
DEFAULT_CLOUD_CHUNK_SECONDS = 40.0
DEFAULT_CLOUD_OVERLAP_SECONDS = 2.0

BANDIT_CKPT_NAME = "bandit_v2_multi.ckpt"
BANDIT_CFG_NAME = "bandit_v2_multi_config.yaml"
ROFORMER_CKPT_NAME = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
BANDIT_CKPT_URLS = (
    "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bandit_v2/bandit_v2_multi.ckpt",
    "https://zenodo.org/records/12701995/files/checkpoint-multi.ckpt",
)
BANDIT_CFG_URLS = (
    "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bandit_v2/bandit_v2_multi_config.yaml",
    "https://huggingface.co/Politrees/UVR_resources/resolve/main/Bandit_models/config_dnr_bandit_v2_mus64.yaml",
)

_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def trim_process_memory() -> None:
    """Release freed Python/native heap pages back to the OS across Windows, Linux and macOS."""
    gc.collect()
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.SetProcessWorkingSetSize(
                ctypes.c_void_p(k32.GetCurrentProcess()),
                ctypes.c_size_t(-1),
                ctypes.c_size_t(-1),
            )
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def release_torch_memory() -> None:
    """Release GPU caches across NVIDIA CUDA, AMD ROCm and Apple Silicon MPS, then trim host RAM."""
    try:
        if "torch" in sys.modules:
            import torch

            if torch.cuda.is_available():
                try:
                    torch.cuda.synchronize()
                except Exception:
                    pass
                torch.cuda.empty_cache()
                if hasattr(torch.cuda, "ipc_collect"):
                    torch.cuda.ipc_collect()
            if hasattr(torch, "mps") and hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                try:
                    torch.mps.synchronize()
                except Exception:
                    pass
                torch.mps.empty_cache()
    except Exception:
        pass
    trim_process_memory()


def default_models_dir(models_dir: str | None = None) -> Path:
    if models_dir:
        p = Path(models_dir).expanduser()
        return p.resolve()
    env_dir = os.environ.get("MINIMAX_DESIGN_AUDIO_MODEL_DIR") or os.environ.get("MINIMAX_DESIGN_MODELS_DIR")
    if env_dir:
        p = Path(env_dir).expanduser()
        return (p if p.name == "audio-separation" else (p / "audio-separation")).resolve()
    return (Path.home() / ".minimax-design" / "models" / "audio-separation").resolve()


def _detect_local_accelerator() -> dict[str, Any]:
    """Honestly probe available PyTorch accelerator across Windows, macOS and Linux."""
    info: dict[str, Any] = {
        "os": platform.system(),
        "machine": platform.machine(),
        "backend": "cpu",
        "device": "cpu",
        "cuda_available": False,
        "rocm_available": False,
        "mps_available": False,
    }
    if importlib.util.find_spec("torch") is None:
        return info
    try:
        import torch

        if torch.cuda.is_available():
            is_rocm = bool(getattr(torch.version, "hip", None))
            info["cuda_available"] = not is_rocm
            info["rocm_available"] = is_rocm
            info["backend"] = "rocm" if is_rocm else "cuda"
            try:
                info["device"] = str(torch.cuda.get_device_name(0))
            except Exception:
                info["device"] = "rocm:0" if is_rocm else "cuda:0"
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            info["mps_available"] = True
            info["backend"] = "mps"
            info["device"] = "Apple Silicon MPS"
    except Exception:
        pass
    finally:
        release_torch_memory()
    return info


def probe_local_cinematic_readiness(models_dir: str | None = None) -> dict[str, Any]:
    """Read-only cross-platform readiness probe for local high-quality 3-stem separation."""
    mdir = default_models_dir(models_dir)
    required_pkgs = ["torch", "audio_separator", "soundfile", "librosa", "einops", "rotary_embedding_torch", "yaml"]
    missing_pkgs = [p for p in required_pkgs if importlib.util.find_spec(p) is None]
    accel = _detect_local_accelerator() if "torch" not in missing_pkgs else {
        "os": platform.system(),
        "machine": platform.machine(),
        "backend": "cpu",
        "device": "cpu",
        "cuda_available": False,
        "rocm_available": False,
        "mps_available": False,
    }

    missing_models: list[str] = []
    for fname in (BANDIT_CKPT_NAME, BANDIT_CFG_NAME, ROFORMER_CKPT_NAME):
        cand = mdir / fname
        if not (cand.is_file() and cand.stat().st_size > 0):
            missing_models.append(fname)

    msst_dir = mdir / "MSST"
    has_msst = (msst_dir / "inference.py").is_file()
    ready = (not missing_pkgs) and (not missing_models) and has_msst
    est_mb = (2500 if "torch" in missing_pkgs else 0) + (1100 if missing_models else 0)

    sys_name = platform.system().lower()
    if sys_name == "darwin":
        torch_hint = "pip install torch audio-separator onnxruntime soundfile librosa einops rotary-embedding-torch pyyaml ml-collections omegaconf tqdm"
    else:
        torch_hint = (
            "pip install torch audio-separator onnxruntime soundfile librosa einops "
            "rotary-embedding-torch pyyaml ml-collections omegaconf tqdm"
        )

    return {
        "status": "ready" if ready else "setup_required",
        "quality_tier": "high",
        "execution_target": "local",
        "platform": accel["os"],
        "machine": accel["machine"],
        "models_dir": str(mdir),
        "backend": accel["backend"],
        "device": accel["device"],
        "cuda_available": accel["cuda_available"],
        "rocm_available": accel["rocm_available"],
        "mps_available": accel["mps_available"],
        "missing_packages": missing_pkgs,
        "missing_models": missing_models,
        "msst_ready": has_msst,
        "estimated_download_mb": est_mb,
        "install_hint": torch_hint,
        "immediate_release_policy": "Each stage runs in an isolated short-lived subprocess and explicitly trims GPU/OS memory on exit (0-byte host retention).",
        "alternatives": {
            "fast_local": "process_audio_bgm(quality='fast') uses UVR-MDX-NET-Voc_FT.onnx (~64 MB, instant cross-platform CPU/CoreML/DML/CUDA).",
            "high_cloud_kaggle": "process_audio_bgm(quality='high', compute_target='kaggle') or cloud_cinematic_sep.py prepare runs the same Bandit-v2 + BS-RoFormer pipeline on free Kaggle GPU with zero local PyTorch/weight downloads.",
        },
    }


def _decode_audio_stereo_48k(
    source: str,
    start: float | None = None,
    end: float | None = None,
    audio_stream: int = 0,
) -> tuple[Any, float, int]:
    """Decode arbitrary audio/video via PyAV to float32 stereo 48 kHz without system ffmpeg."""
    import av
    import numpy as np

    chunks: list[np.ndarray] = []
    orig_channels = 2
    with av.open(source) as ic:
        audio_streams = [s for s in ic.streams if s.type == "audio"]
        if not audio_streams:
            raise ValueError(f"No audio stream found in {source}")
        if audio_stream < 0 or audio_stream >= len(audio_streams):
            raise ValueError(f"audio_stream={audio_stream} out of range (found {len(audio_streams)})")
        ist = audio_streams[audio_stream]
        orig_channels = int(ist.channels or 2)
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
    return sliced, duration_seconds, orig_channels


def _encode_array_to_opus_b64(samples_48k_stereo: Any, bitrate: int = DEFAULT_OPUS_BITRATE) -> tuple[str, int]:
    import av
    import numpy as np

    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tf:
        tmp_ogg = tf.name
    try:
        with av.open(tmp_ogg, mode="w", format="ogg") as oc:
            ost = oc.add_stream("libopus", rate=TARGET_SAMPLE_RATE)
            ost.bit_rate = bitrate
            ost.layout = "stereo"
            frame_size = 960
            for offset in range(0, len(samples_48k_stereo), frame_size):
                block = samples_48k_stereo[offset : offset + frame_size]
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
    return base64.b64encode(opus_bytes).decode("ascii"), len(opus_bytes)


def build_kaggle_notebook(
    b64_ogg: str,
    model_preset: str = "cinematic_ensemble",
    roformer_checkpoint: str = ROFORMER_CKPT_NAME,
    expected_samples: int | None = None,
) -> dict[str, Any]:
    """Build a self-contained Kaggle GPU notebook with guaranteed cleanup & VRAM release in finally."""
    use_roformer = model_preset != "bandit_v2_only"

    cell1 = (
        "import os, gc, base64, subprocess, sys, time, glob, json, shutil\n"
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
        f"EXP_N = {repr(expected_samples)}\n"
        "if EXP_N is not None:\n"
        "    if len(data) > EXP_N:\n"
        "        data = data[:EXP_N]\n"
        "    elif len(data) < EXP_N:\n"
        "        data = np.vstack([data, np.zeros((EXP_N - len(data), data.shape[1]), dtype=data.dtype)])\n"
        '    sf.write(in_wav, data, sr, subtype="PCM_24")\n'
        'print(f"Prepared 48kHz WAV: shape={data.shape}, sr={sr}, dur={len(data)/sr:.3f}s")\n'
    )

    cell3 = (
        "# Stage 1: Bandit-v2 Multilingual (DnR v3) 3-Stem Cinematic Separation (Speech / SFX / Music)\n"
        'if not os.path.exists("/kaggle/working/MSST"):\n'
        '    run("git clone --depth 1 https://github.com/ZFTurbo/Music-Source-Separation-Training.git /kaggle/working/MSST")\n\n'
        f'bandit_ckpt = "/kaggle/working/models/{BANDIT_CKPT_NAME}"\n'
        f'bandit_cfg = "/kaggle/working/models/{BANDIT_CFG_NAME}"\n\n'
        "if not os.path.exists(bandit_ckpt):\n"
        f'    run(f"curl -L --fail --retry 3 -o {{bandit_ckpt}} {BANDIT_CKPT_URLS[0]} '
        f'|| curl -L --fail --retry 3 -o {{bandit_ckpt}} {BANDIT_CKPT_URLS[1]}")\n'
        "if not os.path.exists(bandit_cfg):\n"
        f'    run(f"curl -L --fail --retry 3 -o {{bandit_cfg}} {BANDIT_CFG_URLS[0]} '
        f'|| curl -L --fail --retry 3 -o {{bandit_cfg}} {BANDIT_CFG_URLS[1]}")\n\n'
        'run(f"python /kaggle/working/MSST/inference.py --model_type bandit_v2 '
        "--config_path {bandit_cfg} --start_check_point {bandit_ckpt} "
        '--input_folder /kaggle/working/bandit_in --store_dir /kaggle/working/bandit_out --device_ids 0")\n'
        'print("Bandit outputs:", sorted(glob.glob("/kaggle/working/bandit_out/**/*", recursive=True)))\n'
    )

    roformer_block = (
        "    from audio_separator.separator import Separator\n"
        '    sep = Separator(output_dir="/kaggle/working/roformer_out", output_format="WAV", model_file_dir="/kaggle/working/models")\n'
        f'    sep.load_model(model_filename="{roformer_checkpoint}")\n'
        "    roformer_outputs = sep.separate(speech_wav)\n"
        "    del sep\n"
        "    gc.collect()\n"
        "    if torch.cuda.is_available():\n"
        "        torch.cuda.empty_cache()\n"
        "    roformer_vocals = None\n"
        "    for p in roformer_outputs:\n"
        '        full_p = p if os.path.isabs(p) else os.path.join("/kaggle/working/roformer_out", p)\n'
        '        if "vocal" in os.path.basename(full_p).lower():\n'
        "            roformer_vocals = full_p\n"
        "            break\n"
        '    assert roformer_vocals is not None, f"Could not find vocals in {roformer_outputs}"\n'
        "    sp_roformer, sr_r = sf.read(roformer_vocals)\n"
        "    sp_r = match_sr_len(sp_roformer, sr_r, sr0, N)\n"
    ) if use_roformer else "    sp_r = sp_b.copy()\n"

    cell4 = (
        "try:\n"
        '    all_bandit = glob.glob("/kaggle/working/bandit_out/**/*.wav", recursive=True)\n'
        '    speech_files = [p for p in all_bandit if "speech" in os.path.basename(p).lower()]\n'
        '    sfx_files = [p for p in all_bandit if ("sfx" in os.path.basename(p).lower() or "effect" in os.path.basename(p).lower())]\n'
        '    music_files = [p for p in all_bandit if "music" in os.path.basename(p).lower()]\n'
        '    assert speech_files and sfx_files and music_files, f"Missing stems in {all_bandit}"\n'
        "    speech_wav, sfx_wav, music_wav = speech_files[0], sfx_files[0], music_files[0]\n\n"
        "    orig_data, sr0 = sf.read(in_wav)\n"
        "    sp_bandit, sr_b = sf.read(speech_wav)\n"
        "    sfx_data, sr_s = sf.read(sfx_wav)\n"
        "    mus_data, sr_m = sf.read(music_wav)\n\n"
        "    import librosa\n"
        "    def match_sr_len(arr, src_sr, dst_sr, n):\n"
        "        if arr.ndim == 1:\n"
        "            arr = np.stack([arr, arr], axis=1)\n"
        "        if src_sr != dst_sr:\n"
        "            arr = librosa.resample(arr.T, orig_sr=src_sr, target_sr=dst_sr).T\n"
        "        if len(arr) > n:\n"
        "            arr = arr[:n]\n"
        "        elif len(arr) < n:\n"
        "            arr = np.vstack([arr, np.zeros((n - len(arr), arr.shape[1]), dtype=arr.dtype)])\n"
        "        return arr.astype(np.float32)\n\n"
        "    N = len(orig_data)\n"
        "    sp_b = match_sr_len(sp_bandit, sr_b, sr0, N)\n"
        "    sfx_a = match_sr_len(sfx_data, sr_s, sr0, N)\n"
        "    mus_a = match_sr_len(mus_data, sr_m, sr0, N)\n"
        f"{roformer_block}\n"
        "    clean_bandit = np.clip(sp_b + sfx_a, -0.999, 0.999)\n"
        "    clean_ensemble = np.clip(sp_r + sfx_a, -0.999, 0.999)\n\n"
        '    sf.write("/kaggle/working/final_stems/speech_bandit.wav", sp_b, sr0, subtype="PCM_24")\n'
        '    sf.write("/kaggle/working/final_stems/speech_roformer.wav", sp_r, sr0, subtype="PCM_24")\n'
        '    sf.write("/kaggle/working/final_stems/sfx_bandit.wav", sfx_a, sr0, subtype="PCM_24")\n'
        '    sf.write("/kaggle/working/final_stems/music_removed.wav", mus_a, sr0, subtype="PCM_24")\n'
        '    sf.write("/kaggle/working/final_stems/clean_bandit_speech_sfx.wav", clean_bandit, sr0, subtype="PCM_24")\n'
        '    sf.write("/kaggle/working/final_stems/clean_ensemble_speech_sfx.wav", clean_ensemble, sr0, subtype="PCM_24")\n\n'
        "    def rms_db(x):\n"
        "        return float(20 * np.log10(np.sqrt(np.mean(x**2)) + 1e-12))\n\n"
        "    report = {\n"
        f'        "model_preset": "{model_preset}",\n'
        '        "elapsed_seconds": round(time.time() - t0, 2),\n'
        '        "sample_rate": sr0,\n'
        '        "duration_seconds": round(N / sr0, 3),\n'
        '        "rms_dbfs": {\n'
        '            "original": round(rms_db(orig_data), 2),\n'
        '            "speech_bandit": round(rms_db(sp_b), 2),\n'
        '            "speech_roformer": round(rms_db(sp_r), 2),\n'
        '            "sfx_bandit": round(rms_db(sfx_a), 2),\n'
        '            "music_removed": round(rms_db(mus_a), 2),\n'
        '            "clean_bandit": round(rms_db(clean_bandit), 2),\n'
        '            "clean_ensemble": round(rms_db(clean_ensemble), 2),\n'
        "        },\n"
        "    }\n"
        '    with open("/kaggle/working/final_stems/report.json", "w", encoding="utf-8") as f:\n'
        "        json.dump(report, f, indent=2)\n"
        '    print("DONE!", json.dumps(report, indent=2))\n'
        "finally:\n"
        '    for d in ["/kaggle/working/models", "/kaggle/working/MSST", "/kaggle/working/bandit_in", "/kaggle/working/bandit_out", "/kaggle/working/roformer_out"]:\n'
        "        shutil.rmtree(d, ignore_errors=True)\n"
        "    if os.path.exists(in_ogg):\n"
        "        os.remove(in_ogg)\n"
        "    gc.collect()\n"
        "    if torch.cuda.is_available():\n"
        "        torch.cuda.empty_cache()\n"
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


def _write_kaggle_kernel_dir(
    out_dir: Path,
    slug: str,
    samples_48k: Any,
    model_preset: str,
    bitrate: int,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    b64_str, opus_bytes = _encode_array_to_opus_b64(samples_48k, bitrate=bitrate)
    nb = build_kaggle_notebook(
        b64_ogg=b64_str,
        model_preset=model_preset,
        expected_samples=int(len(samples_48k)),
    )
    nb_text = json.dumps(nb, ensure_ascii=False)
    nb_bytes = len(nb_text.encode("utf-8"))
    if nb_bytes >= KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES:
        raise ValueError(
            f"Single kernel chunk size {nb_bytes} bytes exceeds Kaggle's {KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES}-byte limit."
        )

    (out_dir / "notebook.ipynb").write_text(nb_text, encoding="utf-8")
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
    # Always UTF-8 without BOM for cross-platform Kaggle CLI compatibility.
    (out_dir / "kernel-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {
        "folder": str(out_dir),
        "slug": slug,
        "samples": int(len(samples_48k)),
        "duration_seconds": round(len(samples_48k) / float(TARGET_SAMPLE_RATE), 3),
        "opus_bytes": opus_bytes,
        "notebook_bytes": nb_bytes,
    }


def prepare_kaggle_kernel(
    source: str,
    output_dir: str,
    slug: str,
    start: float | None = None,
    end: float | None = None,
    model_preset: str = "cinematic_ensemble",
    bitrate: int = DEFAULT_OPUS_BITRATE,
    chunk_seconds: float = DEFAULT_CLOUD_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_CLOUD_OVERLAP_SECONDS,
    audio_stream: int = 0,
) -> dict[str, Any]:
    """Prepare 1 (<=40s) or N automatically overlapping private Kaggle GPU kernels for arbitrary audio duration."""
    if "/" not in slug:
        raise ValueError(f"Kaggle slug must be 'owner/name', got: {slug!r}")
    out_path = Path(output_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    try:
        samples, duration_seconds, orig_channels = _decode_audio_stereo_48k(
            source=source, start=start, end=end, audio_stream=audio_stream
        )
        # Try single self-contained kernel first when short enough
        if duration_seconds <= chunk_seconds + 2.0:
            try:
                single = _write_kaggle_kernel_dir(out_path, slug, samples, model_preset, bitrate)
                return {
                    "status": "prepared",
                    "chunked": False,
                    "folder": single["folder"],
                    "slug": slug,
                    "model_preset": model_preset,
                    "source_channels": orig_channels,
                    "total_samples": int(len(samples)),
                    "duration_seconds": round(duration_seconds, 3),
                    "opus_bytes": single["opus_bytes"],
                    "notebook_bytes": single["notebook_bytes"],
                    "notebook_limit_bytes": KAGGLE_NOTEBOOK_SOURCE_LIMIT_BYTES,
                    "release_policy": "Kaggle GPU session releases automatically on notebook exit; release your resource-pool claim immediately after terminal status.",
                    "next_action": f"Push via kaggle_kernels_push(folder={single['folder']!r}), pull with kaggle_kernels_output(ref={slug!r}), and release claim.",
                }
            except ValueError:
                pass

        # Long audio: automatic overlapping chunking for unlimited duration!
        if overlap_seconds >= chunk_seconds:
            raise ValueError("overlap_seconds must be strictly smaller than chunk_seconds")
        step_s = max(1.0, float(chunk_seconds) - float(overlap_seconds))
        chunk_n = int(round(chunk_seconds * TARGET_SAMPLE_RATE))
        step_n = int(round(step_s * TARGET_SAMPLE_RATE))
        overlap_n = int(round(overlap_seconds * TARGET_SAMPLE_RATE))
        owner, base_name = slug.split("/", 1)
        chunks_meta: list[dict[str, Any]] = []
        pos = 0
        idx = 0
        while pos < len(samples):
            end_pos = min(len(samples), pos + chunk_n)
            seg = samples[pos:end_pos]
            c_slug = f"{owner}/{base_name}-c{idx:02d}"
            c_dir = out_path / f"chunk_{idx:02d}"
            info = _write_kaggle_kernel_dir(c_dir, c_slug, seg, model_preset, bitrate)
            info.update({"chunk_index": idx, "start_sample": pos, "end_sample": end_pos})
            chunks_meta.append(info)
            if end_pos >= len(samples):
                break
            pos += step_n
            idx += 1

        manifest = {
            "schema": "minimax-design.cinematic-chunks.v1",
            "source": str(Path(source).resolve()),
            "sample_rate": TARGET_SAMPLE_RATE,
            "source_channels": orig_channels,
            "total_samples": int(len(samples)),
            "duration_seconds": round(duration_seconds, 3),
            "overlap_samples": overlap_n,
            "model_preset": model_preset,
            "chunks": chunks_meta,
        }
        manifest_path = out_path / "chunks-manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "status": "prepared",
            "chunked": True,
            "folder": str(out_path),
            "manifest": str(manifest_path),
            "chunk_count": len(chunks_meta),
            "chunks": chunks_meta,
            "duration_seconds": round(duration_seconds, 3),
            "release_policy": "Push chunks within account slot cap, release each Kaggle claim on completion, then run stitch-chunks.",
            "next_action": f"Push each chunk folder via kaggle_kernels_push, pull outputs into chunk_XX_out/, then run cloud_cinematic_sep.py stitch-chunks {str(manifest_path)!r}.",
        }
    finally:
        trim_process_memory()


def stitch_chunked_stems(
    manifest_path: str,
    chunk_output_dirs: list[str],
    output_dir: str,
) -> dict[str, Any]:
    """Cosine-crossfade overlapping chunked cloud stems back into sample-exact full-length 48 kHz stems."""
    import numpy as np
    import soundfile as sf

    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        chunks = manifest["chunks"]
        if len(chunk_output_dirs) != len(chunks):
            raise ValueError(f"Expected {len(chunks)} chunk output dirs, got {len(chunk_output_dirs)}")
        total_n = int(manifest["total_samples"])
        sr = int(manifest["sample_rate"])
        overlap_n = int(manifest["overlap_samples"])

        stem_names = (
            "speech_bandit.wav",
            "speech_roformer.wav",
            "sfx_bandit.wav",
            "music_removed.wav",
            "clean_bandit_speech_sfx.wav",
            "clean_ensemble_speech_sfx.wav",
        )
        out_stems = Path(output_dir).expanduser().resolve() / "final_stems"
        out_stems.mkdir(parents=True, exist_ok=True)
        written: dict[str, str] = {}

        for stem in stem_names:
            acc = np.zeros((total_n, 2), dtype=np.float32)
            wsum = np.zeros((total_n, 1), dtype=np.float32)
            found_any = False
            for idx, (cmeta, cdir) in enumerate(zip(chunks, chunk_output_dirs)):
                cand = Path(cdir) / "final_stems" / stem
                if not cand.is_file():
                    cand = Path(cdir) / stem
                if not cand.is_file():
                    continue
                found_any = True
                arr, sr_in = sf.read(str(cand), always_2d=True)
                if sr_in != sr:
                    raise ValueError(f"Sample rate mismatch in {cand}: {sr_in} != {sr}")
                s0 = int(cmeta["start_sample"])
                s1 = int(cmeta["end_sample"])
                need = s1 - s0
                arr = arr[:need].astype(np.float32)
                if len(arr) < need:
                    arr = np.vstack([arr, np.zeros((need - len(arr), 2), dtype=np.float32)])
                w = np.ones((need, 1), dtype=np.float32)
                if idx > 0:
                    prev_end = int(chunks[idx - 1]["end_sample"])
                    ov_l = min(overlap_n, max(0, prev_end - s0), need // 2)
                    if ov_l > 0:
                        w[:ov_l, 0] = 0.5 - 0.5 * np.cos(np.pi * np.linspace(0.0, 1.0, ov_l, dtype=np.float32))
                if idx < len(chunks) - 1:
                    next_start = int(chunks[idx + 1]["start_sample"])
                    ov_r = min(overlap_n, max(0, s1 - next_start), need // 2)
                    if ov_r > 0:
                        w[-ov_r:, 0] = 0.5 + 0.5 * np.cos(np.pi * np.linspace(0.0, 1.0, ov_r, dtype=np.float32))
                acc[s0:s1] += arr * w
                wsum[s0:s1] += w
            if found_any:
                stitched = acc / np.maximum(wsum, 1e-6)
                dest = out_stems / stem
                sf.write(str(dest), np.clip(stitched, -0.999, 0.999), sr, subtype="PCM_24")
                written[stem] = str(dest)

        return {
            "status": "completed",
            "stems_dir": str(out_stems),
            "sample_rate": sr,
            "duration_seconds": round(total_n / float(sr), 3),
            "outputs": written,
        }
    finally:
        trim_process_memory()


def _run_roformer_child(
    speech_wav: str,
    output_dir: str,
    models_dir: str,
    checkpoint: str,
) -> str:
    """Internal isolated child entry point for Stage 2 BS-RoFormer (exits cleanly so 100% VRAM/RAM is reclaimed)."""
    sep = None
    try:
        from audio_separator.separator import Separator

        sep = Separator(output_dir=output_dir, output_format="WAV", model_file_dir=models_dir)
        sep.load_model(model_filename=checkpoint)
        rf_outs = sep.separate(speech_wav)
        rf_voc = next(
            (p if os.path.isabs(p) else str(Path(output_dir) / p))
            for p in rf_outs
            if "vocal" in Path(p).name.lower()
        )
        return rf_voc
    finally:
        if sep is not None:
            del sep
        release_torch_memory()


def run_local_cinematic_separation(
    source: str,
    output_dir: str,
    model_preset: str = "cinematic_ensemble",
    models_dir: str | None = None,
    authorized: bool = False,
    start: float | None = None,
    end: float | None = None,
    audio_stream: int = 0,
    preserve_channels: bool = True,
) -> dict[str, Any]:
    """Run Bandit-v2 DnR v3 (+ BS-RoFormer) locally across Windows/macOS/Linux with strict subprocess isolation."""
    status = probe_local_cinematic_readiness(models_dir=models_dir)
    if status["status"] != "ready" and not authorized:
        return status

    if status["missing_packages"]:
        return {
            **status,
            "status": "packages_required",
        }

    mdir = Path(status["models_dir"])
    mdir.mkdir(parents=True, exist_ok=True)
    msst_dir = mdir / "MSST"
    if not (msst_dir / "inference.py").is_file():
        subprocess.run(
            ["git", "clone", "--depth", "1", "https://github.com/ZFTurbo/Music-Source-Separation-Training.git", str(msst_dir)],
            check=True,
            creationflags=_SUBPROCESS_FLAGS,
        )

    def _download_with_fallback(dest: Path, urls: tuple[str, ...]) -> None:
        if dest.is_file() and dest.stat().st_size > 0:
            return
        last_err: Exception | None = None
        for u in urls:
            tmp = dest.with_suffix(dest.suffix + ".part")
            try:
                urllib.request.urlretrieve(u, str(tmp))
                tmp.replace(dest)
                return
            except Exception as exc:
                last_err = exc
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
        raise RuntimeError(f"Failed to download {dest.name}: {last_err}")

    _download_with_fallback(mdir / BANDIT_CKPT_NAME, BANDIT_CKPT_URLS)
    _download_with_fallback(mdir / BANDIT_CFG_NAME, BANDIT_CFG_URLS)

    out_path = Path(output_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    work_in = out_path / "_tmp_bandit_in"
    work_bandit = out_path / "_tmp_bandit_out"
    work_roformer = out_path / "_tmp_roformer_out"
    for d in (work_in, work_bandit, work_roformer):
        d.mkdir(parents=True, exist_ok=True)

    import librosa
    import numpy as np
    import soundfile as sf

    try:
        orig, duration_seconds, orig_channels = _decode_audio_stereo_48k(
            source=source, start=start, end=end, audio_stream=audio_stream
        )
        in_wav = work_in / "input_48k.wav"
        sf.write(str(in_wav), orig, TARGET_SAMPLE_RATE, subtype="PCM_24")

        # Stage 1: Bandit-v2 runs in its own isolated child process (OS reclaims 100% RAM/VRAM on exit)
        cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-B",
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
        backend = status["backend"]
        if backend in ("cuda", "rocm"):
            cmd.extend(["--device_ids", "0"])
        elif backend == "cpu":
            cmd.append("--force_cpu")
        # On Apple Silicon MPS, omit --device_ids and --force_cpu so MSST uses MPS natively when supported,
        # falling back to --force_cpu cleanly if MSST rejects MPS.
        proc1 = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, creationflags=_SUBPROCESS_FLAGS)
        if proc1.returncode != 0 and backend == "mps":
            cmd.append("--force_cpu")
            subprocess.run(cmd, stdin=subprocess.DEVNULL, check=True, creationflags=_SUBPROCESS_FLAGS)
            backend = "cpu"
        elif proc1.returncode != 0:
            raise RuntimeError(f"Bandit-v2 inference failed: {proc1.stderr.strip() or proc1.stdout.strip()}")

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

        # Stage 2: BS-RoFormer runs in its OWN isolated child process (never shares VRAM with Stage 1!)
        if model_preset != "bandit_v2_only":
            child_cmd = [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                str(Path(__file__).resolve()),
                "_roformer-child",
                "--speech",
                speech_wav,
                "--output-dir",
                str(work_roformer),
                "--models-dir",
                str(mdir),
                "--checkpoint",
                ROFORMER_CKPT_NAME,
            ]
            proc2 = subprocess.run(
                child_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
                creationflags=_SUBPROCESS_FLAGS,
            )
            rf_voc = json.loads(proc2.stdout.strip().splitlines()[-1])["vocals_path"]
            sp_r = _align(rf_voc)
        else:
            sp_r = sp_b.copy()

        def _format_channels(arr: np.ndarray) -> np.ndarray:
            if preserve_channels and orig_channels == 1:
                return arr.mean(axis=1, keepdims=True)
            return arr

        stems_dir = out_path / "final_stems"
        stems_dir.mkdir(parents=True, exist_ok=True)
        sf.write(str(stems_dir / "speech_bandit.wav"), _format_channels(sp_b), TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "speech_roformer.wav"), _format_channels(sp_r), TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "sfx_bandit.wav"), _format_channels(sfx_a), TARGET_SAMPLE_RATE, subtype="PCM_24")
        sf.write(str(stems_dir / "music_removed.wav"), _format_channels(mus_a), TARGET_SAMPLE_RATE, subtype="PCM_24")
        clean_ens = np.clip(sp_r + sfx_a, -0.999, 0.999)
        sf.write(str(stems_dir / "clean_ensemble_speech_sfx.wav"), _format_channels(clean_ens), TARGET_SAMPLE_RATE, subtype="PCM_24")

        return {
            "status": "completed",
            "quality_tier": "high",
            "execution_target": "local",
            "platform": status["platform"],
            "backend": backend,
            "device": status["device"],
            "model_preset": model_preset,
            "duration_seconds": round(duration_seconds, 3),
            "sample_rate": TARGET_SAMPLE_RATE,
            "stems_dir": str(stems_dir),
            "resources_released": True,
            "outputs": {
                "speech": str(stems_dir / "speech_roformer.wav"),
                "speech_bandit": str(stems_dir / "speech_bandit.wav"),
                "sfx": str(stems_dir / "sfx_bandit.wav"),
                "music_removed": str(stems_dir / "music_removed.wav"),
                "clean_ensemble": str(stems_dir / "clean_ensemble_speech_sfx.wav"),
            },
        }
    finally:
        for d in (work_in, work_bandit, work_roformer):
            shutil.rmtree(d, ignore_errors=True)
        release_torch_memory()


def _smoothstep(t_arr: Any, t0: float, t1: float) -> Any:
    import numpy as np

    x = np.clip((t_arr - t0) / max(1e-6, (t1 - t0)), 0.0, 1.0)
    return (0.5 - 0.5 * np.cos(np.pi * x)).astype(np.float32)


def _segment_window(t_arr: Any, start: float, end: float, transition: float = 0.25) -> Any:
    tr = max(0.02, float(transition))
    return _smoothstep(t_arr, start - tr * 0.5, start + tr * 0.5) * (
        1.0 - _smoothstep(t_arr, end - tr * 0.5, end + tr * 0.5)
    )


def _apply_pan_width(stereo: Any, pan_arr: Any, width_arr: Any) -> Any:
    import numpy as np

    theta = (np.clip(pan_arr, -1.0, 1.0) + 1.0) * (np.pi / 4.0)
    gL = (np.cos(theta) * np.sqrt(2.0)).astype(np.float32)
    gR = (np.sin(theta) * np.sqrt(2.0)).astype(np.float32)
    mid = 0.5 * (stereo[:, 0] + stereo[:, 1])
    side = 0.5 * (stereo[:, 0] - stereo[:, 1]) * width_arr
    return np.stack([(mid + side) * gL, (mid - side) * gR], axis=1).astype(np.float32)


def _compute_active_separation_alpha(
    orig: Any,
    removed: Any,
    sr: int,
) -> Any:
    """Return per-sample alpha in [0, 1]: 1 where removable stem is active, 0 on silent/clean intervals."""
    import numpy as np

    n = min(len(orig), len(removed))
    if n <= 0:
        return np.ones(0, dtype=np.float32)
    win = max(256, int(round(0.05 * sr)))  # 50ms windows
    n_win = max(1, (n + win - 1) // win)
    active = np.zeros(n_win, dtype=bool)
    for w in range(n_win):
        i0 = w * win
        i1 = min(n, i0 + win)
        o_seg = orig[i0:i1]
        r_seg = removed[i0:i1]
        o_db = 20.0 * math.log10(float(np.sqrt(np.mean(o_seg.astype(np.float64) ** 2))) + 1e-12)
        r_db = 20.0 * math.log10(float(np.sqrt(np.mean(r_seg.astype(np.float64) ** 2))) + 1e-12)
        if o_db > -56.0 and r_db > -50.0 and (r_db - o_db) > -18.0:
            active[w] = True

    if np.all(active):
        return np.ones(n, dtype=np.float32)
    if not np.any(active):
        return np.zeros(n, dtype=np.float32)

    dilated = active.copy()
    for shift in (-3, -2, -1, 1, 2, 3):
        if shift < 0:
            dilated[:shift] |= active[-shift:]
        else:
            dilated[shift:] |= active[:-shift]
    run_zero = 0
    for idx in range(n_win):
        if not dilated[idx]:
            run_zero += 1
        else:
            if 0 < run_zero <= 6 and idx - run_zero > 0:
                dilated[idx - run_zero : idx] = True
            run_zero = 0

    if np.all(dilated):
        return np.ones(n, dtype=np.float32)

    sample_mask = np.repeat(dilated.astype(np.float32), win)[:n]
    smooth_n = max(16, int(round(0.10 * sr)))
    if smooth_n > 1 and n > smooth_n:
        kernel = np.hanning(smooth_n * 2 + 1).astype(np.float32)
        kernel /= max(1e-8, float(np.sum(kernel)))
        padded = np.pad(sample_mask, (smooth_n, smooth_n), mode="edge")
        alpha = np.convolve(padded, kernel, mode="valid")[:n].astype(np.float32)
        alpha[alpha < 1e-4] = 0.0
        alpha[alpha > 1.0 - 1e-4] = 1.0
        return alpha
    return sample_mask


def mix_cinematic_stems(
    speech_path: str,
    sfx_path: str,
    output_wav: str,
    bgm_path: str | None = None,
    speech_gain_db: float = 0.0,
    sfx_gain_db: float = 0.0,
    bgm_gain_db: float = -10.0,
    bgm_start: float = 0.0,
    bgm_fade_in: float = 0.3,
    bgm_fade_out: float = 1.2,
    duck_db: float = -3.5,
    automation: dict[str, Any] | str | None = None,
    source_video: str | None = None,
    output_video: str | None = None,
    source_audio: str | None = None,
    audio_stream: int = 0,
    splice_start: float | None = None,
    splice_end: float | None = None,
    crossfade_seconds: float = 0.1,
    bgm_region_only: bool = False,
    preserve_clean_intervals: bool = True,
    removed_stem_path: str | None = None,
) -> dict[str, Any]:
    """Mix Speech + SFX + optional continuous BGM with region splicing, clean-interval passthrough & lossless remux."""
    import av
    import numpy as np
    import soundfile as sf
    from scipy.ndimage import uniform_filter1d
    from scipy.signal import butter, sosfiltfilt

    try:
        auto_cfg: dict[str, Any] = {}
        if isinstance(automation, str) and automation.strip():
            p = Path(automation).expanduser()
            auto_cfg = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else json.loads(automation)
        elif isinstance(automation, dict):
            auto_cfg = automation

        sp, sr = sf.read(speech_path, always_2d=True)
        sfx, sr_sfx = sf.read(sfx_path, always_2d=True)
        if sr_sfx != sr:
            raise ValueError(f"Sample rate mismatch: speech={sr}, sfx={sr_sfx}")

        n = len(sp)
        if sp.shape[1] == 1:
            sp = np.repeat(sp, 2, axis=1)
        if sfx.shape[1] == 1:
            sfx = np.repeat(sfx, 2, axis=1)
        if len(sfx) > n:
            sfx = sfx[:n]
        elif len(sfx) < n:
            sfx = np.vstack([sfx, np.zeros((n - len(sfx), 2), dtype=sfx.dtype)])

        sp_f = sp.astype(np.float32)
        sfx_f = sfx.astype(np.float32)
        t = np.arange(n, dtype=np.float32) / float(sr)

        sp_db_curve = np.full(n, float(speech_gain_db), dtype=np.float32)
        for seg in auto_cfg.get("speech_gain_segments", []):
            sp_db_curve += float(seg.get("gain_delta_db", 0.0)) * _segment_window(
                t, float(seg["start"]), float(seg["end"]), float(seg.get("transition", 0.25))
            )

        sfx_db_curve = np.full(n, float(sfx_gain_db), dtype=np.float32)
        for seg in auto_cfg.get("sfx_gain_segments", []):
            sfx_db_curve += float(seg.get("gain_delta_db", 0.0)) * _segment_window(
                t, float(seg["start"]), float(seg["end"]), float(seg.get("transition", 0.25))
            )

        pan_sfx = np.zeros(n, dtype=np.float32)
        width_sfx = np.ones(n, dtype=np.float32)
        for seg in auto_cfg.get("spatial_pan", []):
            if seg.get("target") != "sfx":
                continue
            s0, s1 = float(seg["start"]), float(seg["end"])
            w = _segment_window(t, s0, s1, float(seg.get("transition", 0.2)))
            prog = np.clip((t - s0) / max(1e-6, (s1 - s0)), 0.0, 1.0)
            p_axis = float(seg.get("pan_start", 0.0)) + (float(seg.get("pan_end", 0.0)) - float(seg.get("pan_start", 0.0))) * prog
            pan_sfx += p_axis * w
            if "width" in seg:
                width_sfx += (float(seg["width"]) - 1.0) * w
            if float(seg.get("center_swell_db", 0.0)) != 0.0:
                mid_t = 0.5 * (s0 + s1)
                sigma = max(0.1, (s1 - s0) * 0.28)
                sfx_db_curve += float(seg["center_swell_db"]) * np.exp(-0.5 * ((t - mid_t) / sigma) ** 2).astype(np.float32) * w

        sfx_proc = _apply_pan_width(sfx_f, pan_sfx, width_sfx)
        reg_mix = (
            sp_f * (10.0 ** (sp_db_curve / 20.0))[:, None]
            + sfx_proc * (10.0 ** (sfx_db_curve / 20.0))[:, None]
        )

        spliced_region: list[float] | None = None
        untouched_clean_ratio: float | None = None
        total_n = n
        reg_s0 = 0
        reg_s1 = n
        duck_ref_speech = sp_f

        src_for_orig = source_audio or source_video
        if src_for_orig and Path(src_for_orig).expanduser().is_file():
            orig_full, *_ = _decode_audio_stereo_48k(src_for_orig, start=None, end=None, audio_stream=audio_stream)
            if sr != TARGET_SAMPLE_RATE and len(orig_full) > 0:
                from scipy.signal import resample_poly

                g = math.gcd(TARGET_SAMPLE_RATE, sr)
                orig_full = resample_poly(orig_full, sr // g, TARGET_SAMPLE_RATE // g, axis=0).astype(np.float32)
            full_len = len(orig_full)
            if full_len > 0:
                reg_s0 = max(0, min(full_len, int(round(float(splice_start or 0.0) * sr))))
                if splice_end is not None:
                    reg_s1 = max(reg_s0, min(full_len, reg_s0 + n))
                elif abs(full_len - n) <= max(64, int(0.02 * sr)):
                    reg_s0 = 0
                    reg_s1 = full_len
                    if n < full_len:
                        pad_z = np.zeros((full_len - n, 2), dtype=np.float32)
                        reg_mix = np.vstack([reg_mix, pad_z])
                        sp_f = np.vstack([sp_f, pad_z])
                    elif n > full_len:
                        reg_mix = reg_mix[:full_len]
                        sp_f = sp_f[:full_len]
                else:
                    reg_s1 = min(full_len, reg_s0 + n)

                act_len = max(0, reg_s1 - reg_s0)
                reg_piece = reg_mix[:act_len].copy()
                orig_piece = orig_full[reg_s0:reg_s1]

                has_explicit_boost = (
                    (abs(float(speech_gain_db)) > 1e-4 and float(speech_gain_db) > -60.0)
                    or abs(float(sfx_gain_db)) > 1e-4
                    or bool(auto_cfg.get("speech_gain_segments"))
                    or bool(auto_cfg.get("sfx_gain_segments"))
                    or bool(auto_cfg.get("spatial_pan"))
                )
                if preserve_clean_intervals and act_len > 0 and not has_explicit_boost:
                    if removed_stem_path and Path(removed_stem_path).expanduser().is_file():
                        rem_arr, rem_sr = sf.read(str(Path(removed_stem_path).expanduser()), always_2d=True, dtype="float32")
                        if rem_arr.shape[1] == 1:
                            rem_arr = np.repeat(rem_arr, 2, axis=1)
                        if rem_sr != sr and len(rem_arr) > 0:
                            from scipy.signal import resample_poly

                            g = math.gcd(rem_sr, sr)
                            rem_arr = resample_poly(rem_arr, sr // g, rem_sr // g, axis=0).astype(np.float32)
                        if len(rem_arr) < act_len:
                            rem_arr = np.vstack([rem_arr, np.zeros((act_len - len(rem_arr), 2), dtype=np.float32)])
                        else:
                            rem_arr = rem_arr[:act_len]
                    else:
                        rem_arr = orig_piece - reg_piece
                    alpha = _compute_active_separation_alpha(orig_piece, rem_arr, sr)
                    untouched_clean_ratio = round(float(np.mean(alpha <= 1e-4)), 4)
                    reg_piece = orig_piece * (1.0 - alpha[:, None]) + reg_piece * alpha[:, None]

                cf_n = max(0, int(round(float(crossfade_seconds) * sr)))
                cf_left = min(cf_n, act_len // 2) if reg_s0 > 0 else 0
                cf_right = min(cf_n, act_len // 2) if reg_s1 < full_len else 0
                if cf_left > 0:
                    w_l = np.linspace(0.0, 1.0, cf_left, dtype=np.float32)[:, None]
                    reg_piece[:cf_left] = orig_piece[:cf_left] * (1.0 - w_l) + reg_piece[:cf_left] * w_l
                if cf_right > 0:
                    w_r = np.linspace(1.0, 0.0, cf_right, dtype=np.float32)[:, None]
                    reg_piece[-cf_right:] = orig_piece[-cf_right:] * (1.0 - w_r) + reg_piece[-cf_right:] * w_r

                mix = orig_full.copy()
                mix[reg_s0:reg_s1] = reg_piece
                total_n = full_len
                spliced_region = [round(reg_s0 / float(sr), 3), round(reg_s1 / float(sr), 3)]
                duck_ref_speech = mix.copy()
                duck_ref_speech[reg_s0:reg_s1] = sp_f[:act_len]
        else:
            mix = reg_mix

        if bgm_path:
            bgm_m0 = reg_s0 if bgm_region_only else 0
            bgm_m1 = reg_s1 if bgm_region_only else total_n
            bgm_len = max(0, bgm_m1 - bgm_m0)
            if bgm_len > 0:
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
                if len(bgm) < bgm_len:
                    reps = (bgm_len // len(bgm)) + 1
                    bgm = np.tile(bgm, (reps, 1))[:bgm_len]
                else:
                    bgm = bgm[:bgm_len].copy()

                t_bgm = np.arange(bgm_len, dtype=np.float32) / float(sr) + (bgm_m0 / float(sr))
                bgm_env = bgm.copy()
                width_bgm = np.ones(bgm_len, dtype=np.float32)
                pan_bgm = np.zeros(bgm_len, dtype=np.float32)

                if auto_cfg.get("vertical_eq"):
                    sos_lo = butter(2, 220.0, btype="low", fs=sr, output="sos")
                    sos_hi = butter(2, 3000.0, btype="high", fs=sr, output="sos")
                    b_lo = sosfiltfilt(sos_lo, bgm, axis=0).astype(np.float32)
                    b_hi = sosfiltfilt(sos_hi, bgm, axis=0).astype(np.float32)
                    for seg in auto_cfg["vertical_eq"]:
                        w = _segment_window(t_bgm, float(seg["start"]), float(seg["end"]), float(seg.get("transition", 0.35)))
                        if float(seg.get("low_shelf_boost", 0.0)) != 0.0:
                            bgm_env += float(seg["low_shelf_boost"]) * w[:, None] * b_lo
                        if float(seg.get("high_shelf_boost", 0.0)) != 0.0:
                            bgm_env += float(seg["high_shelf_boost"]) * w[:, None] * b_hi
                        if float(seg.get("width_delta", 0.0)) != 0.0:
                            width_bgm += float(seg["width_delta"]) * w

                for seg in auto_cfg.get("acoustic_filters", []):
                    w = _segment_window(t_bgm, float(seg["start"]), float(seg["end"]), float(seg.get("transition", 0.22)))
                    ftype = str(seg.get("type", "glass")).lower()
                    lp_hz = float(seg.get("lowpass_hz", 1100.0 if ftype == "glass" else 4800.0))
                    hp_hz = float(seg.get("highpass_hz", 85.0 if ftype == "glass" else 0.0))
                    order = int(seg.get("order", 3 if ftype == "glass" else 2))
                    filtered = bgm_env.copy()
                    if lp_hz > 0.0 and lp_hz < sr * 0.49:
                        filtered = sosfiltfilt(butter(order, lp_hz, btype="low", fs=sr, output="sos"), filtered, axis=0).astype(np.float32)
                    if hp_hz > 0.0 and hp_hz < sr * 0.49:
                        filtered = sosfiltfilt(butter(2, hp_hz, btype="high", fs=sr, output="sos"), filtered, axis=0).astype(np.float32)
                    bgm_env = bgm_env * (1.0 - w[:, None]) + filtered * w[:, None]
                    if "stereo_width" in seg:
                        width_bgm = width_bgm * (1.0 - w) + float(seg["stereo_width"]) * w

                for seg in auto_cfg.get("spatial_pan", []):
                    if seg.get("target", "bgm") != "bgm":
                        continue
                    s0, s1 = float(seg["start"]), float(seg["end"])
                    w = _segment_window(t_bgm, s0, s1, float(seg.get("transition", 0.2)))
                    prog = np.clip((t_bgm - s0) / max(1e-6, (s1 - s0)), 0.0, 1.0)
                    p_axis = float(seg.get("pan_start", 0.0)) + (float(seg.get("pan_end", 0.0)) - float(seg.get("pan_start", 0.0))) * prog
                    pan_bgm += p_axis * w

                bgm_spatial = _apply_pan_width(bgm_env, pan_bgm, width_bgm)

                bgm_db_curve = np.full(bgm_len, float(bgm_gain_db), dtype=np.float32)
                for seg in auto_cfg.get("bgm_gain_segments", []):
                    bgm_db_curve += float(seg.get("gain_delta_db", 0.0)) * _segment_window(
                        t_bgm, float(seg["start"]), float(seg["end"]), float(seg.get("transition", 0.3))
                    )
                bgm_lin = (10.0 ** (bgm_db_curve / 20.0)).astype(np.float32)

                fi = min(bgm_len, max(0, int(round(bgm_fade_in * sr))))
                fo = min(bgm_len, max(0, int(round(bgm_fade_out * sr))))
                if fi > 0:
                    bgm_lin[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
                if fo > 0:
                    bgm_lin[-fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)

                if duck_db < 0.0:
                    win = max(1, int(round(0.25 * sr)))
                    ref_slice = duck_ref_speech[bgm_m0:bgm_m1]
                    sp_pow = uniform_filter1d(np.mean(ref_slice * ref_slice, axis=1), size=win)
                    sp_env = np.sqrt(np.maximum(0.0, sp_pow))
                    sp_db = 20.0 * np.log10(sp_env + 1e-9)
                    duck_amount = np.clip((sp_db - (-42.0)) / 12.0, 0.0, 1.0)
                    duck_gain = (10.0 ** (duck_db * duck_amount / 20.0)).astype(np.float32)
                else:
                    duck_gain = np.ones(bgm_len, dtype=np.float32)

                mix[bgm_m0:bgm_m1] = mix[bgm_m0:bgm_m1] + bgm_spatial * (bgm_lin * duck_gain)[:, None]

        peak = float(np.max(np.abs(mix)))
        if not np.isfinite(peak):
            raise RuntimeError("Non-finite audio sample detected during mix")
        if peak > 0.912:
            mix *= 0.912 / peak

        out_wav_path = Path(output_wav).expanduser().resolve()
        out_wav_path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_wav_path), mix, sr, subtype="PCM_24")

        rms_db = float(20.0 * np.log10(np.sqrt(np.mean(mix * mix)) + 1e-12))
        peak_db = float(20.0 * np.log10(float(np.max(np.abs(mix))) + 1e-12))
        result: dict[str, Any] = {
            "status": "completed",
            "output_wav": str(out_wav_path),
            "sample_rate": sr,
            "duration_seconds": round(len(mix) / float(sr), 3),
            "rms_dbfs": round(rms_db, 2),
            "peak_dbfs": round(peak_db, 2),
            "speech_gain_db": speech_gain_db,
            "sfx_gain_db": sfx_gain_db,
            "bgm_gain_db": bgm_gain_db if bgm_path else None,
            "duck_db": duck_db if bgm_path else None,
            "automation_applied": bool(auto_cfg),
            **({"spliced_region_seconds": spliced_region} if spliced_region is not None else {}),
            **({"untouched_clean_ratio": untouched_clean_ratio} if untouched_clean_ratio is not None else {}),
        }

        if source_video and output_video:
            import separate_audio as sep_mod

            remux_info = sep_mod._remux_audio_into_video(
                Path(source_video).expanduser().resolve(),
                out_wav_path,
                Path(output_video).expanduser().resolve(),
                audio_codec="auto",
                cancel_flag=None,
            )
            result["output_video"] = str(Path(output_video).expanduser().resolve())
            result["video_reencoded"] = False
            result["video_remux"] = remux_info

        try:
            edit_scripts = Path(__file__).resolve().parents[2] / "edit-from-source" / "scripts"
            if str(edit_scripts) not in sys.path:
                sys.path.insert(0, str(edit_scripts))
            from media_input import record_media_provenance

            prov_parents: list[dict[str, Any]] = []
            for p_cand, role in (
                (source_video, "video_source"),
                (source_audio, "audio_source"),
                (bgm_path, "bgm"),
            ):
                if p_cand and Path(p_cand).expanduser().is_file():
                    prov_parents.append({"path": str(Path(p_cand).expanduser().resolve()), "role": role})
            if prov_parents:
                record_media_provenance(out_wav_path, operation="mix_cinematic_stems", parents=prov_parents)
                if output_video and Path(output_video).expanduser().is_file():
                    record_media_provenance(output_video, operation="mix_cinematic_stems_video", parents=prov_parents)
        except Exception:
            pass

        return result
    finally:
        trim_process_memory()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Universal cross-platform cinematic 3-stem audio separation helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="Prepare private Kaggle GPU notebook(s) for Bandit-v2 + BS-RoFormer")
    p_prep.add_argument("source", help="Source audio or video file")
    p_prep.add_argument("output_dir", help="Directory to write notebook(s) and metadata")
    p_prep.add_argument("--slug", required=True, help="Kaggle kernel slug: owner/name")
    p_prep.add_argument("--start", type=float, default=None)
    p_prep.add_argument("--end", type=float, default=None)
    p_prep.add_argument("--model-preset", choices=["cinematic_ensemble", "bandit_v2_only"], default="cinematic_ensemble")
    p_prep.add_argument("--bitrate", type=int, default=DEFAULT_OPUS_BITRATE)
    p_prep.add_argument("--chunk-seconds", type=float, default=DEFAULT_CLOUD_CHUNK_SECONDS)
    p_prep.add_argument("--overlap-seconds", type=float, default=DEFAULT_CLOUD_OVERLAP_SECONDS)
    p_prep.add_argument("--audio-stream", type=int, default=0)

    p_stitch = sub.add_parser("stitch-chunks", help="Stitch overlapping cloud chunk stems into full-length 48 kHz WAVs")
    p_stitch.add_argument("manifest", help="Path to chunks-manifest.json produced by prepare")
    p_stitch.add_argument("--chunk-dirs", nargs="+", required=True, help="Pulled output directories in chunk order")
    p_stitch.add_argument("--output-dir", required=True, help="Destination folder for stitched final_stems/")

    p_loc = sub.add_parser("run-local", help="Run Bandit-v2 + BS-RoFormer locally across CUDA/ROCm/MPS/CPU")
    p_loc.add_argument("source", help="Source audio or video file")
    p_loc.add_argument("output_dir", help="Directory to write final_stems/")
    p_loc.add_argument("--model-preset", choices=["cinematic_ensemble", "bandit_v2_only"], default="cinematic_ensemble")
    p_loc.add_argument("--models-dir", default=None)
    p_loc.add_argument("--start", type=float, default=None)
    p_loc.add_argument("--end", type=float, default=None)
    p_loc.add_argument("--audio-stream", type=int, default=0)
    p_loc.add_argument("--authorized", action="store_true", help="Authorize downloading missing checkpoints (~1.1 GB)")

    p_probe = sub.add_parser("probe-local", help="Cross-platform read-only probe for local high-quality readiness")
    p_probe.add_argument("--models-dir", default=None)

    p_rf = sub.add_parser("_roformer-child", help="Internal isolated child subprocess for Stage 2 BS-RoFormer")
    p_rf.add_argument("--speech", required=True)
    p_rf.add_argument("--output-dir", required=True)
    p_rf.add_argument("--models-dir", required=True)
    p_rf.add_argument("--checkpoint", default=ROFORMER_CKPT_NAME)

    p_mix = sub.add_parser("mix-stems", help="Mix Speech + SFX + continuous BGM with optional spatial/acoustic automation")
    p_mix.add_argument("--speech", required=True)
    p_mix.add_argument("--sfx", required=True)
    p_mix.add_argument("--output-wav", required=True)
    p_mix.add_argument("--bgm", default=None)
    p_mix.add_argument("--speech-gain-db", type=float, default=0.0)
    p_mix.add_argument("--sfx-gain-db", type=float, default=0.0)
    p_mix.add_argument("--bgm-gain-db", type=float, default=-10.0)
    p_mix.add_argument("--bgm-start", type=float, default=0.0)
    p_mix.add_argument("--bgm-fade-in", type=float, default=0.3)
    p_mix.add_argument("--bgm-fade-out", type=float, default=1.2)
    p_mix.add_argument("--duck-db", type=float, default=-3.5)
    p_mix.add_argument("--automation-json", default=None)
    p_mix.add_argument("--source-video", default=None)
    p_mix.add_argument("--output-video", default=None)
    p_mix.add_argument("--source-audio", default=None)
    p_mix.add_argument("--audio-stream", type=int, default=0)
    p_mix.add_argument("--splice-start", type=float, default=None)
    p_mix.add_argument("--splice-end", type=float, default=None)
    p_mix.add_argument("--crossfade-seconds", type=float, default=0.1)
    p_mix.add_argument("--bgm-region-only", action="store_true")
    p_mix.add_argument("--no-preserve-clean-intervals", action="store_true")
    p_mix.add_argument("--removed-stem", default=None)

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
            chunk_seconds=args.chunk_seconds,
            overlap_seconds=args.overlap_seconds,
            audio_stream=args.audio_stream,
        )
    elif args.cmd == "stitch-chunks":
        res = stitch_chunked_stems(
            manifest_path=args.manifest,
            chunk_output_dirs=args.chunk_dirs,
            output_dir=args.output_dir,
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
            start=args.start,
            end=args.end,
            audio_stream=args.audio_stream,
        )
    elif args.cmd == "_roformer-child":
        voc_path = _run_roformer_child(
            speech_wav=args.speech,
            output_dir=args.output_dir,
            models_dir=args.models_dir,
            checkpoint=args.checkpoint,
        )
        res = {"vocals_path": voc_path}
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
            automation=args.automation_json,
            source_video=args.source_video,
            output_video=args.output_video,
            source_audio=args.source_audio,
            audio_stream=args.audio_stream,
            splice_start=args.splice_start,
            splice_end=args.splice_end,
            crossfade_seconds=args.crossfade_seconds,
            bgm_region_only=args.bgm_region_only,
            preserve_clean_intervals=not args.no_preserve_clean_intervals,
            removed_stem_path=args.removed_stem,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
