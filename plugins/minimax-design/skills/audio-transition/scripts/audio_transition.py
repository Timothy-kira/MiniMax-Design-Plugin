#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""音频过渡（audio-transition）统一命令行入口。

子命令：
    runtime   输出运行环境（numpy / ffmpeg / ffprobe）
    probe     探测源音视频参数（时长、采样率、声道、是否有视频流）
    analyze   节拍分析预览：bpm、节拍时间点（调 extend 参数时先看这个）
    fade      结尾淡出 / 余音拖尾（echo_tail | smooth_fade）
    extend    音乐不够长时按节拍对齐循环延长到目标时长，接缝缓入缓出 + 结尾淡出
    join      两首音乐衔接转场：A 淡出 + B 淡入交叉衔接，叠重音对齐的 slow down / hit 音效

示例：
    python -X utf8 -B scripts/audio_transition.py fade   "成片.mp4" "成片_收尾.mp4" --tail 4
    python -X utf8 -B scripts/audio_transition.py extend "成片.mp4" "成片_加长.mp4"
    python -X utf8 -B scripts/audio_transition.py join "曲目A.wav" "曲目B.wav" "衔接.wav"
    python -X utf8 -B scripts/audio_transition.py analyze "配乐.wav"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import music_extend as mx  # noqa: E402
import music_fade_out as mfo  # noqa: E402
import music_join as mjn  # noqa: E402


def _extend_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="audio_transition extend",
        description="节拍对齐循环延长：音乐不够长时，循环一个整数拍的片段无缝延长到目标时长",
    )
    p.add_argument("source", help="源音视频路径或 https:// 链接")
    p.add_argument("output", help="输出路径（.mp4/.mov/.mkv 视频零重编码回填；.wav/.flac/.m4a/.mp3 纯音频）")
    p.add_argument("--duration", type=float, default=None,
                   help="目标总时长（秒）；视频输出默认取视频总时长，纯音频输出必须给 --duration 或 --repeat")
    p.add_argument("--repeat", type=int, default=None,
                   help="循环段重复次数（与 --duration 二选一；目标时长 = 循环终点 + repeat × 循环段长）")
    p.add_argument("--loop-start", type=float, default=None, help="手动指定循环段起点（秒，默认吸附到最近节拍）")
    p.add_argument("--loop-end", type=float, default=None, help="手动指定循环段终点（秒，默认吸附到最近节拍）")
    p.add_argument("--loop-beats", type=int, default=None, help="自动选取末尾 N 拍作为循环段（优先于 --loop-bars）")
    p.add_argument("--loop-bars", type=int, default=4, help="自动循环段小节数，默认 4（与 --beats-per-bar 相乘得拍数）")
    p.add_argument("--beats-per-bar", type=int, default=4, help="每小节拍数（4/4 拍=4，3/4 拍=3），默认 4")
    p.add_argument("--bpm", type=float, default=None, help="手动指定速度覆盖自动节拍检测")
    p.add_argument("--no-snap", action="store_true", help="手动 --loop-start/--loop-end 时不吸附到节拍点")
    p.add_argument("--crossfade", type=float, default=0.06,
                   help="每个接缝的缓出/缓入时长（秒，等功率互补），默认 0.06")
    p.add_argument("--end-fade", type=float, default=1.5,
                   help="延长后结尾淡出时长（秒），默认 1.5；0=不做结尾淡出（仍保留 20ms 收口）")
    p.add_argument("--curve", choices=["cosine", "expo", "linear"], default="cosine", help="结尾淡出曲线，默认 cosine")
    p.add_argument("--wav-codec", choices=["pcm_s16le", "pcm_s24le", "pcm_f32le"], default="pcm_s24le",
                   help=".wav 输出位深编码，默认 pcm_s24le")
    p.add_argument("--no-verify", action="store_true", help="跳过回读校验")
    p.add_argument("--dry-run", action="store_true", help="只输出方案不写文件")
    return p


def _join_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="audio_transition join",
        description="两首音乐衔接转场：A 段淡出、B 段淡入交叉衔接，并叠加重音对齐的 slow down 与 hit 音效",
    )
    p.add_argument("source_a", help="前段音乐（本地路径或 https:// 链接）")
    p.add_argument("source_b", help="后段音乐（本地路径或 https:// 链接）")
    p.add_argument("output", help="输出音频路径（.wav/.flac/.m4a/.mp3）")
    p.add_argument("--cut-a", type=float, default=None, help="A 段结束点（秒，默认 A 全曲）")
    p.add_argument("--xf", type=float, default=0.5, help="A 淡出 / B 淡入的等功率交叉淡化时长（秒），默认 0.5")
    p.add_argument("--b-start", type=float, default=0.0, help="B 段在 B 内的起点（秒），默认 0")
    p.add_argument("--b-snap-beat", action="store_true", help="把 --b-start 吸附到 B 最近的节拍点")
    p.add_argument("--b-length", type=float, default=None, help="B 段取用时长（秒，默认取到 B 结尾）")
    p.add_argument("--duration", type=float, default=None, help="输出总时长（秒，默认 A 段 + B 段 - 交叠）")
    p.add_argument("--hit-at", type=float, default=None, help="重击落点（输出时间，秒），默认 = A 段结束点")
    p.add_argument("--no-sfx", action="store_true", help="不叠加转场音效，只做 A→B 交叉衔接")
    p.add_argument("--slowdown-len", type=float, default=2.0, help="内置 slow down 音效时长（秒），默认 2.0")
    p.add_argument("--slowdown-file", default=None, help="自定义 slow down 音效文件（自动检测其重音并落到 hit 点）")
    p.add_argument("--hit-file", default=None, help="自定义 hit 音效文件（自动检测其重音并落到 hit 点）")
    p.add_argument("--slowdown-gain-db", type=float, default=-3.0, help="slow down 音效增益（dB），默认 -3")
    p.add_argument("--hit-gain-db", type=float, default=0.0, help="hit 音效增益（dB），默认 0")
    p.add_argument("--end-fade", type=float, default=1.5, help="输出结尾淡出时长（秒），默认 1.5")
    p.add_argument("--curve", choices=["cosine", "expo", "linear"], default="cosine", help="结尾淡出曲线")
    p.add_argument("--wav-codec", choices=["pcm_s16le", "pcm_s24le", "pcm_f32le"], default="pcm_s24le")
    p.add_argument("--no-verify", action="store_true", help="跳过回读校验")
    p.add_argument("--dry-run", action="store_true", help="只输出方案不写文件")
    return p


def _analyze(source: str, bpm: float | None) -> dict:
    src = mfo._download_if_url(source)
    info = mfo.probe_media(src)
    sr, ch = info["sample_rate"], info["channels"]
    import tempfile
    with tempfile.TemporaryDirectory(prefix="audio_analyze_") as td:
        raw = Path(td) / "in.f32"
        mfo.decode_to_f32_raw(src, raw, sr, ch)
        mm = np.memmap(raw, dtype="<f4", mode="r").reshape(-1, ch)
        dur = mm.shape[0] / float(sr)
        if dur > 90.0:
            step = int(np.ceil(dur / 90.0))
            mono = np.asarray(mm[::step], dtype=np.float32).mean(axis=1)
            beat = mx.analyze_beats(mono, int(round(sr / step)), bpm_override=bpm)
        else:
            mono = np.asarray(mm, dtype=np.float32).mean(axis=1)
            beat = mx.analyze_beats(mono, sr, bpm_override=bpm)
    return {"source_info": info, "beat": beat}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]

    try:
        if cmd == "fade":
            # 透传给结尾淡出引擎（apply 子命令）
            return int(mfo.main(["apply", *rest]))
        if cmd == "extend":
            args = _extend_parser().parse_args(rest)
            res = mx.apply_extend(
                args.source, args.output, duration=args.duration, repeat=args.repeat,
                loop_start=args.loop_start, loop_end=args.loop_end, loop_beats=args.loop_beats,
                loop_bars=args.loop_bars, beats_per_bar=args.beats_per_bar, bpm=args.bpm,
                snap=not args.no_snap, crossfade=args.crossfade, end_fade=args.end_fade,
                curve=args.curve, wav_codec=args.wav_codec, dry_run=args.dry_run,
                verify=not args.no_verify,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if cmd == "join":
            args = _join_parser().parse_args(rest)
            res = mjn.apply_join(
                args.source_a, args.source_b, args.output, cut_a=args.cut_a, xf=args.xf,
                b_start=args.b_start, b_snap_beat=args.b_snap_beat, b_length=args.b_length,
                duration=args.duration, hit_at=args.hit_at, sfx=not args.no_sfx,
                slowdown_len=args.slowdown_len, slowdown_file=args.slowdown_file,
                hit_file=args.hit_file, slowdown_gain_db=args.slowdown_gain_db,
                hit_gain_db=args.hit_gain_db, end_fade=args.end_fade, curve=args.curve,
                wav_codec=args.wav_codec, dry_run=args.dry_run, verify=not args.no_verify,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if cmd == "analyze":
            ap = argparse.ArgumentParser(prog="audio_transition analyze", description="节拍分析预览")
            ap.add_argument("source")
            ap.add_argument("--bpm", type=float, default=None)
            args = ap.parse_args(rest)
            print(json.dumps(_analyze(args.source, args.bpm), ensure_ascii=False, indent=2))
            return 0
        if cmd == "probe":
            ap = argparse.ArgumentParser(prog="audio_transition probe")
            ap.add_argument("source")
            args = ap.parse_args(rest)
            src = mfo._download_if_url(args.source)
            print(json.dumps(mfo.probe_media(src), ensure_ascii=False, indent=2))
            return 0
        if cmd == "runtime":
            out = {"numpy": np.__version__}
            if mfo.ffmpeg_info is not None:
                out["ffmpeg"] = mfo.ffmpeg_info()
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps({"ok": False, "error": f"未知子命令：{cmd}（可用：fade / extend / join / analyze / probe / runtime）"},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    except SystemExit:
        raise
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
