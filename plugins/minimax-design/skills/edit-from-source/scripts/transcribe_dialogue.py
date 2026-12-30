"""Universal cross-device faster-whisper dialogue transcription with zero-config model discovery,
GPU CUDA / Apple Silicon / multi-core CPU auto-acceleration, Silero VAD filtering, and ASS/SRT/JSON export.
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
from importlib.metadata import PackageNotFoundError, version
import inspect
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from time import monotonic, perf_counter

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fast_media import ffmpeg, transcode
from media_acceleration import optically_center_ass_text
from media_index import atomic_write, digest
from media_input import edit_cache_root, polite_threads, resolve_media_input

SAMPLE_RATE = 16000
CACHE_VERSION = 2
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json")
MODEL_OPTIONAL_FILES = ("preprocessor_config.json", "vocabulary.txt", "vocabulary.json")
PREFERRED_MODEL_ALIASES = (
    "large-v3-turbo",
    "turbo",
    "medium",
    "small",
    "base",
    "large-v3",
    "medium.en",
    "small.en",
    "base.en",
)

_DLL_LOCK = threading.Lock()
_DLL_HANDLES: list[object] = []
_DLL_REGISTERED = False

_WARM_LOCK = threading.Lock()
_WARM_ENTRY: dict[str, object] = {}
_WARM_IDLE_SECONDS = 180.0
_WARM_TIMER: threading.Timer | None = None
_LAST_RUNTIME_INFO: dict[str, object] = {"device": "cpu", "compute_type": "int8"}


def _trim_process_memory():
    """Release freed Whisper/CTranslate2 pages back to the OS immediately after eviction."""
    gc.collect()
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.SetProcessWorkingSetSize(
                ctypes.c_void_p(k32.GetCurrentProcess()), ctypes.c_size_t(-1), ctypes.c_size_t(-1)
            )
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def _evict_warm_model() -> None:
    global _WARM_TIMER
    with _WARM_LOCK:
        had = bool(_WARM_ENTRY)
        _WARM_ENTRY.clear()
        _WARM_TIMER = None
    if had:
        _trim_process_memory()


def _touch_warm_timer() -> None:
    global _WARM_TIMER
    if _WARM_TIMER is not None:
        _WARM_TIMER.cancel()
    t = threading.Timer(_WARM_IDLE_SECONDS, _evict_warm_model)
    t.daemon = True
    t.start()
    _WARM_TIMER = t


def _physical_cpu_threads() -> int:
    """Choose optimal CTranslate2 CPU threads across Apple Silicon P-cores, Windows, Linux & Cloud VMs."""
    logical = os.cpu_count() or 4
    phys = None
    if sys.platform == "darwin":
        for key in ("hw.perflevel0.physicalcpu", "hw.physicalcpu"):
            try:
                out = subprocess.check_output(["sysctl", "-n", key], stderr=subprocess.DEVNULL, timeout=2)
                val = int(out.decode("utf-8", "ignore").strip())
                if val > 0:
                    phys = val
                    break
            except Exception:
                continue
    elif sys.platform.startswith("linux"):
        try:
            cores = set()
            phys_id = "0"
            for ln in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ln.startswith("physical id"):
                    phys_id = ln.split(":", 1)[1].strip()
                elif ln.startswith("core id"):
                    cores.add((phys_id, ln.split(":", 1)[1].strip()))
            if cores:
                phys = len(cores)
        except Exception:
            pass
    if phys is None:
        phys = max(1, logical // 2) if logical >= 4 else logical
    return max(1, min(phys, polite_threads(logical)))


def _register_cuda_runtime_dirs() -> list[str]:
    """Auto-discover CUDA 12 / cuBLAS / cuDNN runtime libraries across Windows & Linux setups."""
    global _DLL_REGISTERED
    with _DLL_LOCK:
        found_dirs: list[str] = []
        candidates: list[Path] = []
        for sp in list(sys.path):
            if not sp:
                continue
            base = Path(sp)
            for sub in (
                "nvidia/cublas/bin",
                "nvidia/cudnn/bin",
                "nvidia/cuda_runtime/bin",
                "nvidia/cublas/lib",
                "nvidia/cudnn/lib",
                "nvidia/cuda_runtime/lib",
                "ctranslate2.libs",
            ):
                cand = base / sub
                if cand.is_dir():
                    candidates.append(cand)
        extra_roots = [
            Path.home() / ".minimax-design",
            Path(os.environ.get("LOCALAPPDATA", "")) / "MiniMaxDesign" if os.environ.get("LOCALAPPDATA") else None,
            Path(os.environ.get("CUDA_PATH", "")) / "bin" if os.environ.get("CUDA_PATH") else None,
        ]
        if sys.platform.startswith("linux"):
            extra_roots.extend([Path("/usr/local/cuda/lib64"), Path("/usr/lib/x86_64-linux-gnu")])
        for er in extra_roots:
            if er and er.is_dir():
                if er.name in {"bin", "lib64", "x86_64-linux-gnu"}:
                    candidates.append(er)
                else:
                    for sub_hit in er.glob("**/site-packages/nvidia/*/bin"):
                        candidates.append(sub_hit)
                    for sub_hit in er.glob("**/site-packages/nvidia/*/lib"):
                        candidates.append(sub_hit)

        seen: set[str] = set()
        path_entries = os.environ.get("PATH", "").split(os.pathsep)
        for d in candidates:
            try:
                resolved = str(d.resolve())
            except OSError:
                continue
            norm_r = os.path.normcase(resolved)
            if norm_r in seen:
                continue
            seen.add(norm_r)
            found_dirs.append(resolved)
            if not _DLL_REGISTERED:
                if os.name == "nt" and hasattr(os, "add_dll_directory"):
                    try:
                        _DLL_HANDLES.append(os.add_dll_directory(resolved))
                    except OSError:
                        pass
                if resolved not in path_entries:
                    os.environ["PATH"] = resolved + os.pathsep + os.environ.get("PATH", "")
                if sys.platform.startswith("linux"):
                    for so_name in ("libcublas.so.12", "libcublasLt.so.12", "libcudnn.so.9"):
                        so_p = Path(resolved) / so_name
                        if so_p.is_file():
                            try:
                                ctypes.CDLL(str(so_p), mode=ctypes.RTLD_GLOBAL)
                            except OSError:
                                pass
        _DLL_REGISTERED = True
        return found_dirs


def _is_valid_ct2_dir(path: Path) -> bool:
    return path.is_dir() and all((path / name).is_file() for name in MODEL_FILES)


def _scan_local_whisper_snapshots() -> dict[str, Path]:
    """Discover already-cached local CTranslate2 faster-whisper directories across Windows/macOS/Linux."""
    discovered: dict[str, Path] = {}
    env_dir = os.environ.get("MINIMAX_ASR_MODEL")
    if env_dir:
        ep = Path(env_dir).expanduser()
        if _is_valid_ct2_dir(ep):
            discovered["env"] = ep.resolve()

    managed_root = Path.home() / ".minimax-design" / "models" / "asr"
    if managed_root.is_dir():
        for child in sorted(managed_root.iterdir()):
            if _is_valid_ct2_dir(child):
                discovered.setdefault(child.name.lower(), child.resolve())
            elif (child / "snapshots").is_dir():
                for snap in sorted((child / "snapshots").iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                    if _is_valid_ct2_dir(snap):
                        discovered.setdefault(child.name.lower(), snap.resolve())
                        break

    hf_roots = [
        Path(os.environ["HF_HUB_CACHE"]) if os.environ.get("HF_HUB_CACHE") else None,
        (Path(os.environ["HF_HOME"]) / "hub") if os.environ.get("HF_HOME") else None,
        Path.home() / ".cache" / "huggingface" / "hub",
    ]
    for hfr in hf_roots:
        if not hfr or not hfr.is_dir():
            continue
        for repo in sorted(hfr.glob("models--*whisper*")):
            snaps_dir = repo / "snapshots"
            if not snaps_dir.is_dir():
                continue
            valid_snaps = [s for s in snaps_dir.iterdir() if _is_valid_ct2_dir(s)]
            if not valid_snaps:
                continue
            best_snap = max(valid_snaps, key=lambda p: p.stat().st_mtime).resolve()
            low = repo.name.lower()
            for alias in PREFERRED_MODEL_ALIASES:
                if low.endswith(f"-{alias}") or low.endswith(f"_{alias}"):
                    discovered.setdefault(alias, best_snap)
                    break
            discovered.setdefault(low, best_snap)
    return discovered


def resolve_whisper_model(model: str | Path | None = None, *, allow_download: bool = True) -> Path:
    """Resolve explicit path, short alias ('auto'|'medium'|'small'|...), local HF cache, or managed download."""
    if isinstance(model, Path):
        if model.exists():
            return model.resolve()
        model = str(model).strip()

    req = (str(model).strip() if model is not None else "auto") or "auto"
    cand_path = Path(req).expanduser()
    if cand_path.exists():
        return cand_path.resolve()

    discovered = _scan_local_whisper_snapshots()
    req_low = req.lower()
    if req_low != "auto":
        if req_low in discovered:
            return discovered[req_low]
        for k, v in discovered.items():
            if k.endswith(req_low):
                return v
    else:
        if "env" in discovered:
            return discovered["env"]
        for pref in PREFERRED_MODEL_ALIASES:
            if pref in discovered:
                return discovered[pref]
        if discovered:
            return next(iter(discovered.values()))

    if allow_download:
        try:
            from faster_whisper.utils import download_model

            dl_alias = "small" if req_low == "auto" else req_low
            dest_root = Path.home() / ".minimax-design" / "models" / "asr" / dl_alias
            dest_root.mkdir(parents=True, exist_ok=True)
            dl_path = Path(download_model(dl_alias, output_dir=str(dest_root)))
            if _is_valid_ct2_dir(dl_path):
                return dl_path.resolve()
        except Exception:
            pass

    raise ValueError(
        f"No local faster-whisper CTranslate2 model found for {req!r}. "
        "Pass an existing model directory or model alias ('small', 'medium', 'large-v3-turbo') with network access."
    )


def default_asr_cache() -> Path:
    d = edit_cache_root() / "asr"
    d.mkdir(parents=True, exist_ok=True)
    return d


def decode_audio(source, stream):
    # With playback's shared zero point, preserve an audio stream's delayed start
    # and timestamp gaps while preparing the same samples for full and local ASR.
    return transcode(
        [
            "-i",
            str(source),
            "-map",
            f"0:a:{stream}",
            "-vn",
            "-af",
            f"aresample={SAMPLE_RATE}:async=1:first_pts=0",
            "-ac",
            "1",
            "-c:a",
            "pcm_f32le",
            "-f",
            "f32le",
            "-",
        ]
    )


def _has_loadable_cublas(cuda_dirs: list[str]) -> bool:
    """0.1ms pre-flight check so machines lacking cublas64_12/libcublas.so.12 never waste seconds loading CUDA weights."""
    if os.name == "nt":
        for d in cuda_dirs:
            cand = Path(d) / "cublas64_12.dll"
            if cand.is_file():
                try:
                    ctypes.WinDLL(str(cand))
                    return True
                except OSError:
                    pass
        try:
            ctypes.WinDLL("cublas64_12.dll")
            return True
        except OSError:
            return False
    if sys.platform.startswith("linux"):
        for d in cuda_dirs:
            cand = Path(d) / "libcublas.so.12"
            if cand.is_file():
                try:
                    ctypes.CDLL(str(cand))
                    return True
                except OSError:
                    pass
        try:
            ctypes.CDLL("libcublas.so.12")
            return True
        except OSError:
            return False
    return True


def _smoke_test_whisper_encode(wm) -> None:
    """Verify CUDA cuBLAS/cuDNN kernels actually execute (ctranslate2 loads cublas lazily on first encode)."""
    import numpy as np

    tiny = np.zeros(SAMPLE_RATE // 2, dtype=np.float32)
    feats = wm.feature_extractor(tiny)
    seg = feats[:, : wm.feature_extractor.nb_max_frames]
    wm.encode(seg)


def load_model(directory):
    """Load faster-whisper on the fastest healthy accelerator (CUDA float16 -> multi-core CPU int8) with warm cache."""
    global _LAST_RUNTIME_INFO
    try:
        import ctranslate2
        from faster_whisper import WhisperModel
    except ImportError as error:
        raise ValueError(
            f"Dialogue recognition requires a working local faster-whisper install: {error}"
        ) from error

    resolved_dir = str(Path(directory).resolve())
    force_cpu = os.environ.get("MINIMAX_FORCE_CPU_ONLY", "").strip().lower() in {"1", "true", "yes"}

    with _WARM_LOCK:
        if _WARM_ENTRY.get("dir") == resolved_dir and _WARM_ENTRY.get("model") is not None:
            _LAST_RUNTIME_INFO = dict(_WARM_ENTRY.get("runtime") or {})
            _touch_warm_timer()
            return _WARM_ENTRY["model"]

    cuda_dirs = _register_cuda_runtime_dirs()
    wm = None
    runtime_info: dict[str, object] = {}

    if not force_cpu:
        try:
            cuda_cnt = ctranslate2.get_cuda_device_count()
        except Exception:
            cuda_cnt = 0
        if cuda_cnt > 0 and _has_loadable_cublas(cuda_dirs):
            try:
                supported = set(ctranslate2.get_supported_compute_types("cuda"))
            except Exception:
                supported = {"float16", "int8_float16", "float32"}
            for ctype in ("float16", "int8_float16", "bfloat16", "int8"):
                if ctype not in supported:
                    continue
                try:
                    cand = WhisperModel(resolved_dir, device="cuda", compute_type=ctype, local_files_only=True)
                    _smoke_test_whisper_encode(cand)
                    wm = cand
                    runtime_info = {"device": "cuda", "compute_type": ctype}
                    break
                except Exception as exc:
                    wm = None
                    if "not found or cannot be loaded" in str(exc):
                        break
                    continue

    if wm is None:
        n_threads = _physical_cpu_threads()
        wm = WhisperModel(
            resolved_dir,
            device="cpu",
            compute_type="int8",
            cpu_threads=n_threads,
            local_files_only=True,
        )
        runtime_info = {"device": "cpu", "compute_type": "int8", "cpu_threads": n_threads}

    with _WARM_LOCK:
        _WARM_ENTRY.clear()
        _WARM_ENTRY["dir"] = resolved_dir
        _WARM_ENTRY["model"] = wm
        _WARM_ENTRY["runtime"] = runtime_info
        _WARM_ENTRY["loaded_at"] = monotonic()
        _LAST_RUNTIME_INFO = dict(runtime_info)
        _touch_warm_timer()
    return wm


def model_identity(directory, cache):
    directory = Path(directory).resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("Choose a local faster-whisper model directory")
    missing = [name for name in MODEL_FILES if not (directory / name).is_file()]
    if missing:
        raise ValueError(
            f"Incomplete local model directory, missing: {', '.join(missing)}"
        )
    try:
        packages = {name: version(name) for name in ("faster-whisper", "ctranslate2")}
    except PackageNotFoundError as error:
        raise ValueError(
            "Dialogue recognition requires a local faster-whisper install"
        ) from error
    files_meta = {}
    for name in (*MODEL_FILES, *MODEL_OPTIONAL_FILES):
        fp = directory / name
        if not fp.is_file():
            continue
        st = fp.stat()
        # Avoid re-reading 1.5-3.0 GB model.bin weights when callers pass a fresh cache folder!
        if st.st_size > 16 * 1024 * 1024:
            files_meta[name] = f"stat:{st.st_size}:{st.st_mtime_ns}"
        else:
            files_meta[name] = digest(fp, cache, "trusted-local")
    return {
        "files": files_meta,
        "packages": packages,
    }


def ffmpeg_identity():
    executable = Path(shutil.which(ffmpeg()) or ffmpeg()).resolve(strict=True)
    info = executable.stat()
    return [str(executable), info.st_size, info.st_mtime_ns]


def cached_result(path):
    try:
        result = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    if isinstance(result, dict) and isinstance(result.get("segments"), list):
        return result
    return None


def timestamp(value, offset, duration):
    return round(min(max(float(value), 0), duration) + offset, 6)


def _has_silero_vad_runtime() -> bool:
    try:
        import faster_whisper
        import onnxruntime  # noqa: F401

        vad_onnx = Path(faster_whisper.__file__).resolve().parent / "assets" / "silero_vad_v6.onnx"
        return vad_onnx.is_file()
    except Exception:
        return False


def _supports_vad_kwargs(transcribe_fn) -> bool:
    try:
        sig = inspect.signature(transcribe_fn)
        if "vad_filter" in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    except (TypeError, ValueError):
        return False


def recognize(model, samples, first, stop, language, beam_size):
    start = first / SAMPLE_RATE
    decoded = samples[first:stop]
    duration = len(decoded) / SAMPLE_RATE
    if not decoded.size:
        return {
            "language": language,
            "segments": [],
            "duration": len(samples) / SAMPLE_RATE,
        }
    extra_kw = {}
    if _has_silero_vad_runtime() and _supports_vad_kwargs(model.transcribe):
        extra_kw["vad_filter"] = True
        extra_kw["vad_parameters"] = {"min_silence_duration_ms": 100, "speech_pad_ms": 40}
        try:
            sig = inspect.signature(model.transcribe)
            if "hallucination_silence_threshold" in sig.parameters:
                extra_kw["hallucination_silence_threshold"] = 1.2
            if "no_speech_threshold" in sig.parameters:
                extra_kw["no_speech_threshold"] = 0.55
        except (TypeError, ValueError):
            pass

    segments, info = model.transcribe(
        decoded,
        language=language,
        beam_size=beam_size,
        word_timestamps=True,
        condition_on_previous_text=False,
        **extra_kw,
    )
    lines = []
    for segment in segments:
        line = {
            "start": timestamp(segment.start, start, duration),
            "end": timestamp(segment.end, start, duration),
            "text": segment.text.strip(),
            "words": [
                {
                    "start": timestamp(word.start, start, duration),
                    "end": timestamp(word.end, start, duration),
                    "text": word.word.strip(),
                }
                for word in segment.words or ()
            ],
        }
        if any(char.isalnum() for char in line["text"]) and line["start"] < line["end"]:
            lines.append(line)
    return {
        "language": info.language,
        "segments": lines,
        "duration": len(samples) / SAMPLE_RATE,
    }


def review_bounds(start, end):
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
        raise ValueError("Review bounds must be finite and follow 0 <= start < end")
    return math.floor(start * SAMPLE_RATE), math.ceil(end * SAMPLE_RATE)


def _format_srt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000.0)))
    hh = ms_total // 3_600_000
    mm = (ms_total % 3_600_000) // 60_000
    ss = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def _format_ass_ts(sec: float) -> str:
    cs_total = max(0, int(round(sec * 100.0)))
    hh = cs_total // 360_000
    mm = (cs_total % 360_000) // 6_000
    ss = (cs_total % 6_000) // 100
    cs = cs_total % 100
    return f"{hh}:{mm:02d}:{ss:02d}.{cs:02d}"


def render_segments_to_subtitle_text(segments: list[dict], *, fmt: str) -> str:
    """Format recognized segments into SRT or resolution-independent 1920x1080 optically-centered ASS."""
    if fmt == "srt":
        blocks = []
        for i, seg in enumerate(segments, 1):
            blocks.append(f"{i}\n{_format_srt_ts(seg['start'])} --> {_format_srt_ts(seg['end'])}\n{seg['text']}\n")
        return "\n".join(blocks)

    template_path = SCRIPTS_DIR.parent / "assets" / "default-subtitles.ass"
    if template_path.is_file():
        header_lines = [
            ln for ln in template_path.read_text(encoding="utf-8-sig").splitlines()
            if not ln.lstrip().startswith("; Dialogue:")
        ]
        header = "\n".join(header_lines).rstrip() + "\n"
    else:
        header = (
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n"
            "ScaledBorderAndShadow: yes\nYCbCr Matrix: TV.709\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Chinese,Microsoft YaHei,45,&H00FFFFFF,&H00FFFFFF,&H00151515,&H80000000,"
            "0,0,0,0,100,100,0,0,1,2.6,0.6,2,70,70,54,1\n"
            "Style: English,Segoe UI,33,&H00FFFFFF,&H00FFFFFF,&H00151515,&H80000000,"
            "0,0,0,0,100,100,0,0,1,2.6,0.6,2,70,70,54,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
    ev_lines = []
    for seg in segments:
        txt = str(seg["text"]).strip()
        if not txt:
            continue
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in txt)
        style_name = "Chinese" if has_cjk else "English"
        ev_lines.append(
            f"Dialogue: 0,{_format_ass_ts(seg['start'])},{_format_ass_ts(seg['end'])},{style_name},,0,0,0,,{txt}"
        )
    return optically_center_ass_text(header + "\n".join(ev_lines) + "\n")


def transcribe(
    source,
    model=None,
    cache=None,
    stream=0,
    language=None,
    beam_size=5,
    reviews=(),
    fingerprint="strict",
    output=None,
):
    started = perf_counter()
    if stream < 0 or beam_size < 1:
        raise ValueError(
            "Audio stream must be nonnegative and beam size must be positive"
        )
    windows = [None, *(review_bounds(*window) for window in reviews)]
    if isinstance(source, Path) and source.exists():
        source_path = source.resolve(strict=True)
    else:
        source_path = resolve_media_input(str(source), label="source")
    model_path = resolve_whisper_model(model)
    cache_path = Path(cache).expanduser().resolve() if cache is not None else default_asr_cache()
    cache_path.mkdir(parents=True, exist_ok=True)
    identity = {
        "version": CACHE_VERSION,
        "source_sha256": digest(source_path, cache_path, fingerprint),
        "audio_stream": stream,
        "ffmpeg": ffmpeg_identity(),
        "model": model_identity(model_path, cache_path),
        "language": language,
        "beam_size": beam_size,
    }
    entries = []
    for window in dict.fromkeys(windows):
        key = hashlib.sha256(
            json.dumps([identity, window], sort_keys=True).encode()
        ).hexdigest()
        path = cache_path / f"dialogue-{key}.json"
        entries.append((window, path, cached_result(path)))

    timings = {
        "cache_lookup": round(perf_counter() - started, 3),
        "decode": 0,
        "load_model": 0,
        "recognize": 0,
    }
    results = {}
    samples = None
    recognizer = None
    if any(hit is None for _, _, hit in entries):
        import numpy as np

        decoded_at = perf_counter()
        pcm = decode_audio(source_path, stream)
        samples = np.frombuffer(pcm, dtype="<f4")
        timings["decode"] = round(perf_counter() - decoded_at, 3)
        loaded_at = perf_counter()
        recognizer = load_model(model_path)
        timings["load_model"] = round(perf_counter() - loaded_at, 3)
    for window, path, hit in entries:
        if hit is None:
            began = perf_counter()
            first, stop = window or (0, len(samples))
            if window is not None and first >= len(samples):
                raise ValueError("Review starts outside the decoded audio stream")
            spoken_language = (
                results[None]["language"] if window is not None else language
            )
            hit = recognize(
                recognizer, samples, first, stop, spoken_language, beam_size
            )
            data = json.dumps(hit, ensure_ascii=False).encode()
            atomic_write(path, data)
            timings["recognize"] += perf_counter() - began
            reused = False
        else:
            reused = True
        results[window] = {**hit, "cache_hit": reused, "cache_path": str(path)}
        if window is not None:
            results[window]["window"] = [bound / SAMPLE_RATE for bound in window]
    samples = None
    timings["recognize"] = round(timings["recognize"], 3)
    timings["total"] = round(perf_counter() - started, 3)
    payload = {
        "source": str(source_path),
        "source_sha256": identity["source_sha256"],
        "audio_stream": stream,
        "status": "draft",
        "model_dir": str(model_path),
        "runtime": dict(_LAST_RUNTIME_INFO),
        "full": results[None],
        "reviews": [results[window] for window in windows[1:]],
        "timings_seconds": timings,
    }
    if output is not None:
        out_p = Path(output).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        suf = out_p.suffix.lower()
        if suf == ".srt":
            atomic_write(out_p, render_segments_to_subtitle_text(results[None]["segments"], fmt="srt").encode("utf-8"))
        elif suf in {".ass", ".ssa"}:
            atomic_write(out_p, render_segments_to_subtitle_text(results[None]["segments"], fmt="ass").encode("utf-8"))
        else:
            atomic_write(out_p, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
        payload["output_path"] = str(out_p)
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument(
        "--model",
        default="auto",
        help="Model alias ('auto'|'medium'|'small'|'large-v3-turbo') or local faster-whisper directory",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=None,
        help="Directory for source-time transcript drafts (defaults to ~/.minimax-design/cache/asr)",
    )
    parser.add_argument(
        "--audio-stream",
        type=int,
        default=0,
        help="Zero-based ordinal among the input's audio streams",
    )
    parser.add_argument(
        "--language", help="Spoken language code, or automatic detection when omitted"
    )
    parser.add_argument("--beam-size", type=int, default=3)
    parser.add_argument(
        "--script",
        type=Path,
        help="Compare quoted dialogue in a screenplay or timed storyboard",
    )
    parser.add_argument(
        "--review",
        action="append",
        nargs=2,
        metavar=("START", "END"),
        type=float,
        default=[],
    )
    parser.add_argument(
        "--fingerprint", choices=["strict", "trusted-local"], default="trusted-local"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path (.json draft, .srt, or 1080p optically-centered .ass)",
    )
    args = parser.parse_args()
    try:
        eff_cache = args.cache.resolve() if args.cache is not None else default_asr_cache()
        result = transcribe(
            args.source,
            args.model,
            eff_cache,
            args.audio_stream,
            args.language,
            args.beam_size,
            args.review,
            args.fingerprint,
            output=args.output,
        )
        if args.script:
            from script_dialogue import compare_script

            result["script_alignment"] = compare_script(
                args.script.resolve(strict=True),
                result["full"],
                result["reviews"],
                eff_cache,
            )
            if args.output and args.output.suffix.lower() == ".json":
                atomic_write(args.output.resolve(), json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8"))
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    # Escape non-ASCII so Windows' default console encoding cannot corrupt captions.
    print(json.dumps(result))


if __name__ == "__main__":
    main()
