#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两首音乐衔接转场（audio-transition · join）。

场景：把曲目 A 换成曲目 B，不要硬切/尴尬停顿，而是做一段有重拍过渡的换歌衔接。

流程（本地 FFmpeg + NumPy 完成）：
    1. A 段原样播放到 cut 点，最后 xf 秒等功率淡出；B 段从 b_start 起在 cut-xf 处等功率淡入接入
       （A/B 同时交接 xf 秒，默认 0.5s），B 段继续播放到结束或 --duration。
    2. 叠一组转场音效（可用内置合成，也可用 --slowdown-file / --hit-file 传自己的素材）：
       - slow down：下行扫频 + 噪声渐强，重音在结束处（作为下坠/抽走感）；
       - hit：低频下潜冲击 + 金属泛音尾（作为落点重击）。
       两个音效按「重音对齐」摆放：各自的能量峰值时刻重合到同一个 hit_at（默认 = A 段结束点）。
    3. 结尾对 B 做 end_fade 淡出 + 末端 20ms 收口到严格 0。
    4. 首个被改动样本之前逐字节保留 A 原声；视频输入不作为输出（输出为纯音频，可再交给
       edit-from-source 合片，或直接给视频配乐用）。

CLI 统一入口见 scripts/audio_transition.py 的 join 子命令。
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
    _download_if_url,
    _rms_db,
    decode_to_f32_raw,
    encode_output,
    equal_power_fade_in,
    equal_power_fade_out,
    fade_curve,
    probe_media,
)


# --------------------------------------------------------------------------- #
# 内置转场音效合成
# --------------------------------------------------------------------------- #
def synth_slowdown(length_s: float, sample_rate: int, channels: int = 2, seed: int = 701) -> np.ndarray:
    """下行扫频 + 渐强噪声的 slow down 音效（重音/能量峰在结尾处）。"""
    n = max(4, int(round(length_s * sample_rate)))
    t = np.arange(n, dtype=np.float64) / sample_rate
    u = np.linspace(0.0, 1.0, n, dtype=np.float64)
    rng = np.random.default_rng(seed)
    out = np.zeros((n, channels), dtype=np.float64)
    # 渐强包络：前段弱→结尾最强，最后 10ms 收口成「重音砸下」
    env = np.power(u, 1.8)
    tail = max(1, int(round(0.012 * sample_rate)))
    env[-tail:] *= np.linspace(1.0, 0.0, tail)

    # 音高一路往下滑（像被拉慢的磁带），左中右轻微失谐
    f_start, f_end = 330.0, 96.0
    for c in range(channels):
        detune = 1.0 + 0.004 * (c - (channels - 1) / 2.0)
        freq = (f_end + (f_start - f_end) * np.power(1.0 - u, 1.35)) * detune
        # 慢速颤音，后半段更明显
        vib = 1.0 + 0.007 * np.sin(2 * np.pi * 5.5 * t) * u
        phase = 2 * np.pi * np.cumsum(freq * vib) / sample_rate
        tone = 0.50 * np.sin(phase) + 0.22 * np.sin(2 * phase + 0.4) + 0.10 * np.sin(3 * phase + 1.1)
        # 噪声带：用一阶低通随时间变暗（alpha 从亮到暗），加渐强
        noise = rng.standard_normal(n)
        alpha = 0.55 * (1.0 - u) + 0.06 * u
        # 分块一阶低通（纯 numpy 向量化近似：用累积滤波）
        lp = np.empty(n, dtype=np.float64)
        prev = 0.0
        a_s = alpha.astype(np.float64)
        x_s = noise
        for i in range(n):
            prev = prev + a_s[i] * (x_s[i] - prev)
            lp[i] = prev
        airy = lp * (0.22 + 0.55 * u)
        out[:, c] = (tone * 0.55 + airy) * env * 0.52

    # 结尾补一个短促的低频「抽干」重音，保证能量峰落在最后
    accent = np.exp(-np.linspace(0, 1, tail * 4)) * np.sin(2 * np.pi * 62 * t[-tail * 4:])
    out[-tail * 4:] += 0.30 * accent[:, None]
    peak = float(np.max(np.abs(out)))
    if peak > 1e-9:
        out *= 0.92 / peak
    return out.astype(np.float32)


def synth_hit(length_s: float, sample_rate: int, channels: int = 2, seed: int = 702) -> np.ndarray:
    """低频下潜冲击 + 瞬态噪声 + 金属泛音尾的 hit 音效（能量峰在起始冲击处）。"""
    n = max(8, int(round(length_s * sample_rate)))
    t = np.arange(n, dtype=np.float64) / sample_rate
    rng = np.random.default_rng(seed)
    out = np.zeros((n, channels), dtype=np.float64)

    # 1) 低频 sub 下潜：频率 120→40Hz，指数衰减
    f_sub = 40.0 + 85.0 * np.exp(-t * 22.0)
    ph_sub = 2 * np.pi * np.cumsum(f_sub) / sample_rate
    sub = np.sin(ph_sub) * np.exp(-t * 4.2) * 0.95

    # 2) 冲击噪声：高通感同瞬态 + 中频闷响
    white = rng.standard_normal(n)
    # 高通（一阶差分）+ 低通（短滑动平均）近似带通
    hp = np.diff(white, prepend=white[:1])
    lp_k = max(1, int(round(0.003 * sample_rate)))
    mid = np.convolve(white, np.ones(lp_k) / lp_k, mode="same")
    punch = mid * np.exp(-t * 40.0) * 0.55 + hp * np.exp(-t * 140.0) * 0.18

    # 3) 金属泛音尾：非谐波分音，左右不同失谐
    metal_freqs = [523.25, 811.0, 1207.0, 1831.0, 2707.0, 3920.0]
    metal = np.zeros((n, channels), dtype=np.float64)
    for i, f0 in enumerate(metal_freqs):
        amp = 0.16 / (1.0 + i * 0.55)
        tau = 0.42 / (1.0 + i * 0.30)
        for c in range(channels):
            f = f0 * (1.0 + 0.003 * (c - (channels - 1) / 2.0)) * rng.uniform(0.995, 1.005)
            metal[:, c] += amp * np.exp(-t / tau) * np.sin(2 * np.pi * f * t + rng.uniform(0, 6.28))

    for c in range(channels):
        out[:, c] = sub + punch * (0.85 + 0.15 * c) + metal[:, c]

    # 起音 2ms 防咔嗒
    att = max(1, int(round(0.002 * sample_rate)))
    out[:att] *= np.linspace(0.0, 1.0, att)[:, None]
    peak = float(np.max(np.abs(out)))
    if peak > 1e-9:
        out *= 0.95 / peak
    return out.astype(np.float32)


def _accent_index(x: np.ndarray, sample_rate: int, window_s: float = 0.05) -> int:
    """能量峰值时刻（50ms 滑动 RMS 最大处的中心），作为音效的「重音」位置。"""
    mono = x.mean(axis=1).astype(np.float64) if x.ndim > 1 else x.astype(np.float64)
    n = mono.shape[0]
    win = max(1, int(round(window_s * sample_rate)))
    # 滑动能量（cumsum 实现）
    c = np.cumsum(np.concatenate([[0.0], mono * mono]))
    end = np.arange(win, n + 1)
    if end.size == 0:
        return int(np.argmax(np.abs(mono)))
    energy = (c[end] - c[end - win]) / win
    k = int(np.argmax(energy))
    return int(k + win // 2)


def _load_sfx(file_path: str, sr: int, ch: int, tmp_dir: Path) -> np.ndarray:
    src = _download_if_url(file_path)
    raw = tmp_dir / ("sfx_" + str(abs(hash(str(src))) % 10 ** 8) + ".f32")
    decode_to_f32_raw(src, raw, sr, ch)
    arr = np.fromfile(raw, dtype="<f4").reshape(-1, ch).astype(np.float32)
    try:
        raw.unlink(missing_ok=True)
    except Exception:
        pass
    return arr


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def apply_join(source_a: str, source_b: str, output: str, *, cut_a: float | None = None,
               xf: float = 0.5, b_start: float = 0.0, b_snap_beat: bool = False,
               b_length: float | None = None, duration: float | None = None,
               hit_at: float | None = None, sfx: bool = True,
               slowdown_len: float = 2.0, slowdown_file: str | None = None,
               hit_file: str | None = None, slowdown_gain_db: float = -3.0,
               hit_gain_db: float = 0.0, end_fade: float = 1.5, curve: str = "cosine",
               wav_codec: str = "pcm_s24le", dry_run: bool = False, verify: bool = True) -> dict:
    if Path(output).expanduser().resolve().suffix.lower() not in AUDIO_EXTS:
        raise RuntimeError(
            f"join 输出为纯音频（.wav/.flac/.m4a/.mp3）；当前输出扩展名 {Path(output).suffix} 不支持。"
            "延长后的配乐可在后续合片时再回填到视频。")
    src_a = _download_if_url(source_a)
    src_b = _download_if_url(source_b)
    out_path = Path(output).expanduser().resolve()
    if out_path in (src_a, src_b):
        raise RuntimeError("输出路径不能与任一源文件相同（源文件只读，绝不覆盖）")
    info_a = probe_media(src_a)
    info_b = probe_media(src_b)
    sr, ch = info_a["sample_rate"], info_a["channels"]

    with tempfile.TemporaryDirectory(prefix="audio_join_") as td:
        td_path = Path(td)
        raw_a = td_path / "a.f32"
        raw_b = td_path / "b.f32"
        decode_to_f32_raw(src_a, raw_a, sr, ch)
        decode_to_f32_raw(src_b, raw_b, sr, ch)
        ma = np.memmap(raw_a, dtype="<f4", mode="r").reshape(-1, ch)
        mb = np.memmap(raw_b, dtype="<f4", mode="r").reshape(-1, ch)
        n_a, n_b = ma.shape[0], mb.shape[0]
        dur_a, dur_b = n_a / sr, n_b / sr

        # A 段结束点
        t_a = min(dur_a, float(cut_a)) if cut_a is not None else dur_a
        if t_a < 0.3:
            raise ValueError(f"A 段结束点过短（{t_a:.2f}s），请检查 --cut-a")
        n_cut = int(round(t_a * sr))
        xf_n = min(int(round(max(0.0, xf) * sr)), n_cut // 2)
        if xf_n <= 0:
            raise ValueError("--xf 必须 > 0（A/B 需要等功率交叉淡化）")
        xf_s = xf_n / sr

        # B 段起点（可选吸附到 B 的节拍点）
        b_start_s = max(0.0, float(b_start))
        b_snap_info = None
        if b_snap_beat:
            try:
                from music_extend import analyze_beats
                mono_b = np.asarray(mb, dtype=np.float32).mean(axis=1)
                if dur_b > 90.0:
                    step = int(math.ceil(dur_b / 90.0))
                    beat = analyze_beats(np.asarray(mb[::step], dtype=np.float32).mean(axis=1),
                                         int(round(sr / step)))
                else:
                    beat = analyze_beats(mono_b, sr)
                bt = np.asarray(beat["beat_times_s"], dtype=np.float64)
                if bt.size:
                    b_start_s = float(bt[int(np.argmin(np.abs(bt - b_start_s)))])
                    b_snap_info = {"b_snap_beat": True, "b_bpm_estimated": beat["bpm_estimated"],
                                   "b_beat_interval_median_s": beat["beat_interval_median_s"]}
            except Exception as exc:  # 节拍吸附失败不阻断主流程
                b_snap_info = {"b_snap_beat": False, "b_snap_error": str(exc)}
        i_bstart = int(round(b_start_s * sr))
        if i_bstart >= n_b - int(0.1 * sr):
            raise ValueError(f"--b-start={b_start_s:.2f}s 超过 B 音频时长 {dur_b:.2f}s")

        b_avail = (n_b - i_bstart) / sr
        b_take_s = float(b_length) if b_length is not None else b_avail
        b_take_s = min(b_take_s, b_avail)
        if b_take_s < 0.2:
            raise ValueError("B 段可用时长不足 0.2s，请检查 --b-start / --b-length")

        b_out_start_s = t_a - xf_s
        natural_total = b_out_start_s + b_take_s
        if duration is not None:
            total_s = float(duration)
            if total_s <= t_a:
                raise ValueError(f"--duration={total_s:.2f}s 必须大于 A 段结束点 {t_a:.2f}s")
            if total_s > natural_total + 1e-6:
                raise ValueError(
                    f"--duration={total_s:.2f}s 超过可用素材时长 {natural_total:.2f}s（A {t_a:.2f}s + B {b_take_s:.2f}s - 交叠 {xf_s:.2f}s）；"
                    "请加长 B 段或不用 --duration")
            b_take_s = total_s - b_out_start_s
        else:
            total_s = natural_total
        n_total = int(round(total_s * sr))
        b_take_n = min(int(round(b_take_s * sr)), n_b - i_bstart, n_total - int(round(b_out_start_s * sr)))
        if b_take_n < int(0.2 * sr):
            raise ValueError("B 段可用时长不足 0.2s（可能被 --duration 截没）")

        # 重击落点：默认 = A 段结束点
        hit_t = float(hit_at) if hit_at is not None else t_a
        if not (0.05 <= hit_t <= total_s - 0.05):
            raise ValueError(f"--hit-at={hit_t:.2f}s 超出输出时长范围（0.05 ~ {total_s - 0.05:.2f}s）")

        # 音效准备与重音对齐
        sfx_plan = {"enabled": bool(sfx), "slowdown": None, "hit": None}
        sfx_buf = np.zeros((n_total, ch), dtype=np.float64)
        sfx_events = []
        if sfx:
            if slowdown_file:
                slow = _load_sfx(slowdown_file, sr, ch, td_path).astype(np.float64)
                slow_name = str(slowdown_file)
            else:
                slow = synth_slowdown(float(slowdown_len), sr, ch).astype(np.float64)
                slow_name = "builtin:slowdown"
            if hit_file:
                hit = _load_sfx(hit_file, sr, ch, td_path).astype(np.float64)
                hit_name = str(hit_file)
            else:
                hit = synth_hit(1.6, sr, ch).astype(np.float64)
                hit_name = "builtin:hit"
            slow_acc = _accent_index(slow.astype(np.float32), sr)
            hit_acc = _accent_index(hit.astype(np.float32), sr)
            hit_center = int(round(hit_t * sr))
            # 两个音效的重音都对齐到 hit_center
            for name, sig, acc, gain_db in (("slowdown", slow, slow_acc, slowdown_gain_db),
                                             ("hit", hit, hit_acc, hit_gain_db)):
                start = hit_center - acc
                g = 10.0 ** (gain_db / 20.0)
                sig_dbuf = sig * g
                src_s0 = max(0, -start)
                dst_s0 = max(0, start)
                n_put = min(sig_dbuf.shape[0] - src_s0, n_total - dst_s0)
                if n_put > 0:
                    sfx_buf[dst_s0:dst_s0 + n_put] += sig_dbuf[src_s0:src_s0 + n_put]
                sfx_events.append({
                    "name": name, "source": slow_name if name == "slowdown" else hit_name,
                    "accent_time_in_sfx_s": round(acc / sr, 4),
                    "placed_start_s": round(start / sr, 4),
                    "accent_lands_at_s": round(hit_center / sr, 4),
                    "gain_db": gain_db,
                })
            sfx_plan = {"enabled": True, "hit_at_s": round(hit_center / sr, 4), "events": sfx_events}

        # 首个被改动样本：crossfade 起点 与 音效起点 取更早者
        mod_start = n_cut - xf_n
        if sfx:
            for ev in sfx_plan["events"]:
                mod_start = min(mod_start, int(round(ev["placed_start_s"] * sr)))
        mod_start = max(0, min(mod_start, n_cut - xf_n))

        # 组装处理区间 [mod_start, n_total)
        region_len = n_total - mod_start
        region = np.zeros((region_len, ch), dtype=np.float64)
        # 1) A 段 [mod_start, n_cut)，尾部 xf 等功率淡出
        a_part = np.asarray(ma[mod_start:n_cut], dtype=np.float64).copy()
        if xf_n > 0:
            a_part[-xf_n:] *= equal_power_fade_out(xf_n)[:, None]
        region[:a_part.shape[0]] += a_part
        # 2) B 段：从输出时间 b_out_start 起，头部 xf 等功率淡入
        b_out_s0 = int(round(b_out_start_s * sr))
        b_seg = np.asarray(mb[i_bstart:i_bstart + b_take_n], dtype=np.float64).copy()
        if xf_n > 0:
            f_in_n = min(xf_n, b_seg.shape[0])
            b_seg[:f_in_n] *= equal_power_fade_in(f_in_n)[:, None]
        dst0 = b_out_s0 - mod_start
        region[dst0:dst0 + b_seg.shape[0]] += b_seg
        # 3) 叠音效
        if sfx:
            region += sfx_buf[mod_start:n_total]
        # 4) 结尾淡出 + 20ms 收口
        end_fade_n = min(int(round(max(0.0, end_fade) * sr)), region_len)
        if end_fade_n > 1:
            region[-end_fade_n:] *= fade_curve(end_fade_n, curve)[:, None]
        n_z = min(region_len, max(2, int(round(0.02 * sr))))
        region[-n_z:] *= np.cos(0.5 * np.pi * np.linspace(0.0, 1.0, n_z))[:, None]
        region[-1] = 0.0
        # 5) 峰值保护（只作用于处理区间）
        peak = float(np.max(np.abs(region))) if region.size else 0.0
        limiter = False
        if peak > 0.985:
            region = np.tanh(region / 0.985) * 0.985
            limiter = True

        # 节拍/RMS 观测点（验证衔接处响度平滑）
        bins_db = []
        for rel0, rel1 in ((-0.5, -0.25), (-0.25, 0.0), (0.0, 0.25), (0.25, 0.5)):
            s = int(round((hit_t + rel0) * sr)) - mod_start
            e = int(round((hit_t + rel1) * sr)) - mod_start
            s, e = max(0, s), min(region_len, e)
            bins_db.append(_rms_db(region[s:e]) if e > s else -120.0)

        plan = {
            "mode": "join",
            "sample_rate": sr,
            "channels": ch,
            "source_a_duration_s": round(dur_a, 4),
            "source_b_duration_s": round(dur_b, 4),
            "a_end_s": round(n_cut / sr, 4),
            "crossfade_s": round(xf_s, 4),
            "b_start_in_source_s": round(i_bstart / sr, 4),
            "b_out_start_s": round(b_out_start_s, 4),
            "b_taken_s": round(b_take_n / sr, 4),
            "total_duration_s": round(n_total / sr, 4),
            "hit_at_s": round(hit_t, 4),
            "sfx": sfx_plan,
            "end_fade_s": round(end_fade_n / sr, 4),
            "curve": curve,
            "prefix_untouched_until_s": round(mod_start / sr, 4),
            "prefix_untouched_until_sample": int(mod_start),
            "junction_rms_db_4bins(-0.5~+0.5s)": bins_db,
            "soft_limiter_applied": limiter,
            **(b_snap_info or {}),
        }
        result = {"ok": True, "source_a": str(src_a), "source_b": str(src_b), "output": str(out_path),
                  "plan": plan, "source_a_info": info_a, "source_b_info": info_b}
        if dry_run:
            result["dry_run"] = True
            return result

        raw_out = td_path / "out.f32"
        prefix_bytes = mod_start * ch * 4
        with open(raw_out, "wb") as fh:
            with open(raw_a, "rb") as src_fh:
                remaining = prefix_bytes
                while remaining > 0:
                    chunk = src_fh.read(min(8 * 1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            fh.write(np.ascontiguousarray(region).astype("<f4").tobytes())

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_path.with_name(out_path.stem + ".__ajoin_tmp__" + out_path.suffix)
        try:
            enc_info = encode_output(src_a, raw_out, sr, ch, tmp_out, info_a, wav_codec=wav_codec)
            os.replace(tmp_out, out_path)
        finally:
            tmp_out.unlink(missing_ok=True)
        result["plan"] = plan
        result["encode"] = enc_info
        if verify:
            try:
                raw_ver = td_path / "verify.f32"
                decode_to_f32_raw(out_path, raw_ver, sr, ch)
                result["verify"] = _verify_join(raw_a, raw_ver, sr, ch, plan)
            except Exception as exc:
                result["verify_error"] = str(exc)
        out_info = probe_media(out_path)
        result["output_info"] = {
            "duration_s": out_info["container_duration_s"],
            "audio_codec": out_info["audio_codec"],
            "sample_rate": out_info["sample_rate"],
            "channels": out_info["channels"],
            "size_bytes": out_info["size_bytes"],
        }
        return result


def _verify_join(raw_a: Path, raw_out: Path, sr: int, ch: int, plan: dict) -> dict:
    ma = np.memmap(raw_a, dtype="<f4", mode="r").reshape(-1, ch)
    mo = np.memmap(raw_out, dtype="<f4", mode="r").reshape(-1, ch)
    n_src, n_out = ma.shape[0], mo.shape[0]
    prefix_n = min(int(plan["prefix_untouched_until_sample"]), n_src, n_out)
    max_diff = 0.0
    sq_src = sq_diff = 0.0
    step = 1_000_000
    for s in range(0, prefix_n, step):
        e = min(prefix_n, s + step)
        a = np.asarray(ma[s:e], dtype=np.float64)
        b = np.asarray(mo[s:e], dtype=np.float64)
        d = np.abs(a - b)
        max_diff = max(max_diff, float(d.max()) if d.size else 0.0)
        sq_src += float(np.sum(a * a))
        sq_diff += float(np.sum(d * d))
    snr_db = None if sq_diff <= 0 else (round(10.0 * math.log10(sq_src / sq_diff), 2) if sq_src > 0 else 0.0)
    diffs = np.abs(np.diff(np.asarray(mo, dtype=np.float32), axis=0)).max(axis=1) if n_out > 1 else np.zeros(1)
    p99 = float(np.percentile(diffs, 99)) if diffs.size else 0.0

    def _step_ratio(t_s: float) -> float | None:
        """关注点 ±5ms 内最大相邻采样步进 ÷ 该点 ±0.25s 邻域的步进 99 分位（≈1 表示与周边信号同量级，无硬切爆音）。"""
        s0 = int(round(t_s * sr))
        half = max(2, int(round(0.005 * sr)))
        a, b = max(1, s0 - half), min(n_out, s0 + half)
        if b <= a + 1:
            return None
        ctx = max(half * 2, int(round(0.25 * sr)))
        ca, cb = max(1, s0 - ctx), min(n_out, s0 + ctx)
        local = diffs[ca - 1:cb - 1]
        base = float(np.percentile(local, 99)) if local.size else p99
        return round(float(diffs[a - 1:b - 1].max()) / max(1e-9, base), 3)

    last_q = max(1, int(round(0.25 * sr)))
    seg_last = np.asarray(mo[max(0, n_out - last_q):n_out], dtype=np.float64)
    peak = float(np.max(np.abs(np.asarray(mo, dtype=np.float32)))) if n_out else 0.0
    hit_t = plan["hit_at_s"]
    return {
        "output_samples": int(n_out),
        "duration_delta_ms": round((n_out - round(plan["total_duration_s"] * sr)) / sr * 1000.0, 3),
        "prefix_untouched_until_s": plan["prefix_untouched_until_s"],
        "prefix_max_abs_diff": max_diff,
        "prefix_bit_exact": bool(max_diff == 0.0),
        "prefix_snr_db": snr_db,
        "step_ratio_at_xf_start": _step_ratio(plan["b_out_start_s"]),
        "step_ratio_at_a_end": _step_ratio(plan["a_end_s"]),
        "step_ratio_at_hit": _step_ratio(hit_t),
        "global_step_p99": round(p99, 5),
        "end_025s_rms_db": _rms_db(seg_last),
        "ends_in_silence": bool(_rms_db(seg_last) <= -50.0),
        "peak_dbfs": round(20.0 * math.log10(peak), 2) if peak > 1e-9 else -120.0,
        "clipped_samples": int(np.sum(np.abs(np.asarray(mo, dtype=np.float32)) >= 0.9999)),
    }
