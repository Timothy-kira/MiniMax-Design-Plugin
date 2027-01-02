#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""节拍对齐循环延长（audio-transition · extend）。

场景：视频比配乐长（音乐不够用）时，把音乐在节拍点处无缝延长到目标时长。

流程（本地 FFmpeg + NumPy 完成）：
    1. 频谱通量起音包络 → 自相关估计速度 → 动态规划节拍跟踪（Ellis 风格）得到节拍时间点。
    2. 取一个「整数拍」的循环段 [loop_start, loop_end]（默认＝末尾若干拍，可手动指定/指定拍数），
       循环段起止都落在节拍点上。
    3. 原曲 [0, loop_end] 原样保留，之后按原循环段长度整数倍逐段接续，每一段起点都落在同一节拍网格上，
       节拍相位不漂移。
    4. 每个接缝做等功率互补「缓出/缓入」（默认 60ms）：上一段尾淡出、下一段头淡入，无爆音无硬切。
    5. 到达目标时长截断并做结尾淡出（默认 1.5s 升余弦）＋末端 20ms 收口到严格 0。
    6. 视频输入自动 `-c:v copy` 零重编码回填，只替换音轨；源文件只读，绝不覆盖。

CLI 统一入口见 scripts/audio_transition.py 的 extend 子命令。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path

import numpy as np

from music_fade_out import (
    AUDIO_EXTS,
    VIDEO_EXTS,
    _download_if_url,
    _ffmpeg,
    _rms_db,
    decode_to_f32_raw,
    encode_output,
    fade_curve,
    probe_media,
)


# --------------------------------------------------------------------------- #
# 节拍分析
# --------------------------------------------------------------------------- #
def _moving_average(x: np.ndarray, win: int) -> np.ndarray:
    win = max(1, int(win))
    if win <= 1:
        return x.copy()
    kernel = np.ones(win, dtype=np.float64) / win
    return np.convolve(x, kernel, mode="same")


def onset_envelope(mono: np.ndarray, sample_rate: int, hop: int = 512, n_fft: int = 2048) -> tuple[np.ndarray, float]:
    """对数压缩幅度谱的正向谱通量起音包络（帧率 = sr / hop）。"""
    mono = np.asarray(mono, dtype=np.float32)
    if mono.shape[0] < n_fft:
        mono = np.pad(mono, (0, n_fft - mono.shape[0]))
    n_frames = 1 + (mono.shape[0] - n_fft) // hop
    view = np.lib.stride_tricks.sliding_window_view(mono, n_fft)[::hop][:n_frames]
    window = np.hanning(n_fft).astype(np.float32)
    flux = np.zeros(n_frames, dtype=np.float64)
    prev_mag = None
    chunk = 1024
    for s in range(0, n_frames, chunk):
        e = min(n_frames, s + chunk)
        block = view[s:e].astype(np.float32) * window[None, :]
        mag = np.log1p(50.0 * np.abs(np.fft.rfft(block, axis=1))).astype(np.float64)
        if prev_mag is None:
            diff = np.diff(mag, axis=0, prepend=mag[:1] * 0.0)
        else:
            stack = np.vstack([prev_mag[None, :], mag])
            diff = np.diff(stack, axis=0)
        flux[s:e] = np.maximum(0.0, diff).sum(axis=1)
        prev_mag = mag[-1]
    fps = sample_rate / float(hop)
    if flux.size:
        local_mean = _moving_average(flux, max(3, int(round(0.5 * fps))))
        env = np.maximum(0.0, flux - local_mean)
        std = float(np.std(env))
        if std > 1e-9:
            env = env / std
    else:
        env = flux
    return env, fps


def estimate_bpm(env: np.ndarray, fps: float, bpm_min: float = 60.0, bpm_max: float = 180.0,
                 prior_bpm: float = 110.0) -> float:
    """对起音包络做自相关估计速度（带轻微对数正态先验抑制倍/半速误判）。"""
    e = env - float(np.mean(env))
    if e.size < 8 or not np.any(e):
        return prior_bpm
    spec = np.fft.rfft(e, n=1 << int(math.ceil(math.log2(2 * e.size))))
    ac = np.fft.irfft(spec * np.conj(spec))[: e.size]
    lag_min = max(1, int(round(fps * 60.0 / bpm_max)))
    lag_max = min(e.size - 2, int(round(fps * 60.0 / bpm_min)))
    if lag_max <= lag_min + 1:
        return prior_bpm
    lags = np.arange(lag_min, lag_max + 1)
    bpms = fps * 60.0 / lags
    prior = np.exp(-0.5 * (np.log2(bpms / prior_bpm) / 0.9) ** 2)
    score = np.maximum(0.0, ac[lag_min:lag_max + 1]) * prior
    # 加二倍周期项，进一步偏向真实拍周期而非半拍
    lags2 = lags * 2
    ok2 = lags2 < e.size
    score2 = np.zeros_like(score)
    score2[ok2] += 0.5 * np.maximum(0.0, ac[lags2[ok2]])
    score = score + score2 * prior
    best = int(np.argmax(score))
    lag = float(lags[best])
    # 抛物线插值细化
    idx = best + lag_min
    if lag_min <= idx - 1 and idx + 1 < ac.size and idx >= 1:
        y0, y1, y2 = ac[idx - 1], ac[idx], ac[idx + 1]
        denom = (y0 - 2 * y1 + y2)
        if abs(denom) > 1e-12:
            delta = 0.5 * (y0 - y2) / denom
            delta = max(-0.5, min(0.5, delta))
            lag = lag + delta
    return float(fps * 60.0 / max(1.0, lag))


def track_beats(env: np.ndarray, fps: float, bpm: float, tightness: float = 100.0) -> np.ndarray:
    """动态规划节拍跟踪（Ellis 风格），返回节拍所在帧号（升序 np.int32）。"""
    n = env.size
    if n == 0:
        return np.zeros(0, dtype=np.int32)
    period = float(fps * 60.0 / max(10.0, bpm))
    d_min = max(1, int(round(period * 0.75)))
    d_max = max(d_min + 1, int(round(period * 1.33)))
    score = np.zeros(n, dtype=np.float64)
    back = np.full(n, -1, dtype=np.int32)
    for i in range(n):
        hi = i - d_min
        if hi < 0:
            score[i] = env[i]
            continue
        lo = max(0, i - d_max)
        js = np.arange(lo, hi + 1)
        deltas = i - js
        cand = score[lo:hi + 1] - tightness * np.log(deltas / period) ** 2
        k = int(np.argmax(cand))
        score[i] = env[i] + cand[k]
        back[i] = lo + k
    # 从最后一个周期窗口内的最高分处回溯
    tail = min(n, max(1, int(round(period))))
    start_idx = n - tail + int(np.argmax(score[n - tail:]))
    frames = []
    idx = start_idx
    while idx >= 0:
        frames.append(int(idx))
        idx = int(back[idx])
    frames = frames[::-1]
    return np.asarray(frames, dtype=np.int32)


def analyze_beats(mono: np.ndarray, sample_rate: int, bpm_override: float | None = None,
                  hop: int = 512) -> dict:
    env, fps = onset_envelope(mono, sample_rate, hop=hop)
    bpm_est = estimate_bpm(env, fps)
    bpm_used = float(bpm_override) if bpm_override else float(bpm_est)
    frames = track_beats(env, fps, bpm_used)
    hop_s = hop / float(sample_rate)
    # 起音包络第 i 帧对应窗口起点时间；粗校正 + hop/2 居中
    beat_times = frames.astype(np.float64) * hop_s + hop_s * 0.5
    if beat_times.size >= 2:
        intervals = np.diff(beat_times)
        median_interval = float(np.median(intervals))
    else:
        median_interval = 60.0 / max(10.0, bpm_used)
    return {
        "bpm_estimated": round(float(bpm_est), 2),
        "bpm_used": round(float(bpm_used), 2),
        "beat_count": int(beat_times.size),
        "beat_interval_median_s": round(median_interval, 4),
        "beat_times_s": [round(float(t), 4) for t in beat_times],
        "hop": int(hop),
    }


# --------------------------------------------------------------------------- #
# 循环段选择与拼接
# --------------------------------------------------------------------------- #
def choose_loop(beats: np.ndarray, duration_s: float, *, loop_start: float | None = None,
                loop_end: float | None = None, loop_beats: int | None = None,
                loop_bars: int = 4, beats_per_bar: int = 4, snap: bool = True) -> dict:
    """确定循环段 [loop_start, loop_end]（秒），返回附带拍数等信息。"""
    beats = np.asarray(beats, dtype=np.float64)
    if (loop_start is None) != (loop_end is None):
        raise ValueError("--loop-start 与 --loop-end 必须同时给出")
    if loop_start is not None and loop_end is not None:
        ls, le = float(loop_start), float(loop_end)
        if snap and beats.size >= 2:
            ls = float(beats[int(np.argmin(np.abs(beats - ls)))])
            le = float(beats[int(np.argmin(np.abs(beats - le)))])
        if le - ls < 0.4:
            raise ValueError(f"循环段太短（{le - ls:.2f}s）；请让 --loop-end - --loop-start ≥ 0.4s")
        if le > duration_s + 0.02:
            raise ValueError(f"--loop-end={le:.2f}s 超过音频时长 {duration_s:.2f}s")
        n_beats = int(np.sum((beats > ls) & (beats <= le + 1e-6))) if beats.size else 0
        return {"loop_start_s": ls, "loop_end_s": le, "loop_beats": n_beats, "mode": "manual"}

    if beats.size < 4:
        raise RuntimeError(
            f"检测到的节拍太少（{beats.size} 个），无法自动对齐；请用 --bpm 指定速度，"
            "或用 --loop-start/--loop-end 手动指定循环段")
    if loop_beats is None:
        loop_beats = int(max(2, loop_bars) * max(1, beats_per_bar))
        while loop_beats > 2 and loop_beats > beats.size - 1:
            loop_beats //= 2
        if loop_beats < 2:
            raise RuntimeError(
                f"检测到的节拍数 {beats.size} 不足以取循环段；请改用 --loop-start/--loop-end 或放宽节拍检测")
    loop_beats = int(loop_beats)
    if loop_beats < 2:
        raise ValueError("--loop-beats 至少为 2")
    if loop_beats > beats.size - 1:
        raise RuntimeError(
            f"--loop-beats={loop_beats} 超过可用节拍数（共检测到 {beats.size} 个拍点，最多取 {beats.size - 1} 拍）；"
            "请减小拍数或手动指定 --loop-start/--loop-end")
    le = float(beats[-1])
    ls = float(beats[beats.size - 1 - loop_beats])
    return {"loop_start_s": ls, "loop_end_s": le, "loop_beats": loop_beats, "mode": "auto"}


def apply_extend(source: str, output: str, *, duration: float | None = None, repeat: int | None = None,
                 loop_start: float | None = None, loop_end: float | None = None,
                 loop_beats: int | None = None, loop_bars: int = 4, beats_per_bar: int = 4,
                 bpm: float | None = None, snap: bool = True, crossfade: float = 0.06,
                 end_fade: float = 1.5, curve: str = "cosine", wav_codec: str = "pcm_s24le",
                 dry_run: bool = False, verify: bool = True) -> dict:
    src = _download_if_url(source)
    info = probe_media(src)
    out_path = Path(output).expanduser().resolve()
    if out_path == src:
        raise RuntimeError("输出路径不能与源文件相同（源文件只读，绝不覆盖）")
    if out_path.suffix.lower() not in (AUDIO_EXTS | VIDEO_EXTS):
        raise RuntimeError(f"不支持的输出扩展名：{out_path.suffix}")

    sr, ch = info["sample_rate"], info["channels"]
    with tempfile.TemporaryDirectory(prefix="audio_extend_") as td:
        td_path = Path(td)
        raw_in = td_path / "in.f32"
        decode_to_f32_raw(src, raw_in, sr, ch)
        mm = np.memmap(raw_in, dtype="<f4", mode="r").reshape(-1, ch)
        n_src = mm.shape[0]
        dur_src = n_src / float(sr)

        # 节拍分析（单声道混合；长音频按需降采样到 ≤ 16 kHz 做分析，节省内存）
        if dur_src > 90.0:
            step = int(math.ceil(dur_src / 90.0))
            mono = np.asarray(mm[::step], dtype=np.float32).mean(axis=1)
            analysis_sr = sr / step
            # 帧 hop 对应分析域，时间换算回原始时间
            beat = analyze_beats(mono, int(round(analysis_sr)), bpm_override=bpm)
            beat_times = np.asarray(beat["beat_times_s"], dtype=np.float64)
        else:
            mono = np.asarray(mm, dtype=np.float32).mean(axis=1)
            beat = analyze_beats(mono, sr, bpm_override=bpm)
            beat_times = np.asarray(beat["beat_times_s"], dtype=np.float64)
        beat_times = beat_times[(beat_times > 0.0) & (beat_times < dur_src - 0.02)]

        loop = choose_loop(beat_times, dur_src, loop_start=loop_start, loop_end=loop_end,
                           loop_beats=loop_beats, loop_bars=loop_bars, beats_per_bar=beats_per_bar,
                           snap=snap)
        ls, le = loop["loop_start_s"], loop["loop_end_s"]
        idx_ls = int(round(ls * sr))
        idx_le = int(round(le * sr))
        idx_ls = max(0, min(n_src - 2, idx_ls))
        idx_le = max(idx_ls + int(0.2 * sr), min(n_src, idx_le))
        loop_len = idx_le - idx_ls
        loop_len_s = loop_len / float(sr)

        # 目标时长
        if duration is not None:
            target_s = float(duration)
        elif repeat is not None:
            target_s = le + int(repeat) * loop_len_s
        elif info["has_video"]:
            target_s = float(info["container_duration_s"])
        else:
            raise ValueError("音频输出需指定 --duration（目标秒数）或 --repeat（重复次数）；视频输出默认取视频总时长")
        if target_s <= le + 0.05:
            raise ValueError(
                f"源音频已到第 {le:.2f}s 的循环终点，目标时长 {target_s:.2f}s 无需延长（请检查 --duration 或视频时长）")
        if target_s > dur_src + 3600.0 * 4:
            raise ValueError(f"目标时长 {target_s:.1f}s 异常偏长，请确认 --duration")

        n_target = int(round(target_s * sr))
        xf_n = min(int(round(max(0.0, crossfade) * sr)), loop_len // 4)
        end_fade_n = min(int(round(max(0.0, end_fade) * sr)), n_target - idx_le if n_target > idx_le else 0)
        end_fade_n = max(0, end_fade_n)

        # 拼接：原曲 [0, idx_le] 保留，之后按 loop_len 整数倍逐段接续（起点全在节拍网格上）
        n_copies = int(math.ceil((n_target - idx_le) / float(loop_len)))
        region_start = idx_le - xf_n
        region_len = n_target - region_start
        out_region = np.zeros((region_len, ch), dtype=np.float64)
        # 1) 原曲在接缝前的尾部，先放入，再做淡出
        out_region[:idx_le - region_start] = np.asarray(mm[region_start:idx_le], dtype=np.float64)
        block = np.asarray(mm[idx_ls:idx_le], dtype=np.float64)
        if xf_n > 0:
            f_out = np.cos(0.5 * np.pi * np.linspace(0.0, 1.0, xf_n))[:, None]
            out_region[idx_le - region_start - xf_n: idx_le - region_start] *= f_out
            f_in = np.sin(0.5 * np.pi * np.linspace(0.0, 1.0, xf_n))[:, None]
        else:
            f_in = None
        seams = []
        for j in range(n_copies):
            p = idx_le + j * loop_len
            pos = p - region_start
            if pos >= region_len:
                break
            take = min(loop_len, region_len - pos)
            seg = block[:take].copy()
            if f_in is not None and take == loop_len:
                seg[:xf_n] *= f_in
                seg[-xf_n:] *= f_out
            elif f_in is not None and take < loop_len:
                seg[:xf_n] *= f_in
            out_region[pos:pos + take] = seg
            seams.append(round(p / float(sr), 4))

        # 结尾淡出
        if end_fade_n > 1:
            env = fade_curve(end_fade_n, curve)
            out_region[-end_fade_n:] *= env[:, None]
        # 末端 20ms 严格收口
        n_z = min(region_len, max(2, int(round(0.02 * sr))))
        out_region[-n_z:] *= np.cos(0.5 * np.pi * np.linspace(0.0, 1.0, n_z))[:, None]
        if region_len > 0 and n_target > 0:
            out_region[-1] = 0.0

        peak = float(np.max(np.abs(out_region))) if out_region.size else 0.0
        limiter = False
        if peak > 0.985:
            out_region = np.tanh(out_region / 0.985) * 0.985
            limiter = True

        plan = {
            "mode": "extend",
            "sample_rate": sr,
            "channels": ch,
            "source_duration_s": round(dur_src, 4),
            "target_duration_s": round(n_target / float(sr), 4),
            "bpm_estimated": beat["bpm_estimated"],
            "bpm_used": beat["bpm_used"],
            "beat_count": int(beat_times.size),
            "beat_interval_median_s": beat["beat_interval_median_s"],
            "loop_mode": loop.get("mode"),
            "loop_start_s": round(idx_ls / float(sr), 4),
            "loop_end_s": round(idx_le / float(sr), 4),
            "loop_beats": loop.get("loop_beats"),
            "loop_duration_s": round(loop_len_s, 4),
            "copies": int(n_copies),
            "seam_crossfade_s": round(xf_n / float(sr), 4),
            "end_fade_s": round(end_fade_n / float(sr), 4),
            "curve": curve,
            "seams_s": seams,
            "prefix_untouched_until_s": round(region_start / float(sr), 4),
            "prefix_untouched_until_sample": int(region_start),
            "soft_limiter_applied": limiter,
        }
        result = {"ok": True, "source": str(src), "output": str(out_path), "plan": plan, "source_info": info}
        if dry_run:
            result["dry_run"] = True
            return result

        raw_out = td_path / "out.f32"
        prefix_bytes = region_start * ch * 4
        with open(raw_out, "wb") as fh:
            with open(raw_in, "rb") as src_fh:
                remaining = prefix_bytes
                while remaining > 0:
                    chunk = src_fh.read(min(8 * 1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            fh.write(np.ascontiguousarray(out_region).astype("<f4").tobytes())

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_path.with_name(out_path.stem + ".__ate_tmp__" + out_path.suffix)
        try:
            enc_info = encode_output(src, raw_out, sr, ch, tmp_out, info, wav_codec=wav_codec)
            os.replace(tmp_out, out_path)
        finally:
            tmp_out.unlink(missing_ok=True)
        result["plan"] = plan
        result["encode"] = enc_info
        if verify:
            try:
                raw_ver = td_path / "verify.f32"
                decode_to_f32_raw(out_path, raw_ver, sr, ch)
                result["verify"] = verify_extend(raw_in, raw_ver, sr, ch, plan)
            except Exception as exc:
                result["verify_error"] = str(exc)
        out_info = probe_media(out_path)
        result["output_info"] = {
            "duration_s": out_info["container_duration_s"],
            "has_video": out_info["has_video"],
            "video_codec": out_info["video_codec"],
            "audio_codec": out_info["audio_codec"],
            "sample_rate": out_info["sample_rate"],
            "channels": out_info["channels"],
            "size_bytes": out_info["size_bytes"],
        }
        return result


def verify_extend(raw_in: Path, raw_out: Path, sr: int, ch: int, plan: dict) -> dict:
    src_mm = np.memmap(raw_in, dtype="<f4", mode="r").reshape(-1, ch)
    out_mm = np.memmap(raw_out, dtype="<f4", mode="r").reshape(-1, ch)
    n_src, n_out = src_mm.shape[0], out_mm.shape[0]
    prefix_n = int(plan["prefix_untouched_until_sample"])
    chk = min(prefix_n, n_src, n_out)
    max_diff = 0.0
    sq_src = sq_diff = 0.0
    step = 1_000_000
    for s in range(0, chk, step):
        e = min(chk, s + step)
        a = np.asarray(src_mm[s:e], dtype=np.float64)
        b = np.asarray(out_mm[s:e], dtype=np.float64)
        d = np.abs(a - b)
        max_diff = max(max_diff, float(d.max()) if d.size else 0.0)
        sq_src += float(np.sum(a * a))
        sq_diff += float(np.sum(d * d))
    snr_db = None if sq_diff <= 0 else (round(10.0 * math.log10(sq_src / sq_diff), 2) if sq_src > 0 else 0.0)

    # 接缝跳变检查：每个接缝 ±5ms 内最大相邻采样步进 vs 全片 99 分位步进
    abs_out = np.abs(np.asarray(out_mm, dtype=np.float32))
    diffs = np.abs(np.diff(np.asarray(out_mm, dtype=np.float32), axis=0)).max(axis=1) if n_out > 1 else np.zeros(1)
    global_p99 = float(np.percentile(diffs, 99)) if diffs.size else 0.0
    seam_stats = []
    half = max(2, int(round(0.005 * sr)))
    for t in plan.get("seams_s", []):
        s0 = int(round(t * sr))
        a, b = max(1, s0 - half), min(n_out, s0 + half)
        if b > a + 1:
            seg = diffs[a - 1:b - 1]
            seam_stats.append({"seam_s": t, "max_step": round(float(seg.max()), 5),
                               "ratio_to_p99": round(float(seg.max()) / max(1e-9, global_p99), 3)})
    last_q = max(1, int(round(0.25 * sr)))
    seg_last = np.asarray(out_mm[max(0, n_out - last_q):n_out], dtype=np.float64)
    peak = float(np.max(abs_out)) if n_out else 0.0
    return {
        "output_samples": int(n_out),
        "target_samples": int(round(plan["target_duration_s"] * sr)),
        "duration_delta_ms": round((n_out - round(plan["target_duration_s"] * sr)) / float(sr) * 1000.0, 3),
        "prefix_untouched_until_s": plan["prefix_untouched_until_s"],
        "prefix_max_abs_diff": max_diff,
        "prefix_bit_exact": bool(max_diff == 0.0),
        "prefix_snr_db": snr_db,
        "seam_click_check": seam_stats,
        "global_step_p99": round(global_p99, 5),
        "end_025s_rms_db": _rms_db(seg_last),
        "ends_in_silence": bool(_rms_db(seg_last) <= -50.0),
        "peak_dbfs": round(20.0 * math.log10(peak), 2) if peak > 1e-9 else -120.0,
        "clipped_samples": int(np.sum(abs_out >= 0.9999)),
    }
