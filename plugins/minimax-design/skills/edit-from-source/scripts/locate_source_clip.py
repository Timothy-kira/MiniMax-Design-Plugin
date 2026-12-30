"""Find the original time range of a single unchanged-speed clip by its audio."""

from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from fast_media import ffmpeg, metadata


RATE = 8000
BIN = 80


def file_signature(path):
    path = path.resolve(strict=True)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"path": str(path), "sha256": digest}


def clock(path):
    info = metadata(path)
    streams = info["streams"]
    audio = next(
        (stream for stream in streams if stream["codec_type"] == "audio"), None
    )
    video = next(
        (stream for stream in streams if stream["codec_type"] == "video"), None
    )
    if not audio or not video:
        raise ValueError(
            "Both picture and original audio are needed to locate the clip"
        )
    start = float(info["format"].get("start_time") or 0)
    video_end = (
        float(video.get("start_time") or 0)
        - start
        + float(video.get("duration") or info["format"]["duration"])
    )
    return audio["index"], float(audio.get("start_time") or 0) - start, video_end


def read_audio(path, index, np):
    data = subprocess.check_output(
        [
            ffmpeg(),
            "-v",
            "error",
            "-nostdin",
            "-i",
            str(path),
            "-map",
            f"0:{index}",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "f32le",
            "-",
        ]
    )
    pcm = np.frombuffer(data, dtype="<f4")
    # Difference consecutive samples to suppress low-frequency rumble and codec offsets.
    return np.diff(pcm, prepend=pcm[:1])


def energy(pcm, np):
    blocks = pcm[: len(pcm) // BIN * BIN].reshape(-1, BIN)
    return np.log1p(1000 * np.sqrt(np.mean(blocks**2, axis=1)))


def candidate_offsets(source_energy, template, np):
    n = len(template)
    centered = template - template.mean()
    squared = float(np.dot(centered, centered))
    if squared < 0.05 or len(source_energy) < n:
        return []
    size = len(source_energy) + n - 1
    fft_size = 1 << (size - 1).bit_length()
    corr = np.fft.irfft(
        np.fft.rfft(source_energy, fft_size) * np.fft.rfft(centered[::-1], fft_size),
        fft_size,
    )
    sums = np.r_[0.0, np.cumsum(source_energy, dtype=np.float64)]
    power = np.r_[0.0, np.cumsum(source_energy**2, dtype=np.float64)]
    variance = (power[n:] - power[:-n]) - (sums[n:] - sums[:-n]) ** 2 / n
    score = corr[n - 1 : len(source_energy)] / np.sqrt(
        squared * np.maximum(variance, 1e-8)
    )
    offsets = []
    for _ in range(10):
        peak = int(np.argmax(score))
        if score[peak] < 0.55:
            break
        offsets.append(peak * BIN)
        score[max(peak - 20, 0) : peak + 21] = -1
    return offsets


def refine(source_pcm, template, coarse, np):
    pad = 3 * BIN
    left = max(0, coarse - pad)
    right = min(len(source_pcm), coarse + len(template) + pad)
    segment = source_pcm[left:right]
    if len(segment) < len(template):
        return -1.0, 0
    n = len(template)
    fft_size = 1 << (len(segment) + n - 2).bit_length()
    corr = np.fft.irfft(
        np.fft.rfft(segment, fft_size) * np.fft.rfft(template[::-1], fft_size), fft_size
    )
    maxima = np.r_[0.0, np.cumsum(segment**2, dtype=np.float64)]
    denom = np.sqrt(
        np.dot(template, template) * np.maximum(maxima[n:] - maxima[:-n], 1e-10)
    )
    scores = corr[n - 1 : len(segment)] / denom
    peak = int(np.argmax(scores))
    return float(scores[peak]), left + peak


def match_audio(source, clip, np):
    if len(clip) < 2 * RATE or len(source) + RATE // 16 < len(clip):
        raise ValueError(
            "Need a clip of at least two seconds within the original audio"
        )
    pattern_len = min(160 * BIN, len(clip) // 2 // BIN * BIN)
    # Sample throughout the clip, including both ends. Silent windows cannot anchor it.
    starts = sorted(
        set(int(x) // BIN * BIN for x in np.linspace(0, len(clip) - pattern_len, 9))
    )
    source_energy = energy(source, np)
    anchors = []
    for start in starts:
        template = clip[start : start + pattern_len]
        if float(np.sqrt(np.mean(template**2))) < 0.001:
            continue
        coarse = candidate_offsets(source_energy, energy(template, np), np)
        candidates = sorted(
            (refine(source, template, offset, np) for offset in coarse), reverse=True
        )
        if not candidates or candidates[0][0] < 0.72:
            continue
        best, position = candidates[0]
        if any(
            score > best - 0.04 and abs(other - position) > RATE // 20
            for score, other in candidates[1:]
        ):
            continue
        anchors.append((start, position - start))
    if len(anchors) < 2 or anchors[-1][0] - anchors[0][0] < pattern_len * 0.7:
        raise ValueError("Could not find a unique matching range in the original audio")
    offsets = [offset for _, offset in anchors]
    if max(offsets) - min(offsets) > RATE * 0.02:
        raise ValueError(
            "Audio offsets disagree. Use the original cut list for a multi-cut edit"
        )
    offset = int(round(float(np.median(offsets))))
    # Confirm the whole proposed span, including any seams between anchors.
    checks = []
    width = len(clip) // 8
    for start in range(0, len(clip), width):
        lo = max(start, -offset)
        hi = min(start + width, len(clip), len(source) - offset)
        if hi - lo < RATE // 8:
            continue
        x, y = clip[lo:hi], source[lo + offset : hi + offset]
        energy_x = float(np.dot(x, x))
        if energy_x > (hi - lo) * 1e-6:
            confidence = float(np.dot(x, y)) / max(
                (energy_x * float(np.dot(y, y))) ** 0.5, 1e-9
            )
            checks.append(confidence)
    if not checks or min(checks) < 0.63:
        raise ValueError(
            "The original sound differs across this span. Use the edit's cut list"
        )
    return offset / RATE, len(anchors)


def locate(source, clip, receipt):
    import numpy as np

    source_info = file_signature(source)
    clip_info = file_signature(clip)
    receipt = receipt.resolve()
    paths = [source.resolve(), clip.resolve()]
    if any(
        receipt == path or (receipt.exists() and receipt.samefile(path))
        for path in paths
    ):
        raise ValueError("Choose a separate JSON receipt")
    if receipt.is_file():
        try:
            current = json.loads(receipt.read_text(encoding="utf-8"))
            if (
                current["schema"] == 1
                and current["source"] == source_info
                and current["clip"] == clip_info
                and 0 <= current["source_in"] < current["source_out"]
            ):
                return {**current, "reused": True}
        except (ValueError, KeyError, TypeError):
            pass
    source_stream, source_start, source_end = clock(source)
    clip_stream, clip_start, clip_end = clock(clip)
    original_pcm = read_audio(source, source_stream, np)
    clip_pcm = read_audio(clip, clip_stream, np)
    offset, count = match_audio(original_pcm, clip_pcm, np)
    start = offset + source_start - clip_start
    if start < -0.05 or start + clip_end > source_end + 0.05:
        raise ValueError("The inferred picture interval is outside the original")
    start = max(0.0, start)
    result = {
        "schema": 1,
        "source": source_info,
        "clip": clip_info,
        "source_in": round(start, 6),
        "source_out": round(min(source_end, start + clip_end), 6),
        "audio_anchors": count,
    }
    receipt.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=receipt.parent) as tmp:
        staged = Path(tmp) / "match.json"
        staged.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        staged.replace(receipt)
    return {**result, "reused": False}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("clip", type=Path)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    result = locate(args.source, args.clip, args.receipt)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
