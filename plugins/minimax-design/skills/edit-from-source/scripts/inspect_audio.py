"""Universal cross-device structured 1D audio perception for LLM Agents (zero waveform/spectrogram images).

Replaces slow, inaccurate "plot waveform PNG -> VLM reads pixel axes -> plot zoomed PNG" loops with
millisecond- and frame-exact structured JSON in <0.15s:
  - `speech_spans`: human speech intervals (via Silero VAD v6 ONNX on CPU across Windows/macOS/Linux,
    with a zero-dependency NumPy STFT voice-band + ZCR fallback) + optional ASR word timestamps;
  - `non_speech_events`: pre-speech/inter-clause breath intakes (`breath_or_mouth`, 气口), impulsive
    sound effects (`transient_sfx`, clicks/impacts/footsteps), and sustained `bgm_or_ambience`;
  - `silence_valleys`: every >=60ms pause valley (never bridged across 150ms!) with `best_cut_s` and
    `best_cut_frame` snapped to the local energy minimum, waveform zero-crossing, and video frame grid;
  - `suggested_keep_clips`: optional ready-to-pass `assemble_edit_video` clip intervals.
"""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import sys
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fast_media import metadata, transcode
from media_input import resolve_media_input

SAMPLE_RATE = 16000
HOP_MS = 10
HOP_SAMPLES = (SAMPLE_RATE * HOP_MS) // 1000  # 160 samples = 10ms


def _probe_fps_and_audio(src_path: Path, audio_stream: int = 0) -> tuple[float, dict[str, Any] | None, float]:
    probe = metadata(src_path)
    fps = 24.0
    vid_dur = 0.0
    for s in probe.get("streams") or []:
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic"):
            rate_s = s.get("avg_frame_rate") or s.get("r_frame_rate") or "24/1"
            if rate_s not in {"0/0", "0", ""}:
                try:
                    val = float(Fraction(str(rate_s)))
                    if 0 < val <= 240:
                        fps = val
                except (ValueError, ZeroDivisionError):
                    pass
            try:
                vid_dur = float(s.get("duration") or 0.0)
            except (TypeError, ValueError):
                pass
            break
    audios = [s for s in (probe.get("streams") or []) if s.get("codec_type") == "audio"]
    ainfo = audios[audio_stream] if 0 <= audio_stream < len(audios) else None
    fmt_dur = 0.0
    try:
        fmt_dur = float((probe.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        pass
    return fps, ainfo, max(vid_dur, fmt_dur)


def _decode_mono_16k(
    src_path: Path,
    *,
    audio_stream: int = 0,
    start_s: float | None = None,
    end_s: float | None = None,
):
    import numpy as np

    af_parts = [f"aresample={SAMPLE_RATE}:async=1:first_pts=0"]
    if start_s is not None or end_s is not None:
        s0 = max(0.0, float(start_s or 0.0))
        if end_s is not None and float(end_s) > s0:
            af_parts.append(f"atrim=start={s0:.6f}:end={float(end_s):.6f},asetpts=PTS-STARTPTS")
        elif s0 > 0:
            af_parts.append(f"atrim=start={s0:.6f},asetpts=PTS-STARTPTS")

    raw = transcode([
        "-i", str(src_path),
        "-map", f"0:a:{audio_stream}",
        "-vn", "-sn", "-dn",
        "-af", ",".join(af_parts),
        "-ac", "1",
        "-c:a", "pcm_f32le",
        "-f", "f32le",
        "-",
    ])
    return np.frombuffer(raw, dtype="<f4").copy()


def _run_silero_vad(samples, *, min_silence_ms: int = 70, speech_pad_ms: int = 20) -> tuple[list[tuple[float, float]] | None, str]:
    """Run Silero VAD v6 ONNX on CPU across Windows/macOS/Linux; return None if unavailable."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        opts = VadOptions(
            threshold=0.45,
            min_speech_duration_ms=80,
            min_silence_duration_ms=max(40, int(min_silence_ms)),
            speech_pad_ms=max(10, int(speech_pad_ms)),
        )
        raw_spans = get_speech_timestamps(samples, opts, sampling_rate=SAMPLE_RATE)
        spans = [
            (float(item["start"]) / SAMPLE_RATE, float(item["end"]) / SAMPLE_RATE)
            for item in raw_spans
            if item["end"] > item["start"]
        ]
        return spans, "silero_vad_onnx"
    except Exception:
        return None, "spectral_fallback"


def _compute_10ms_acoustics(samples):
    """Vectorized 10ms RMS dB, ZCR, 300-3400Hz voice-band ratio, spectral flatness & onset flux."""
    import numpy as np

    n_total = int(samples.shape[0])
    n_hops = max(1, math.ceil(n_total / HOP_SAMPLES))
    win_len = 320  # 20ms Hann window stepped every 10ms
    need_len = (n_hops - 1) * HOP_SAMPLES + win_len
    padded = np.pad(samples, (0, max(0, need_len - n_total)))

    strides = (padded.strides[0] * HOP_SAMPLES, padded.strides[0])
    frames = np.lib.stride_tricks.as_strided(padded, shape=(n_hops, win_len), strides=strides)

    rms = np.sqrt(np.mean(frames[:, :HOP_SAMPLES] ** 2, axis=1) + 1e-12)
    db = (20.0 * np.log10(np.maximum(rms, 1e-5))).astype(np.float32)

    signs = np.signbit(frames[:, :HOP_SAMPLES])
    zcr = (np.mean(signs[:, 1:] != signs[:, :-1], axis=1)).astype(np.float32)

    hann = np.hanning(win_len).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * hann[None, :], axis=1)).astype(np.float32) + 1e-8
    freqs = np.fft.rfftfreq(win_len, d=1.0 / SAMPLE_RATE)
    power = spec * spec
    total_pow = np.sum(power, axis=1) + 1e-12
    voice_mask = (freqs >= 280.0) & (freqs <= 3600.0)
    hf_mask = freqs > 3600.0
    voice_ratio = (np.sum(power[:, voice_mask], axis=1) / total_pow).astype(np.float32)
    hf_ratio = (np.sum(power[:, hf_mask], axis=1) / total_pow).astype(np.float32)

    log_mean = np.exp(np.mean(np.log(spec), axis=1))
    arith_mean = np.mean(spec, axis=1) + 1e-8
    flatness = (log_mean / arith_mean).astype(np.float32)

    diff_spec = np.maximum(0.0, spec[1:] - spec[:-1])
    flux = np.concatenate([[0.0], np.sum(diff_spec, axis=1) / (np.sum(spec[:-1], axis=1) + 1e-5)]).astype(np.float32)
    return {
        "db": db,
        "zcr": zcr,
        "voice_ratio": voice_ratio,
        "hf_ratio": hf_ratio,
        "flatness": flatness,
        "flux": flux,
    }


def _fallback_spectral_speech_spans(feats: dict[str, Any], dur_s: float, min_silence_ms: int) -> list[tuple[float, float]]:
    import numpy as np

    db = feats["db"]
    vr = feats["voice_ratio"]
    flat = feats["flatness"]
    active_vals = db[db > -68.0]
    floor_db = float(np.percentile(active_vals, 20)) if active_vals.size > 4 else -55.0
    thresh = max(-44.0, min(-26.0, floor_db + 10.0))
    mask = ((db >= thresh) & (vr >= 0.42) & (flat <= 0.55)).tolist()

    min_gap_hops = max(2, int(round(min_silence_ms / HOP_MS)))
    i = 0
    while i < len(mask):
        if not mask[i]:
            j = i
            while j < len(mask) and not mask[j]:
                j += 1
            if i > 0 and j < len(mask) and (j - i) < min_gap_hops:
                for k in range(i, j):
                    mask[k] = True
            i = j
        else:
            i += 1

    spans: list[tuple[float, float]] = []
    i = 0
    while i < len(mask):
        if mask[i]:
            j = i + 1
            while j < len(mask) and mask[j]:
                j += 1
            if (j - i) * HOP_MS >= 80:
                spans.append((i * 0.01, min(dur_s, j * 0.01)))
            i = j
        else:
            i += 1
    return spans


def _snap_zero_crossing_and_frame(
    samples,
    target_local_s: float,
    *,
    offset_s: float,
    fps: float,
    radius_ms: float = 22.0,
) -> tuple[float, int]:
    """Snap a silence cut timestamp to the nearest video frame boundary and local waveform zero-crossing."""
    import numpy as np

    abs_s = offset_s + target_local_s
    best_frame = max(0, int(round(abs_s * fps)))
    frame_local_s = max(0.0, (best_frame / fps) - offset_s)
    center_idx = int(round(frame_local_s * SAMPLE_RATE))
    rad = max(8, int(round((radius_ms / 1000.0) * SAMPLE_RATE)))
    lo = max(0, center_idx - rad)
    hi = min(int(samples.shape[0]) - 1, center_idx + rad)
    if hi > lo + 1:
        seg = samples[lo : hi + 1]
        zc = np.where(np.signbit(seg[:-1]) != np.signbit(seg[1:]))[0]
        if zc.size > 0:
            nearest_zc = int(zc[np.argmin(np.abs((lo + zc) - center_idx))]) + lo
            zc_abs_s = round(offset_s + (nearest_zc / float(SAMPLE_RATE)), 4)
            return zc_abs_s, max(0, int(round(zc_abs_s * fps)))
    snapped_s = round(best_frame / fps, 4)
    return snapped_s, best_frame


def inspect_edit_audio(
    source: str,
    *,
    start_s: float | None = None,
    end_s: float | None = None,
    start_frame: int | None = None,
    end_frame: int | None = None,
    audio_stream: int = 0,
    min_silence_ms: int = 60,
    transcribe: bool = False,
    language: str | None = None,
    model: str | None = None,
    trim_silences: bool = False,
    keep_pad_ms: int = 70,
) -> dict[str, Any]:
    """Return compact, millisecond- and frame-exact structured audio events without plotting any images."""
    import numpy as np

    src_path = resolve_media_input(source, label="source")
    fps, ainfo, container_dur_s = _probe_fps_and_audio(src_path, audio_stream=audio_stream)

    win_start_s = start_s
    win_end_s = end_s
    if win_start_s is None and start_frame is not None:
        win_start_s = max(0.0, float(start_frame) / fps)
    if win_end_s is None and end_frame is not None:
        win_end_s = max(0.0, float(end_frame) / fps)
    offset_s = max(0.0, float(win_start_s or 0.0))

    if ainfo is None:
        return {
            "source": str(src_path),
            "has_audio": False,
            "fps": round(fps, 4),
            "duration_s": round(container_dur_s, 4),
            "speech_spans": [],
            "non_speech_events": [],
            "silence_valleys": [],
        }

    samples = _decode_mono_16k(src_path, audio_stream=audio_stream, start_s=win_start_s, end_s=win_end_s)
    local_dur_s = float(samples.shape[0]) / float(SAMPLE_RATE)
    if samples.shape[0] == 0:
        return {
            "source": str(src_path),
            "has_audio": True,
            "codec": ainfo.get("codec_name"),
            "fps": round(fps, 4),
            "window_s": [round(offset_s, 4), round(offset_s, 4)],
            "speech_spans": [],
            "non_speech_events": [],
            "silence_valleys": [],
        }

    feats = _compute_10ms_acoustics(samples)
    db = feats["db"]
    zcr = feats["zcr"]
    hf_ratio = feats["hf_ratio"]
    flux = feats["flux"]
    n_hops = int(db.shape[0])

    vad_spans, vad_backend = _run_silero_vad(samples, min_silence_ms=min_silence_ms)
    if vad_spans is None:
        vad_spans = _fallback_spectral_speech_spans(feats, local_dur_s, min_silence_ms=min_silence_ms)

    speech_mask = np.zeros(n_hops, dtype=bool)
    speech_spans: list[dict[str, Any]] = []
    for sp_a, sp_b in vad_spans:
        h0 = max(0, min(n_hops - 1, int(math.floor(sp_a / 0.01))))
        h1 = max(h0 + 1, min(n_hops, int(math.ceil(sp_b / 0.01))))
        speech_mask[h0:h1] = True
        abs_a = round(offset_s + sp_a, 3)
        abs_b = round(offset_s + sp_b, 3)
        seg_db = db[h0:h1]
        speech_spans.append({
            "start_s": abs_a,
            "end_s": abs_b,
            "duration_s": round(abs_b - abs_a, 3),
            "start_frame": int(round(abs_a * fps)),
            "end_frame": int(round(abs_b * fps)),
            "mean_db": round(float(np.mean(seg_db)), 1),
            "peak_db": round(float(np.max(seg_db)), 1),
        })

    # Adaptive background / silence floor
    non_speech_db = db[~speech_mask] if np.any(~speech_mask) else db
    valid_ns = non_speech_db[non_speech_db > -75.0]
    noise_floor_db = float(np.percentile(valid_ns, 35)) if valid_ns.size > 4 else -58.0
    quiet_ceiling_db = max(-48.0, min(-30.0, noise_floor_db + 6.0))
    event_thresh_db = max(-43.0, min(-22.0, noise_floor_db + 9.5))

    # Classify non-speech acoustic events: breath_or_mouth (气口), transient_sfx, bgm_or_ambience
    ns_active = (~speech_mask) & (db >= event_thresh_db)
    non_speech_events: list[dict[str, Any]] = []
    i = 0
    while i < n_hops:
        if not ns_active[i]:
            i += 1
            continue
        j = i + 1
        while j < n_hops and ns_active[j]:
            j += 1
        dur_ev = (j - i) * 0.01
        if dur_ev >= 0.03:
            ev_a_local = i * 0.01
            ev_b_local = min(local_dur_s, j * 0.01)
            abs_a = round(offset_s + ev_a_local, 3)
            abs_b = round(offset_s + ev_b_local, 3)
            seg_db = db[i:j]
            pk_db = float(np.max(seg_db))
            mn_db = float(np.mean(seg_db))
            mn_zcr = float(np.mean(zcr[i:j]))
            mn_hf = float(np.mean(hf_ratio[i:j]))
            pk_flux = float(np.max(flux[i:j]))
            near_speech = any(
                (0.0 <= (sp_a - ev_b_local) <= 0.35) or (0.0 <= (ev_a_local - sp_b) <= 0.25)
                for sp_a, sp_b in vad_spans
            )
            if 0.04 <= dur_ev <= 0.28 and near_speech and pk_db <= -18.0 and (mn_zcr >= 0.08 or mn_hf >= 0.14):
                ev_kind = "breath_or_mouth"
            elif dur_ev <= 0.55 and (pk_flux >= 0.35 or (pk_db - mn_db) >= 3.0):
                ev_kind = "transient_sfx"
            else:
                ev_kind = "bgm_or_ambience"
            non_speech_events.append({
                "kind": ev_kind,
                "start_s": abs_a,
                "end_s": abs_b,
                "duration_s": round(abs_b - abs_a, 3),
                "start_frame": int(round(abs_a * fps)),
                "end_frame": int(round(abs_b * fps)),
                "peak_db": round(pk_db, 1),
            })
        i = j

    # Detect silence/pause valleys (>= min_silence_ms) with exact best_cut_s & best_cut_frame
    min_valley_hops = max(3, int(round(max(30, min_silence_ms) / HOP_MS)))
    quiet_mask = (~speech_mask) & (db <= quiet_ceiling_db)
    silence_valleys: list[dict[str, Any]] = []
    i = 0
    while i < n_hops:
        if not quiet_mask[i]:
            i += 1
            continue
        j = i + 1
        while j < n_hops and quiet_mask[j]:
            j += 1
        if (j - i) >= min_valley_hops:
            v_a_local = i * 0.01
            v_b_local = min(local_dur_s, j * 0.01)
            # Prefer interior minimum away from immediate speech edges
            margin = min(3, (j - i) // 4)
            sub_lo = i + margin
            sub_hi = max(sub_lo + 1, j - margin)
            min_hop = sub_lo + int(np.argmin(db[sub_lo:sub_hi]))
            cut_s, cut_frame = _snap_zero_crossing_and_frame(
                samples,
                (min_hop + 0.5) * 0.01,
                offset_s=offset_s,
                fps=fps,
            )
            abs_a = round(offset_s + v_a_local, 3)
            abs_b = round(offset_s + v_b_local, 3)
            silence_valleys.append({
                "start_s": abs_a,
                "end_s": abs_b,
                "duration_s": round(abs_b - abs_a, 3),
                "start_frame": int(round(abs_a * fps)),
                "end_frame": int(round(abs_b * fps)),
                "min_db": round(float(np.min(db[i:j])), 1),
                "best_cut_s": cut_s,
                "best_cut_frame": cut_frame,
            })
        i = j

    out: dict[str, Any] = {
        "source": str(src_path),
        "has_audio": True,
        "codec": ainfo.get("codec_name"),
        "sample_rate": int(ainfo.get("sample_rate") or 48000),
        "channels": int(ainfo.get("channels") or 2),
        "fps": round(fps, 4),
        "window_s": [round(offset_s, 4), round(offset_s + local_dur_s, 4)],
        "vad_backend": vad_backend,
        "noise_floor_db": round(noise_floor_db, 1),
        "quiet_ceiling_db": round(quiet_ceiling_db, 1),
        "speech_count": len(speech_spans),
        "speech_spans": speech_spans[:80],
        "non_speech_events": non_speech_events[:60],
        "silence_valleys": silence_valleys[:80],
    }

    if transcribe and speech_spans:
        import transcribe_dialogue

        asr_res = transcribe_dialogue.transcribe(
            src_path,
            model=model,
            cache=None,
            stream=audio_stream,
            language=language,
            reviews=[(offset_s, offset_s + local_dur_s)] if (win_start_s is not None or win_end_s is not None) else (),
        )
        segs = (
            asr_res["reviews"][0]["segments"]
            if (asr_res.get("reviews") and (win_start_s is not None or win_end_s is not None))
            else asr_res["full"]["segments"]
        )
        out["dialogue_segments"] = [
            {
                **seg,
                "start_frame": int(round(float(seg["start"]) * fps)),
                "end_frame": int(round(float(seg["end"]) * fps)),
            }
            for seg in segs
        ]
        out["language"] = asr_res["full"].get("language")
        out["asr_runtime"] = asr_res.get("runtime")

    if trim_silences and speech_spans:
        pad_s = max(0.0, float(keep_pad_ms) / 1000.0)
        win_max_s = offset_s + local_dur_s
        merged: list[list[float]] = []
        for sp in speech_spans:
            ka = max(offset_s, sp["start_s"] - pad_s)
            kb = min(win_max_s, sp["end_s"] + pad_s)
            if merged and ka - merged[-1][1] <= 0.12:
                merged[-1][1] = max(merged[-1][1], kb)
            else:
                merged.append([ka, kb])
        keep_clips = []
        for ka, kb in merged:
            f_a = max(0, int(math.floor(ka * fps)))
            f_b = max(f_a + 1, int(math.ceil(kb * fps)))
            keep_clips.append({
                "source": str(src_path),
                "start_frame": f_a,
                "end_frame": f_b,
                "start_s": round(f_a / fps, 3),
                "end_s": round(f_b / fps, 3),
            })
        out["suggested_keep_clips"] = keep_clips

    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Structured 1D audio/speech/breath/silence analyzer (zero images)")
    p.add_argument("source")
    p.add_argument("--start-s", type=float, default=None)
    p.add_argument("--end-s", type=float, default=None)
    p.add_argument("--start-frame", type=int, default=None)
    p.add_argument("--end-frame", type=int, default=None)
    p.add_argument("--audio-stream", type=int, default=0)
    p.add_argument("--min-silence-ms", type=int, default=60)
    p.add_argument("--transcribe", action="store_true", help="Include zero-config faster-whisper word timestamps")
    p.add_argument("--language", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--trim-silences", action="store_true", help="Emit suggested_keep_clips for assemble_edit_video")
    p.add_argument("--keep-pad-ms", type=int, default=70)
    args = p.parse_args(argv)
    rep = inspect_edit_audio(
        args.source,
        start_s=args.start_s,
        end_s=args.end_s,
        start_frame=args.start_frame,
        end_frame=args.end_frame,
        audio_stream=args.audio_stream,
        min_silence_ms=args.min_silence_ms,
        transcribe=args.transcribe,
        language=args.language,
        model=args.model,
        trim_silences=args.trim_silences,
        keep_pad_ms=args.keep_pad_ms,
    )
    sys.stdout.write(json.dumps(rep, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    try:
        from call_log_cli import run_logged
    except Exception:
        raise SystemExit(main())
    raise SystemExit(run_logged("inspect_audio.py", main, subcommand=False))
