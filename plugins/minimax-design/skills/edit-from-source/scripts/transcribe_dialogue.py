"""Transcribe local dialogue, with cached source-time results and optional review windows."""

import argparse
import ctypes
import gc
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import math
import os
from pathlib import Path
import shutil
import sys
from time import perf_counter

from fast_media import ffmpeg, transcode
from media_index import atomic_write, digest


def _trim_process_memory():
    """Release freed Whisper/CTranslate2 pages back to the OS immediately after inference."""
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

SAMPLE_RATE = 16000
CACHE_VERSION = 2
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json")
MODEL_OPTIONAL_FILES = ("preprocessor_config.json", "vocabulary.txt", "vocabulary.json")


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


def load_model(directory):
    try:
        from faster_whisper import WhisperModel
    except ImportError as error:
        raise ValueError(
            f"Dialogue recognition requires a working local faster-whisper install: {error}"
        ) from error
    return WhisperModel(
        str(directory), device="cpu", compute_type="int8", local_files_only=True
    )


def model_identity(directory, cache):
    directory = directory.resolve(strict=True)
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
    return {
        "files": {
            name: digest(directory / name, cache, "trusted-local")
            for name in (*MODEL_FILES, *MODEL_OPTIONAL_FILES)
            if (directory / name).is_file()
        },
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
    segments, info = model.transcribe(
        decoded,
        language=language,
        beam_size=beam_size,
        word_timestamps=True,
        condition_on_previous_text=False,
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


def transcribe(
    source,
    model,
    cache,
    stream=0,
    language=None,
    beam_size=5,
    reviews=(),
    fingerprint="strict",
):
    started = perf_counter()
    if stream < 0 or beam_size < 1:
        raise ValueError(
            "Audio stream must be nonnegative and beam size must be positive"
        )
    windows = [None, *(review_bounds(*window) for window in reviews)]
    source = source.resolve(strict=True)
    model = model.resolve(strict=True)
    cache = cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    identity = {
        "version": CACHE_VERSION,
        "source_sha256": digest(source, cache, fingerprint),
        "audio_stream": stream,
        "ffmpeg": ffmpeg_identity(),
        "model": model_identity(model, cache),
        "language": language,
        "beam_size": beam_size,
    }
    entries = []
    for window in dict.fromkeys(windows):
        key = hashlib.sha256(
            json.dumps([identity, window], sort_keys=True).encode()
        ).hexdigest()
        path = cache / f"dialogue-{key}.json"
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
    try:
        if any(hit is None for _, _, hit in entries):
            import numpy as np

            decoded_at = perf_counter()
            pcm = decode_audio(source, stream)
            samples = np.frombuffer(pcm, dtype="<f4")
            timings["decode"] = round(perf_counter() - decoded_at, 3)
            loaded_at = perf_counter()
            recognizer = load_model(model)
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
    finally:
        if recognizer is not None or samples is not None:
            recognizer = None
            samples = None
            _trim_process_memory()
    timings["recognize"] = round(timings["recognize"], 3)
    timings["total"] = round(perf_counter() - started, 3)
    return {
        "source": str(source),
        "source_sha256": identity["source_sha256"],
        "audio_stream": stream,
        "status": "draft",
        "full": results[None],
        "reviews": [results[window] for window in windows[1:]],
        "timings_seconds": timings,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument(
        "--model",
        required=True,
        type=Path,
        help="Existing local faster-whisper model directory",
    )
    parser.add_argument(
        "--cache",
        required=True,
        type=Path,
        help="Directory for source-time transcript drafts",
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
    parser.add_argument("--beam-size", type=int, default=5)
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
        "--fingerprint", choices=["strict", "trusted-local"], default="strict"
    )
    args = parser.parse_args()
    try:
        result = transcribe(
            args.source,
            args.model,
            args.cache,
            args.audio_stream,
            args.language,
            args.beam_size,
            args.review,
            args.fingerprint,
        )
        if args.script:
            from script_dialogue import compare_script

            result["script_alignment"] = compare_script(
                args.script.resolve(strict=True),
                result["full"],
                result["reviews"],
                args.cache.resolve(),
            )
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    # Escape non-ASCII so Windows' default console encoding cannot corrupt captions.
    print(json.dumps(result))


if __name__ == "__main__":
    main()
