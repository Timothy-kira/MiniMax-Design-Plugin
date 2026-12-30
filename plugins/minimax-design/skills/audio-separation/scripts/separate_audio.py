"""Cross-platform streaming local vocal/accompaniment separation, BGM removal,
new-BGM mixing, and zero-reencode video remux worker.

Design invariants:
- No external ffmpeg/ffprobe binary required (uses PyAV + soundfile).
- Default engine uses direct ONNX Runtime on UVR-MDX-NET with
  enable_cpu_mem_arena=False & enable_mem_pattern=False, streaming one native
  block (254,976 samples with 3,072-sample true audio context on each side) at
  a time: bit-identical to unchunked full-file sherpa-onnx (SNR > 120 dB) while
  keeping peak RSS bounded <= ~1.45 GB for arbitrarily long audio.
- Automatic fallback to sherpa-onnx single-window non-reused chunks (<= 1.45 GB)
  when onnxruntime is not installed directly.
- BGM removal preserves the verified STFT + 2D median-filter SFX-retention
  recipe via 512-sample-aligned chunking and GIL-released multithreaded median
  filtering (SNR > 200 dB, max_diff = 0.0 vs full-region reference).
- Never overwrites source files; writes outputs atomically and cleans up all
  temporary files on completion, error, or cooperative cancellation.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from fractions import Fraction
import gc
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time

UVR_SR = 44100
STFT_NPERSEG = 2048
STFT_NOVERLAP = 1536
STFT_HOP = STFT_NPERSEG - STFT_NOVERLAP  # 512
MASK_PAD_FRAMES = 100  # 51,200 samples (~1.16s), exact multiple of 512 (>48 median half-width + gaussian + window)
SHERPA_SINGLE_WINDOW_SAMPLES = 242550  # 5.5s <= gen_size (254,976) -> guarantees batch_size=1 in sherpa-onnx
BIT_DEPTH_SUBTYPE = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}
FALLBACK_STDERR_MARKERS = (
    "please compile with",
    "unsupported string",
    "fallback to cpu",
    "falling back to cpu",
    "coreml is for apple only",
    "not supported",
    "not available",
)
LOCAL_ORT_PROVIDER_MAP = {
    "cuda": "CUDAExecutionProvider",
    "dml": "DmlExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "rocm": "ROCMExecutionProvider",
    "openvino": "OpenVINOExecutionProvider",
    "cpu": "CPUExecutionProvider",
}
ORT_PROVIDER_TO_NAME = {v: k for k, v in LOCAL_ORT_PROVIDER_MAP.items()}
SOUNDFILE_DIRECT_EXTS = {".wav", ".flac", ".aif", ".aiff", ".aifc", ".ogg", ".oga", ".caf", ".rf64", ".w64"}


def _trim_process_memory() -> None:
    """Force GC and ask the OS to release freed UVR ONNX Runtime working-set pages immediately."""
    gc.collect()
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.SetProcessWorkingSetSize(ctypes.c_void_p(k32.GetCurrentProcess()), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


class _StreamingGatedMeter:
    """O(1)-RAM ITU-style gated active RMS loudness meter over 400ms frames."""

    def __init__(self, sr: int):
        self.sr = max(1, int(sr))
        self.win = max(1, int(round(0.4 * self.sr)))
        self._buf_sq = 0.0
        self._buf_n = 0
        self._frame_ms: list[float] = []
        self._peak = 0.0

    def update(self, arr) -> None:
        import numpy as np

        if arr is None or arr.size == 0:
            return
        x = np.asarray(arr, dtype=np.float32)
        if x.ndim == 1:
            x = x[:, None]
        p = float(np.max(np.abs(x)))
        if p > self._peak:
            self._peak = p
        # Mean square across channels per sample
        ms_per_sample = np.mean(x * x, axis=1, dtype=np.float64)
        idx = 0
        total = ms_per_sample.shape[0]
        while idx < total:
            take = min(self.win - self._buf_n, total - idx)
            self._buf_sq += float(np.sum(ms_per_sample[idx : idx + take]))
            self._buf_n += take
            idx += take
            if self._buf_n >= self.win:
                self._frame_ms.append(self._buf_sq / float(self._buf_n))
                self._buf_sq = 0.0
                self._buf_n = 0

    def summarize(self) -> dict:
        if self._buf_n > 0 and (not self._frame_ms or self._buf_n >= self.win // 4):
            self._frame_ms.append(self._buf_sq / float(self._buf_n))
        peak_db = round(20.0 * math.log10(max(self._peak, 1e-12)), 2)
        if not self._frame_ms:
            return {"active_db": None, "integrated_db": None, "peak_db": peak_db, "active_ratio": 0.0}
        # Absolute gate at -60 dBFS (mean square = 1e-6)
        abs_thresh = 1e-6
        above_abs = [e for e in self._frame_ms if e > abs_thresh]
        if not above_abs:
            return {"active_db": None, "integrated_db": None, "peak_db": peak_db, "active_ratio": 0.0}
        ungated_mean = sum(above_abs) / float(len(above_abs))
        integrated_db = round(10.0 * math.log10(max(ungated_mean, 1e-12)), 2)
        # Relative gate at -10 dB below ungated mean (0.1x power) to isolate active speech/music
        rel_thresh = max(abs_thresh, ungated_mean * 0.1)
        active = [e for e in above_abs if e >= rel_thresh]
        active_mean = sum(active) / float(len(active)) if active else ungated_mean
        active_db = round(10.0 * math.log10(max(active_mean, 1e-12)), 2)
        ratio = round(len(active) / float(len(self._frame_ms)), 3)
        return {
            "active_db": active_db,
            "integrated_db": integrated_db,
            "peak_db": peak_db,
            "active_ratio": ratio,
        }


def _measure_wav_loudness(wav_path: Path, start_sample: int = 0, end_sample: int | None = None) -> dict:
    import soundfile as sf

    with sf.SoundFile(str(wav_path), mode="r") as rf:
        sr = rf.samplerate
        total = rf.frames
        s0 = max(0, min(total, int(start_sample)))
        s1 = total if end_sample is None else max(s0, min(total, int(end_sample)))
        meter = _StreamingGatedMeter(sr)
        blk = sr * 2
        pos = s0
        while pos < s1:
            cnt = min(blk, s1 - pos)
            rf.seek(pos)
            meter.update(rf.read(cnt, dtype="float32", always_2d=True))
            pos += cnt
    return meter.summarize()


def _read_bgm_baseline(baseline_file: Path | None, group_key: str | None) -> dict | None:
    if not baseline_file or not group_key or not baseline_file.is_file():
        return None
    try:
        data = json.loads(baseline_file.read_text(encoding="utf-8"))
        groups = data.get("groups") if isinstance(data, dict) else None
        entry = groups.get(group_key) if isinstance(groups, dict) else None
        if isinstance(entry, dict) and isinstance(entry.get("target_bgm_db"), (int, float)):
            return entry
    except (OSError, ValueError):
        return None
    return None


def _write_bgm_baseline(baseline_file: Path | None, group_key: str | None, entry: dict) -> None:
    if not baseline_file or not group_key:
        return
    try:
        baseline_file.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if baseline_file.is_file():
            try:
                loaded = json.loads(baseline_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        groups = data.get("groups")
        if not isinstance(groups, dict):
            groups = {}
        groups[group_key] = entry
        # Bound history to most recent 128 groups so file stays tiny
        if len(groups) > 128:
            ranked = sorted(groups.items(), key=lambda kv: kv[1].get("updated_at", 0.0), reverse=True)
            groups = dict(ranked[:128])
        data["schema"] = "minimax-design.bgm-loudness.v1"
        data["groups"] = groups
        tmp = baseline_file.with_name(f".{baseline_file.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, baseline_file)
    except OSError:
        return


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows raises WinError 5 when a concurrent status reader holds the file open briefly.
                if attempt == 9:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _hardware_info() -> dict:
    system = platform.system()
    machine = platform.machine().lower()
    logical = os.cpu_count() or 4
    physical = None
    p_cores = None
    try:
        import psutil
        physical = psutil.cpu_count(logical=False)
    except Exception:
        physical = None

    if system == "Darwin":
        for key, target in (("hw.perflevel0.physicalcpu", "p"), ("hw.physicalcpu", "phys")):
            try:
                out = subprocess.check_output(["sysctl", "-n", key], text=True, timeout=2).strip()
                val = int(out)
                if val > 0:
                    if target == "p":
                        p_cores = val
                    elif physical is None:
                        physical = val
            except Exception:
                pass

    if not physical or physical <= 0:
        physical = max(1, logical // 2) if logical >= 2 else 1

    # Empirical cross-platform optimal intra-op thread count:
    # - Apple Silicon (arm64 macOS): use P-cores (avoid E-core stragglers), capped at 12.
    # - Intel / AMD (x86_64): 75% of logical cores (at least physical_cores), capped at 12
    #   (proven peak 1.65x realtime on 8C/16T at 12 threads vs 1.50x at 8 and 1.36x at 16).
    if system == "Darwin" and ("arm" in machine or "aarch64" in machine):
        base = p_cores or physical
        recommended = max(1, min(12, base))
    else:
        recommended = max(physical, (logical * 3) // 4)
        recommended = max(1, min(12, min(logical, recommended)))

    return {
        "system": system,
        "machine": platform.machine(),
        "logical_cores": logical,
        "physical_cores": physical,
        "performance_cores": p_cores,
        "recommended_threads": recommended,
    }


def _module_version(name: str) -> str | None:
    if importlib.util.find_spec(name) is None:
        return None
    try:
        mod = __import__(name)
        return str(getattr(mod, "__version__", "installed"))
    except Exception:
        return "error"


def _ort_platform_priority() -> list[str]:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Darwin":
        if "arm" in machine or "aarch64" in machine:
            return ["coreml", "cpu"]
        return ["cpu"]
    if system == "Windows":
        return ["cuda", "dml", "openvino", "cpu"]
    return ["cuda", "rocm", "openvino", "cpu"]


def _probe_sherpa_provider(model_path: str | None, requested: str) -> dict:
    if importlib.util.find_spec("sherpa_onnx") is None:
        return {"available": False, "effective_provider": "unavailable", "reason": "sherpa_onnx not installed"}
    if requested == "auto":
        requested = "cpu"
    if requested == "cpu":
        return {"available": True, "requested_provider": "cpu", "effective_provider": "cpu",
                "verified_with_model": bool(model_path and Path(model_path).is_file()), "notes": []}
    if not model_path or not Path(model_path).is_file():
        return {"available": True, "requested_provider": requested, "effective_provider": "cpu",
                "verified_with_model": False,
                "notes": ["Model file not present yet; sherpa-onnx PyPI wheels default to CPU unless GPU-compiled."]}
    code = (
        "import sys, sherpa_onnx\n"
        "cfg = sherpa_onnx.OfflineSourceSeparationConfig("
        "model=sherpa_onnx.OfflineSourceSeparationModelConfig("
        "uvr=sherpa_onnx.OfflineSourceSeparationUvrModelConfig(model=sys.argv[1]), "
        "num_threads=2, provider=sys.argv[2]))\n"
        "sherpa_onnx.OfflineSourceSeparation(cfg)\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-c", code, model_path, requested],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stderr_low = (proc.stderr or "").lower()
    fell_back = proc.returncode != 0 or any(tok in stderr_low for tok in FALLBACK_STDERR_MARKERS)
    notes = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()][-3:]
    return {
        "available": True,
        "requested_provider": requested,
        "effective_provider": "cpu" if fell_back else requested,
        "fallback_detected": fell_back,
        "verified_with_model": True,
        "notes": notes,
    }


def _probe_ort_provider(model_path: str | None, requested: str, threads: int) -> dict:
    if importlib.util.find_spec("onnxruntime") is None:
        return {"available": False, "effective_provider": "unavailable", "reason": "onnxruntime not installed"}
    import onnxruntime as ort

    raw_available = list(ort.get_available_providers())
    local_available = [ORT_PROVIDER_TO_NAME[p] for p in raw_available if p in ORT_PROVIDER_TO_NAME]
    notes: list[str] = []

    if requested == "auto":
        candidates = [p for p in _ort_platform_priority() if p in local_available]
        if "cpu" not in candidates:
            candidates.append("cpu")
    else:
        if requested in local_available:
            candidates = [requested] if requested == "cpu" else [requested, "cpu"]
        else:
            notes.append(f"Requested ORT provider '{requested}' is not available in this installation ({local_available}); using cpu.")
            candidates = ["cpu"]

    # Never assume an accelerator works without verifying session provider binding (and 1-step inference on non-CPU).
    for cand in candidates:
        ep = LOCAL_ORT_PROVIDER_MAP[cand]
        if cand == "cpu":
            return {
                "available": True,
                "available_providers": local_available,
                "raw_providers": raw_available,
                "requested_provider": requested,
                "effective_provider": "cpu",
                "effective_execution_provider": ep,
                "verified_with_model": bool(model_path and Path(model_path).is_file()),
                "notes": notes,
            }
        if not model_path or not Path(model_path).is_file():
            # Without the model we cannot verify non-CPU ops support; be honest and report unverified candidate.
            notes.append(f"Hardware provider '{cand}' ({ep}) is listed by onnxruntime; full op compatibility will be verified once the model is downloaded.")
            return {
                "available": True,
                "available_providers": local_available,
                "raw_providers": raw_available,
                "requested_provider": requested,
                "effective_provider": cand,
                "effective_execution_provider": ep,
                "verified_with_model": False,
                "notes": notes,
            }
        sess = None
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = max(1, min(4, threads))
            opts.inter_op_num_threads = 1
            opts.enable_cpu_mem_arena = False
            opts.enable_mem_pattern = False
            sess = ort.InferenceSession(model_path, sess_options=opts, providers=[ep])
            bound = list(sess.get_providers())
            if ep not in bound:
                notes.append(f"ORT did not bind '{ep}' (bound={bound}); falling back.")
                continue
            # Quick dummy shape run to confirm the EP actually executes UVR ops without runtime error
            import numpy as np
            inp = sess.get_inputs()[0]
            out_name = sess.get_outputs()[0].name
            shape = [1 if not isinstance(d, int) or d <= 0 else d for d in inp.shape]
            dummy = np.zeros(shape, dtype=np.float32)
            out = sess.run([out_name], {inp.name: dummy})[0]
            if not np.all(np.isfinite(out)):
                notes.append(f"ORT provider '{ep}' returned non-finite output; falling back to CPU.")
                del dummy, out
                continue
            del dummy, out
            return {
                "available": True,
                "available_providers": local_available,
                "raw_providers": raw_available,
                "requested_provider": requested,
                "effective_provider": cand,
                "effective_execution_provider": ep,
                "verified_with_model": True,
                "notes": notes,
            }
        except Exception as exc:
            notes.append(f"ORT provider '{ep}' failed live verification ({exc}); falling back.")
            continue
        finally:
            if sess is not None:
                sess = None
                _trim_process_memory()

    return {
        "available": True,
        "available_providers": local_available,
        "raw_providers": raw_available,
        "requested_provider": requested,
        "effective_provider": "cpu",
        "effective_execution_provider": "CPUExecutionProvider",
        "verified_with_model": bool(model_path and Path(model_path).is_file()),
        "notes": notes,
    }


def cmd_probe_runtime(args: argparse.Namespace) -> dict:
    hw = _hardware_info()
    deps = {
        name: _module_version(name)
        for name in ("av", "numpy", "scipy", "soundfile", "onnxruntime", "sherpa_onnx", "psutil")
    }
    base_missing = [k for k in ("av", "numpy", "scipy", "soundfile") if not deps[k] or deps[k] == "error"]
    has_ort = bool(deps["onnxruntime"] and deps["onnxruntime"] != "error")
    has_sherpa = bool(deps["sherpa_onnx"] and deps["sherpa_onnx"] != "error")
    engine_missing = [] if (has_ort or has_sherpa) else ["onnxruntime"]

    requested_engine = args.engine
    if requested_engine == "auto":
        effective_engine = "onnxruntime" if has_ort else ("sherpa_onnx" if has_sherpa else "unavailable")
    elif requested_engine == "onnxruntime":
        effective_engine = "onnxruntime" if has_ort else "unavailable"
    else:
        effective_engine = "sherpa_onnx" if has_sherpa else "unavailable"

    model_path = args.model if args.model and Path(args.model).is_file() else None
    if effective_engine == "onnxruntime":
        provider_info = _probe_ort_provider(model_path, args.provider, hw["recommended_threads"])
    elif effective_engine == "sherpa_onnx":
        provider_info = _probe_sherpa_provider(model_path, args.provider)
    else:
        provider_info = {"available": False, "requested_provider": args.provider,
                         "effective_provider": "unavailable", "verified_with_model": False, "notes": []}

    return {
        "python": sys.executable,
        "python_version": platform.python_version(),
        "hardware": hw,
        "dependencies": deps,
        "missing_dependencies": base_missing + engine_missing,
        "ready_for_separation": not base_missing and (has_ort or has_sherpa),
        "ready_for_mix_only": not base_missing,
        "requested_engine": requested_engine,
        "effective_engine": effective_engine,
        "provider": provider_info,
        "effective_provider": provider_info.get("effective_provider", "unavailable"),
        "recommended_defaults": {
            "engine": effective_engine if effective_engine != "unavailable" else "onnxruntime",
            "num_threads": hw["recommended_threads"],
            "chunk_seconds": 5.78 if effective_engine == "onnxruntime" else 5.5,
            "overlap_seconds": 0.0 if effective_engine == "onnxruntime" else 0.5,
            "bit_depth": 24,
            "sfx_gain": 1.2,
            "harmonic_weight": 1.25,
            "crossfade_seconds": 0.1,
        },
    }


def _probe_audio_meta(source: Path, audio_stream_idx: int = 0) -> dict:
    import av
    import soundfile as sf

    has_video = False
    video_info = None
    ext = source.suffix.lower()
    if ext in SOUNDFILE_DIRECT_EXTS and audio_stream_idx == 0:
        try:
            info = sf.info(str(source))
            if info.frames > 0 and info.samplerate > 0 and info.channels > 0:
                return {
                    "sample_rate": int(info.samplerate),
                    "channels": int(info.channels),
                    "frames": int(info.frames),
                    "duration": float(info.frames) / float(info.samplerate),
                    "direct_soundfile": True,
                    "has_video": False,
                    "video": None,
                }
        except Exception:
            pass

    with av.open(str(source)) as container:
        if container.streams.video:
            has_video = True
            vs = container.streams.video[0]
            video_info = {
                "codec": vs.codec_context.name,
                "width": vs.width,
                "height": vs.height,
            }
        audio_streams = list(container.streams.audio)
        if not audio_streams:
            raise ValueError(f"输入文件不包含音轨（无可用音频流）：{source}")
        if audio_stream_idx < 0 or audio_stream_idx >= len(audio_streams):
            raise ValueError(
                f"音频流索引 audio_stream={audio_stream_idx} 超出范围（文件共 {len(audio_streams)} 条音轨）"
            )
        st = audio_streams[audio_stream_idx]
        sr = int(st.rate or st.codec_context.sample_rate or 44100)
        ch = int(st.channels or st.codec_context.channels or 2)
        dur = None
        if st.duration is not None and st.time_base is not None:
            dur = float(st.duration * st.time_base)
        elif container.duration is not None:
            dur = float(container.duration) / 1_000_000.0
        return {
            "sample_rate": sr,
            "channels": ch,
            "frames": int(round(dur * sr)) if dur is not None else None,
            "duration": dur,
            "direct_soundfile": False,
            "has_video": has_video,
            "video": video_info,
        }


def _decode_to_temp_wav(
    source: Path,
    dest_wav: Path,
    audio_stream_idx: int = 0,
    target_sr: int | None = None,
    target_channels: int | None = None,
) -> dict:
    """Stream-decode any PyAV-supported media audio track to float32 WAV in O(1) RAM."""
    import av
    import numpy as np
    import soundfile as sf

    with av.open(str(source)) as container:
        audio_streams = list(container.streams.audio)
        if not audio_streams:
            raise ValueError(f"输入文件不包含音轨（无可用音频流）：{source}")
        if audio_stream_idx < 0 or audio_stream_idx >= len(audio_streams):
            raise ValueError(
                f"音频流索引 audio_stream={audio_stream_idx} 超出范围（文件共 {len(audio_streams)} 条音轨）"
            )
        st = audio_streams[audio_stream_idx]
        src_sr = int(st.rate or st.codec_context.sample_rate or 44100)
        src_ch = int(st.channels or st.codec_context.channels or 2)
        out_sr = target_sr or src_sr
        if target_channels is not None:
            out_ch = target_channels
        else:
            out_ch = 1 if src_ch == 1 else 2  # Preserve mono; fold multichannel (>=2) cleanly to stereo
        layout = "mono" if out_ch == 1 else "stereo"
        resampler = av.AudioResampler(format="fltp", layout=layout, rate=out_sr)

        total_frames = 0
        with sf.SoundFile(str(dest_wav), mode="w", samplerate=out_sr, channels=out_ch, subtype="FLOAT") as wf:
            for frame in container.decode(st):
                for rf in resampler.resample(frame):
                    arr = rf.to_ndarray()  # (ch, samples) float32
                    if arr.size:
                        wf.write(np.ascontiguousarray(arr.T, dtype=np.float32))
                        total_frames += arr.shape[1]
            for rf in resampler.resample(None):
                arr = rf.to_ndarray()
                if arr.size:
                    wf.write(np.ascontiguousarray(arr.T, dtype=np.float32))
                    total_frames += arr.shape[1]

    if total_frames <= 0:
        raise ValueError(f"解码后未获得任何有效音频采样：{source}")
    return {
        "path": dest_wav,
        "original_sample_rate": src_sr,
        "original_channels": src_ch,
        "sample_rate": out_sr,
        "channels": out_ch,
        "frames": total_frames,
        "duration": float(total_frames) / float(out_sr),
    }


def _open_pcm_source(source: Path, tmp_dir: Path, audio_stream_idx: int = 0) -> dict:
    """Return a seekable lossless WAV/FLAC path without decoding if already directly readable."""
    meta = _probe_audio_meta(source, audio_stream_idx=audio_stream_idx)
    if meta["direct_soundfile"] and meta["channels"] in (1, 2):
        return {
            "path": source,
            "original_sample_rate": meta["sample_rate"],
            "original_channels": meta["channels"],
            "sample_rate": meta["sample_rate"],
            "channels": meta["channels"],
            "frames": meta["frames"],
            "duration": meta["duration"],
            "has_video": False,
            "video": None,
            "temp_decoded": False,
        }
    decoded_wav = tmp_dir / "decoded_source.wav"
    info = _decode_to_temp_wav(source, decoded_wav, audio_stream_idx=audio_stream_idx)
    info["has_video"] = meta["has_video"]
    info["video"] = meta["video"]
    info["temp_decoded"] = True
    return info


def _to_stereo(arr):
    import numpy as np
    if arr.ndim == 1:
        return np.stack([arr, arr], axis=1).astype(np.float32, copy=False)
    if arr.shape[1] == 1:
        return np.repeat(arr, 2, axis=1).astype(np.float32, copy=False)
    if arr.shape[1] == 2:
        return np.asarray(arr, dtype=np.float32)
    return np.asarray(arr[:, :2], dtype=np.float32)


def _match_channels(arr, target_ch: int):
    import numpy as np
    if arr.shape[1] == target_ch:
        return arr
    if target_ch == 1:
        return np.mean(arr, axis=1, keepdims=True, dtype=np.float32)
    return _to_stereo(arr)


def _resample_block(arr, src_sr: int, dst_sr: int, expected_len: int | None = None):
    import numpy as np
    from scipy.signal import resample_poly

    if src_sr == dst_sr:
        out = np.asarray(arr, dtype=np.float32)
    else:
        ratio = Fraction(dst_sr, src_sr).limit_denominator(1000)
        out = resample_poly(arr, ratio.numerator, ratio.denominator, axis=0).astype(np.float32, copy=False)
    if expected_len is not None:
        if out.shape[0] > expected_len:
            out = out[:expected_len]
        elif out.shape[0] < expected_len:
            pad = np.zeros((expected_len - out.shape[0], out.shape[1]), dtype=np.float32)
            out = np.concatenate([out, pad], axis=0)
    return out


class _OrtUvrRunner:
    """Exact UVR-MDX-NET single-block streaming runner on ONNX Runtime (bounded <= 1.45 GB RSS)."""

    def __init__(self, model_path: str, threads: int, provider_req: str):
        import numpy as np
        import onnxruntime as ort

        self.model_path = model_path
        self.threads = threads
        probe = _probe_ort_provider(model_path, provider_req, threads)
        ep = probe.get("effective_execution_provider", "CPUExecutionProvider")
        self.effective_provider = probe.get("effective_provider", "cpu")
        self.provider_notes = probe.get("notes", [])

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(model_path, sess_options=opts, providers=[ep])
        meta = self.sess.get_modelmeta().custom_metadata_map
        self.n_fft = int(meta.get("n_fft", 6144))
        self.hop = int(meta.get("hop_length", 1024))
        self.dim_t = int(meta.get("dim_t", 256))
        self.dim_f = int(meta.get("dim_f", 3072))
        self.trim = self.n_fft // 2
        self.chunk_size = self.hop * (self.dim_t - 1)
        self.gen_size = self.chunk_size - 2 * self.trim
        self.pad = self.n_fft // 2
        self.in_name = self.sess.get_inputs()[0].name
        self.out_name = self.sess.get_outputs()[0].name
        self.win = np.hanning(self.n_fft + 1)[:-1].astype(np.float32)
        self.win2 = self.win * self.win

    def process_window(self, seg_chunk_2):
        """Input: (chunk_size, 2) float32 @ 44.1kHz. Returns central (gen_size, 2) vocals float32."""
        import numpy as np

        seg = np.ascontiguousarray(seg_chunk_2.T, dtype=np.float32)
        seg_pad = np.pad(seg, ((0, 0), (self.pad, self.pad)), mode="reflect")
        s0, s1 = seg_pad.strides
        frames = np.lib.stride_tricks.as_strided(
            seg_pad,
            shape=(2, self.dim_t, self.n_fft),
            strides=(s0, self.hop * s1, s1),
        )
        spec = np.fft.rfft(frames * self.win[None, None, :], axis=-1)
        spec_f = spec[:, :, : self.dim_f].transpose(0, 2, 1)
        x = np.empty((1, 4, self.dim_f, self.dim_t), dtype=np.float32)
        x[0, 0] = spec_f[0].real
        x[0, 1] = spec_f[0].imag
        x[0, 2] = spec_f[1].real
        x[0, 3] = spec_f[1].imag
        y = self.sess.run([self.out_name], {self.in_name: x})[0][0]
        out_spec = np.zeros((2, self.n_fft // 2 + 1, self.dim_t), dtype=np.complex64)
        out_spec[0, : self.dim_f, :] = y[0] + 1j * y[1]
        out_spec[1, : self.dim_f, :] = y[2] + 1j * y[3]
        time_frames = np.fft.irfft(out_spec.transpose(0, 2, 1), n=self.n_fft, axis=-1).astype(np.float32)
        time_frames *= self.win[None, None, :]
        out_len = self.chunk_size + 2 * self.pad
        ola = np.zeros((2, out_len), dtype=np.float32)
        wsum = np.zeros(out_len, dtype=np.float32)
        for fi in range(self.dim_t):
            p = fi * self.hop
            ola[:, p : p + self.n_fft] += time_frames[:, fi, :]
            wsum[p : p + self.n_fft] += self.win2
        ola /= np.maximum(wsum[None, :], 1e-8)
        return ola[:, self.pad + self.trim : self.pad + self.trim + self.gen_size].T.copy()

    def close(self) -> None:
        self.sess = None
        _trim_process_memory()


class _SherpaUvrRunner:
    """Fallback single-window non-reused sherpa-onnx runner (bounded <= 1.45 GB RSS)."""

    def __init__(self, model_path: str, threads: int, provider_req: str, chunk_samples: int = SHERPA_SINGLE_WINDOW_SAMPLES):
        self.model_path = model_path
        self.threads = threads
        probe = _probe_sherpa_provider(model_path, provider_req)
        self.effective_provider = probe.get("effective_provider", "cpu")
        self.provider_notes = probe.get("notes", [])
        self.chunk_samples = max(UVR_SR, min(SHERPA_SINGLE_WINDOW_SAMPLES, int(chunk_samples)))

    def process_chunk(self, seg_n_2):
        """Input: (N, 2) float32 @ 44.1kHz (N <= 242,550). Returns (voc, acc) each (N, 2) float32."""
        import numpy as np
        import sherpa_onnx

        n = seg_n_2.shape[0]
        cfg = sherpa_onnx.OfflineSourceSeparationConfig(
            model=sherpa_onnx.OfflineSourceSeparationModelConfig(
                uvr=sherpa_onnx.OfflineSourceSeparationUvrModelConfig(model=self.model_path),
                num_threads=self.threads,
                provider=self.effective_provider,
            )
        )
        sep = sherpa_onnx.OfflineSourceSeparation(cfg)
        res = sep.process(sample_rate=UVR_SR, samples=np.ascontiguousarray(seg_n_2.T, dtype=np.float32))
        voc = np.asarray(res.stems[0].data, dtype=np.float32).T[:n].copy()
        acc = np.asarray(res.stems[1].data, dtype=np.float32).T[:n].copy()
        del res, sep
        gc.collect()
        return voc, acc

    def close(self) -> None:
        _trim_process_memory()


def _median_1d_threaded(arr, size: tuple[int, int], workers: int):
    import numpy as np
    from scipy.ndimage import median_filter

    if workers <= 1 or min(arr.shape) < 8:
        return median_filter(arr, size=size, mode="reflect")
    rows, cols = arr.shape
    out = np.empty_like(arr)
    if size[0] == 1:
        step = max(1, (rows + workers - 1) // workers)
        slices = [(i, min(rows, i + step)) for i in range(0, rows, step)]
        with ThreadPoolExecutor(max_workers=len(slices)) as ex:
            list(ex.map(lambda s: out.__setitem__(slice(s[0], s[1]), median_filter(arr[s[0]:s[1]], size=size, mode="reflect")), slices))
    else:
        step = max(1, (cols + workers - 1) // workers)
        slices = [(i, min(cols, i + step)) for i in range(0, cols, step)]
        with ThreadPoolExecutor(max_workers=len(slices)) as ex:
            list(ex.map(lambda s: out.__setitem__((slice(None), slice(s[0], s[1])), median_filter(arr[:, s[0]:s[1]], size=size, mode="reflect")), slices))
    return out


def _apply_bgm_removal_mask(
    voc_ctx,
    acc_ctx,
    sr: int,
    out_start: int,
    out_len: int,
    *,
    sfx_gain: float = 1.2,
    harmonic_weight: float = 1.25,
    time_median_frames: int = 97,
    freq_median_bins: int = 41,
    gaussian_sigma: float = 0.5,
    workers: int = 8,
):
    """Exact Section 3 STFT + 2D median-filter SFX-retention mask (float32, GIL-parallel).

    Returns (cleaned, sfx, bgm_only) sliced to [out_start : out_start + out_len],
    where sfx + bgm_only == acc (perfect reconstruction) and cleaned = voc + sfx * sfx_gain.
    """
    import numpy as np
    from scipy.ndimage import gaussian_filter
    from scipy.signal import istft, stft

    _, _, z = stft(acc_ctx.T, fs=sr, nperseg=STFT_NPERSEG, noverlap=STFT_NOVERLAP, axis=-1)
    m = np.mean(np.abs(z), axis=0).astype(np.float32)
    h = _median_1d_threaded(m, (1, int(time_median_frames)), workers)
    p = _median_1d_threaded(m, (int(freq_median_bins), 1), workers)
    hw = np.float32(harmonic_weight)
    mask = np.maximum(
        (p * p) / (p * p + (hw * h) ** 2 + 1e-16),
        0.5 * np.minimum(1.0, (p / (m + 1e-10)) ** 2),
    ).astype(np.float32)
    if gaussian_sigma > 0:
        mask = np.clip(gaussian_filter(mask, (gaussian_sigma, gaussian_sigma)), 0.0, 1.0).astype(np.float32)
    _, fx = istft(
        z * mask[None, :, :],
        fs=sr,
        nperseg=STFT_NPERSEG,
        noverlap=STFT_NOVERLAP,
        input_onesided=True,
        time_axis=-1,
        freq_axis=-2,
    )
    fx = fx[:, : acc_ctx.shape[0]].T.astype(np.float32)
    sl = slice(out_start, out_start + out_len)
    sfx_seg = fx[sl]
    bgm_seg = (acc_ctx[sl] - sfx_seg).astype(np.float32)
    cleaned_seg = (voc_ctx[sl] + sfx_seg * np.float32(sfx_gain)).astype(np.float32)
    return cleaned_seg, sfx_seg, bgm_seg


class _StreamingMetrics:
    """Compute verifiable before/after RMS & spectral flatness (overall + dialogue gaps) in O(1) RAM."""

    def __init__(self, sr: int):
        self.sr = sr
        self.frame_n = max(512, int(round(0.1 * sr)))  # 100ms analysis frames
        self.records: list[tuple[float, float, float, float, float]] = []  # (voc_rms, orig_e, proc_e, orig_sfm, proc_sfm)
        self.total_samples = 0
        self.orig_sq_sum = 0.0
        self.proc_sq_sum = 0.0
        self.peak_after = 0.0
        self.clipped_samples = 0

    def update(self, orig_blk, proc_blk, voc_blk=None) -> None:
        import numpy as np

        n = min(orig_blk.shape[0], proc_blk.shape[0])
        if n <= 0:
            return
        o = np.mean(orig_blk[:n], axis=1) if orig_blk.ndim == 2 else orig_blk[:n]
        p = np.mean(proc_blk[:n], axis=1) if proc_blk.ndim == 2 else proc_blk[:n]
        v = (np.mean(voc_blk[:n], axis=1) if voc_blk.ndim == 2 else voc_blk[:n]) if voc_blk is not None else p

        self.total_samples += n
        self.orig_sq_sum += float(np.sum(o.astype(np.float64) ** 2))
        self.proc_sq_sum += float(np.sum(p.astype(np.float64) ** 2))
        abs_p = np.abs(proc_blk[:n])
        blk_peak = float(np.max(abs_p))
        if blk_peak > self.peak_after:
            self.peak_after = blk_peak
        self.clipped_samples += int(np.sum(abs_p >= 0.9999))

        fn = self.frame_n
        n_fr = n // fn
        for i in range(n_fr):
            s = i * fn
            e = s + fn
            osub = o[s:e]
            psub = p[s:e]
            vsub = v[s:e]
            v_rms = float(np.sqrt(np.mean(vsub.astype(np.float64) ** 2)))
            o_e = float(np.mean(osub.astype(np.float64) ** 2))
            p_e = float(np.mean(psub.astype(np.float64) ** 2))
            o_sfm = self._frame_sfm(osub)
            p_sfm = self._frame_sfm(psub)
            self.records.append((v_rms, o_e, p_e, o_sfm, p_sfm))

    @staticmethod
    def _frame_sfm(seg) -> float:
        import numpy as np
        win = np.hanning(len(seg)).astype(np.float32)
        mag = np.abs(np.fft.rfft(seg * win)).astype(np.float64) + 1e-12
        gmean = math.exp(float(np.mean(np.log(mag))))
        amean = float(np.mean(mag))
        return gmean / max(amean, 1e-12)

    def summarize(self) -> dict:
        import numpy as np

        if self.total_samples <= 0:
            return {}
        orig_rms = math.sqrt(self.orig_sq_sum / self.total_samples) + 1e-12
        proc_rms = math.sqrt(self.proc_sq_sum / self.total_samples) + 1e-12
        orig_db = 20.0 * math.log10(orig_rms)
        proc_db = 20.0 * math.log10(proc_rms)
        out = {
            "region_rms_dbfs_before": round(orig_db, 2),
            "region_rms_dbfs_after": round(proc_db, 2),
            "region_rms_delta_db": round(proc_db - orig_db, 2),
            "peak_dbfs_after": round(20.0 * math.log10(max(self.peak_after, 1e-12)), 2),
            "clipped_samples": self.clipped_samples,
        }
        if self.records:
            arr = np.asarray(self.records, dtype=np.float64)
            out["region_spectral_flatness_before"] = round(float(np.mean(arr[:, 3])), 4)
            out["region_spectral_flatness_after"] = round(float(np.mean(arr[:, 4])), 4)
            thresh = float(np.percentile(arr[:, 0], 35))
            gaps = arr[arr[:, 0] <= thresh]
            if len(gaps) > 0:
                g_before_db = 20.0 * math.log10(math.sqrt(float(np.mean(gaps[:, 1]))) + 1e-12)
                g_after_db = 20.0 * math.log10(math.sqrt(float(np.mean(gaps[:, 2]))) + 1e-12)
                out["dialogue_gap_frames"] = int(len(gaps))
                out["dialogue_gap_rms_dbfs_before"] = round(g_before_db, 2)
                out["dialogue_gap_rms_dbfs_after"] = round(g_after_db, 2)
                out["dialogue_gap_rms_delta_db"] = round(g_after_db - g_before_db, 2)
                out["dialogue_gap_spectral_flatness_before"] = round(float(np.mean(gaps[:, 3])), 4)
                out["dialogue_gap_spectral_flatness_after"] = round(float(np.mean(gaps[:, 4])), 4)
        return out


class _CancelledError(RuntimeError):
    pass


def _check_cancel(cancel_flag: Path | None) -> None:
    if cancel_flag is not None and cancel_flag.exists():
        raise _CancelledError("任务已被用户取消")


class _ProgressTracker:
    def __init__(self, progress_file: Path | None, cancel_flag: Path | None):
        self.progress_file = progress_file
        self.cancel_flag = cancel_flag
        self.t0 = time.perf_counter()
        self.peak_rss_bytes = 0
        self._stop = threading.Event()
        self._proc = None
        try:
            import psutil
            self._proc = psutil.Process()
            self.peak_rss_bytes = self._proc.memory_info().rss
            self._thread = threading.Thread(target=self._poll, daemon=True)
            self._thread.start()
        except Exception:
            self._thread = None

    def _poll(self) -> None:
        while not self._stop.is_set():
            try:
                r = self._proc.memory_info().rss
                if r > self.peak_rss_bytes:
                    self.peak_rss_bytes = r
            except Exception:
                pass
            time.sleep(0.05)

    def current_rss_mb(self) -> float | None:
        if self._proc is None:
            return None
        try:
            return round(self._proc.memory_info().rss / 1048576.0, 1)
        except Exception:
            return None

    def peak_rss_mb(self) -> float | None:
        if self.peak_rss_bytes <= 0:
            return None
        return round(self.peak_rss_bytes / 1048576.0, 1)

    def emit(self, stage: str, completed_chunks: int, total_chunks: int) -> None:
        _check_cancel(self.cancel_flag)
        if self.progress_file is None:
            return
        elapsed = time.perf_counter() - self.t0
        pct = round(min(100.0, (completed_chunks * 100.0 / max(1, total_chunks))), 1)
        eta = round(elapsed / completed_chunks * max(0, total_chunks - completed_chunks), 1) if completed_chunks > 0 else None
        _atomic_write_json(self.progress_file, {
            "stage": stage,
            "completed_chunks": completed_chunks,
            "total_chunks": total_chunks,
            "percent": pct,
            "elapsed_seconds": round(elapsed, 2),
            "eta_seconds": eta,
            "rss_mb": self.current_rss_mb(),
            "peak_rss_mb": self.peak_rss_mb(),
            "updated_at": time.time(),
        })

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


def _stream_uvr_region_to_wavs(
    pcm_path: Path,
    src_sr: int,
    src_ch: int,
    reg_start: int,
    reg_end: int,
    *,
    model_path: str,
    engine: str,
    provider: str,
    threads: int,
    chunk_seconds: float | None,
    overlap_seconds: float | None,
    vocals_wav: Path | None,
    acc_wav: Path | None,
    sfx_wav: Path | None,
    bgm_wav: Path | None,
    cleaned_wav: Path | None,
    subtype: str,
    out_channels: int,
    apply_mask: bool,
    sfx_gain: float,
    harmonic_weight: float,
    time_median_frames: int,
    freq_median_bins: int,
    gaussian_sigma: float,
    tracker: _ProgressTracker,
    metrics: _StreamingMetrics | None,
    tmp_dir: Path,
) -> dict:
    """Stream-separate region [reg_start, reg_end) with bounded O(1) RAM and exact boundary fidelity."""
    import numpy as np
    import soundfile as sf

    reg_len_src = reg_end - reg_start
    if reg_len_src <= 0:
        raise ValueError("处理区间长度必须大于 0")

    # Prepare 44.1 kHz stereo source view for UVR without redundant resampling when src_sr == 44100
    need_resample = src_sr != UVR_SR
    if need_resample:
        uvr_in_wav = tmp_dir / "region_44k_stereo.wav"
        reg_len_44k = int(round(reg_len_src * UVR_SR / src_sr))
        with sf.SoundFile(str(pcm_path), mode="r") as rf, sf.SoundFile(
            str(uvr_in_wav), mode="w", samplerate=UVR_SR, channels=2, subtype="FLOAT"
        ) as wf:
            # Resample in overlapping blocks (block = 10s, pad = 0.2s) to keep O(1) RAM & zero filter-edge ripple
            blk = src_sr * 10
            pad = max(256, int(round(0.2 * src_sr)))
            pos = 0
            written_44k = 0
            while pos < reg_len_src:
                end = min(pos + blk, reg_len_src)
                c0 = max(0, pos - pad)
                c1 = min(reg_len_src, end + pad)
                rf.seek(reg_start + c0)
                raw = _to_stereo(rf.read(c1 - c0, dtype="float32", always_2d=True))
                rs = _resample_block(raw, src_sr, UVR_SR)
                off_44 = int(round((pos - c0) * UVR_SR / src_sr))
                cnt_44 = (reg_len_44k - written_44k) if end >= reg_len_src else int(round((end - pos) * UVR_SR / src_sr))
                slice_44 = rs[off_44 : off_44 + cnt_44]
                if slice_44.shape[0] < cnt_44:
                    slice_44 = np.concatenate([slice_44, np.zeros((cnt_44 - slice_44.shape[0], 2), dtype=np.float32)], axis=0)
                wf.write(slice_44)
                written_44k += slice_44.shape[0]
                pos = end
        uvr_src_path = uvr_in_wav
        uvr_base_offset = 0
        uvr_total_n = written_44k
    else:
        uvr_src_path = pcm_path
        uvr_base_offset = reg_start
        uvr_total_n = reg_len_src

    # Choose engine
    has_ort = importlib.util.find_spec("onnxruntime") is not None
    has_sherpa = importlib.util.find_spec("sherpa_onnx") is not None
    if engine == "auto":
        use_engine = "onnxruntime" if has_ort else ("sherpa_onnx" if has_sherpa else None)
    elif engine == "onnxruntime":
        use_engine = "onnxruntime" if has_ort else None
    else:
        use_engine = "sherpa_onnx" if has_sherpa else None
    if use_engine is None:
        raise RuntimeError(f"请求的分离引擎 '{engine}' 不可用，请安装 onnxruntime 或 sherpa-onnx。")

    # If resampling back to src_sr, write 44.1k outputs to temp first then stream-resample cleanly to exact reg_len_src
    v_target = (tmp_dir / "voc_44k.wav") if (vocals_wav and need_resample) else vocals_wav
    a_target = (tmp_dir / "acc_44k.wav") if (acc_wav and need_resample) else acc_wav
    s_target = (tmp_dir / "sfx_44k.wav") if (sfx_wav and need_resample) else sfx_wav
    b_target = (tmp_dir / "bgm_44k.wav") if (bgm_wav and need_resample) else bgm_wav
    c_target = (tmp_dir / "clean_44k.wav") if (cleaned_wav and need_resample) else cleaned_wav
    w_subtype = "FLOAT" if need_resample else subtype
    w_ch = 2 if need_resample else out_channels

    run_mask = bool(apply_mask or sfx_wav is not None or bgm_wav is not None)
    mask_pad = MASK_PAD_FRAMES * STFT_HOP  # 51,200 samples (~1.16s, exact multiple of 512)
    mask_workers = max(1, min(8, threads))

    vf = sf.SoundFile(str(v_target), mode="w", samplerate=UVR_SR, channels=w_ch, subtype=w_subtype) if v_target else None
    af = sf.SoundFile(str(a_target), mode="w", samplerate=UVR_SR, channels=w_ch, subtype=w_subtype) if a_target else None
    sxf = sf.SoundFile(str(s_target), mode="w", samplerate=UVR_SR, channels=w_ch, subtype=w_subtype) if s_target else None
    bgf = sf.SoundFile(str(b_target), mode="w", samplerate=UVR_SR, channels=w_ch, subtype=w_subtype) if b_target else None
    cf = sf.SoundFile(str(c_target), mode="w", samplerate=UVR_SR, channels=w_ch, subtype=w_subtype) if c_target else None

    effective_provider = "cpu"
    provider_notes: list[str] = []
    chunks_done = 0
    vocals_meter = _StreamingGatedMeter(UVR_SR)

    try:
        with sf.SoundFile(str(uvr_src_path), mode="r") as rf:
            prev_voc_tail = None
            prev_acc_tail = None
            pending_voc = None
            pending_acc = None
            pending_mix = None
            pending_valid = 0

            def _write_masked(ctx_v, ctx_a, left_len: int, valid_len: int, mix_ref, voc_ref) -> None:
                cleaned, sfx_seg, bgm_seg = _apply_bgm_removal_mask(
                    ctx_v, ctx_a, UVR_SR, left_len, valid_len,
                    sfx_gain=sfx_gain, harmonic_weight=harmonic_weight,
                    time_median_frames=time_median_frames, freq_median_bins=freq_median_bins,
                    gaussian_sigma=gaussian_sigma, workers=mask_workers,
                )
                if cf is not None:
                    cf.write(np.clip(_match_channels(cleaned, w_ch), -1.0, 1.0))
                if sxf is not None:
                    sxf.write(np.clip(_match_channels(sfx_seg, w_ch), -1.0, 1.0))
                if bgf is not None:
                    bgf.write(np.clip(_match_channels(bgm_seg, w_ch), -1.0, 1.0))
                if metrics is not None:
                    metrics.update(mix_ref[:valid_len], cleaned if apply_mask else voc_ref[:valid_len], voc_ref[:valid_len])

            def emit_block(voc_blk, acc_blk, mix_blk, valid_len: int) -> None:
                nonlocal prev_voc_tail, prev_acc_tail, pending_voc, pending_acc, pending_mix, pending_valid
                vocals_meter.update(voc_blk[:valid_len])
                if vf is not None:
                    vf.write(np.clip(_match_channels(voc_blk[:valid_len], w_ch), -1.0, 1.0))
                if af is not None:
                    af.write(np.clip(_match_channels(acc_blk[:valid_len], w_ch), -1.0, 1.0))
                if not run_mask:
                    if metrics is not None:
                        metrics.update(mix_blk[:valid_len], voc_blk[:valid_len], voc_blk[:valid_len])
                    return
                if pending_voc is not None:
                    lv = prev_voc_tail if prev_voc_tail is not None else np.empty((0, 2), dtype=np.float32)
                    la = prev_acc_tail if prev_acc_tail is not None else np.empty((0, 2), dtype=np.float32)
                    rv = voc_blk[: min(mask_pad, valid_len)]
                    ra = acc_blk[: min(mask_pad, valid_len)]
                    ctx_v = np.concatenate([lv, pending_voc, rv], axis=0)
                    ctx_a = np.concatenate([la, pending_acc, ra], axis=0)
                    _write_masked(ctx_v, ctx_a, lv.shape[0], pending_valid, pending_mix, pending_voc)
                    prev_voc_tail = pending_voc[-mask_pad:].copy()
                    prev_acc_tail = pending_acc[-mask_pad:].copy()
                pending_voc = voc_blk[:valid_len]
                pending_acc = acc_blk[:valid_len]
                pending_mix = mix_blk[:valid_len]
                pending_valid = valid_len

            def flush_mask_tail() -> None:
                nonlocal pending_voc, pending_acc, pending_mix, pending_valid
                if run_mask and pending_voc is not None:
                    lv = prev_voc_tail if prev_voc_tail is not None else np.empty((0, 2), dtype=np.float32)
                    la = prev_acc_tail if prev_acc_tail is not None else np.empty((0, 2), dtype=np.float32)
                    ctx_v = np.concatenate([lv, pending_voc], axis=0)
                    ctx_a = np.concatenate([la, pending_acc], axis=0)
                    _write_masked(ctx_v, ctx_a, lv.shape[0], pending_valid, pending_mix, pending_voc)
                    pending_voc = pending_acc = pending_mix = None
                    pending_valid = 0

            if use_engine == "onnxruntime":
                runner = _OrtUvrRunner(model_path, threads, provider)
                effective_provider = runner.effective_provider
                provider_notes = runner.provider_notes
                try:
                    gen_size = runner.gen_size
                    trim = runner.trim
                    chunk_size = runner.chunk_size
                    ov_n = int(round((overlap_seconds or 0.0) * UVR_SR))
                    ov_n = max(0, min(ov_n, gen_size // 2))
                    step = gen_size - ov_n
                    total_chunks = max(1, math.ceil(max(0, uvr_total_n - ov_n) / step)) if ov_n > 0 else max(1, math.ceil(uvr_total_n / gen_size))
                    tracker.emit("separating", 0, total_chunks)

                    prev_ov_voc = None
                    prev_ov_acc = None
                    prev_ov_mix = None
                    fade_in = (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, ov_n, dtype=np.float32)))[:, None] if ov_n > 0 else None

                    pos = 0
                    while pos < uvr_total_n:
                        _check_cancel(tracker.cancel_flag)
                        valid = min(gen_size, uvr_total_n - pos)
                        r0 = max(0, pos - trim)
                        r1 = min(uvr_total_n, pos + gen_size + trim)
                        rf.seek(uvr_base_offset + r0)
                        raw = _to_stereo(rf.read(r1 - r0, dtype="float32", always_2d=True))
                        seg = np.zeros((chunk_size, 2), dtype=np.float32)
                        lpad = r0 - (pos - trim)
                        seg[lpad : lpad + raw.shape[0]] = raw
                        voc_blk = runner.process_window(seg)[:valid]
                        mix_blk = seg[trim : trim + valid]
                        acc_blk = mix_blk - voc_blk

                        is_last = (pos + valid) >= uvr_total_n
                        if ov_n <= 0:
                            emit_block(voc_blk, acc_blk, mix_blk, valid)
                        else:
                            if prev_ov_voc is not None:
                                b = min(ov_n, valid, prev_ov_voc.shape[0])
                                fi = fade_in[:b] if b == ov_n else (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, b, dtype=np.float32)))[:, None]
                                voc_blk[:b] = prev_ov_voc[:b] * (1.0 - fi) + voc_blk[:b] * fi
                                acc_blk[:b] = prev_ov_acc[:b] * (1.0 - fi) + acc_blk[:b] * fi
                            if is_last:
                                emit_block(voc_blk, acc_blk, mix_blk, valid)
                            else:
                                keep = valid - ov_n
                                emit_block(voc_blk[:keep], acc_blk[:keep], mix_blk[:keep], keep)
                                prev_ov_voc = voc_blk[keep:].copy()
                                prev_ov_acc = acc_blk[keep:].copy()
                                prev_ov_mix = mix_blk[keep:].copy()

                        chunks_done += 1
                        tracker.emit("separating", chunks_done, total_chunks)
                        if is_last:
                            break
                        pos += step
                    flush_mask_tail()
                finally:
                    runner.close()
            else:
                # Fallback: sherpa-onnx single-window non-reused (5.5s, 0.5s overlap, bounded <= 1.45 GB)
                cs = int(round((chunk_seconds or 5.5) * UVR_SR))
                cs = max(UVR_SR, min(SHERPA_SINGLE_WINDOW_SAMPLES, cs))
                ov_n = int(round((overlap_seconds if overlap_seconds is not None else 0.5) * UVR_SR))
                ov_n = max(0, min(ov_n, cs // 3))
                step = cs - ov_n
                runner = _SherpaUvrRunner(model_path, threads, provider, chunk_samples=cs)
                effective_provider = runner.effective_provider
                provider_notes = runner.provider_notes
                try:
                    total_chunks = max(1, math.ceil(max(0, uvr_total_n - ov_n) / step))
                    tracker.emit("separating", 0, total_chunks)
                    prev_ov_voc = None
                    prev_ov_acc = None
                    fade_in = (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, ov_n, dtype=np.float32)))[:, None] if ov_n > 0 else None
                    pos = 0
                    while pos < uvr_total_n:
                        _check_cancel(tracker.cancel_flag)
                        valid = min(cs, uvr_total_n - pos)
                        rf.seek(uvr_base_offset + pos)
                        raw = _to_stereo(rf.read(valid, dtype="float32", always_2d=True))
                        voc_blk, acc_blk = runner.process_chunk(raw)
                        is_last = (pos + valid) >= uvr_total_n
                        if ov_n > 0 and prev_ov_voc is not None:
                            b = min(ov_n, valid, prev_ov_voc.shape[0])
                            fi = fade_in[:b] if b == ov_n else (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, b, dtype=np.float32)))[:, None]
                            voc_blk[:b] = prev_ov_voc[:b] * (1.0 - fi) + voc_blk[:b] * fi
                            acc_blk[:b] = prev_ov_acc[:b] * (1.0 - fi) + acc_blk[:b] * fi
                        if is_last or ov_n <= 0:
                            emit_block(voc_blk, acc_blk, raw, valid)
                        else:
                            keep = valid - ov_n
                            emit_block(voc_blk[:keep], acc_blk[:keep], raw[:keep], keep)
                            prev_ov_voc = voc_blk[keep:].copy()
                            prev_ov_acc = acc_blk[keep:].copy()
                        chunks_done += 1
                        tracker.emit("separating", chunks_done, total_chunks)
                        if is_last:
                            break
                        pos += step
                    flush_mask_tail()
                finally:
                    runner.close()
    finally:
        for h in (vf, af, sxf, bgf, cf):
            if h is not None:
                h.close()

    # If input sample rate != 44100, stream-resample temp 44.1k outputs back to exact src_sr & reg_len_src
    if need_resample:
        pairs = [
            (v_target, vocals_wav),
            (a_target, acc_wav),
            (s_target, sfx_wav),
            (b_target, bgm_wav),
            (c_target, cleaned_wav),
        ]
        for src_44, dst_orig in pairs:
            if src_44 is None or dst_orig is None:
                continue
            with sf.SoundFile(str(src_44), mode="r") as rf, sf.SoundFile(
                str(dst_orig), mode="w", samplerate=src_sr, channels=out_channels, subtype=subtype
            ) as wf:
                blk = UVR_SR * 10
                pad = max(256, int(round(0.2 * UVR_SR)))
                total_44 = rf.frames
                pos = 0
                written = 0
                while pos < total_44:
                    end = min(pos + blk, total_44)
                    c0 = max(0, pos - pad)
                    c1 = min(total_44, end + pad)
                    rf.seek(c0)
                    raw = rf.read(c1 - c0, dtype="float32", always_2d=True)
                    rs = _resample_block(raw, UVR_SR, src_sr)
                    off = int(round((pos - c0) * src_sr / UVR_SR))
                    cnt = (reg_len_src - written) if end >= total_44 else int(round((end - pos) * src_sr / UVR_SR))
                    piece = rs[off : off + cnt]
                    if piece.shape[0] < cnt:
                        piece = np.concatenate([piece, np.zeros((cnt - piece.shape[0], piece.shape[1]), dtype=np.float32)], axis=0)
                    wf.write(np.clip(_match_channels(piece, out_channels), -1.0, 1.0))
                    written += piece.shape[0]
                    pos = end

    return {
        "engine": use_engine,
        "effective_provider": effective_provider,
        "provider_notes": provider_notes,
        "chunks": chunks_done,
        "resampled": need_resample,
        "vocals_loudness": vocals_meter.summarize(),
    }


def _preserve_clean_original_intervals(
    orig_wav: Path,
    region_wav: Path,
    out_wav: Path,
    *,
    sr: int,
    channels: int,
    subtype: str,
    reg_start: int,
    reg_end: int,
    removed_wav: Path | None = None,
) -> dict[str, Any]:
    """Pass through 100% untouched original audio on silent or non-BGM/non-target sub-intervals."""
    import numpy as np
    import soundfile as sf

    reg_len = max(0, reg_end - reg_start)
    if reg_len <= 0:
        shutil.copyfile(region_wav, out_wav)
        return {"untouched_clean_ratio": 0.0, "active_windows": 0, "total_windows": 0}

    win = max(256, int(round(0.05 * sr)))  # 50ms windows
    n_win = max(1, (reg_len + win - 1) // win)
    active = np.zeros(n_win, dtype=bool)

    rem_sf = sf.SoundFile(str(removed_wav), mode="r") if (removed_wav is not None and removed_wav.is_file()) else None
    try:
        with sf.SoundFile(str(orig_wav), mode="r") as of, sf.SoundFile(str(region_wav), mode="r") as pf:
            for w in range(n_win):
                pos = w * win
                cnt = min(win, reg_len - pos)
                if cnt <= 0:
                    break
                of.seek(reg_start + pos)
                o_seg = _match_channels(of.read(cnt, dtype="float32", always_2d=True), channels)
                if rem_sf is not None:
                    rem_sf.seek(pos)
                    r_seg = _match_channels(rem_sf.read(cnt, dtype="float32", always_2d=True), channels)
                    if len(r_seg) < len(o_seg):
                        r_seg = np.vstack([r_seg, np.zeros((len(o_seg) - len(r_seg), channels), dtype=np.float32)])
                else:
                    pf.seek(pos)
                    p_seg = _match_channels(pf.read(cnt, dtype="float32", always_2d=True), channels)
                    if len(p_seg) < len(o_seg):
                        p_seg = np.vstack([p_seg, np.zeros((len(o_seg) - len(p_seg), channels), dtype=np.float32)])
                    r_seg = o_seg - p_seg
                o_db = 20.0 * math.log10(float(np.sqrt(np.mean(o_seg.astype(np.float64) ** 2))) + 1e-12)
                r_db = 20.0 * math.log10(float(np.sqrt(np.mean(r_seg.astype(np.float64) ** 2))) + 1e-12)
                if o_db > -56.0 and r_db > -50.0 and (r_db - o_db) > -18.0:
                    active[w] = True
    finally:
        if rem_sf is not None:
            rem_sf.close()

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
        if region_wav.resolve() != out_wav.resolve():
            shutil.copyfile(region_wav, out_wav)
        return {"untouched_clean_ratio": 0.0, "active_windows": int(np.sum(dilated)), "total_windows": int(n_win)}

    # Build smoothed per-window weights (smooth across +-1 window = ~100ms raised ramp) and stream-blend in O(1) RAM
    w_float = dilated.astype(np.float32)
    if n_win >= 3:
        padded_w = np.pad(w_float, (1, 1), mode="edge")
        w_smooth = (0.25 * padded_w[:-2] + 0.50 * padded_w[1:-1] + 0.25 * padded_w[2:]).astype(np.float32)
        w_smooth[w_smooth < 1e-4] = 0.0
        w_smooth[w_smooth > 1.0 - 1e-4] = 1.0
    else:
        w_smooth = w_float

    blk_wins = 80  # 4 seconds per block
    blk = win * blk_wins
    tmp_blend = out_wav.with_name(f".{out_wav.stem}.cleanblend.wav")
    with sf.SoundFile(str(orig_wav), mode="r") as of, sf.SoundFile(str(region_wav), mode="r") as pf, sf.SoundFile(
        str(tmp_blend), mode="w", samplerate=sr, channels=channels, subtype=subtype
    ) as wf:
        pos = 0
        w_cursor = 0
        while pos < reg_len:
            cnt = min(blk, reg_len - pos)
            n_sub = max(1, (cnt + win - 1) // win)
            # Linearly interpolate window centers across this block for click-free transitions
            w_slice = w_smooth[w_cursor : min(n_win, w_cursor + n_sub + 1)]
            if len(w_slice) == 0:
                alpha = np.zeros(cnt, dtype=np.float32)
            elif len(w_slice) == 1 or np.all(w_slice == w_slice[0]):
                alpha = np.full(cnt, float(w_slice[0]), dtype=np.float32)
            else:
                xs = np.minimum(cnt, np.arange(len(w_slice), dtype=np.float32) * win)
                if xs[-1] < cnt:
                    xs = np.append(xs, float(cnt))
                    w_slice = np.append(w_slice, float(w_slice[-1]))
                alpha = np.interp(np.arange(cnt, dtype=np.float32), xs, w_slice).astype(np.float32)
                alpha[alpha < 1e-4] = 0.0
                alpha[alpha > 1.0 - 1e-4] = 1.0

            of.seek(reg_start + pos)
            obuf = _match_channels(of.read(cnt, dtype="float32", always_2d=True), channels)
            if np.all(alpha == 0.0):
                wf.write(np.clip(obuf, -1.0, 1.0))
            else:
                pf.seek(pos)
                pbuf = _match_channels(pf.read(cnt, dtype="float32", always_2d=True), channels)
                if len(pbuf) < len(obuf):
                    pbuf = np.vstack([pbuf, obuf[len(pbuf) :]])
                mixed = obuf * (1.0 - alpha[:, None]) + pbuf[: len(obuf)] * alpha[:, None]
                wf.write(np.clip(mixed, -1.0, 1.0))
            pos += cnt
            w_cursor += n_sub
    os.replace(tmp_blend, out_wav)
    return {
        "untouched_clean_ratio": round(float(np.mean(~dilated)), 4),
        "active_windows": int(np.sum(dilated)),
        "total_windows": int(n_win),
    }


def _splice_region_with_crossfade(
    orig_wav: Path,
    region_wav: Path,
    out_wav: Path,
    *,
    sr: int,
    channels: int,
    subtype: str,
    reg_start: int,
    reg_end: int,
    crossfade_seconds: float,
) -> None:
    """Splice processed region back into untouched original audio with exact linear crossfade in O(1) RAM."""
    import numpy as np
    import soundfile as sf

    blk = sr * 4
    cf_n = max(0, int(round(crossfade_seconds * sr)))
    with sf.SoundFile(str(orig_wav), mode="r") as of, sf.SoundFile(str(region_wav), mode="r") as pf, sf.SoundFile(
        str(out_wav), mode="w", samplerate=sr, channels=channels, subtype=subtype
    ) as wf:
        total = of.frames
        reg_len = reg_end - reg_start
        cf_left = min(cf_n, reg_len // 2) if reg_start > 0 else 0
        cf_right = min(cf_n, reg_len // 2) if reg_end < total else 0

        # 1. Pre-region untouched original
        pos = 0
        while pos < reg_start:
            cnt = min(blk, reg_start - pos)
            of.seek(pos)
            wf.write(_match_channels(of.read(cnt, dtype="float32", always_2d=True), channels))
            pos += cnt

        # 2. Processed region with boundary linear crossfades
        rpos = 0
        while rpos < reg_len:
            cnt = min(blk, reg_len - rpos)
            pf.seek(rpos)
            pbuf = _match_channels(pf.read(cnt, dtype="float32", always_2d=True), channels)
            # Apply left crossfade if overlapping [0, cf_left)
            if cf_left > 0 and rpos < cf_left:
                b0 = rpos
                b1 = min(cf_left, rpos + cnt)
                of.seek(reg_start + b0)
                obuf = _match_channels(of.read(b1 - b0, dtype="float32", always_2d=True), channels)
                alpha = (np.arange(b0, b1, dtype=np.float32) / float(max(1, cf_left)))[:, None]
                pbuf[: b1 - b0] = obuf * (1.0 - alpha) + pbuf[: b1 - b0] * alpha
            # Apply right crossfade if overlapping [reg_len - cf_right, reg_len)
            if cf_right > 0 and (rpos + cnt) > (reg_len - cf_right):
                s0 = max(rpos, reg_len - cf_right)
                s1 = rpos + cnt
                of.seek(reg_start + s0)
                obuf = _match_channels(of.read(s1 - s0, dtype="float32", always_2d=True), channels)
                dist = (np.arange(s0, s1, dtype=np.float32) - float(reg_len - cf_right)) / float(max(1, cf_right))
                alpha = (1.0 - dist)[:, None]
                pbuf[s0 - rpos : s1 - rpos] = obuf * (1.0 - alpha) + pbuf[s0 - rpos : s1 - rpos] * alpha
            wf.write(np.clip(pbuf, -1.0, 1.0))
            rpos += cnt

        # 3. Post-region untouched original
        pos = reg_end
        while pos < total:
            cnt = min(blk, total - pos)
            of.seek(pos)
            wf.write(_match_channels(of.read(cnt, dtype="float32", always_2d=True), channels))
            pos += cnt


def _stream_mix_new_bgm(
    base_wav: Path,
    new_bgm_source: Path,
    out_wav: Path,
    *,
    sr: int,
    channels: int,
    subtype: str,
    bgm_gain_db: float,
    voice_gain_db: float,
    bgm_start: float,
    bgm_fade_in: float,
    bgm_fade_out: float,
    bgm_loop: bool,
    mix_start_sample: int,
    mix_end_sample: int,
    tmp_dir: Path,
    cancel_flag: Path | None,
    auto_align_bgm: bool = False,
    bgm_gain_explicit: bool = False,
    bgm_headroom_db: float = 10.0,
    vocals_active_db: float | None = None,
    reference_bgm_path: Path | None = None,
    reference_bgm_db: float | None = None,
    bgm_baseline_file: Path | None = None,
    bgm_loudness_group: str | None = None,
) -> dict:
    """Stream-mix new BGM onto base_wav in O(1) RAM with auto loudness alignment, fades, loop, and peak protection."""
    import numpy as np
    import soundfile as sf

    bgm_wav = tmp_dir / "decoded_new_bgm.wav"
    bgm_info = _decode_to_temp_wav(new_bgm_source, bgm_wav, audio_stream_idx=0, target_sr=sr, target_channels=channels)
    bgm_total = bgm_info["frames"]
    bgm_offset = max(0, int(round(bgm_start * sr)))
    if bgm_offset >= bgm_total:
        if bgm_loop:
            bgm_offset = bgm_offset % bgm_total
        else:
            raise ValueError(f"bgm_start ({bgm_start}s) 超出新 BGM 总时长 ({bgm_info['duration']:.2f}s)")

    mix_len = max(0, mix_end_sample - mix_start_sample)
    applied_bgm_gain_db = float(bgm_gain_db)
    loudness_alignment: dict = {"enabled": bool(auto_align_bgm)}

    if auto_align_bgm:
        # Measure BGM loudness over the actual played span (or full file if looped)
        bgm_measure_end = bgm_total if (bgm_loop and (bgm_offset + mix_len) > bgm_total) else min(bgm_total, bgm_offset + max(mix_len, sr))
        bgm_stats = _measure_wav_loudness(bgm_wav, bgm_offset, bgm_measure_end)
        bgm_src_db = bgm_stats.get("active_db")
        if bgm_src_db is None:
            bgm_stats = _measure_wav_loudness(bgm_wav, 0, bgm_total)
            bgm_src_db = bgm_stats.get("active_db")

        # Measure active voice loudness (prefer isolated UVR vocals if available, else gated active loudness of base_wav)
        voice_source = "uvr_vocals" if vocals_active_db is not None else "base_audio_gated"
        eff_voice_db = vocals_active_db
        if eff_voice_db is None:
            base_stats = _measure_wav_loudness(base_wav, mix_start_sample, mix_end_sample)
            eff_voice_db = base_stats.get("active_db")
        if eff_voice_db is not None:
            eff_voice_db = round(float(eff_voice_db) + float(voice_gain_db), 2)

        # Resolve cross-segment reference BGM loudness baseline (explicit dB > reference file > saved group baseline)
        ref_db: float | None = None
        align_source = "vocal_headroom_initial"
        if reference_bgm_db is not None:
            ref_db = round(float(reference_bgm_db), 2)
            align_source = "explicit_reference_db"
        elif reference_bgm_path is not None:
            ref_wav = tmp_dir / "decoded_ref_bgm.wav"
            _decode_to_temp_wav(reference_bgm_path, ref_wav, audio_stream_idx=0, target_sr=sr, target_channels=channels)
            ref_stats = _measure_wav_loudness(ref_wav)
            if ref_stats.get("active_db") is not None:
                ref_db = float(ref_stats["active_db"])
                align_source = "reference_bgm_path"
        else:
            saved_base = _read_bgm_baseline(bgm_baseline_file, bgm_loudness_group)
            if saved_base is not None:
                ref_db = round(float(saved_base["target_bgm_db"]), 2)
                align_source = "previous_segment_baseline"

        voice_ceiling_db = (
            round(eff_voice_db - float(bgm_headroom_db), 2)
            if (eff_voice_db is not None and eff_voice_db > -55.0)
            else None
        )
        clamped_below_voice = False
        if ref_db is not None:
            target_bgm_db = ref_db
            if voice_ceiling_db is not None and target_bgm_db > voice_ceiling_db:
                target_bgm_db = voice_ceiling_db
                clamped_below_voice = True
        elif voice_ceiling_db is not None:
            target_bgm_db = min(voice_ceiling_db, max(-42.0, min(-14.0, voice_ceiling_db)))
            clamped_below_voice = True
        else:
            target_bgm_db = -24.0
            align_source = "silent_voice_default"

        offset_db = float(bgm_gain_db) if bgm_gain_explicit else 0.0
        target_bgm_db = round(target_bgm_db + offset_db, 2)
        if voice_ceiling_db is not None and not bgm_gain_explicit and target_bgm_db > voice_ceiling_db:
            target_bgm_db = voice_ceiling_db
            clamped_below_voice = True

        if bgm_src_db is not None:
            applied_bgm_gain_db = round(max(-48.0, min(24.0, target_bgm_db - float(bgm_src_db))), 2)
        else:
            applied_bgm_gain_db = -12.0

        loudness_alignment = {
            "enabled": True,
            "alignment_source": align_source,
            "voice_measurement_source": voice_source,
            "voice_active_db": eff_voice_db,
            "bgm_source_db": bgm_src_db,
            "reference_bgm_db": ref_db,
            "bgm_headroom_db": float(bgm_headroom_db),
            "voice_ceiling_db": voice_ceiling_db,
            "target_bgm_db": target_bgm_db,
            "applied_gain_db": applied_bgm_gain_db,
            "clamped_below_voice": clamped_below_voice,
            "loudness_group": bgm_loudness_group,
        }
        if bgm_baseline_file and bgm_loudness_group and reference_bgm_db is None:
            _write_bgm_baseline(
                bgm_baseline_file,
                bgm_loudness_group,
                {
                    "target_bgm_db": target_bgm_db,
                    "voice_active_db": eff_voice_db,
                    "bgm_source": str(new_bgm_source),
                    "updated_at": time.time(),
                },
            )

    v_lin = float(10.0 ** (voice_gain_db / 20.0))
    b_lin = float(10.0 ** (applied_bgm_gain_db / 20.0))
    fi_n = max(0, int(round(bgm_fade_in * sr)))
    fo_n = max(0, int(round(bgm_fade_out * sr)))
    blk = sr * 2  # ~0.7 MB buffer

    peak = 0.0
    limiter_engaged = False

    with sf.SoundFile(str(base_wav), mode="r") as bf, sf.SoundFile(str(bgm_wav), mode="r") as mf, sf.SoundFile(
        str(out_wav), mode="w", samplerate=sr, channels=channels, subtype=subtype
    ) as wf:
        total = bf.frames
        pos = 0
        bgm_cursor = bgm_offset
        while pos < total:
            _check_cancel(cancel_flag)
            cnt = min(blk, total - pos)
            bf.seek(pos)
            base_seg = _match_channels(bf.read(cnt, dtype="float32", always_2d=True), channels)
            out_seg = base_seg * np.float32(v_lin)

            # Intersection of [pos, pos+cnt) with [mix_start_sample, mix_end_sample)
            ov0 = max(pos, mix_start_sample)
            ov1 = min(pos + cnt, mix_end_sample)
            if ov1 > ov0:
                need = ov1 - ov0
                bgm_seg = np.zeros((need, channels), dtype=np.float32)
                filled = 0
                while filled < need:
                    if bgm_cursor >= bgm_total:
                        if not bgm_loop:
                            break
                        bgm_cursor = 0
                    take = min(need - filled, bgm_total - bgm_cursor)
                    mf.seek(bgm_cursor)
                    bgm_seg[filled : filled + take] = mf.read(take, dtype="float32", always_2d=True)
                    filled += take
                    bgm_cursor += take

                # Compute smooth fade-in / fade-out envelope relative to [mix_start_sample, mix_end_sample)
                rel = np.arange(ov0 - mix_start_sample, ov1 - mix_start_sample, dtype=np.float32)
                env = np.ones(need, dtype=np.float32)
                if fi_n > 0:
                    env = np.minimum(env, np.clip(rel / float(fi_n), 0.0, 1.0))
                if fo_n > 0:
                    rem = float(mix_len) - rel
                    env = np.minimum(env, np.clip(rem / float(fo_n), 0.0, 1.0))
                out_seg[ov0 - pos : ov1 - pos] += bgm_seg * (env[:, None] * np.float32(b_lin))

            blk_peak = float(np.max(np.abs(out_seg)))
            if blk_peak > 0.999:
                limiter_engaged = True
                # Gentle soft-clip only above 0.95 to prevent harsh digital wrap/clipping
                above = np.abs(out_seg) > 0.95
                out_seg = np.where(
                    above,
                    np.sign(out_seg) * (0.95 + 0.049 * np.tanh((np.abs(out_seg) - 0.95) / 0.05)),
                    out_seg,
                ).astype(np.float32)
                blk_peak = float(np.max(np.abs(out_seg)))
            if blk_peak > peak:
                peak = blk_peak
            wf.write(np.clip(out_seg, -1.0, 1.0))
            pos += cnt

    return {
        "bgm_source": str(new_bgm_source),
        "bgm_duration": round(bgm_info["duration"], 3),
        "bgm_gain_db": applied_bgm_gain_db,
        "voice_gain_db": voice_gain_db,
        "bgm_loop": bgm_loop,
        "peak_dbfs": round(20.0 * math.log10(max(peak, 1e-12)), 2),
        "limiter_engaged": limiter_engaged,
        "loudness_alignment": loudness_alignment,
    }


def _remux_audio_into_video(
    video_source: Path,
    audio_wav: Path,
    output_video: Path,
    *,
    audio_codec: str = "auto",
    cancel_flag: Path | None = None,
) -> dict:
    """Stream-copy video packets via PyAV (ZERO video re-encoding) and mux new audio track."""
    import av
    import numpy as np
    import soundfile as sf

    ext = output_video.suffix.lower()
    if audio_codec == "auto":
        if ext == ".mov":
            codec_name = "pcm_s24le"
        elif ext == ".mkv":
            codec_name = "flac"
        else:
            codec_name = "aac"
    else:
        codec_name = audio_codec

    tmp_out = output_video.with_name(f".{output_video.stem}.{os.getpid()}.tmp{output_video.suffix}")
    output_video.parent.mkdir(parents=True, exist_ok=True)
    options = {"movflags": "+faststart"} if ext in {".mp4", ".m4v", ".mov"} else {}

    t0 = time.perf_counter()
    v_packets = 0
    try:
        with av.open(str(video_source), "r") as in_c, sf.SoundFile(str(audio_wav), mode="r") as af:
            if not in_c.streams.video:
                raise ValueError(f"源文件不包含视频流，无法回填视频：{video_source}")
            in_v = in_c.streams.video[0]
            sr = af.samplerate
            ch = af.channels
            layout = "mono" if ch == 1 else "stereo"

            with av.open(str(tmp_out), "w", options=options) as out_c:
                out_v = out_c.add_stream_from_template(in_v)
                out_a = out_c.add_stream(codec_name, rate=sr)
                out_a.layout = layout
                if codec_name == "aac":
                    out_a.bit_rate = 256000
                enc_fmt = out_a.format.name if out_a.format else "fltp"
                enc_resampler = (
                    av.AudioResampler(format=enc_fmt, layout=layout, rate=sr)
                    if enc_fmt != "fltp"
                    else None
                )

                for pkt in in_c.demux(in_v):
                    if pkt.dts is None:
                        continue
                    _check_cancel(cancel_flag)
                    pkt.stream = out_v
                    out_c.mux(pkt)
                    v_packets += 1

                pts = 0
                blk = 4096
                while True:
                    _check_cancel(cancel_flag)
                    data = af.read(blk, dtype="float32", always_2d=True)
                    if data.shape[0] == 0:
                        break
                    f32 = np.ascontiguousarray(data.T, dtype=np.float32)
                    frame = av.AudioFrame.from_ndarray(f32, format="fltp", layout=layout)
                    frame.sample_rate = sr
                    frame.pts = pts
                    pts += data.shape[0]
                    frames_to_encode = enc_resampler.resample(frame) if enc_resampler is not None else [frame]
                    for ef in frames_to_encode:
                        for pkt in out_a.encode(ef):
                            out_c.mux(pkt)
                if enc_resampler is not None:
                    for ef in enc_resampler.resample(None):
                        for pkt in out_a.encode(ef):
                            out_c.mux(pkt)
                for pkt in out_a.encode():
                    out_c.mux(pkt)

        os.replace(tmp_out, output_video)
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass

    elapsed = round(time.perf_counter() - t0, 3)
    with av.open(str(output_video), "r") as check_c:
        nv = check_c.streams.video[0]
        na = check_c.streams.audio[0]
        return {
            "output_video": str(output_video),
            "video_reencoded": False,
            "video_codec": nv.codec_context.name,
            "video_packets_copied": v_packets,
            "width": nv.width,
            "height": nv.height,
            "audio_codec": na.codec_context.name,
            "audio_sample_rate": na.rate,
            "audio_channels": na.channels,
            "duration_seconds": round(float(check_c.duration) / 1_000_000.0, 3) if check_c.duration else None,
            "remux_seconds": elapsed,
            "bytes": output_video.stat().st_size,
        }


def _stem_cache_key(source_sha256: str, audio_stream: int, model_key: str, sr: int, reg_start: int | None, reg_end: int | None) -> str:
    import hashlib
    span = "full" if (reg_start is None and reg_end is None) else f"{reg_start}:{reg_end}"
    raw = f"v1|{source_sha256}|{audio_stream}|{model_key}|{sr}|{span}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _find_stems_in_dir(directory: Path) -> tuple[Path, Path] | None:
    if not directory.is_dir():
        return None
    voc = directory / "vocals.wav"
    acc = directory / "accompaniment.wav"
    if voc.is_file() and acc.is_file():
        return voc, acc
    vocs = sorted(directory.glob("*_vocals.wav"))
    accs = sorted(directory.glob("*_accompaniment.wav"))
    if vocs and accs:
        return vocs[0], accs[0]
    return None


def _stem_cache_lookup(
    cache_root: Path | None,
    reuse_dir: Path | None,
    *,
    source_sha256: str,
    audio_stream: int,
    model_key: str,
    sr: int,
    reg_start: int,
    reg_end: int,
    total_frames: int,
) -> dict | None:
    import soundfile as sf

    reg_len = reg_end - reg_start
    if reuse_dir is not None:
        pair = _find_stems_in_dir(reuse_dir)
        if pair is not None:
            voc_p, acc_p = pair
            try:
                vi = sf.info(str(voc_p))
                ai = sf.info(str(acc_p))
                if vi.samplerate == sr and ai.samplerate == sr and min(vi.frames, ai.frames) >= reg_len:
                    frames = min(vi.frames, ai.frames)
                    if frames >= reg_end:
                        return {"vocals": voc_p, "accompaniment": acc_p, "offset": reg_start,
                                "source": "reuse_stems_dir", "dir": reuse_dir}
                    if abs(frames - reg_len) <= max(64, int(0.01 * sr)):
                        return {"vocals": voc_p, "accompaniment": acc_p, "offset": 0,
                                "source": "reuse_stems_dir", "dir": reuse_dir}
            except Exception:
                pass

    if cache_root is None or not source_sha256 or not cache_root.is_dir():
        return None

    def _check_entry(entry_dir: Path, source_label: str) -> dict | None:
        meta_p = entry_dir / "meta.json"
        voc_p = entry_dir / "vocals.wav"
        acc_p = entry_dir / "accompaniment.wav"
        if not (meta_p.is_file() and voc_p.is_file() and acc_p.is_file()):
            return None
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            if (meta.get("source_sha256") != source_sha256
                    or int(meta.get("audio_stream", -1)) != audio_stream
                    or meta.get("model_key") != model_key
                    or int(meta.get("sample_rate", 0)) != sr):
                return None
            c_start = int(meta.get("reg_start", 0))
            c_end = int(meta.get("reg_end", 0))
            if c_start <= reg_start and c_end >= reg_end:
                vi = sf.info(str(voc_p))
                ai = sf.info(str(acc_p))
                off = reg_start - c_start
                if vi.samplerate == sr and ai.samplerate == sr and min(vi.frames, ai.frames) >= off + reg_len:
                    meta["accessed_at"] = time.time()
                    try:
                        _atomic_write_json(meta_p, meta)
                    except OSError:
                        pass
                    return {
                        "vocals": voc_p,
                        "accompaniment": acc_p,
                        "offset": off,
                        "source": source_label,
                        "dir": entry_dir,
                        "meta": meta,
                    }
        except Exception:
            return None
        return None

    exact_key = _stem_cache_key(source_sha256, audio_stream, model_key, sr, reg_start, reg_end)
    hit = _check_entry(cache_root / exact_key, "exact_region_cache")
    if hit is not None:
        return hit

    full_key = _stem_cache_key(source_sha256, audio_stream, model_key, sr, None, None)
    hit = _check_entry(cache_root / full_key, "full_file_cache")
    if hit is not None:
        return hit

    # Also check any cached sub-range that completely covers [reg_start, reg_end]
    try:
        for child in sorted(cache_root.iterdir()):
            if child.is_dir() and child.name not in (exact_key, full_key):
                hit = _check_entry(child, "covering_region_cache")
                if hit is not None:
                    return hit
    except OSError:
        pass
    return None


def _prune_stem_cache(cache_root: Path, max_entries: int = 16, max_bytes: int = 4 * 1024 * 1024 * 1024) -> None:
    import shutil
    if not cache_root.is_dir():
        return
    entries = []
    for child in cache_root.iterdir():
        if not child.is_dir():
            continue
        meta_p = child / "meta.json"
        accessed = 0.0
        if meta_p.is_file():
            try:
                accessed = float(json.loads(meta_p.read_text(encoding="utf-8")).get("accessed_at") or 0.0)
            except Exception:
                accessed = child.stat().st_mtime
        else:
            accessed = child.stat().st_mtime
        sz = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
        entries.append((accessed, sz, child))
    entries.sort(key=lambda item: item[0])
    total_sz = sum(item[1] for item in entries)
    while entries and (len(entries) > max_entries or total_sz > max_bytes):
        _, sz, victim = entries.pop(0)
        shutil.rmtree(victim, ignore_errors=True)
        total_sz -= sz


def _stem_cache_save(cache_root: Path, key: str, voc_src: Path, acc_src: Path, meta: dict) -> Path | None:
    try:
        entry_dir = cache_root / key
        entry_dir.mkdir(parents=True, exist_ok=True)
        _atomic_publish(voc_src, entry_dir / "vocals.wav")
        _atomic_publish(acc_src, entry_dir / "accompaniment.wav")
        now = time.time()
        _atomic_write_json(entry_dir / "meta.json", {**meta, "created_at": now, "accessed_at": now})
        _prune_stem_cache(cache_root)
        return entry_dir
    except OSError:
        return None


def _process_cached_stems_to_wavs(
    voc_cache: Path,
    acc_cache: Path,
    cache_offset: int,
    reg_len: int,
    orig_pcm: Path,
    reg_start: int,
    sr: int,
    *,
    vocals_wav: Path | None,
    acc_wav: Path | None,
    sfx_wav: Path | None,
    bgm_wav: Path | None,
    cleaned_wav: Path | None,
    subtype: str,
    out_channels: int,
    apply_mask: bool,
    sfx_gain: float,
    harmonic_weight: float,
    time_median_frames: int,
    freq_median_bins: int,
    gaussian_sigma: float,
    threads: int,
    tracker: _ProgressTracker,
    metrics: _StreamingMetrics | None,
) -> dict:
    """Fast O(1)-RAM stem slicing & STFT BGM-removal mask directly from cached vocals/accompaniment WAVs (zero ML inference)."""
    import numpy as np
    import soundfile as sf

    run_mask = bool(apply_mask or sfx_wav is not None or bgm_wav is not None)
    mask_pad = int(round(MASK_PAD_FRAMES * STFT_HOP * sr / UVR_SR))
    mask_workers = max(1, min(8, threads))
    blk = max(sr * 4, mask_pad * 2)

    vf = sf.SoundFile(str(vocals_wav), mode="w", samplerate=sr, channels=out_channels, subtype=subtype) if vocals_wav else None
    af = sf.SoundFile(str(acc_wav), mode="w", samplerate=sr, channels=out_channels, subtype=subtype) if acc_wav else None
    sxf = sf.SoundFile(str(sfx_wav), mode="w", samplerate=sr, channels=out_channels, subtype=subtype) if sfx_wav else None
    bgf = sf.SoundFile(str(bgm_wav), mode="w", samplerate=sr, channels=out_channels, subtype=subtype) if bgm_wav else None
    cf = sf.SoundFile(str(cleaned_wav), mode="w", samplerate=sr, channels=out_channels, subtype=subtype) if cleaned_wav else None
    vocals_meter = _StreamingGatedMeter(sr)

    try:
        with sf.SoundFile(str(voc_cache), mode="r") as cvf, sf.SoundFile(str(acc_cache), mode="r") as caf, sf.SoundFile(str(orig_pcm), mode="r") as of:
            total_blks = max(1, math.ceil(reg_len / blk))
            tracker.emit("reusing_cached_stems", 0, total_blks)
            pos = 0
            idx = 0
            while pos < reg_len:
                _check_cancel(tracker.cancel_flag)
                cnt = min(blk, reg_len - pos)
                c0 = max(0, pos - mask_pad) if run_mask else pos
                c1 = min(reg_len, pos + cnt + mask_pad) if run_mask else (pos + cnt)
                left_pad = pos - c0

                cvf.seek(cache_offset + c0)
                v_ctx = _to_stereo(cvf.read(c1 - c0, dtype="float32", always_2d=True))
                caf.seek(cache_offset + c0)
                a_ctx = _to_stereo(caf.read(c1 - c0, dtype="float32", always_2d=True))
                v_blk = v_ctx[left_pad : left_pad + cnt]
                a_blk = a_ctx[left_pad : left_pad + cnt]

                of.seek(reg_start + pos)
                m_blk = _to_stereo(of.read(cnt, dtype="float32", always_2d=True))

                vocals_meter.update(v_blk)
                if vf is not None:
                    vf.write(np.clip(_match_channels(v_blk, out_channels), -1.0, 1.0))
                if af is not None:
                    af.write(np.clip(_match_channels(a_blk, out_channels), -1.0, 1.0))

                if run_mask:
                    cleaned, sfx_seg, bgm_seg = _apply_bgm_removal_mask(
                        v_ctx, a_ctx, sr, left_pad, cnt,
                        sfx_gain=sfx_gain, harmonic_weight=harmonic_weight,
                        time_median_frames=time_median_frames, freq_median_bins=freq_median_bins,
                        gaussian_sigma=gaussian_sigma, workers=mask_workers,
                    )
                    if cf is not None:
                        cf.write(np.clip(_match_channels(cleaned, out_channels), -1.0, 1.0))
                    if sxf is not None:
                        sxf.write(np.clip(_match_channels(sfx_seg, out_channels), -1.0, 1.0))
                    if bgf is not None:
                        bgf.write(np.clip(_match_channels(bgm_seg, out_channels), -1.0, 1.0))
                    if metrics is not None:
                        metrics.update(m_blk, cleaned if apply_mask else v_blk, v_blk)
                elif metrics is not None:
                    metrics.update(m_blk, v_blk, v_blk)

                pos += cnt
                idx += 1
                tracker.emit("reusing_cached_stems", idx, total_blks)
    finally:
        for h in (vf, af, sxf, bgf, cf):
            if h is not None:
                h.close()

    return {
        "engine": "stem_cache",
        "effective_provider": "cache",
        "provider_notes": ["reused_cached_stems_zero_inference"],
        "chunks": 0,
        "resampled": False,
        "vocals_loudness": vocals_meter.summarize(),
    }


def _atomic_publish(src_tmp: Path, dst_final: Path) -> None:
    dst_final.parent.mkdir(parents=True, exist_ok=True)
    # Use a staging file in destination directory for guaranteed atomic os.replace across filesystems
    stage = dst_final.with_name(f".{dst_final.name}.{os.getpid()}.stage")
    try:
        import shutil
        if src_tmp.resolve().parent == dst_final.resolve().parent:
            os.replace(src_tmp, dst_final)
            return
        shutil.copyfile(src_tmp, stage)
        os.replace(stage, dst_final)
    finally:
        if stage.exists():
            try:
                stage.unlink()
            except OSError:
                pass


def cmd_process(args: argparse.Namespace) -> dict:
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    mode = spec["mode"]
    source = Path(spec["source"]).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"找不到输入文件：{source}")

    progress_file = Path(args.progress_file) if args.progress_file else None
    cancel_flag = Path(args.cancel_flag) if args.cancel_flag else None
    tracker = _ProgressTracker(progress_file, cancel_flag)
    t_start = time.perf_counter()

    bit_depth = int(spec.get("bit_depth", 24))
    if bit_depth not in BIT_DEPTH_SUBTYPE:
        raise ValueError("bit_depth 仅支持 16、24 或 32")
    subtype = BIT_DEPTH_SUBTYPE[bit_depth]

    hw = _hardware_info()
    threads = int(spec["num_threads"]) if spec.get("num_threads") else hw["recommended_threads"]
    threads = max(1, min(32, threads))

    try:
        with tempfile.TemporaryDirectory(prefix="mm-audio-sep-") as tmp_str:
            tmp_dir = Path(tmp_str)
            tracker.emit("decoding", 0, 1)

            # For mix_bgm or replace_bgm with pre-cleaned clean_audio, decode base audio from clean_audio if supplied
            base_audio_input = Path(spec["clean_audio"]).resolve() if (
                mode in {"mix_bgm", "replace_bgm"} and spec.get("clean_audio") and Path(spec["clean_audio"]).is_file()
            ) else source
            skip_uvr = (mode == "mix_bgm") or (mode == "replace_bgm" and base_audio_input != source)

            pcm = _open_pcm_source(base_audio_input, tmp_dir, audio_stream_idx=int(spec.get("audio_stream", 0)))
            sr = pcm["sample_rate"]
            src_ch = pcm["channels"]
            total_frames = pcm["frames"]
            duration = pcm["duration"]
            preserve_channels = bool(spec.get("preserve_channels", True))
            out_ch = src_ch if preserve_channels else 2

            start_s = float(spec["start"]) if spec.get("start") is not None else 0.0
            end_s = float(spec["end"]) if spec.get("end") is not None else duration
            if start_s < 0 or end_s <= start_s:
                raise ValueError(f"无效区间：start={start_s}, end={end_s}")
            reg_start = max(0, min(total_frames, int(round(start_s * sr))))
            reg_end = max(reg_start + 1, min(total_frames, int(round(end_s * sr))))
            if reg_end <= reg_start:
                raise ValueError("所选时间区间超出了音频实际时长")
            full_range = (reg_start == 0 and reg_end >= total_frames)

            result: dict = {
                "status": "completed",
                "mode": mode,
                "source": str(source),
                "source_sample_rate": pcm["original_sample_rate"],
                "source_channels": pcm["original_channels"],
                "output_sample_rate": sr,
                "output_channels": out_ch,
                "bit_depth": bit_depth,
                "subtype": subtype,
                "duration_seconds": round(duration, 3),
                "region_seconds": [round(reg_start / sr, 3), round(reg_end / sr, 3)],
                "num_threads": threads,
                "outputs": {},
            }

            use_stem_cache = bool(spec.get("use_stem_cache", True))
            stem_cache_root = Path(spec["stem_cache_dir"]).resolve() if (use_stem_cache and spec.get("stem_cache_dir")) else None
            reuse_dir = Path(spec["reuse_stems_dir"]).resolve() if spec.get("reuse_stems_dir") else None
            source_sha256 = str(spec.get("source_sha256") or "")
            model_cache_key = str(spec.get("model_sha256") or Path(spec.get("model_path") or "").name)
            audio_stream_idx = int(spec.get("audio_stream", 0))

            if mode == "separate":
                voc_final = Path(spec["vocals_output"]).resolve()
                acc_final = Path(spec["accompaniment_output"]).resolve() if spec.get("accompaniment_output") else None
                sfx_final = Path(spec["sfx_output"]).resolve() if spec.get("sfx_output") else None
                bgm_final = Path(spec["bgm_output"]).resolve() if spec.get("bgm_output") else None
                voc_tmp = tmp_dir / "vocals_out.wav"
                acc_tmp = (tmp_dir / "acc_out.wav") if (acc_final or stem_cache_root is not None) else None
                sfx_tmp = (tmp_dir / "sfx_out.wav") if sfx_final else None
                bgm_tmp = (tmp_dir / "bgm_out.wav") if bgm_final else None
                metrics = _StreamingMetrics(sr)
                cache_hit = _stem_cache_lookup(
                    stem_cache_root, reuse_dir,
                    source_sha256=source_sha256, audio_stream=audio_stream_idx,
                    model_key=model_cache_key, sr=sr,
                    reg_start=reg_start, reg_end=reg_end, total_frames=total_frames,
                )
                if cache_hit is not None:
                    run_info = _process_cached_stems_to_wavs(
                        cache_hit["vocals"], cache_hit["accompaniment"], cache_hit["offset"],
                        reg_end - reg_start, pcm["path"], reg_start, sr,
                        vocals_wav=voc_tmp, acc_wav=acc_tmp, sfx_wav=sfx_tmp, bgm_wav=bgm_tmp, cleaned_wav=None,
                        subtype=subtype, out_channels=out_ch, apply_mask=False,
                        sfx_gain=float(spec.get("sfx_gain", 1.2)),
                        harmonic_weight=float(spec.get("harmonic_weight", 1.25)),
                        time_median_frames=int(spec.get("time_median_frames", 97)),
                        freq_median_bins=int(spec.get("freq_median_bins", 41)),
                        gaussian_sigma=float(spec.get("gaussian_sigma", 0.5)),
                        threads=threads, tracker=tracker, metrics=metrics,
                    )
                    result["stem_cache_hit"] = True
                    result["stem_cache_source"] = cache_hit["source"]
                    result["stem_cache_dir"] = str(cache_hit["dir"])
                else:
                    metrics = _StreamingMetrics(UVR_SR)
                    run_info = _stream_uvr_region_to_wavs(
                        pcm["path"], sr, src_ch, reg_start, reg_end,
                        model_path=spec["model_path"],
                        engine=spec.get("engine", "auto"),
                        provider=spec.get("provider", "auto"),
                        threads=threads,
                        chunk_seconds=spec.get("chunk_seconds"),
                        overlap_seconds=spec.get("overlap_seconds"),
                        vocals_wav=voc_tmp,
                        acc_wav=acc_tmp,
                        sfx_wav=sfx_tmp,
                        bgm_wav=bgm_tmp,
                        cleaned_wav=None,
                        subtype=subtype,
                        out_channels=out_ch,
                        apply_mask=False,
                        sfx_gain=float(spec.get("sfx_gain", 1.2)),
                        harmonic_weight=float(spec.get("harmonic_weight", 1.25)),
                        time_median_frames=int(spec.get("time_median_frames", 97)),
                        freq_median_bins=int(spec.get("freq_median_bins", 41)),
                        gaussian_sigma=float(spec.get("gaussian_sigma", 0.5)),
                        tracker=tracker,
                        metrics=metrics,
                        tmp_dir=tmp_dir,
                    )
                    result["stem_cache_hit"] = False
                    if stem_cache_root is not None and source_sha256 and voc_tmp.is_file() and acc_tmp and acc_tmp.is_file():
                        ckey = _stem_cache_key(
                            source_sha256, audio_stream_idx, model_cache_key, sr,
                            None if full_range else reg_start, None if full_range else reg_end,
                        )
                        saved_dir = _stem_cache_save(
                            stem_cache_root, ckey, voc_tmp, acc_tmp,
                            {"source_sha256": source_sha256, "audio_stream": audio_stream_idx,
                             "model_key": model_cache_key, "sample_rate": sr, "channels": out_ch,
                             "reg_start": reg_start, "reg_end": reg_end, "full_range": full_range},
                        )
                        if saved_dir is not None:
                            result["stem_cache_dir"] = str(saved_dir)
                _atomic_publish(voc_tmp, voc_final)
                outputs_map = {"vocals": str(voc_final)}
                if acc_tmp and acc_final:
                    _atomic_publish(acc_tmp, acc_final)
                    outputs_map["accompaniment"] = str(acc_final)
                if sfx_tmp and sfx_final:
                    _atomic_publish(sfx_tmp, sfx_final)
                    outputs_map["sfx"] = str(sfx_final)
                if bgm_tmp and bgm_final:
                    _atomic_publish(bgm_tmp, bgm_final)
                    outputs_map["bgm"] = str(bgm_final)
                result.update({
                    "engine": run_info["engine"],
                    "effective_provider": run_info["effective_provider"],
                    "provider_notes": run_info["provider_notes"],
                    "chunks": run_info["chunks"],
                    "resampled": run_info["resampled"],
                    "outputs": outputs_map,
                    "metrics": metrics.summarize(),
                })

            elif mode in {"remove_bgm", "remove_vocals", "replace_bgm", "mix_bgm"}:
                import shutil

                final_audio = Path(spec["output"]).resolve() if spec.get("output") else None
                clean_audio_out = Path(spec["clean_audio"]).resolve() if (
                    mode == "replace_bgm" and spec.get("clean_audio") and not skip_uvr
                ) else None
                output_video = Path(spec["output_video"]).resolve() if spec.get("output_video") else None

                cleaned_full_tmp = tmp_dir / "cleaned_full.wav"
                measured_vocals_active_db: float | None = None
                if not skip_uvr:
                    is_remove_vocals = mode == "remove_vocals"
                    preserve_clean = bool(spec.get("preserve_clean_intervals", True))
                    reg_clean_tmp = tmp_dir / "region_cleaned.wav"
                    need_cache_save = stem_cache_root is not None and bool(source_sha256)
                    voc_tmp = (tmp_dir / "vocals_out.wav") if (spec.get("vocals_output") or need_cache_save or (preserve_clean and is_remove_vocals)) else None
                    acc_tmp = (tmp_dir / "acc_out.wav") if (is_remove_vocals or spec.get("accompaniment_output") or need_cache_save) else None
                    sfx_tmp = (tmp_dir / "sfx_out.wav") if spec.get("sfx_output") else None
                    bgm_tmp = (tmp_dir / "bgm_out.wav") if (spec.get("bgm_output") or (preserve_clean and not is_remove_vocals)) else None
                    use_bgm_mask = not is_remove_vocals
                    cache_hit = _stem_cache_lookup(
                        stem_cache_root, reuse_dir,
                        source_sha256=source_sha256, audio_stream=audio_stream_idx,
                        model_key=model_cache_key, sr=sr,
                        reg_start=reg_start, reg_end=reg_end, total_frames=total_frames,
                    )
                    if cache_hit is not None:
                        metrics = _StreamingMetrics(sr)
                        run_info = _process_cached_stems_to_wavs(
                            cache_hit["vocals"], cache_hit["accompaniment"], cache_hit["offset"],
                            reg_end - reg_start, pcm["path"], reg_start, sr,
                            vocals_wav=voc_tmp if (spec.get("vocals_output") or (preserve_clean and is_remove_vocals)) else None,
                            acc_wav=acc_tmp if (is_remove_vocals or spec.get("accompaniment_output")) else None,
                            sfx_wav=sfx_tmp, bgm_wav=bgm_tmp,
                            cleaned_wav=None if is_remove_vocals else reg_clean_tmp,
                            subtype=subtype, out_channels=out_ch, apply_mask=use_bgm_mask,
                            sfx_gain=float(spec.get("sfx_gain", 1.2)),
                            harmonic_weight=float(spec.get("harmonic_weight", 1.25)),
                            time_median_frames=int(spec.get("time_median_frames", 97)),
                            freq_median_bins=int(spec.get("freq_median_bins", 41)),
                            gaussian_sigma=float(spec.get("gaussian_sigma", 0.5)),
                            threads=threads, tracker=tracker, metrics=metrics,
                        )
                        if is_remove_vocals and acc_tmp and acc_tmp.is_file():
                            shutil.copyfile(acc_tmp, reg_clean_tmp)
                        result["stem_cache_hit"] = True
                        result["stem_cache_source"] = cache_hit["source"]
                        result["stem_cache_dir"] = str(cache_hit["dir"])
                    else:
                        metrics = _StreamingMetrics(UVR_SR)
                        run_info = _stream_uvr_region_to_wavs(
                            pcm["path"], sr, src_ch, reg_start, reg_end,
                            model_path=spec["model_path"],
                            engine=spec.get("engine", "auto"),
                            provider=spec.get("provider", "auto"),
                            threads=threads,
                            chunk_seconds=spec.get("chunk_seconds"),
                            overlap_seconds=spec.get("overlap_seconds"),
                            vocals_wav=voc_tmp,
                            acc_wav=acc_tmp,
                            sfx_wav=sfx_tmp,
                            bgm_wav=bgm_tmp,
                            cleaned_wav=None if is_remove_vocals else reg_clean_tmp,
                            subtype=subtype,
                            out_channels=out_ch,
                            apply_mask=use_bgm_mask,
                            sfx_gain=float(spec.get("sfx_gain", 1.2)),
                            harmonic_weight=float(spec.get("harmonic_weight", 1.25)),
                            time_median_frames=int(spec.get("time_median_frames", 97)),
                            freq_median_bins=int(spec.get("freq_median_bins", 41)),
                            gaussian_sigma=float(spec.get("gaussian_sigma", 0.5)),
                            tracker=tracker,
                            metrics=metrics,
                            tmp_dir=tmp_dir,
                        )
                        if is_remove_vocals and acc_tmp and acc_tmp.is_file():
                            shutil.copyfile(acc_tmp, reg_clean_tmp)
                        result["stem_cache_hit"] = False
                        if need_cache_save and voc_tmp and voc_tmp.is_file() and acc_tmp and acc_tmp.is_file():
                            ckey = _stem_cache_key(
                                source_sha256, audio_stream_idx, model_cache_key, sr,
                                None if full_range else reg_start, None if full_range else reg_end,
                            )
                            saved_dir = _stem_cache_save(
                                stem_cache_root, ckey, voc_tmp, acc_tmp,
                                {"source_sha256": source_sha256, "audio_stream": audio_stream_idx,
                                 "model_key": model_cache_key, "sample_rate": sr, "channels": out_ch,
                                 "reg_start": reg_start, "reg_end": reg_end, "full_range": full_range},
                            )
                            if saved_dir is not None:
                                result["stem_cache_dir"] = str(saved_dir)
                    result.update({
                        "engine": run_info["engine"],
                        "effective_provider": run_info["effective_provider"],
                        "provider_notes": run_info["provider_notes"],
                        "chunks": run_info["chunks"],
                        "resampled": run_info["resampled"],
                        "metrics": metrics.summarize(),
                    })
                    vloud = run_info.get("vocals_loudness") or {}
                    if isinstance(vloud.get("active_db"), (int, float)):
                        measured_vocals_active_db = float(vloud["active_db"])
                    if voc_tmp and spec.get("vocals_output"):
                        vf_dst = Path(spec["vocals_output"]).resolve()
                        _atomic_publish(voc_tmp, vf_dst)
                        result["outputs"]["vocals"] = str(vf_dst)
                    if acc_tmp and spec.get("accompaniment_output"):
                        af_dst = Path(spec["accompaniment_output"]).resolve()
                        _atomic_publish(acc_tmp, af_dst)
                        result["outputs"]["accompaniment"] = str(af_dst)
                    if sfx_tmp and spec.get("sfx_output"):
                        sf_dst = Path(spec["sfx_output"]).resolve()
                        _atomic_publish(sfx_tmp, sf_dst)
                        result["outputs"]["sfx"] = str(sf_dst)
                    if bgm_tmp and spec.get("bgm_output"):
                        bf_dst = Path(spec["bgm_output"]).resolve()
                        _atomic_publish(bgm_tmp, bf_dst)
                        result["outputs"]["bgm"] = str(bf_dst)

                    if preserve_clean:
                        rem_ref = voc_tmp if is_remove_vocals else bgm_tmp
                        clean_guard = _preserve_clean_original_intervals(
                            pcm["path"], reg_clean_tmp, reg_clean_tmp,
                            sr=sr, channels=out_ch, subtype=subtype,
                            reg_start=reg_start, reg_end=reg_end,
                            removed_wav=rem_ref if (rem_ref and rem_ref.is_file()) else None,
                        )
                        result["untouched_clean_passthrough"] = clean_guard

                    if full_range:
                        cleaned_full_tmp = reg_clean_tmp
                    else:
                        tracker.emit("splicing", 1, 1)
                        _splice_region_with_crossfade(
                            pcm["path"], reg_clean_tmp, cleaned_full_tmp,
                            sr=sr, channels=out_ch, subtype=subtype,
                            reg_start=reg_start, reg_end=reg_end,
                            crossfade_seconds=float(spec.get("crossfade_seconds", 0.1)),
                        )
                    if clean_audio_out is not None:
                        _atomic_publish(cleaned_full_tmp, clean_audio_out)
                        result["outputs"]["clean_audio"] = str(clean_audio_out)
                else:
                    cleaned_full_tmp = pcm["path"]
                    result.update({
                        "engine": "bypass_uvr",
                        "effective_provider": "cpu",
                        "chunks": 0,
                        "reused_clean_audio": str(base_audio_input) if base_audio_input != source else None,
                    })

                final_mix_tmp = cleaned_full_tmp
                if mode in {"replace_bgm", "mix_bgm"}:
                    tracker.emit("mixing_bgm", 0, 1)
                    new_bgm_path = Path(spec["new_bgm_path"]).resolve()
                    if not new_bgm_path.is_file():
                        raise FileNotFoundError(f"找不到新 BGM 文件：{new_bgm_path}")
                    mixed_tmp = tmp_dir / "mixed_final.wav"
                    mix_region_only = bool(spec.get("bgm_region_only", False))
                    m_start = reg_start if mix_region_only else 0
                    m_end = reg_end if mix_region_only else total_frames
                    mix_info = _stream_mix_new_bgm(
                        cleaned_full_tmp, new_bgm_path, mixed_tmp,
                        sr=sr, channels=out_ch, subtype=subtype,
                        bgm_gain_db=float(spec.get("bgm_gain_db", -12.0)),
                        voice_gain_db=float(spec.get("voice_gain_db", 0.0)),
                        bgm_start=float(spec.get("bgm_start", 0.0)),
                        bgm_fade_in=float(spec.get("bgm_fade_in", 0.5)),
                        bgm_fade_out=float(spec.get("bgm_fade_out", 1.0)),
                        bgm_loop=bool(spec.get("bgm_loop", True)),
                        mix_start_sample=m_start,
                        mix_end_sample=m_end,
                        tmp_dir=tmp_dir,
                        cancel_flag=cancel_flag,
                        auto_align_bgm=bool(spec.get("auto_align_bgm", False)),
                        bgm_gain_explicit=bool(spec.get("bgm_gain_explicit", False)),
                        bgm_headroom_db=float(spec.get("bgm_headroom_db", 10.0)),
                        vocals_active_db=measured_vocals_active_db,
                        reference_bgm_path=Path(spec["reference_bgm_path"]).resolve() if spec.get("reference_bgm_path") else None,
                        reference_bgm_db=spec.get("reference_bgm_db"),
                        bgm_baseline_file=Path(spec["bgm_baseline_file"]) if spec.get("bgm_baseline_file") else None,
                        bgm_loudness_group=spec.get("bgm_loudness_group"),
                    )
                    result["bgm_mix"] = mix_info
                    final_mix_tmp = mixed_tmp
                    tracker.emit("mixing_bgm", 1, 1)

                if final_audio is not None:
                    _atomic_publish(final_mix_tmp, final_audio)
                    result["outputs"]["audio"] = str(final_audio)

                if output_video is not None:
                    tracker.emit("remuxing_video", 0, 1)
                    remux_info = _remux_audio_into_video(
                        source, final_mix_tmp, output_video,
                        audio_codec=str(spec.get("video_audio_codec", "auto")),
                        cancel_flag=cancel_flag,
                    )
                    result["video_remux"] = remux_info
                    result["outputs"]["video"] = str(output_video)
                    tracker.emit("remuxing_video", 1, 1)
            else:
                raise ValueError(f"不支持的处理模式：{mode}")

            elapsed = round(time.perf_counter() - t_start, 3)
            result["elapsed_seconds"] = elapsed
            result["peak_rss_mb"] = tracker.peak_rss_mb()
            try:
                edit_scripts = Path(__file__).resolve().parents[2] / "edit-from-source" / "scripts"
                if str(edit_scripts) not in sys.path:
                    sys.path.insert(0, str(edit_scripts))
                from media_input import record_media_provenance

                prov_parents = [{"path": str(source), "role": "audio_video_source"}]
                if spec.get("clean_audio") and Path(spec["clean_audio"]).is_file() and Path(spec["clean_audio"]).resolve() != source:
                    prov_parents.append({"path": str(Path(spec["clean_audio"]).resolve()), "role": "clean_audio"})
                if spec.get("new_bgm_path") and Path(spec["new_bgm_path"]).is_file():
                    prov_parents.append({"path": str(Path(spec["new_bgm_path"]).resolve()), "role": "bgm"})
                for out_p_str in (result.get("outputs") or {}).values():
                    if isinstance(out_p_str, str) and Path(out_p_str).is_file():
                        record_media_provenance(out_p_str, operation=f"process_audio_bgm:{mode}", parents=prov_parents)
            except Exception:
                pass
            tracker.emit("completed", 1, 1)
            return result
    finally:
        tracker.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local UVR audio separation & streaming BGM workflow worker")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe-runtime")
    p_probe.add_argument("--model", default=None)
    p_probe.add_argument("--provider", default="auto")
    p_probe.add_argument("--engine", default="auto")

    p_proc = sub.add_parser("process")
    p_proc.add_argument("--spec", required=True)
    p_proc.add_argument("--progress-file", default=None)
    p_proc.add_argument("--cancel-flag", default=None)

    p_meta = sub.add_parser("probe-media")
    p_meta.add_argument("source")
    p_meta.add_argument("--audio-stream", type=int, default=0)

    args = parser.parse_args(argv)
    try:
        if args.command == "probe-runtime":
            out = cmd_probe_runtime(args)
        elif args.command == "probe-media":
            out = _probe_audio_meta(Path(args.source).resolve(), audio_stream_idx=args.audio_stream)
        elif args.command == "process":
            out = cmd_process(args)
        else:
            raise ValueError(f"Unknown command: {args.command}")
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        return 0
    except _CancelledError as err:
        sys.stdout.write(json.dumps({"status": "cancelled", "error": str(err)}, ensure_ascii=False) + "\n")
        return 3
    except Exception as err:
        sys.stderr.write(f"{err}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
