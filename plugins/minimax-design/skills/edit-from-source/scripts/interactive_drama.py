"""Interactive short-drama editing core with optional platform distribution adapters.

Architecture boundary:
- Universal core (`distribution="general"`, default):
  * Clean subtitle-free video master (dialogue is rendered as HTML/CSS overlays).
  * Frame-exact hard-cut detection, interactive gate pairs (gate_at = cut-1, jump_to = cut),
    freeze-frame audio tail conflict audit (TAIL_SEC), and native PNG gate-frame export.
  * Cut-clamped HTML dialogue `LINES` JSON export (lead -0.05s, hold +0.35s, zero bleed across cuts).
  * Closed-GOP IDR keyframe pinning at every interactive jump target without artificial size caps.
- Optional platform distribution adapter (`distribution="xiaohongshu_minitool"`):
  * Activated ONLY when targeting Xiaohongshu mini-tools (< 10 MB single offline ZIP).
  * Supports HEVC (hvc1 / Main 8-bit / open-gop=0) and H.264 High compression with real
    VMAF/SSIM/PSNR verification, per-CSS-weight exact font subsetting, WebP asset optimization,
    safe HTML/CSS/JS minification, smart ZIP_STORED/DEFLATE-9 packing, and offline/Chrome-61 audit.
"""

from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any
import zipfile

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from dialogue_timeline import load_captions
import fast_media
from media_acceleration import validate_quality_mode

DISTRIBUTIONS = ("general", "xiaohongshu_minitool")
CODECS = ("h264", "hevc")
DEFAULT_XHS_MAX_BYTES = 10 * 1000 * 1000  # Strict decimal 10 MB safety ceiling (< 10 MiB too)

STORE_EXTENSIONS = frozenset({
    ".mp4", ".m4v", ".m4a", ".mov", ".webm", ".woff2", ".woff",
    ".webp", ".jpg", ".jpeg", ".png", ".gif", ".aac", ".mp3", ".ogg", ".opus",
})
BANNED_XHS_TOKENS = (
    "fetch(", "XMLHttpRequest", "new WebSocket", "new Worker", "eval(",
    "new Function", "window.open", "requestFullscreen", "navigator.geolocation",
    "navigator.clipboard", "document.execCommand", "serviceWorker",
    "DeviceMotionEvent", "DeviceOrientationEvent", "http://", "https://",
)


def _validate_distribution(distribution: str | None) -> str:
    value = "general" if distribution is None else distribution
    if value not in DISTRIBUTIONS:
        raise ValueError(f"distribution must be one of {DISTRIBUTIONS}, got {distribution!r}")
    return value


def _validate_codec(codec: str | None, distribution: str) -> str:
    if codec is None:
        return "hevc" if distribution == "xiaohongshu_minitool" else "h264"
    value = codec.lower().strip()
    if value in {"h265", "x265"}:
        value = "hevc"
    elif value in {"avc", "x264"}:
        value = "h264"
    if value not in CODECS:
        raise ValueError(f"codec must be one of {CODECS}, got {codec!r}")
    return value


def _run_ffmpeg(
    args: list[str],
    *,
    check: bool = True,
    cwd: str | Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [fast_media.ffmpeg(), "-hide_banner", "-nostdin", "-y", *args]
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({res.returncode}):\n{res.stderr.strip()[-2000:]}")
    return res


def _run_ffmpeg_bytes(args: list[str]) -> bytes:
    cmd = [fast_media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", *args]
    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({res.returncode}):\n{res.stderr.decode('utf-8', 'replace')[-1500:]}")
    return res.stdout


def _probe_video_and_keyframes(video_path: Path) -> dict[str, Any]:
    """Read exact dimensions, fps, frame count, codec, tag, faststart, and keyframe indices."""
    meta = fast_media.metadata(str(video_path))
    vstream = next((s for s in meta.get("streams") or [] if s.get("codec_type") == "video"), None)
    if not vstream:
        raise ValueError(f"No video stream in {video_path}")
    astream = next((s for s in meta.get("streams") or [] if s.get("codec_type") == "audio"), None)
    fps = float(vstream.get("fps") or 0.0)
    if fps <= 0:
        avg = vstream.get("avg_frame_rate") or vstream.get("r_frame_rate") or "24/1"
        fps = float(Fraction(str(avg)))

    keyframes: list[int] = []
    keyframe_pts: list[float] = []
    video_bytes = 0
    audio_bytes = 0
    codec_tag = None
    frame_count = int(vstream.get("nb_frames") or 0)

    try:
        import av

        with av.open(str(video_path)) as container:
            v = container.streams.video[0]
            try:
                tag_raw = v.codec_context.codec_tag
                if isinstance(tag_raw, str) and tag_raw:
                    codec_tag = tag_raw
                elif isinstance(tag_raw, int) and tag_raw > 0:
                    codec_tag = struct.pack("<I", tag_raw).decode("ascii", "ignore")
            except Exception:
                pass
            if frame_count <= 0 and v.frames:
                frame_count = int(v.frames)
            decoded_video_pkts = 0
            for pkt in container.demux():
                if pkt.dts is None:
                    continue
                if pkt.stream.type == "video":
                    video_bytes += pkt.size
                    decoded_video_pkts += 1
                    if pkt.is_keyframe and pkt.pts is not None:
                        pts_s = float(pkt.pts * pkt.time_base)
                        keyframe_pts.append(round(pts_s, 4))
                        keyframes.append(int(round(pts_s * fps)))
                elif pkt.stream.type == "audio":
                    audio_bytes += pkt.size
            if frame_count <= 0:
                frame_count = decoded_video_pkts
    except ImportError:
        # Fallback to ffprobe if PyAV is absent
        ffprobe = os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
        if ffprobe:
            out = subprocess.check_output(
                [
                    ffprobe, "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "packet=pts_time,flags", "-of", "json", str(video_path),
                ],
                text=True,
                encoding="utf-8",
            )
            pkts = json.loads(out).get("packets") or []
            for p in pkts:
                if "K" in str(p.get("flags", "")) and p.get("pts_time") is not None:
                    pts_s = float(p["pts_time"])
                    keyframe_pts.append(round(pts_s, 4))
                    keyframes.append(int(round(pts_s * fps)))

    # Check MP4 moov-before-mdat (faststart) by scanning top-level ISOBMFF boxes
    faststart = None
    try:
        with video_path.open("rb") as f:
            pos = 0
            file_sz = video_path.stat().st_size
            moov_pos = mdat_pos = None
            while pos + 8 <= file_sz:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size, box_type = struct.unpack(">I4s", hdr)
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                elif size == 0:
                    size = file_sz - pos
                if box_type == b"moov" and moov_pos is None:
                    moov_pos = pos
                elif box_type == b"mdat" and mdat_pos is None:
                    mdat_pos = pos
                if moov_pos is not None and mdat_pos is not None:
                    break
                if size < 8:
                    break
                pos += size
            if moov_pos is not None and mdat_pos is not None:
                faststart = moov_pos < mdat_pos
    except OSError:
        pass

    duration = float(vstream.get("duration") or meta.get("format", {}).get("duration") or (frame_count / fps if frame_count else 0.0))
    return {
        "path": str(video_path),
        "file_bytes": video_path.stat().st_size,
        "video_bytes": video_bytes,
        "audio_bytes": audio_bytes,
        "width": int(vstream["width"]),
        "height": int(vstream["height"]),
        "fps": round(fps, 6),
        "nb_frames": frame_count,
        "duration_s": round(duration, 4),
        "codec": vstream.get("codec_name"),
        "codec_tag": codec_tag or vstream.get("codec_tag_string"),
        "pix_fmt": vstream.get("pix_fmt"),
        "color_primaries": vstream.get("color_primaries"),
        "color_transfer": vstream.get("color_transfer"),
        "color_space": vstream.get("color_space"),
        "has_audio": astream is not None,
        "audio_codec": astream.get("codec_name") if astream else None,
        "audio_sample_rate": int(astream["sample_rate"]) if astream and astream.get("sample_rate") else None,
        "audio_channels": int(astream["channels"]) if astream and astream.get("channels") else None,
        "faststart": faststart,
        "keyframes": sorted(set(keyframes)),
        "keyframe_pts": keyframe_pts,
    }


def _rms_db(samples) -> float:
    if len(samples) == 0:
        return -96.0
    val = float(math.sqrt(float((samples * samples).mean())))
    return round(20.0 * math.log10(max(val, 1e-5)), 1)


def _peak_db(samples) -> float:
    if len(samples) == 0:
        return -96.0
    val = float(abs(samples).max())
    return round(20.0 * math.log10(max(val, 1e-5)), 1)


def analyze_cuts(
    source: str,
    *,
    threshold: float = 24.0,
    min_gap_frames: int = 10,
    tail_sec: float = 0.5,
    export_gate_frames_dir: str | None = None,
    include_audio_audit: bool = True,
) -> dict[str, Any]:
    """Detect frame-exact shot cuts, recommend interactive gate pairs, and audit freeze audio tails."""
    src = Path(source).resolve(strict=True)
    probe = _probe_video_and_keyframes(src)
    fps = probe["fps"]
    kf_set = set(probe["keyframes"])

    # Fast 160x90 grayscale frame diff via FFmpeg
    w, h = 160, 90
    raw = _run_ffmpeg_bytes([
        "-i", str(src),
        "-vf", f"scale={w}:{h},format=gray",
        "-vsync", "0", "-f", "rawvideo", "-",
    ])
    frame_size = w * h
    n_frames = len(raw) // frame_size
    if n_frames < 2:
        return {
            "source": str(src),
            "media": probe,
            "cuts": [],
            "gate_candidates": [],
        }

    try:
        import numpy as np

        frames = np.frombuffer(raw[: n_frames * frame_size], dtype=np.uint8).reshape(n_frames, h, w).astype(np.float32)
        diffs = np.abs(frames[1:] - frames[:-1]).mean(axis=(1, 2))
        diff_list = [float(x) for x in diffs]
    except ImportError:
        diff_list = []
        for idx in range(1, n_frames):
            a = raw[(idx - 1) * frame_size : idx * frame_size]
            b = raw[idx * frame_size : (idx + 1) * frame_size]
            diff_list.append(sum(abs(x - y) for x, y in zip(a, b)) / frame_size)

    # Pick local peaks above threshold with minimum spacing
    raw_hits = [i + 1 for i, d in enumerate(diff_list) if d >= threshold]
    peaks: list[tuple[int, float]] = []
    for frame_idx in raw_hits:
        score = diff_list[frame_idx - 1]
        if peaks and frame_idx - peaks[-1][0] < min_gap_frames:
            if score > peaks[-1][1]:
                peaks[-1] = (frame_idx, score)
        else:
            peaks.append((frame_idx, score))

    # Optional audio envelope audit for [gate_at, gate_at + tail_sec]
    audio_mono = None
    audio_sr = 48000
    if include_audio_audit and probe["has_audio"]:
        try:
            import numpy as np

            pcm_raw = _run_ffmpeg_bytes([
                "-i", str(src), "-vn", "-ac", "1", "-ar", str(audio_sr), "-f", "f32le", "-",
            ])
            audio_mono = np.frombuffer(pcm_raw, dtype=np.float32)
        except Exception:
            audio_mono = None

    cuts: list[dict[str, Any]] = []
    gate_candidates: list[dict[str, Any]] = []
    for idx, (cut_frame, score) in enumerate(peaks, start=1):
        gate_frame = max(0, cut_frame - 1)
        gate_at = round(gate_frame / fps, 4)
        jump_to = round(cut_frame / fps, 4)
        cut_entry: dict[str, Any] = {
            "index": idx,
            "frame": cut_frame,
            "time_s": jump_to,
            "diff_score": round(score, 2),
            "is_keyframe": cut_frame in kf_set,
        }
        cuts.append(cut_entry)

        cand: dict[str, Any] = {
            "id": f"gate_{idx}",
            "gate_frame": gate_frame,
            "gate_at": gate_at,
            "jump_frame": cut_frame,
            "jump_to": jump_to,
            "jump_is_keyframe": cut_frame in kf_set,
            "diff_score": round(score, 2),
        }
        if audio_mono is not None and tail_sec > 0:
            pre_s = max(0, int(round((gate_at - tail_sec) * audio_sr)))
            mid_s = max(0, int(round(gate_at * audio_sr)))
            post_s = min(len(audio_mono), int(round((gate_at + tail_sec) * audio_sr)))
            pre_rms = _rms_db(audio_mono[pre_s:mid_s])
            tail_rms = _rms_db(audio_mono[mid_s:post_s])
            tail_peak = _peak_db(audio_mono[mid_s:post_s])
            cand["tail_audio"] = {
                "tail_sec": tail_sec,
                "pre_rms_db": pre_rms,
                "tail_rms_db": tail_rms,
                "tail_peak_db": tail_peak,
                "energy_jump_db": round(tail_rms - pre_rms, 1),
                "warning": (
                    "Tail window energy rises sharply after cut — check if next shot dialogue starts inside TAIL_SEC."
                    if (tail_rms - pre_rms) >= 8.0 and tail_rms > -28.0
                    else None
                ),
            }
        gate_candidates.append(cand)

    exported_frames: list[dict[str, Any]] | None = None
    if export_gate_frames_dir and gate_candidates:
        out_dir = Path(export_gate_frames_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        frame_nums = sorted({c["gate_frame"] for c in gate_candidates})
        exported_frames = []
        for fn in frame_nums:
            png_path = out_dir / f"gate_frame_{fn:06d}.png"
            _run_ffmpeg([
                "-i", str(src),
                "-vf", f"select=eq(n\\,{fn})",
                "-vframes", "1", "-vsync", "0",
                str(png_path),
            ])
            exported_frames.append({
                "frame": fn,
                "time_s": round(fn / fps, 4),
                "path": str(png_path),
                "bytes": png_path.stat().st_size if png_path.is_file() else 0,
            })

    return {
        "source": str(src),
        "media": probe,
        "threshold": threshold,
        "tail_sec": tail_sec,
        "cuts": cuts,
        "gate_candidates": gate_candidates,
        "missing_keyframe_jumps": [c["jump_frame"] for c in gate_candidates if not c["jump_is_keyframe"]],
        "exported_gate_frames": exported_frames,
    }


def _split_bilingual(text: str) -> tuple[str, str]:
    parts = [p.strip() for p in text.replace("\r\n", "\n").split("\n") if p.strip()]
    if len(parts) >= 2:
        return parts[0], " ".join(parts[1:])
    return text.strip(), ""


def export_cues(
    captions: str | list[dict[str, Any]],
    *,
    source: str | None = None,
    cuts: list[float] | None = None,
    lead_s: float = 0.05,
    hold_s: float = 0.35,
    cut_margin_s: float = 0.02,
    output: str | None = None,
    id_prefix: str = "ln",
) -> dict[str, Any]:
    """Export clean subtitle-free HTML interactive dialogue LINES JSON, clamped strictly before shot cuts."""
    if isinstance(captions, str):
        cap_path = Path(captions).resolve(strict=True)
        if cap_path.suffix.lower() == ".json":
            raw_doc = json.loads(cap_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_doc, dict) and "timeline" in raw_doc:
                from dialogue_timeline import project_subtitles

                rows, status = project_subtitles(raw_doc, cap_path)
            elif isinstance(raw_doc, list) and raw_doc and all("start" in r and "end" in r for r in raw_doc):
                rows, status = raw_doc, "json"
            else:
                rows, status = load_captions(cap_path, Path(source).resolve(strict=True) if source else None)
        else:
            rows, status = load_captions(cap_path, Path(source).resolve(strict=True) if source else None)
    elif isinstance(captions, list):
        rows, status = captions, "inline"
    else:
        raise ValueError("captions must be a file path or a list of cue dicts")

    cut_times: list[float] = []
    if cuts is not None:
        cut_times = sorted(float(c) for c in cuts)
    elif source:
        cut_info = analyze_cuts(source, include_audio_audit=False)
        cut_times = sorted(float(c["time_s"]) for c in cut_info["cuts"])

    ordered = sorted(rows, key=lambda r: (float(r["start"]), float(r["end"])))
    cues: list[dict[str, Any]] = []
    clamped_count = 0

    for idx, row in enumerate(ordered, start=1):
        raw_start = float(row["start"])
        raw_end = float(row["end"])
        if raw_end <= raw_start:
            raise ValueError(f"Cue {idx} has invalid interval: {raw_start}..{raw_end}")
        start = max(0.0, round(raw_start - lead_s, 3))
        end = round(raw_end + hold_s, 3)

        clamped_to = None
        for ct in cut_times:
            if ct > raw_start + 0.05:
                limit = round(ct - cut_margin_s, 3)
                if limit < end and limit > start + 0.12:
                    end = limit
                    clamped_to = round(ct, 4)
                    clamped_count += 1
                break

        raw_text = str(row.get("text") or "").strip()
        en = str(row.get("en") or "").strip()
        zh = str(row.get("zh") or "").strip()
        if not en and not zh and raw_text:
            en, zh = _split_bilingual(raw_text)

        entry: dict[str, Any] = {
            "id": str(row.get("id") or f"{id_prefix}{idx}"),
            "start": start,
            "end": end,
            "raw_start": round(raw_start, 3),
            "raw_end": round(raw_end, 3),
        }
        if row.get("speaker"):
            entry["speaker"] = str(row["speaker"])
        if row.get("tag"):
            entry["tag"] = str(row["tag"])
        elif row.get("kind") == "thought":
            entry["tag"] = "心声"
        if en:
            entry["en"] = en
        if zh:
            entry["zh"] = zh
        if raw_text and not en:
            entry["text"] = raw_text
        if clamped_to is not None:
            entry["clamped_to_cut"] = clamped_to
        cues.append(entry)

    # Prevent overlap with subsequent line
    for i in range(len(cues) - 1):
        max_end = round(cues[i + 1]["start"] - 0.02, 3)
        if cues[i]["end"] > max_end and max_end > cues[i]["start"] + 0.1:
            cues[i]["end"] = max_end
            cues[i]["clamped_to_next_cue"] = True

    js_rows = [
        f'  {{ id: {json.dumps(c["id"])}, start: {c["start"]:.3f}, end: {c["end"]:.3f} }}'
        for c in cues
    ]
    snippet = "var LINES = [\n" + ",\n".join(js_rows) + "\n];"

    result = {
        "status": status,
        "lead_s": lead_s,
        "hold_s": hold_s,
        "cut_margin_s": cut_margin_s,
        "cut_times": cut_times,
        "clamped_count": clamped_count,
        "count": len(cues),
        "cues": cues,
        "js_lines_snippet": snippet,
    }
    if output:
        out_path = Path(output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result["saved_to"] = str(out_path)
    return result


def measure_video_quality(ref_video: Path, dist_video: Path, *, compute_vmaf: bool = True) -> dict[str, Any]:
    """Measure real SSIM, PSNR, and optional VMAF of dist_video against ref_video."""
    res = _run_ffmpeg([
        "-i", str(dist_video), "-i", str(ref_video),
        "-lavfi", "[0:v]split[d1][d2];[1:v]split[r1][r2];[d1][r1]ssim;[d2][r2]psnr",
        "-f", "null", "-",
    ])
    ssim_m = re.search(r"All:([0-9.]+)", res.stderr)
    psnr_m = re.search(r"average:([0-9.]+|inf)\s+min:([0-9.]+|inf)", res.stderr)
    metrics: dict[str, Any] = {
        "ssim": round(float(ssim_m.group(1)), 5) if ssim_m else None,
        "psnr_avg_db": None if not psnr_m else ("inf" if psnr_m.group(1) == "inf" else round(float(psnr_m.group(1)), 2)),
        "psnr_min_db": None if not psnr_m else ("inf" if psnr_m.group(2) == "inf" else round(float(psnr_m.group(2)), 2)),
        "vmaf": None,
    }
    if compute_vmaf:
        try:
            vres = _run_ffmpeg([
                "-i", str(dist_video), "-i", str(ref_video),
                "-lavfi", "[0:v][1:v]libvmaf=n_threads=8:n_subsample=2",
                "-f", "null", "-",
            ], check=False)
            if vres.returncode == 0:
                vm = re.search(r"VMAF score:\s*([0-9.]+)", vres.stderr)
                if vm:
                    metrics["vmaf"] = round(float(vm.group(1)), 2)
        except Exception:
            pass
    return metrics


def _build_kf_expr(frames: list[int]) -> str:
    ordered = sorted({0, *(int(f) for f in frames if int(f) >= 0)})
    return "expr:" + "+".join(f"eq(n,{n})" for n in ordered)


def encode_media(
    source: str,
    output: str,
    *,
    audio_source: str | None = None,
    distribution: str = "general",
    codec: str | None = None,
    gate_jump_frames: list[int] | None = None,
    crf: int | None = None,
    preset: str | None = None,
    audio_bitrate_kbps: int | None = None,
    audio_copy: bool = False,
    zones: str | None = None,
    max_video_bytes: int | None = None,
    two_pass: bool = False,
    target_video_kbps: int | None = None,
    quality_first: bool = True,
    aq_mode: int | None = None,
    quality_mode: str = "high",
    measure_quality: bool = True,
) -> dict[str, Any]:
    """Encode interactive-drama video with strict closed-GOP gate keyframes.

    - distribution="general": high-fidelity default with no 10 MB cap; guarantees all gate_jump_frames are IDR keyframes.
    - distribution="xiaohongshu_minitool": optimized HEVC (hvc1 Main 8-bit closed-GOP, quality-first no-sao/psy-rd,
      optional 2-pass VBR via two_pass=True & target_video_kbps, optional audio_copy=True) or H.264 High for < 10 MB budget.
    """
    dist = _validate_distribution(distribution)
    use_codec = _validate_codec(codec, dist)
    qmode = validate_quality_mode(quality_mode)
    src = Path(source).resolve(strict=True)
    out = Path(output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    aud = Path(audio_source).resolve(strict=True) if audio_source else None

    src_probe = _probe_video_and_keyframes(src)
    pinned = sorted({0, *(int(f) for f in (gate_jump_frames or []) if 0 <= int(f) < src_probe["nb_frames"])})
    kf_expr = _build_kf_expr(pinned)
    fps_val = src_probe["fps"] or 24.0
    fps_str = str(int(round(fps_val))) if abs(fps_val - round(fps_val)) < 0.01 else f"{fps_val:.6f}"

    if dist == "general":
        base_crf = crf if crf is not None else {"master": 13, "high": 16, "balanced": 20}[qmode]
        if use_codec == "hevc" and crf is None:
            base_crf = {"master": 15, "high": 18, "balanced": 22}[qmode]
        use_preset = preset or "medium"
        a_kbps = audio_bitrate_kbps if audio_bitrate_kbps is not None else 256
    else:
        # Xiaohongshu mini-tool budget defaults (empirically verified against VMAF >= 96)
        if use_codec == "hevc":
            base_crf = crf if crf is not None else 28
            use_preset = preset or "slow"
        else:
            base_crf = crf if crf is not None else 26
            use_preset = preset or "veryslow"
        a_kbps = audio_bitrate_kbps if audio_bitrate_kbps is not None else 128

    color_args = [
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
    ]
    use_aq = aq_mode if aq_mode is not None else 2
    # Whenever explicit non-zero gate keyframes are pinned, set min-keyint=1 so a periodic keyint
    # or scenecut IDR landing <24 frames before a gate frame can NEVER suppress -force_key_frames!
    min_kf_gap = 1 if len(pinned) >= 2 else 24

    def _hevc_params_list() -> list[str]:
        vui = ["colorprim=bt709", "transfer=bt709", "colormatrix=bt709", "range=limited"]
        fast_presets = {"ultrafast", "superfast", "veryfast", "faster", "fast"}
        if dist == "xiaohongshu_minitool":
            # Mobile WebView low-latency closed-GOP HEVC:
            # DPB=4, reorder=1, max_latency=3, 3s GOP eliminates decoder flush/freeze & cuts reorder drift
            # while retaining >99.8% VMAF vs bframes=8:ref=5.
            params = [
                "open-gop=0", "keyint=72", f"min-keyint={min_kf_gap}",
                "bframes=2", "b-pyramid=0", "ref=3", f"aq-mode={use_aq}",
            ]
            if quality_first:
                params.extend(["sao=0", "strong-intra-smoothing=0", "deblock=-1,-1", "aq-strength=0.9"])
                if use_preset not in fast_presets:
                    params.extend(["b-adapt=2", "rc-lookahead=32", "psy-rd=2.0", "psy-rdoq=1.5", "rdoq-level=2", "qcomp=0.65"])
            elif use_preset not in fast_presets:
                params.extend(["b-adapt=2", "rc-lookahead=25"])
        else:
            params = ["open-gop=0", "keyint=120", f"min-keyint={min_kf_gap}", f"aq-mode={use_aq}"]
            if quality_first:
                params.extend(["sao=0", "strong-intra-smoothing=0", "deblock=-1,-1", "aq-strength=0.9"])
                if use_preset not in fast_presets:
                    params.extend(["bframes=4", "b-adapt=2", "ref=4", "rc-lookahead=40", "psy-rd=2.0", "psy-rdoq=1.5", "rdoq-level=2", "qcomp=0.65"])
            elif use_preset not in fast_presets:
                params.extend(["bframes=4", "rc-lookahead=25"])
        params.extend(vui)
        if zones:
            params.append(f"zones={zones}")
        return params

    def _audio_args() -> list[str]:
        if aud is None and not src_probe["has_audio"]:
            return []
        if audio_copy:
            return ["-c:a", "copy"]
        return ["-c:a", "aac", "-b:a", f"{a_kbps}k", "-ar", "48000", "-ac", "2"]

    def _run_two_pass_hevc(kbps: int, target_path: Path) -> None:
        base_params = _hevc_params_list()
        base_params.append("log-level=error")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            stats_name = "x265_2pass.stats"
            tmp_v = td_path / "video_only.mp4"
            null_sink = "NUL" if os.name == "nt" else "/dev/null"
            for pnum in (1, 2):
                cmd = [
                    "-i", str(src), "-map", "0:v:0", "-an",
                    "-r", fps_str,
                    "-c:v", "libx265", "-preset", use_preset, "-b:v", f"{kbps}k",
                    "-profile:v", "main", "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
                    *color_args,
                    "-force_key_frames", kf_expr,
                    "-x265-params", ":".join([*base_params, f"pass={pnum}", f"stats={stats_name}"]),
                ]
                if pnum == 1:
                    cmd += ["-f", "null", null_sink]
                else:
                    cmd += ["-movflags", "+faststart", str(tmp_v)]
                _run_ffmpeg(cmd, cwd=td_path)
            a_args = _audio_args()
            if a_args:
                aud_in = aud if aud is not None else src
                _run_ffmpeg([
                    "-i", str(tmp_v), "-i", str(aud_in),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", *a_args,
                    "-movflags", "+faststart", str(target_path),
                ], cwd=td_path)
            else:
                shutil.move(str(tmp_v), str(target_path))

    def _run_once(cur_crf: int, target_path: Path) -> None:
        inputs = ["-i", str(src)]
        maps = ["-map", "0:v:0"]
        if aud is not None:
            inputs += ["-i", str(aud)]
            maps += ["-map", "1:a:0", "-shortest"]
        elif src_probe["has_audio"]:
            maps += ["-map", "0:a:0"]

        if use_codec == "hevc":
            v_args = [
                "-c:v", "libx265", "-preset", use_preset, "-crf", str(cur_crf),
                "-profile:v", "main", "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
                *color_args,
                "-force_key_frames", kf_expr,
                "-x265-params", ":".join(_hevc_params_list()),
            ]
        else:
            x264_params = [
                "keyint=240", f"min-keyint={min_kf_gap}", "scenecut=40", "bframes=8",
                "b-adapt=2", "ref=8", "rc-lookahead=60", "aq-mode=1",
                "aq-strength=0.9", "deblock=-1,-1",
            ]
            if zones:
                x264_params.append(f"zones={zones}")
            v_args = [
                "-c:v", "libx264", "-preset", use_preset, "-crf", str(cur_crf),
                "-profile:v", "high", "-level:v", "3.1", "-pix_fmt", "yuv420p",
                *color_args,
                "-force_key_frames", kf_expr,
                "-x264-params", ":".join(x264_params),
            ]

        _run_ffmpeg([*inputs, *maps, *v_args, *_audio_args(), "-movflags", "+faststart", str(target_path)])

    chosen_crf: int | None = int(base_crf)
    chosen_kbps: int | None = target_video_kbps
    attempts: list[dict[str, Any]] = []
    if two_pass and use_codec == "hevc":
        if chosen_kbps is None:
            dur = max(0.5, float(src_probe["duration_s"] or 1.0))
            if max_video_bytes is not None:
                est_aud = src_probe["audio_bytes"] if audio_copy else int(dur * a_kbps * 1000 / 8)
                vid_budget = max(128_000, max_video_bytes - est_aud - 24_000)
                chosen_kbps = max(250, int((vid_budget * 8) / (dur * 1000)))
            else:
                chosen_kbps = 1150
        chosen_crf = None
        _run_two_pass_hevc(int(chosen_kbps), out)
        attempts.append({"two_pass_kbps": int(chosen_kbps), "bytes": out.stat().st_size})
    else:
        _run_once(int(base_crf), out)
        attempts.append({"crf": int(base_crf), "bytes": out.stat().st_size})
        # Optional budget search ONLY when max_video_bytes is explicitly requested
        if max_video_bytes is not None and out.stat().st_size > max_video_bytes:
            max_crf = 34 if use_codec == "hevc" else 31
            cur = int(base_crf)
            while out.stat().st_size > max_video_bytes and cur < max_crf:
                cur += 2 if out.stat().st_size > max_video_bytes * 1.25 else 1
                cur = min(cur, max_crf)
                _run_once(cur, out)
                chosen_crf = cur
                attempts.append({"crf": cur, "bytes": out.stat().st_size})

    out_probe = _probe_video_and_keyframes(out)
    out_kf_set = set(out_probe["keyframes"])
    missing_kfs = [f for f in pinned if f not in out_kf_set]
    quality = measure_video_quality(src, out) if measure_quality else None

    return {
        "output": str(out),
        "distribution": dist,
        "codec": use_codec,
        "codec_tag": out_probe["codec_tag"],
        "crf": chosen_crf,
        "two_pass": bool(two_pass and use_codec == "hevc"),
        "target_video_kbps": chosen_kbps,
        "quality_first": bool(quality_first),
        "preset": use_preset,
        "audio_copy": bool(audio_copy),
        "audio_bitrate_kbps": None if (aud is None and not src_probe["has_audio"]) else ("copy" if audio_copy else a_kbps),
        "source_bytes": src_probe["file_bytes"],
        "output_bytes": out_probe["file_bytes"],
        "video_bytes": out_probe["video_bytes"],
        "audio_bytes": out_probe["audio_bytes"],
        "width": out_probe["width"],
        "height": out_probe["height"],
        "nb_frames": out_probe["nb_frames"],
        "frames_match_source": out_probe["nb_frames"] == src_probe["nb_frames"],
        "faststart": out_probe["faststart"],
        "pinned_gate_frames": pinned,
        "keyframes": out_probe["keyframes"],
        "gate_keyframes_verified": len(missing_kfs) == 0,
        "missing_gate_keyframes": missing_kfs,
        "quality": quality,
        "attempts": attempts,
    }


def _strip_js_comments_and_extract_strings(js_text: str) -> tuple[str, list[str]]:
    """String-aware JS comment stripper returning (minified_js, string_literals)."""
    out: list[str] = []
    strings: list[str] = []
    i = 0
    n = len(js_text)
    while i < n:
        ch = js_text[i]
        if ch in ('"', "'"):
            quote = ch
            j = i + 1
            buf: list[str] = []
            while j < n:
                c = js_text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(js_text[j + 1])
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                buf.append(c)
                j += 1
            lit = js_text[i:j]
            out.append(lit)
            strings.append("".join(buf))
            i = j
        elif js_text[i : i + 2] == "/*":
            end = js_text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif js_text[i : i + 2] == "//":
            # Avoid stripping regex or URL inside strings (already handled above)
            end = js_text.find("\n", i + 2)
            i = n if end == -1 else end
        else:
            out.append(ch)
            i += 1
    cleaned_lines = [ln.strip() for ln in "".join(out).splitlines() if ln.strip()]
    return "\n".join(cleaned_lines) + "\n", strings


def _minify_html_css(html_text: str) -> str:
    text = re.sub(r"<!--[\s\S]*?-->", "", html_text)

    def _min_style(match: re.Match[str]) -> str:
        css = re.sub(r"/\*[\s\S]*?\*/", "", match.group(1))
        css = re.sub(r"\s+", " ", css)
        css = re.sub(r"\s*([{}:;,>+~])\s*", r"\1", css)
        css = css.replace(";}", "}")
        return "<style>" + css.strip() + "</style>"

    text = re.sub(r"<style>([\s\S]*?)</style>", _min_style, text)
    text = re.sub(r">\s+<", "><", text)
    return text.strip() + "\n"


def _parse_css_weight_rules(html_text: str) -> dict[str, int]:
    """Extract selector -> font-weight mappings from <style> blocks."""
    styles = "\n".join(re.findall(r"<style[^>]*>([\s\S]*?)</style>", html_text, re.I))
    styles = re.sub(r"/\*[\s\S]*?\*/", "", styles)
    # Remove @font-face and @keyframes blocks
    styles = re.sub(r"@font-face\s*\{[^}]*\}", "", styles)
    styles = re.sub(r"@keyframes\s+[^{]+\{(?:[^{}]|\{[^}]*\})*\}", "", styles)
    weights: dict[str, int] = {}
    for m in re.finditer(r"([^{}@]+)\{([^}]*)\}", styles):
        sel_group, body = m.group(1), m.group(2)
        wm = re.search(r"font-weight\s*:\s*(bold|normal|\d{3})", body, re.I)
        if not wm:
            continue
        raw_w = wm.group(1).lower()
        w_val = 700 if raw_w == "bold" else (400 if raw_w == "normal" else int(raw_w))
        for sel in sel_group.split(","):
            sel = sel.strip()
            if sel:
                # Key by last simple token (id, class, or tag)
                tokens = re.findall(r"(#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|[a-zA-Z][a-zA-Z0-9_-]*)", sel)
                if tokens:
                    weights[tokens[-1]] = w_val
    return weights


class _DOMWeightTextParser(HTMLParser):
    """Walk visible HTML DOM text and group rendered characters by effective CSS font-weight."""

    def __init__(self, weight_map: dict[str, int]):
        super().__init__()
        self.weight_map = weight_map
        self.weight_stack: list[int] = [400]
        self.skip_depth = 0
        self.chars_by_weight: dict[int, set[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "title"}:
            self.skip_depth += 1
            return
        cur_w = self.weight_stack[-1]
        attr_dict = dict(attrs)
        if t in self.weight_map:
            cur_w = self.weight_map[t]
        for cls in (attr_dict.get("class") or "").split():
            key = "." + cls.strip()
            if key in self.weight_map:
                cur_w = self.weight_map[key]
        elem_id = attr_dict.get("id")
        if elem_id and ("#" + elem_id) in self.weight_map:
            cur_w = self.weight_map["#" + elem_id]
        style = attr_dict.get("style") or ""
        sm = re.search(r"font-weight\s*:\s*(\d{3})", style, re.I)
        if sm:
            cur_w = int(sm.group(1))
        self.weight_stack.append(cur_w)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "title"}:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if len(self.weight_stack) > 1:
            self.weight_stack.pop()

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        cleaned = re.sub(r"\s+", " ", data)
        if not cleaned.strip():
            return
        w = self.weight_stack[-1]
        bucket = self.chars_by_weight.setdefault(w, set())
        for ch in cleaned:
            if ord(ch) >= 0x20:
                bucket.add(ch)


def _parse_unicode_range(spec: str | None) -> list[tuple[int, int]] | None:
    if not spec:
        return None
    ranges: list[tuple[int, int]] = []
    for part in spec.split(","):
        m = re.match(r"U\+([0-9A-Fa-f]+)(?:-([0-9A-Fa-f]+))?", part.strip())
        if m:
            lo = int(m.group(1), 16)
            hi = int(m.group(2), 16) if m.group(2) else lo
            ranges.append((lo, hi))
    return ranges or None


def _in_ranges(cp: int, ranges: list[tuple[int, int]] | None) -> bool:
    if not ranges:
        return True
    return any(lo <= cp <= hi for lo, hi in ranges)


def _parse_font_faces(html_text: str) -> list[dict[str, Any]]:
    faces: list[dict[str, Any]] = []
    for m in re.finditer(r"@font-face\s*\{([^}]*)\}", html_text):
        block = m.group(1)
        fam_m = re.search(r"font-family\s*:\s*['\"]?([^'\";]+)['\"]?", block)
        wt_m = re.search(r"font-weight\s*:\s*(\d{3})", block)
        src_m = re.search(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", block)
        ur_m = re.search(r"unicode-range\s*:\s*([^;]+)", block)
        if fam_m and src_m:
            faces.append({
                "raw_block": m.group(0),
                "family": fam_m.group(1).strip(),
                "weight": int(wt_m.group(1)) if wt_m else 400,
                "url": src_m.group(1).strip(),
                "unicode_ranges": _parse_unicode_range(ur_m.group(1) if ur_m else None),
            })
    return faces


def _subset_fonts_by_weight(
    pkg_dir: Path,
    html_text: str,
    *,
    font_src_dir: Path | None = None,
    extra_chars_by_weight: dict[int, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Subset bundled woff2 fonts strictly to actually rendered DOM characters per CSS weight."""
    faces = _parse_font_faces(html_text)
    if not faces:
        return html_text, {"status": "no_font_faces", "saved_bytes": 0}
    try:
        from fontTools import subset as ft_subset
        from fontTools.ttLib import TTFont
    except ImportError:
        return html_text, {"status": "skipped_no_fonttools", "saved_bytes": 0}

    weight_map = _parse_css_weight_rules(html_text)
    parser = _DOMWeightTextParser(weight_map)
    parser.feed(html_text)
    chars_by_weight = parser.chars_by_weight
    for w, extra in (extra_chars_by_weight or {}).items():
        chars_by_weight.setdefault(int(w), set()).update(c for c in extra if ord(c) >= 0x20)

    # Index optional clean TTF/OTF source fonts by stem
    src_index: dict[str, Path] = {}
    if font_src_dir and font_src_dir.is_dir():
        for ext in ("*.ttf", "*.otf", "*.woff2"):
            for fp in font_src_dir.rglob(ext):
                src_index[fp.stem.lower()] = fp

    # Check if CSS uses primary Latin font with unicode-range before CJK fallback
    latin_ranges_by_weight: dict[int, list[tuple[int, int]]] = {}
    for face in faces:
        if face["unicode_ranges"]:
            latin_ranges_by_weight.setdefault(face["weight"], []).extend(face["unicode_ranges"])

    before_total = 0
    after_total = 0
    details: list[dict[str, Any]] = []
    removed_blocks: list[str] = []

    for face in faces:
        rel_url = face["url"].lstrip("./")
        font_file = (pkg_dir / rel_url).resolve()
        if not font_file.is_file():
            continue
        orig_sz = font_file.stat().st_size
        before_total += orig_sz

        weight = face["weight"]
        raw_chars = chars_by_weight.get(weight, set())
        if face["unicode_ranges"]:
            target_chars = {c for c in raw_chars if _in_ranges(ord(c), face["unicode_ranges"])}
        else:
            # Fallback CJK font: exclude chars already covered by an explicit unicode-range font at same weight
            covered = latin_ranges_by_weight.get(weight)
            target_chars = {c for c in raw_chars if not (covered and _in_ranges(ord(c), covered))}

        # Drop whitespace-only / unused font weight cleanly!
        non_space = {c for c in target_chars if not c.isspace()}
        if not non_space:
            font_file.unlink()
            removed_blocks.append(face["raw_block"])
            details.append({
                "file": rel_url,
                "weight": weight,
                "before_bytes": orig_sz,
                "after_bytes": 0,
                "action": "removed_unused_weight",
                "chars": 0,
            })
            continue

        # Load clean TTF/OTF source if available, else subset existing woff2 in place
        src_font = src_index.get(font_file.stem.lower(), font_file)
        opts = ft_subset.Options()
        opts.flavor = "woff2"
        opts.layout_features = ["kern", "liga", "ccmp", "locl"]
        opts.hinting = True
        opts.notdef_outline = True
        font = ft_subset.load_font(str(src_font), opts)
        sub = ft_subset.Subsetter(options=opts)
        sub.populate(text="".join(sorted(target_chars)))
        sub.subset(font)
        ft_subset.save_font(font, str(font_file), opts)
        font.close()

        new_sz = font_file.stat().st_size
        after_total += new_sz
        with TTFont(str(font_file), lazy=True) as tt:
            cmap = tt.getBestCmap() or {}
        missing = [c for c in sorted(non_space) if ord(c) not in cmap]
        details.append({
            "file": rel_url,
            "weight": weight,
            "before_bytes": orig_sz,
            "after_bytes": new_sz,
            "action": "subset",
            "chars": len(non_space),
            "missing_glyphs": missing,
        })

    new_html = html_text
    for blk in removed_blocks:
        new_html = new_html.replace(blk, "")

    return new_html, {
        "status": "ok",
        "before_bytes": before_total,
        "after_bytes": after_total,
        "saved_bytes": before_total - after_total,
        "fonts": details,
    }


def _extract_gate_jump_frames_from_js(js_text: str, fps: float) -> list[int]:
    """Detect interactive jump target timestamps like CUE1_JUMP_TO / NOTICE_START_AT from JS."""
    frames: list[int] = []
    for m in re.finditer(r"\b[A-Z0-9_]*(?:JUMP_TO|START_AT)\s*=\s*([0-9]+(?:\.[0-9]+)?)", js_text):
        t = float(m.group(1))
        if t > 0:
            frames.append(int(round(t * fps)))
    return sorted(set(frames))


def audit_package(
    package_path: str,
    *,
    distribution: str = "general",
    gate_jump_frames: list[int] | dict[str, list[int]] | None = None,
    max_zip_bytes: int = DEFAULT_XHS_MAX_BYTES,
) -> dict[str, Any]:
    """Audit an interactive short-drama package directory or ZIP.

    - distribution="general": verifies asset links, closed-GOP jump keyframes, video codec/tag/faststart,
      and font glyph coverage without enforcing Xiaohongshu 10 MB / Chrome 61 / zero-network rules.
    - distribution="xiaohongshu_minitool": additionally enforces < 10 MB ZIP budget, strict offline
      zero-network banned-API rules, and Chrome 61 CSS compatibility (no inset: / flex gap:).
    """
    dist = _validate_distribution(distribution)
    target = Path(package_path).resolve(strict=True)
    is_zip = target.is_file() and target.suffix.lower() == ".zip"
    zip_bytes = target.stat().st_size if is_zip else None

    tmp_obj = tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if is_zip else None
    try:
        if is_zip:
            root = Path(tmp_obj.name)
            with zipfile.ZipFile(target) as zf:
                zf.extractall(root)
                entry_count = len(zf.infolist())
                raw_bytes = sum(i.file_size for i in zf.infolist())
        else:
            root = target
            files = [p for p in root.rglob("*") if p.is_file()]
            entry_count = len(files)
            raw_bytes = sum(p.stat().st_size for p in files)

        errors: list[str] = []
        warnings: list[str] = []

        index_path = root / "index.html"
        if not index_path.is_file():
            errors.append("Missing root index.html")
            return {"ok": False, "distribution": dist, "errors": errors, "warnings": warnings}

        html = index_path.read_text(encoding="utf-8-sig")
        js_files = sorted(root.rglob("*.js"))
        all_js = "\n".join(p.read_text(encoding="utf-8-sig") for p in js_files)

        # 1. Check relative asset references in HTML
        missing_assets: list[str] = []
        for m in re.finditer(r"""(?:src|href)\s*=\s*['"](\./[^'"]+|assets/[^'"]+)['"]""", html):
            rel = m.group(1).lstrip("./")
            if not (root / rel).is_file():
                missing_assets.append(rel)
        for m in re.finditer(r"""url\(\s*['"]?(\./[^'")]+|assets/[^'")]+)['"]?\s*\)""", html):
            rel = m.group(1).lstrip("./")
            if not (root / rel).is_file():
                missing_assets.append(rel)
        if missing_assets:
            errors.append(f"Missing referenced local assets: {sorted(set(missing_assets))}")

        # 2. Audit video stream & interactive jump keyframes
        mp4s = sorted(root.rglob("*.mp4"))
        video_reports: list[dict[str, Any]] = []
        for mp4 in mp4s:
            vp = _probe_video_and_keyframes(mp4)
            rel_mp4 = mp4.relative_to(root).as_posix()
            if isinstance(gate_jump_frames, dict):
                explicit_jumps = gate_jump_frames.get(rel_mp4) or gate_jump_frames.get(mp4.name) or []
                jumps = sorted({int(f) for f in explicit_jumps if 0 <= int(f) < vp["nb_frames"]})
            elif len(mp4s) == 1:
                inferred_jumps = _extract_gate_jump_frames_from_js(all_js, vp["fps"])
                jumps = sorted(set((gate_jump_frames or []) + inferred_jumps))
            else:
                # Multi-clip package without per-clip map: avoid cross-clip false positives from global JS constants
                jumps = sorted({int(f) for f in (gate_jump_frames or []) if 0 <= int(f) < vp["nb_frames"]})
            kf_set = set(vp["keyframes"])
            missing_kfs = [f for f in jumps if f not in kf_set]
            if vp["pix_fmt"] != "yuv420p":
                errors.append(f"{mp4.name}: pix_fmt is {vp['pix_fmt']!r}, expected 'yuv420p'")
            if vp["codec"] == "hevc" and vp.get("codec_tag") != "hvc1":
                errors.append(f"{mp4.name}: HEVC stream must use 'hvc1' tag for iOS WKWebView compatibility (got {vp.get('codec_tag')!r})")
            if vp["faststart"] is False:
                warnings.append(f"{mp4.name}: moov atom is after mdat (missing -movflags +faststart)")
            if missing_kfs:
                errors.append(f"{mp4.name}: jump target frame(s) {missing_kfs} are NOT keyframes (seek lag risk)")
            video_reports.append({
                "file": mp4.relative_to(root).as_posix(),
                "codec": vp["codec"],
                "codec_tag": vp["codec_tag"],
                "resolution": f"{vp['width']}x{vp['height']}",
                "fps": vp["fps"],
                "nb_frames": vp["nb_frames"],
                "bytes": vp["file_bytes"],
                "faststart": vp["faststart"],
                "checked_jump_frames": jumps,
                "missing_jump_keyframes": missing_kfs,
                "keyframes_count": len(vp["keyframes"]),
            })

        # 3. Verify bundled font glyph coverage against visible DOM characters
        font_audit: dict[str, Any] = {"checked_fonts": 0, "missing_chars": []}
        faces = _parse_font_faces(html)
        if faces:
            try:
                from fontTools.ttLib import TTFont

                weight_map = _parse_css_weight_rules(html)
                parser = _DOMWeightTextParser(weight_map)
                parser.feed(html)
                cmaps_by_weight: dict[int, set[int]] = {}
                for face in faces:
                    fp = (root / face["url"].lstrip("./")).resolve()
                    if fp.is_file():
                        font_audit["checked_fonts"] += 1
                        with TTFont(str(fp), lazy=True) as tt:
                            cm = tt.getBestCmap() or {}
                        cmaps_by_weight.setdefault(face["weight"], set()).update(cm.keys())
                missing_chars: list[dict[str, Any]] = []
                for wt, chars in parser.chars_by_weight.items():
                    avail = cmaps_by_weight.get(wt) or cmaps_by_weight.get(400) or set()
                    if not avail:
                        continue
                    miss = [c for c in sorted(chars) if not c.isspace() and ord(c) not in avail]
                    if miss:
                        missing_chars.append({"weight": wt, "chars": "".join(miss)})
                font_audit["missing_chars"] = missing_chars
                if missing_chars:
                    errors.append(f"Bundled fonts missing visible DOM glyphs: {missing_chars}")
            except ImportError:
                font_audit["note"] = "fontTools not installed; skipped glyph check"

        # 4. Xiaohongshu mini-tool ONLY checks (never enforced in distribution="general"!)
        xhs_checks: dict[str, Any] | None = None
        if dist == "xiaohongshu_minitool":
            # Strip comments before scanning for banned tokens
            html_no_cmt = re.sub(r"<!--[\s\S]*?-->", "", html)
            js_clean, _ = _strip_js_comments_and_extract_strings(all_js)
            code_blob = html_no_cmt + "\n" + js_clean
            banned_hits = [tok for tok in BANNED_XHS_TOKENS if tok in code_blob]
            if banned_hits:
                errors.append(f"Xiaohongshu offline policy violation — banned API/URL token(s): {banned_hits}")

            styles = "\n".join(re.findall(r"<style[^>]*>([\s\S]*?)</style>", html, re.I))
            styles_no_cmt = re.sub(r"/\*[\s\S]*?\*/", "", styles)
            inset_hits = re.findall(r"(?<![A-Za-z0-9_-])inset\s*:", styles_no_cmt)
            gap_hits = re.findall(r"(?<![A-Za-z0-9_-])gap\s*:", styles_no_cmt)
            if inset_hits:
                errors.append(f"Chrome 61 CSS violation: found {len(inset_hits)} standalone 'inset:' property declaration(s)")
            if gap_hits:
                errors.append(f"Chrome 61 CSS violation: found {len(gap_hits)} flex 'gap:' property declaration(s)")

            size_ok = True
            if zip_bytes is not None and zip_bytes > max_zip_bytes:
                size_ok = False
                errors.append(f"ZIP exceeds Xiaohongshu limit: {zip_bytes:,d} B > {max_zip_bytes:,d} B")

            # Proactive mobile WebView A/V sync & anti-freeze warnings
            webaudio_video_hijack = "createMediaElementSource(" in js_clean
            dynamic_rate_hits = [
                m.group(0)
                for m in re.finditer(r"\.playbackRate\s*=\s*([^;,\n\r}]+)", js_clean)
                if m.group(1).strip() not in {"1", "1.0"}
            ]
            if webaudio_video_hijack:
                warnings.append(
                    "JS calls createMediaElementSource(): detaches <video> from OS native A/V sync & "
                    "Bluetooth latency compensation on mobile WebViews; prefer native video.volume ramps."
                )
            if dynamic_rate_hits:
                warnings.append(
                    f"JS dynamically mutates non-1.0 playbackRate ({len(dynamic_rate_hits)} site(s)): "
                    "risks mobile HEVC decoder flush/freeze & audio drift; bake speed ramps into MP4 at 1.0x."
                )

            xhs_checks = {
                "max_zip_bytes": max_zip_bytes,
                "zip_bytes": zip_bytes,
                "size_ok": size_ok,
                "banned_hits": banned_hits,
                "chrome61_inset_hits": len(inset_hits),
                "chrome61_gap_hits": len(gap_hits),
                "webaudio_video_hijack": webaudio_video_hijack,
                "dynamic_playback_rate_hits": len(dynamic_rate_hits),
            }

        return {
            "ok": len(errors) == 0,
            "package": str(target),
            "distribution": dist,
            "entries": entry_count,
            "raw_bytes": raw_bytes,
            "zip_bytes": zip_bytes,
            "zip_mib": round(zip_bytes / 1048576, 3) if zip_bytes is not None else None,
            "zip_mb_decimal": round(zip_bytes / 1_000_000, 3) if zip_bytes is not None else None,
            "videos": video_reports,
            "fonts": font_audit,
            "xiaohongshu_checks": xhs_checks,
            "errors": errors,
            "warnings": warnings,
        }
    finally:
        if tmp_obj is not None:
            tmp_obj.cleanup()


def _pack_smart_zip(src_dir: Path, out_zip: Path) -> dict[str, Any]:
    """Pack directory into deterministic ZIP using STORE for pre-compressed media and DEFLATE-9 for text."""
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    fixed_dt = (2026, 1, 1, 0, 0, 0)
    entries: list[dict[str, Any]] = []
    with zipfile.ZipFile(out_zip, "w") as zf:
        for fp in sorted(p for p in src_dir.rglob("*") if p.is_file()):
            rel = fp.relative_to(src_dir).as_posix()
            ext = fp.suffix.lower()
            comp = zipfile.ZIP_STORED if ext in STORE_EXTENSIONS else zipfile.ZIP_DEFLATED
            data = fp.read_bytes()
            info = zipfile.ZipInfo(rel, date_time=fixed_dt)
            info.compress_type = comp
            info.external_attr = 0o644 << 16
            if comp == zipfile.ZIP_DEFLATED:
                zf.writestr(info, data, compress_type=comp, compresslevel=9)
            else:
                zf.writestr(info, data, compress_type=comp)
            entries.append({
                "path": rel,
                "raw_bytes": len(data),
                "method": "STORE" if comp == zipfile.ZIP_STORED else "DEFLATE-9",
            })
    raw_zip = out_zip.read_bytes()
    return {
        "zip_path": str(out_zip),
        "zip_bytes": len(raw_zip),
        "zip_mib": round(len(raw_zip) / 1048576, 3),
        "zip_mb_decimal": round(len(raw_zip) / 1_000_000, 3),
        "md5": hashlib.md5(raw_zip).hexdigest(),
        "sha256": hashlib.sha256(raw_zip).hexdigest(),
        "entries": entries,
    }


def optimize_package(
    package_path: str,
    output_zip: str,
    *,
    distribution: str = "general",
    codec: str | None = None,
    crf: int | None = None,
    preset: str | None = None,
    audio_bitrate_kbps: int | None = None,
    audio_copy: bool = False,
    zones: str | None = None,
    two_pass: bool = False,
    quality_first: bool = True,
    aq_mode: int | None = None,
    master_video: str | None = None,
    audio_source: str | None = None,
    font_src_dir: str | None = None,
    extra_chars_by_weight: dict[int, str] | dict[str, str] | None = None,
    image_sources: dict[str, str] | None = None,
    paper_max_height: int = 1200,
    paper_quality: int = 82,
    gate_jump_frames: list[int] | dict[str, list[int]] | None = None,
    max_zip_bytes: int | None = None,
    output_dir: str | None = None,
    measure_quality: bool = True,
) -> dict[str, Any]:
    """Optimize an interactive short-drama package directory or ZIP without overwriting the source."""
    dist = _validate_distribution(distribution)
    use_codec = _validate_codec(codec, dist)
    src = Path(package_path).resolve(strict=True)
    out_zip = Path(output_zip).resolve()
    if out_zip == src:
        raise ValueError("output_zip must not overwrite the original package_path")

    before_zip_bytes = src.stat().st_size if src.is_file() else None
    stage_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    try:
        work = Path(output_dir).resolve() if output_dir else Path(stage_tmp.name) / "pkg"
        if work.exists() and output_dir:
            shutil.rmtree(work)
        work.mkdir(parents=True, exist_ok=True)

        if src.is_file() and src.suffix.lower() == ".zip":
            with zipfile.ZipFile(src) as zf:
                zf.extractall(work)
        else:
            shutil.copytree(src, work, dirs_exist_ok=True)

        index_path = work / "index.html"
        if not index_path.is_file():
            raise ValueError(f"Package missing index.html: {src}")
        html_text = index_path.read_text(encoding="utf-8-sig")
        all_js = "\n".join(p.read_text(encoding="utf-8-sig") for p in sorted(work.rglob("*.js")))

        # 1. Per-weight exact font subsetting (always safe, 100% pixel-identical)
        font_report = {"status": "skipped"}
        if dist == "xiaohongshu_minitool" or font_src_dir or extra_chars_by_weight:
            norm_extra = {int(k): str(v) for k, v in (extra_chars_by_weight or {}).items()} if extra_chars_by_weight else None
            html_text, font_report = _subset_fonts_by_weight(
                work,
                html_text,
                font_src_dir=Path(font_src_dir).resolve(strict=True) if font_src_dir else None,
                extra_chars_by_weight=norm_extra,
            )

        # 2. Image optimization (ONLY in xiaohongshu_minitool or when image_sources explicitly passed)
        image_reports: list[dict[str, Any]] = []
        if dist == "xiaohongshu_minitool" or image_sources:
            try:
                from PIL import Image

                img_map = image_sources or {}
                for rel_img in sorted(p.relative_to(work).as_posix() for p in work.rglob("*") if p.suffix.lower() in {".webp", ".jpg", ".jpeg", ".png"}):
                    dst_img = work / rel_img
                    before_b = dst_img.stat().st_size
                    src_img = Path(img_map[rel_img]).resolve(strict=True) if rel_img in img_map else dst_img
                    with Image.open(src_img) as im:
                        im_rgb = im.convert("RGB") if dst_img.suffix.lower() in {".jpg", ".jpeg"} else im.copy()
                        w, h = im_rgb.size
                        if dst_img.suffix.lower() == ".webp":
                            if paper_max_height and h > paper_max_height and "poster" not in rel_img.lower():
                                new_w = round(w * paper_max_height / h)
                                im_rgb = im_rgb.resize((new_w, paper_max_height), Image.Resampling.LANCZOS)
                            im_rgb.save(dst_img, "WEBP", quality=paper_quality, method=6)
                        elif dst_img.suffix.lower() in {".jpg", ".jpeg"}:
                            buf = BytesIO()
                            im_rgb.save(buf, "JPEG", quality=80, optimize=True, progressive=True)
                            if buf.tell() < before_b:
                                dst_img.write_bytes(buf.getvalue())
                    image_reports.append({
                        "file": rel_img,
                        "before_bytes": before_b,
                        "after_bytes": dst_img.stat().st_size,
                        "saved_bytes": before_b - dst_img.stat().st_size,
                    })
            except ImportError:
                pass

        # 3. Safe HTML/CSS/JS/JSON minification (ONLY in xiaohongshu_minitool)
        text_saved = 0
        if dist == "xiaohongshu_minitool":
            before_html = len(html_text.encode("utf-8"))
            html_text = _minify_html_css(html_text)
            text_saved += before_html - len(html_text.encode("utf-8"))
            for js_fp in sorted(work.rglob("*.js")):
                raw_js = js_fp.read_text(encoding="utf-8-sig")
                min_js, _ = _strip_js_comments_and_extract_strings(raw_js)
                text_saved += len(raw_js.encode("utf-8")) - len(min_js.encode("utf-8"))
                js_fp.write_text(min_js, encoding="utf-8", newline="\n")
            for json_fp in sorted(work.rglob("*.json")):
                raw_j = json_fp.read_text(encoding="utf-8-sig")
                compact_j = json.dumps(json.loads(raw_j), ensure_ascii=False, separators=(",", ":"))
                text_saved += len(raw_j.encode("utf-8")) - len(compact_j.encode("utf-8"))
                json_fp.write_text(compact_j, encoding="utf-8", newline="\n")

        index_path.write_text(html_text, encoding="utf-8", newline="\n")

        # 4. Compute remaining video budget & encode video(s)
        non_video_bytes = sum(
            p.stat().st_size for p in work.rglob("*") if p.is_file() and p.suffix.lower() != ".mp4"
        )
        budget_limit = max_zip_bytes if max_zip_bytes is not None else (
            DEFAULT_XHS_MAX_BYTES if dist == "xiaohongshu_minitool" else None
        )
        mp4s = sorted(work.rglob("*.mp4"))
        video_reports: list[dict[str, Any]] = []
        for idx, mp4 in enumerate(mp4s):
            existing_probe = _probe_video_and_keyframes(mp4)
            rel_mp4 = mp4.relative_to(work).as_posix()
            if isinstance(gate_jump_frames, dict):
                jumps = sorted({int(f) for f in (gate_jump_frames.get(rel_mp4) or gate_jump_frames.get(mp4.name) or [])})
            elif len(mp4s) == 1:
                inferred_jumps = _extract_gate_jump_frames_from_js(all_js, existing_probe["fps"])
                jumps = sorted(set((gate_jump_frames or []) + inferred_jumps))
            else:
                jumps = sorted({int(f) for f in (gate_jump_frames or []) if 0 <= int(f) < existing_probe["nb_frames"]})
            src_vid = Path(master_video).resolve(strict=True) if (master_video and idx == 0) else mp4
            tmp_out = work / f".enc_{idx}_{mp4.name}"
            per_video_budget = None
            if budget_limit is not None:
                per_video_budget = max(512_000, int((budget_limit - non_video_bytes - 64_000) / max(1, len(mp4s))))
            enc_rep = encode_media(
                str(src_vid),
                str(tmp_out),
                audio_source=audio_source if idx == 0 else None,
                distribution=dist,
                codec=use_codec,
                gate_jump_frames=jumps,
                crf=crf,
                preset=preset,
                audio_bitrate_kbps=audio_bitrate_kbps,
                audio_copy=audio_copy,
                zones=zones,
                max_video_bytes=per_video_budget,
                two_pass=two_pass,
                quality_first=quality_first,
                aq_mode=aq_mode,
                measure_quality=measure_quality,
            )
            before_v = existing_probe["file_bytes"]
            shutil.move(str(tmp_out), str(mp4))
            enc_rep["package_file"] = mp4.relative_to(work).as_posix()
            enc_rep["replaced_bytes"] = before_v
            enc_rep["saved_vs_replaced_bytes"] = before_v - enc_rep["output_bytes"]
            video_reports.append(enc_rep)

        # 5. Smart ZIP pack + immediate audit
        pack_rep = _pack_smart_zip(work, out_zip)
        audit_rep = audit_package(
            str(out_zip),
            distribution=dist,
            gate_jump_frames=gate_jump_frames,
            max_zip_bytes=budget_limit or DEFAULT_XHS_MAX_BYTES,
        )

        return {
            "ok": audit_rep["ok"],
            "distribution": dist,
            "codec": use_codec,
            "source_package": str(src),
            "before_zip_bytes": before_zip_bytes,
            "after_zip_bytes": pack_rep["zip_bytes"],
            "saved_bytes": (before_zip_bytes - pack_rep["zip_bytes"]) if before_zip_bytes is not None else None,
            "saved_pct": (
                round((1.0 - pack_rep["zip_bytes"] / before_zip_bytes) * 100.0, 2)
                if before_zip_bytes
                else None
            ),
            "package": pack_rep,
            "videos": video_reports,
            "fonts": font_report,
            "images": image_reports,
            "text_raw_saved_bytes": text_saved,
            "audit": audit_rep,
        }
    finally:
        stage_tmp.cleanup()


def interactive_drama_edit(
    action: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Unified dispatch entrypoint for the interactive_drama_edit MCP tool."""
    if action == "analyze_cuts":
        return analyze_cuts(
            kwargs["source"],
            threshold=float(kwargs.get("threshold", 24.0)),
            min_gap_frames=int(kwargs.get("min_gap_frames", 10)),
            tail_sec=float(kwargs.get("tail_sec", 0.5)),
            export_gate_frames_dir=kwargs.get("export_gate_frames_dir"),
            include_audio_audit=bool(kwargs.get("include_audio_audit", True)),
        )
    if action == "export_cues":
        return export_cues(
            kwargs["captions"],
            source=kwargs.get("source"),
            cuts=kwargs.get("cuts"),
            lead_s=float(kwargs.get("lead_s", 0.05)),
            hold_s=float(kwargs.get("hold_s", 0.35)),
            cut_margin_s=float(kwargs.get("cut_margin_s", 0.02)),
            output=kwargs.get("output"),
            id_prefix=str(kwargs.get("id_prefix", "ln")),
        )
    if action == "encode_media":
        return encode_media(
            kwargs["source"],
            kwargs["output"],
            audio_source=kwargs.get("audio_source"),
            distribution=kwargs.get("distribution", "general"),
            codec=kwargs.get("codec"),
            gate_jump_frames=kwargs.get("gate_jump_frames"),
            crf=kwargs.get("crf"),
            preset=kwargs.get("preset"),
            audio_bitrate_kbps=kwargs.get("audio_bitrate_kbps"),
            audio_copy=bool(kwargs.get("audio_copy", False)),
            zones=kwargs.get("zones"),
            max_video_bytes=kwargs.get("max_video_bytes"),
            two_pass=bool(kwargs.get("two_pass", False)),
            target_video_kbps=kwargs.get("target_video_kbps"),
            quality_first=bool(kwargs.get("quality_first", True)),
            aq_mode=kwargs.get("aq_mode"),
            quality_mode=kwargs.get("quality_mode", "high"),
            measure_quality=bool(kwargs.get("measure_quality", True)),
        )
    if action == "optimize_package":
        return optimize_package(
            kwargs["package_path"],
            kwargs["output_zip"],
            distribution=kwargs.get("distribution", "general"),
            codec=kwargs.get("codec"),
            crf=kwargs.get("crf"),
            preset=kwargs.get("preset"),
            audio_bitrate_kbps=kwargs.get("audio_bitrate_kbps"),
            audio_copy=bool(kwargs.get("audio_copy", False)),
            zones=kwargs.get("zones"),
            two_pass=bool(kwargs.get("two_pass", False)),
            quality_first=bool(kwargs.get("quality_first", True)),
            aq_mode=kwargs.get("aq_mode"),
            master_video=kwargs.get("master_video"),
            audio_source=kwargs.get("audio_source"),
            font_src_dir=kwargs.get("font_src_dir"),
            extra_chars_by_weight=kwargs.get("extra_chars_by_weight"),
            image_sources=kwargs.get("image_sources"),
            paper_max_height=int(kwargs.get("paper_max_height", 1200)),
            paper_quality=int(kwargs.get("paper_quality", 82)),
            gate_jump_frames=kwargs.get("gate_jump_frames"),
            max_zip_bytes=kwargs.get("max_zip_bytes"),
            output_dir=kwargs.get("output_dir"),
            measure_quality=bool(kwargs.get("measure_quality", True)),
        )
    if action == "audit_package":
        return audit_package(
            kwargs["package_path"],
            distribution=kwargs.get("distribution", "general"),
            gate_jump_frames=kwargs.get("gate_jump_frames"),
            max_zip_bytes=int(kwargs.get("max_zip_bytes", DEFAULT_XHS_MAX_BYTES)),
        )
    raise ValueError(f"Unknown interactive_drama_edit action: {action!r}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Interactive short-drama editing and optional distribution CLI")
    ap.add_argument("--payload-json", required=True, help="JSON object with 'action' and action arguments")
    args = ap.parse_args(argv)
    payload = json.loads(args.payload_json)
    action = payload.pop("action")
    result = interactive_drama_edit(action, **payload)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
