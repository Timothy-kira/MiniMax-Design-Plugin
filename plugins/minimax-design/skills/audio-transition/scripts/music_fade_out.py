#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""结尾淡出与「余音拖尾」引擎（audio-transition · fade）。

给音乐或视频里的 BGM 做自然收尾：主段原样播放到淡出起点 T，干声在 T 前 F 秒等功率淡出，
交给「空间混响 + 延迟回声」生成的余音拖尾按曲线缓缓散到静音。全部在本地用 FFmpeg + NumPy 完成：

    --fade-start T / --tail L   淡出起点（主段结束、余音开始）
    --fade 0.5                  干声淡出交接窗（等功率交叉淡化）
    --space 100 --strength 100  空间混响：RT60 0.8s→5.0s、湿声增益 0.30→1.00
    --echo 50                   延迟回声强度（多拍反馈延迟，默认 280ms 一拍）
    尾段自然消散                 升余弦淡出包络（--curve）+ 末端 20ms 收口到严格 0

两种模式：
    echo_tail   （默认）干声交接进「混响 + 延迟回声」余音拖尾，尾段随曲线衰减至 0。
    smooth_fade 纯淡出曲线（cosine / expo / linear），从 T 淡到结尾。

硬约束：
    * T 之前的采样逐字节原样复制（--fade 交接窗口之前 100% 保留源音频，不做任何处理）。
    * 视频输入自动 `-c:v copy` 零重编码回填，只替换音轨；画面码流逐包不变。
    * 源文件只读，绝不覆盖；输出原子落盘。

CLI 统一入口（scripts/audio_transition.py）：
    python -X utf8 -B scripts/audio_transition.py fade "<源音视频>" "<输出.wav|mp4|flac|m4a>" --tail 4
    python -X utf8 -B scripts/audio_transition.py fade "<源音视频>" "<输出>" --dry-run
本文件亦可直接运行：probe / plan / apply（参数相同）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from ffmpeg_locator import ffmpeg_path, ffprobe_path, ffmpeg_info  # type: ignore
except Exception:  # pragma: no cover - 独立运行兜底
    ffmpeg_path = ffprobe_path = None
    ffmpeg_info = None

try:  # 可选：scipy 仅用于 IR 的逐块低通，缺失时用纯 NumPy 退化实现
    from scipy.signal import lfilter as _scipy_lfilter  # type: ignore
except Exception:  # pragma: no cover
    _scipy_lfilter = None


DEFAULT_SOURCE = "audio-transition"
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".ts", ".avi"}
AUDIO_EXTS = {".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".aiff", ".aif", ".wma"}
GENUINE_FADE_DB_FLOOR = -70.0  # 尾段最后 0.25s 低于此值视为已落到静音


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _run(cmd, *, capture=True, check=True):
    cmd = [str(c) for c in cmd]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=False,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"命令执行失败（exit {proc.returncode}）：{' '.join(cmd[:4])} ...\n{err[-2000:]}")
    return proc


def _ffmpeg():
    if ffmpeg_path is None:
        found = shutil.which("ffmpeg")
        if not found:
            raise RuntimeError("找不到 ffmpeg，请安装 FFmpeg 或设置 FFMPEG_BINARY / MINIMAX_DESIGN_FFMPEG_DIR")
        return found
    path, _src = ffmpeg_path()
    return path


def _ffprobe():
    if ffprobe_path is not None:
        path, _src = ffprobe_path()
        if path:
            return path
    found = shutil.which("ffprobe")
    if not found:
        raise RuntimeError("找不到 ffprobe（FFmpeg 套件自带），请安装 FFmpeg 或设置 FFPROBE_BINARY")
    return found


def _download_if_url(source: str) -> Path:
    if not source.lower().startswith(("http://", "https://")):
        p = Path(source).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"源文件不存在：{p}")
        return p.resolve()
    cache_dir = Path.home() / ".minimax-design" / "cache" / "downloads"
    cache_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(urllib.parse.urlparse(source).path).suffix or ".bin"
    key = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]
    dst = cache_dir / f"{key}{suffix}"
    if dst.is_file() and dst.stat().st_size > 0:
        return dst
    tmp = dst.with_suffix(dst.suffix + ".part")
    with urllib.request.urlopen(source, timeout=120) as resp, open(tmp, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    tmp.replace(dst)
    return dst


def probe_media(path: Path) -> dict:
    """读取媒体信息：时长、音频流参数、是否带视频流。"""
    ffprobe = _ffprobe()
    proc = _run([
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path,
    ])
    data = json.loads(proc.stdout.decode("utf-8", "replace"))
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if audio is None:
        raise RuntimeError(f"源文件不包含音频流：{path}")

    def _f(v, default=0.0):
        try:
            return float(v)
        except Exception:
            return default

    duration = _f(fmt.get("duration")) or _f(audio.get("duration"))
    info = {
        "source": str(path),
        "container_duration_s": round(duration, 6),
        "has_video": video is not None,
        "video_codec": video.get("codec_name") if video else None,
        "video_width": int(video["width"]) if video and video.get("width") else None,
        "video_height": int(video["height"]) if video and video.get("height") else None,
        "audio_codec": audio.get("codec_name"),
        "sample_rate": int(audio.get("sample_rate") or 48000),
        "channels": int(audio.get("channels") or 2),
        "audio_duration_s": round(_f(audio.get("duration")) or duration, 6),
        "audio_bit_rate": int(audio.get("bit_rate") or 0) or None,
        "format_bit_rate": int(fmt.get("bit_rate") or 0) or None,
        "size_bytes": int(fmt.get("size") or path.stat().st_size),
    }
    return info


def decode_to_f32_raw(src: Path, dst_raw: Path, sample_rate: int, channels: int) -> None:
    """用 FFmpeg 把源音频解码成 f32le 原始 PCM（与源同采样率、原声道数）。"""
    _run([
        _ffmpeg(), "-y", "-v", "error", "-i", src,
        "-vn", "-map", "0:a:0",
        "-f", "f32le", "-acodec", "pcm_f32le",
        "-ar", str(sample_rate), "-ac", str(channels),
        dst_raw,
    ])


# --------------------------------------------------------------------------- #
# DSP：空间混响 + 延迟回声
# --------------------------------------------------------------------------- #
def _one_pole_block(x: np.ndarray, alpha: float) -> np.ndarray:
    """一阶低通 y[n] = (1-a)y[n-1] + a x[n]（块内首样本按零初始状态）。"""
    if _scipy_lfilter is not None:
        return _scipy_lfilter([alpha], [1.0, -(1.0 - alpha)], x)
    out = np.empty_like(x)
    prev = 0.0
    a = float(alpha)
    for i in range(x.shape[0]):
        prev = prev + a * (x[i] - prev)
        out[i] = prev
    return out


def build_reverb_ir(sample_rate: int, rt60: float, channels: int, *, seed: int = 20270102,
                    predelay_s: float = 0.022, max_seconds: float | None = None) -> np.ndarray:
    """合成一个立体声去相关混响脉冲响应（指数衰减噪声 + 早期反射 + 随时间变暗）。

    能量归一化到每个声道 sum(h^2) == 1，因此对稳态素材卷积后湿声 RMS ≈ 输入 RMS。
    """
    rt60 = float(max(0.1, rt60))
    length_s = min(max(rt60 * 1.05, 0.25), max_seconds if max_seconds else 30.0)
    n_ir = max(8, int(round(length_s * sample_rate)))
    rng = np.random.default_rng(seed)
    t = np.arange(n_ir, dtype=np.float64) / sample_rate
    decay = np.exp(-math.log(1000.0) * t / rt60)  # -60 dB @ rt60

    noise = rng.standard_normal((n_ir, channels))
    # 随时间变暗：前段亮（截止 ~7 kHz），后段暗（截止 ~1.2 kHz），分块一阶低通
    ir = np.zeros_like(noise)
    block = max(64, int(round(0.03 * sample_rate)))
    blocks = max(1, int(math.ceil(n_ir / block)))
    for b in range(blocks):
        s, e = b * block, min(n_ir, (b + 1) * block)
        if s >= e:
            break
        frac = b / max(1, blocks - 1)          # 0 → 1
        alpha = 0.62 * (1.0 - frac) + 0.10 * frac   # 0.62（亮）→ 0.10（暗）
        for c in range(channels):
            ir[s:e, c] = _one_pole_block(noise[s:e, c], alpha)

    ir *= decay[:, None]

    # 少量离散早期反射（20~70 ms），让开头有空间感而不是纯噪声云
    early_times = [0.011, 0.019, 0.027, 0.041, 0.053, 0.067]
    early_gains = [0.55, 0.42, 0.34, 0.26, 0.20, 0.15]
    for k, (et, eg) in enumerate(zip(early_times, early_gains)):
        idx = int(round(et * sample_rate))
        if idx < n_ir:
            ch = k % channels
            ir[idx, ch] += eg * rng.choice([-1.0, 1.0]) * (1.0 - 0.5 * idx / n_ir) * 6.0

    # 预延迟
    pre = max(0, int(round(predelay_s * sample_rate)))
    if pre:
        ir = np.vstack([np.zeros((pre, channels)), ir])[:n_ir]

    # 起音 6 ms 柔化，避免脉冲开头硬边
    att = max(1, int(round(0.006 * sample_rate)))
    ir[:att] *= np.linspace(0.0, 1.0, att, dtype=np.float64)[:, None]

    energy = np.sqrt(np.sum(ir * ir, axis=0))
    energy[energy <= 1e-12] = 1.0
    return (ir / energy[None, :]).astype(np.float64)


def fft_convolve(x: np.ndarray, h: np.ndarray) -> np.ndarray:
    """逐声道 FFT 卷积，返回 full 长度（len(x)+len(h)-1, channels）。"""
    n_x, ch = x.shape
    n_h = h.shape[0]
    n_out = n_x + n_h - 1
    n_fft = 1 << int(math.ceil(math.log2(max(2, n_out))))
    out = np.empty((n_out, ch), dtype=np.float64)
    for c in range(ch):
        hc = h[:, c] if h.shape[1] > c else h[:, 0]
        spec = np.fft.rfft(x[:, c].astype(np.float64), n_fft) * np.fft.rfft(hc, n_fft)
        out[:, c] = np.fft.irfft(spec, n_fft)[:n_out]
    return out


def apply_echo(x: np.ndarray, sample_rate: int, *, mix: float, feedback: float,
               delay_ms: float, max_output_samples: int, stereo_spread_ms: float = 9.0) -> np.ndarray:
    """反馈延迟回声：out[n] = Σ_{k>=1} mix * feedback^(k-1) * x[n - k*D]。

    右声道相对左声道额外延迟 stereo_spread_ms，形成轻微左右穿梭的宽度。
    """
    n_x, ch = x.shape
    out_len = max_output_samples
    out = np.zeros((out_len, ch), dtype=np.float64)
    if mix <= 1e-6:
        return out
    d_base = max(1, int(round(delay_ms / 1000.0 * sample_rate)))
    spread = int(round(stereo_spread_ms / 1000.0 * sample_rate))
    max_k = int(math.ceil(out_len / max(1, d_base))) + 1
    for k in range(1, max_k + 1):
        amp = mix * (feedback ** (k - 1))
        if amp < 1e-4:
            break
        for c in range(ch):
            # 立体声：交替给左右声道加一点时间偏移（奇拍偏左，偶拍偏右）
            offset = k * d_base + (spread if (c % 2 == (k % 2)) else 0)
            if offset >= out_len:
                continue
            take = min(n_x, out_len - offset)
            if take > 0:
                out[offset:offset + take, c] += amp * x[:take, c]
    return out


# --------------------------------------------------------------------------- #
# 淡出曲线
# --------------------------------------------------------------------------- #
def fade_curve(n: int, kind: str = "cosine") -> np.ndarray:
    """返回长度 n、从 1 单调降到 0 的增益曲线（首样本=1，末样本=0）。"""
    if n <= 0:
        return np.zeros(0, dtype=np.float64)
    if n == 1:
        return np.zeros(1, dtype=np.float64)
    u = np.linspace(0.0, 1.0, n, dtype=np.float64)
    if kind == "linear":
        g = 1.0 - u
    elif kind == "expo":
        g = (1.0 - u) ** 2.0
    else:  # cosine（等功率/升余弦 S 曲线）
        g = 0.5 * (1.0 + np.cos(np.pi * u))
    g[0] = 1.0
    g[-1] = 0.0
    return g


def equal_power_fade_in(n: int) -> np.ndarray:
    if n <= 0:
        return np.zeros(0, dtype=np.float64)
    if n == 1:
        return np.ones(1, dtype=np.float64)
    u = np.linspace(0.0, 1.0, n, dtype=np.float64)
    g = np.sin(0.5 * np.pi * u)
    g[0] = 0.0
    g[-1] = 1.0
    return g


def equal_power_fade_out(n: int) -> np.ndarray:
    if n <= 0:
        return np.zeros(0, dtype=np.float64)
    if n == 1:
        return np.zeros(1, dtype=np.float64)
    u = np.linspace(0.0, 1.0, n, dtype=np.float64)
    g = np.cos(0.5 * np.pi * u)
    g[0] = 1.0
    g[-1] = 0.0
    return g


def _rms_db(x: np.ndarray) -> float:
    if x.size == 0:
        return -120.0
    r = float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))
    if r <= 1e-9:
        return -120.0
    return round(20.0 * math.log10(r), 2)


# --------------------------------------------------------------------------- #
# 主处理
# --------------------------------------------------------------------------- #
def resolve_timeline(total_samples: int, sample_rate: int, tail: float | None,
                     fade_start: float | None) -> tuple[int, int]:
    """返回 (cut_sample, tail_samples)。cut = 淡出起点（干声结束点）。"""
    if fade_start is not None:
        cut = int(round(float(fade_start) * sample_rate))
    elif tail is not None:
        cut = total_samples - int(round(float(tail) * sample_rate))
    else:
        cut = total_samples - int(round(4.0 * sample_rate))
    cut = max(1, min(total_samples - 1, cut))
    return cut, total_samples - cut


def plan_job(info: dict, *, mode: str, tail: float | None, fade_start: float | None,
             fade: float, curve: str, space: float, strength: float, echo: float,
             echo_delay_ms: float, echo_feedback: float | None, pre: float) -> dict:
    sr = info["sample_rate"]
    dur = info["audio_duration_s"]
    total = int(round(dur * sr))
    if fade_start is not None:
        if not (0.05 <= float(fade_start) <= dur - 0.25):
            raise ValueError(
                f"--fade-start={fade_start}s 超出范围：需在 0.05 ~ {max(0.05, dur - 0.25):.2f}s 之间（音频总长 {dur:.2f}s）")
        tail = dur - float(fade_start)
    else:
        if tail is None:
            tail = min(4.0, max(0.25, dur * 0.9))      # 未指定时：默认尾长 4s，短素材自动收窄
        if float(tail) < 0.25:
            raise ValueError(f"--tail 至少 0.25 秒（当前 {tail}s）")
        if float(tail) > dur - 0.1:
            raise ValueError(
                f"--tail={tail}s 超过音频时长 {dur:.2f}s；请把 --tail 改小（建议 2~6s，且小于总时长）")
    cut, tail_n = resolve_timeline(total, sr, tail, fade_start)
    tail_s = tail_n / sr
    fade_s = min(float(fade), tail_s) if mode == "echo_tail" else tail_s
    fade_n = int(round(fade_s * sr))
    start_wet = cut - fade_n if mode == "echo_tail" else cut
    start_wet = max(0, start_wet)
    pre_n = min(start_wet, int(round(max(0.0, pre) * sr)))
    rt60 = 0.8 + 4.2 * max(0.0, min(100.0, space)) / 100.0
    strength_gain = 0.30 + 0.70 * max(0.0, min(100.0, strength)) / 100.0
    echo_mix = max(0.0, min(100.0, echo)) / 100.0
    fb = echo_feedback if echo_feedback is not None else 0.35 + 0.30 * echo_mix
    return {
        "mode": mode,
        "sample_rate": sr,
        "channels": info["channels"],
        "audio_duration_s": round(dur, 6),
        "total_samples": total,
        "cut_sample": cut,
        "fade_start_s": round(cut / sr, 6),
        "tail_s": round(tail_s, 6),
        "tail_samples": tail_n,
        "fade_s": round(fade_s, 6),
        "prefix_untouched_until_s": round(start_wet / sr, 6),
        "prefix_untouched_until_sample": start_wet,
        "pre_roll_s": round(pre_n / sr, 6),
        "curve": curve,
        "reverb_rt60_s": round(rt60, 4),
        "reverb_wet_gain": round(strength_gain, 4),
        "echo_mix": round(echo_mix, 4),
        "echo_feedback": round(fb, 4),
        "echo_delay_ms": float(echo_delay_ms),
        "space": float(space),
        "strength": float(strength),
        "echo": float(echo),
        "has_video": info["has_video"],
    }


def _slice_padded(arr: np.ndarray, start: int, length: int, channels: int) -> np.ndarray:
    out = np.zeros((length, channels), dtype=np.float64)
    if start >= arr.shape[0] or length <= 0:
        return out
    take = min(length, arr.shape[0] - start)
    if take > 0:
        out[:take] = arr[start:start + take]
    return out


def process_tail(audio: np.ndarray, plan: dict) -> np.ndarray:
    """对 [start_wet, N) 区间计算处理后的浮点音频（shape: (N - start_wet, ch)）。"""
    sr = plan["sample_rate"]
    total = audio.shape[0]
    ch = audio.shape[1]
    cut = plan["cut_sample"]
    start_wet = plan["prefix_untouched_until_sample"]
    pre_n = int(round(plan["pre_roll_s"] * sr))
    fade_n = cut - start_wet
    need = total - start_wet  # 输出区间总样本

    if plan["mode"] == "smooth_fade":
        region = audio[start_wet:total].astype(np.float64, copy=True)
        env = fade_curve(region.shape[0], plan["curve"])[:, None]
        region *= env
        return region.astype(np.float32)

    # ---- echo_tail 模式 ---------------------------------------------------- #
    ex_start = start_wet - pre_n
    ex = audio[ex_start:total].astype(np.float64, copy=False)       # 激励 = 预卷 + 淡出交接窗 + 尾段

    # 1) 空间混响（RT60 由 --space 决定，湿声增益由 --strength 决定）
    ir = build_reverb_ir(sr, plan["reverb_rt60_s"], ch, seed=20270102,
                         predelay_s=0.022, max_seconds=need / sr + 0.2)
    rev_full = fft_convolve(ex, ir)                                  # full conv
    rev = _slice_padded(rev_full, pre_n, need, ch)                   # 对齐到 start_wet
    rev *= plan["reverb_wet_gain"]

    # 2) 延迟回声（--echo 强度）
    echo_out = apply_echo(ex, sr, mix=plan["echo_mix"], feedback=plan["echo_feedback"],
                          delay_ms=plan["echo_delay_ms"], max_output_samples=pre_n + need)
    echo_sig = _slice_padded(echo_out, pre_n, need, ch)

    # 3) 尾段干声（保留素材本身的旋律尾部，在混响里一起衰减）
    dry_tail = np.zeros((need, ch), dtype=np.float64)
    dry_tail[fade_n:] = audio[cut:total].astype(np.float64, copy=False)
    dry_gain = 1.0 - 0.35 * (plan["strength"] / 100.0)
    wet_mix = dry_gain * dry_tail + rev + echo_sig

    # 4) 尾段整体淡出包络（从 cut 起按曲线衰减到精确 0）
    tail_len = total - cut
    env = np.zeros(need, dtype=np.float64)
    env[fade_n:] = fade_curve(tail_len, plan["curve"])
    # 交接窗 [start_wet, cut)：干声等功率淡出，湿声等功率淡入
    if fade_n > 0:
        env[:fade_n] = equal_power_fade_in(fade_n)
    wet_mix *= env[:, None]

    # 5) 交接窗干声：原干声等功率淡出（与 env 的干声部分配合）
    dry_main = np.zeros((need, ch), dtype=np.float64)
    dry_main[:fade_n] = audio[start_wet:cut].astype(np.float64, copy=False) * equal_power_fade_out(fade_n)[:, None]
    region = dry_main + wet_mix

    # 6) 响度锚定：让尾段起始 0.5s 的 RMS 与原始尾部前 0.5s 的 RMS 保持同一水平（避免突兀变响/变轻）
    anchor_n = min(tail_len, int(round(0.5 * sr)))
    src_anchor = audio[cut:cut + anchor_n].astype(np.float64, copy=False)
    src_rms = float(np.sqrt(np.mean(np.square(src_anchor)))) if src_anchor.size else 0.0
    out_anchor = region[fade_n:fade_n + anchor_n]
    out_rms = float(np.sqrt(np.mean(np.square(out_anchor)))) if out_anchor.size else 0.0
    if src_rms > 1e-5 and out_rms > 1e-6:
        gain = src_rms / out_rms
        gain = max(0.25, min(4.0, gain))       # 限幅防止把已经静音的尾部放大成噪声
        region *= gain
        plan["loudness_anchor_gain"] = round(gain, 4)

    # 7) 峰值保护：仅在超过 -0.3 dBFS 时做软限幅（只作用于处理区间，动不到前缀）
    peak = float(np.max(np.abs(region))) if region.size else 0.0
    if peak > 0.985:
        limit = 0.985
        region = np.tanh(region / limit) * limit
        plan["soft_limiter_applied"] = True
    else:
        plan["soft_limiter_applied"] = False

    # 8) 末端 20 ms 余弦收口，保证最后一个样本严格为 0（不爆音、不残留）
    n_z = min(need, max(2, int(round(0.02 * sr))))
    region[-n_z:] *= np.cos(0.5 * np.pi * np.linspace(0.0, 1.0, n_z))[:, None]
    return region.astype(np.float32)


def _choose_audio_codec(out_ext: str, wav_codec: str) -> tuple[str, list[str]]:
    ext = out_ext.lower()
    if ext == ".wav":
        codec = wav_codec if wav_codec in {"pcm_s16le", "pcm_s24le", "pcm_f32le"} else "pcm_s24le"
        return codec, ["-c:a", codec]
    if ext == ".flac":
        return "flac", ["-c:a", "flac", "-sample_fmt", "s32"]
    if ext in {".m4a", ".aac", ".mp4", ".mov", ".mkv"}:
        return "aac", ["-c:a", "aac", "-b:a", "256k"]
    if ext == ".mp3":
        return "libmp3lame", ["-c:a", "libmp3lame", "-b:a", "320k"]
    if ext in {".ogg", ".opus"}:
        return "libopus", ["-c:a", "libopus", "-b:a", "192k"]
    return "flac", ["-c:a", "flac"]


def encode_output(src: Path, raw_path: Path, sample_rate: int, channels: int,
                  out_path: Path, info: dict, *, wav_codec: str) -> dict:
    ffmpeg = _ffmpeg()
    out_ext = out_path.suffix.lower()
    want_video = out_ext in VIDEO_EXTS
    if want_video and not info["has_video"]:
        raise RuntimeError(f"输出 {out_ext} 需要视频流，但源文件 {src.name} 只有音频；请改输出 .wav/.flac/.m4a/.mp3")
    raw_in = ["-f", "f32le", "-ar", str(sample_rate), "-ac", str(channels), "-i", raw_path]

    if want_video:
        tmp_wav = out_path.with_name(out_path.stem + ".__mfa_tmp__.wav")
        try:
            _run([ffmpeg, "-y", "-v", "error", *raw_in, "-c:a", "pcm_s24le", tmp_wav])
            cmd = [ffmpeg, "-y", "-v", "error", "-i", src, "-i", tmp_wav,
                   "-map", "0:v:0", "-map", "1:a:0",
                   "-c:v", "copy", "-c:a", "aac", "-b:a", "256k"]
            if out_ext in {".mp4", ".mov", ".m4v"}:
                cmd += ["-movflags", "+faststart"]
            cmd += [out_path]
            _run(cmd)
        finally:
            if tmp_wav.exists():
                tmp_wav.unlink(missing_ok=True)
        return {"video_reencoded": False, "audio_codec": "aac", "audio_bitrate": "256k"}

    codec, codec_args = _choose_audio_codec(out_ext, wav_codec)
    _run([ffmpeg, "-y", "-v", "error", *raw_in, *codec_args, out_path])
    return {"video_reencoded": None, "audio_codec": codec}


def verify_output(src: Path, out_path: Path, raw_src: Path, raw_out: Path,
                  sample_rate: int, channels: int, plan: dict) -> dict:
    """回读输出：核对前缀保真度、尾段衰减包络与削波。"""
    decode_to_f32_raw(out_path, raw_out, sample_rate, channels)
    src_mm = np.memmap(raw_src, dtype="<f4", mode="r").reshape(-1, channels)
    out_mm = np.memmap(raw_out, dtype="<f4", mode="r").reshape(-1, channels)
    n_src, n_out = src_mm.shape[0], out_mm.shape[0]
    start_wet = int(plan["prefix_untouched_until_sample"])
    chk = min(start_wet, n_src, n_out)

    max_diff = 0.0
    sq_src = 0.0
    sq_diff = 0.0
    step = 1_000_000
    for s in range(0, chk, step):
        e = min(chk, s + step)
        a = np.asarray(src_mm[s:e], dtype=np.float64)
        b = np.asarray(out_mm[s:e], dtype=np.float64)
        d = np.abs(a - b)
        max_diff = max(max_diff, float(d.max()) if d.size else 0.0)
        sq_src += float(np.sum(a * a))
        sq_diff += float(np.sum(d * d))
    if sq_diff <= 0:
        snr_db = None
    elif sq_src <= 0:
        snr_db = 0.0
    else:
        snr_db = round(10.0 * math.log10(sq_src / sq_diff), 2)

    # 尾段包络：从 cut 到结尾 8 等分窗口的 RMS（dBFS）
    cut = int(plan["cut_sample"])
    n_end = min(n_out, n_src)
    tail_env = []
    tail_len = max(1, n_end - cut)
    for i in range(8):
        s = cut + int(round(tail_len * i / 8))
        e = cut + int(round(tail_len * (i + 1) / 8))
        if e <= s:
            tail_env.append(-120.0)
        else:
            seg = np.asarray(out_mm[s:e], dtype=np.float64)
            tail_env.append(_rms_db(seg))

    last_q = max(1, int(round(0.25 * sample_rate)))
    seg_last = np.asarray(out_mm[max(0, n_out - last_q):n_out], dtype=np.float64)
    end_rms_db = _rms_db(seg_last)
    peak = float(np.max(np.abs(out_mm[:n_out]))) if n_out else 0.0
    clipped = int(np.sum(np.abs(np.asarray(out_mm[:n_out], dtype=np.float32)) >= 0.9999))
    return {
        "output_audio_samples": int(n_out),
        "source_audio_samples": int(n_src),
        "duration_delta_ms": round((n_out - n_src) / sample_rate * 1000.0, 3),
        "prefix_untouched_until_s": plan["prefix_untouched_until_s"],
        "prefix_max_abs_diff": max_diff,
        "prefix_bit_exact": bool(max_diff == 0.0),
        "prefix_snr_db": snr_db,
        "tail_rms_db_8bins": tail_env,
        "end_025s_rms_db": end_rms_db,
        "tail_ends_in_silence": bool(end_rms_db <= -50.0),
        "peak_dbfs": round(20.0 * math.log10(peak), 2) if peak > 1e-9 else -120.0,
        "clipped_samples": clipped,
    }


def apply_job(source: str, output: str, *, mode: str = "echo_tail", tail: float | None = None,
              fade_start: float | None = None, fade: float = 0.5, curve: str = "cosine",
              space: float = 100.0, strength: float = 100.0, echo: float = 50.0,
              echo_delay_ms: float = 280.0, echo_feedback: float | None = None,
              pre: float = 1.5, wav_codec: str = "pcm_s24le", dry_run: bool = False,
              verify: bool = True) -> dict:
    src = _download_if_url(source)
    info = probe_media(src)
    plan = plan_job(info, mode=mode, tail=tail, fade_start=fade_start, fade=fade, curve=curve,
                    space=space, strength=strength, echo=echo, echo_delay_ms=echo_delay_ms,
                    echo_feedback=echo_feedback, pre=pre)
    out_path = Path(output).expanduser().resolve()
    if out_path == src:
        raise RuntimeError("输出路径不能与源文件相同（源文件只读，绝不覆盖）")
    if out_path.suffix.lower() not in VIDEO_EXTS | AUDIO_EXTS:
        raise RuntimeError(f"不支持的输出扩展名：{out_path.suffix}（支持 {'/'.join(sorted(VIDEO_EXTS | AUDIO_EXTS))}）")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    result = {"ok": True, "source": str(src), "output": str(out_path), "plan": plan,
              "source_info": info}

    if dry_run:
        result["dry_run"] = True
        return result

    sr, ch = info["sample_rate"], info["channels"]
    with tempfile.TemporaryDirectory(prefix="music_fade_out_") as td:
        td_path = Path(td)
        raw_in = td_path / "in.f32"
        raw_out = td_path / "out.f32"
        decode_to_f32_raw(src, raw_in, sr, ch)
        src_mm = np.memmap(raw_in, dtype="<f4", mode="r").reshape(-1, ch)
        n_total = src_mm.shape[0]
        # 以实际解码样本数为准重新对齐时间线（容器时长与解码样本可能差几毫秒）
        plan = plan_job(info, mode=mode, tail=tail, fade_start=fade_start, fade=fade, curve=curve,
                        space=space, strength=strength, echo=echo, echo_delay_ms=echo_delay_ms,
                        echo_feedback=echo_feedback, pre=pre)
        total = plan["total_samples"]
        if abs(total - n_total) > sr // 20:  # 偏差 > 50ms 时按实际样本重算
            info2 = dict(info, audio_duration_s=n_total / sr)
            plan = plan_job(info2, mode=mode, tail=tail, fade_start=fade_start, fade=fade, curve=curve,
                            space=space, strength=strength, echo=echo, echo_delay_ms=echo_delay_ms,
                            echo_feedback=echo_feedback, pre=pre)
        start_wet = int(plan["prefix_untouched_until_sample"])
        region = process_tail(src_mm, plan)

        # 原子写出：先写临时 raw，再编码到临时输出，最后 rename
        prefix_bytes = start_wet * ch * 4
        with open(raw_out, "wb") as fh:
            with open(raw_in, "rb") as src_fh:
                remaining = prefix_bytes
                while remaining > 0:
                    chunk = src_fh.read(min(8 * 1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            fh.write(np.ascontiguousarray(region).astype("<f4").tobytes())

        tmp_out = out_path.with_name(out_path.stem + ".__mfa_tmp__" + out_path.suffix)
        try:
            enc_info = encode_output(src, raw_out, sr, ch, tmp_out, info, wav_codec=wav_codec)
            os.replace(tmp_out, out_path)
        finally:
            tmp_out.unlink(missing_ok=True)

        result["plan"] = plan
        result["encode"] = enc_info
        if verify:
            raw_verify = td_path / "verify.f32"
            try:
                result["verify"] = verify_output(src, out_path, raw_in, raw_verify, sr, ch, plan)
            except Exception as exc:  # 校验失败不抹掉已成功产出的成品，但如实报告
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


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--mode", choices=["echo_tail", "smooth_fade"], default="echo_tail",
                   help="echo_tail=干声淡出+混响+延迟回声余音拖尾（默认）；smooth_fade=纯淡出曲线")
    p.add_argument("--tail", type=float, default=None,
                   help="结尾淡出/余音拖尾总长度（秒），默认 4.0（短素材自动按 90%% 时长收窄）；未传 --fade-start 时生效")
    p.add_argument("--fade-start", type=float, default=None,
                   help="直接指定淡出起点（秒，从片头计），优先于 --tail")
    p.add_argument("--fade", type=float, default=0.5,
                   help="echo_tail 模式下干声淡出交接窗时长（秒，等功率交叉淡化），默认 0.5")
    p.add_argument("--curve", choices=["cosine", "expo", "linear"], default="cosine",
                   help="尾段衰减曲线，默认 cosine（升余弦 S 曲线/等功率）")
    p.add_argument("--space", type=float, default=100.0,
                   help="空间混响大小 0~100，映射 RT60（0→0.8s，100→5.0s），默认 100")
    p.add_argument("--strength", type=float, default=100.0,
                   help="混响强度 0~100，映射湿声增益 0.30~1.00，默认 100")
    p.add_argument("--echo", type=float, default=50.0,
                   help="延迟回声强度 0~100，默认 50")
    p.add_argument("--echo-delay-ms", type=float, default=280.0, help="延迟回声单拍间隔（毫秒），默认 280")
    p.add_argument("--echo-feedback", type=float, default=None,
                   help="回声反馈系数 0~0.9；默认随 --echo 自动取 0.35+0.30*echo/100")
    p.add_argument("--pre", type=float, default=1.5,
                   help="混响激励的预卷长度（秒），默认 1.5（让混响在切点前就建立起来）")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="music_fade_out", description="本地音乐/BGM 结尾淡出与余音拖尾")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe", help="探测源文件音频参数")
    p_probe.add_argument("source")

    p_plan = sub.add_parser("plan", help="只输出处理计划，不写文件")
    p_plan.add_argument("source")
    _add_common(p_plan)

    p_apply = sub.add_parser("apply", help="执行淡出并输出成品")
    p_apply.add_argument("source")
    p_apply.add_argument("output")
    _add_common(p_apply)
    p_apply.add_argument("--wav-codec", choices=["pcm_s16le", "pcm_s24le", "pcm_f32le"], default="pcm_s24le",
                         help=".wav 输出位深编码，默认 pcm_s24le（pcm_f32le 可做到前缀逐字节相等）")
    p_apply.add_argument("--no-verify", action="store_true", help="跳过回读校验")
    p_apply.add_argument("--dry-run", action="store_true", help="等同 plan")

    p_runtime = sub.add_parser("runtime", help="输出 ffmpeg/ffprobe/numpy 运行环境信息")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "runtime":
            out = {"numpy": np.__version__}
            if ffmpeg_info is not None:
                out["ffmpeg"] = ffmpeg_info()
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "probe":
            src = _download_if_url(args.source)
            print(json.dumps(probe_media(src), ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "plan":
            src = _download_if_url(args.source)
            info = probe_media(src)
            plan = plan_job(info, mode=args.mode, tail=args.tail, fade_start=args.fade_start,
                            fade=args.fade, curve=args.curve, space=args.space, strength=args.strength,
                            echo=args.echo, echo_delay_ms=args.echo_delay_ms,
                            echo_feedback=args.echo_feedback, pre=args.pre)
            print(json.dumps({"source_info": info, "plan": plan}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "apply":
            res = apply_job(args.source, args.output, mode=args.mode, tail=args.tail,
                            fade_start=args.fade_start, fade=args.fade, curve=args.curve,
                            space=args.space, strength=args.strength, echo=args.echo,
                            echo_delay_ms=args.echo_delay_ms, echo_feedback=args.echo_feedback,
                            pre=args.pre, wav_codec=args.wav_codec, dry_run=args.dry_run,
                            verify=not args.no_verify)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
