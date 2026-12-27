"""Local FFmpeg helpers for media inspection, frame and audio windows, and export."""

import argparse
from array import array
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import hashlib
import json
import math
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import zlib

from media_acceleration import (
    CODECS,
    DEFAULT_CODEC,
    DEFAULT_QUALITY_MODE,
    HIGH_QUALITY_OPTIONS,
    PROXY_SCALE,
    QUALITY_MODES,
    adapt_codec_options,
    build_routes,
    calibrated_routes,
    encoder_family,
    has_usable_gpu_device,
    mark_route_failed,
    probe_source_bitrate_bps,
    resolve_codec,
    subtitle_overlay_graph,
    validate_codec,
    validate_quality_mode,
)
from media_index import (cached_metadata, digest, packet_index,
                         read_index, source_cache, source_stamp, terminal_time, write_index)

ENCODERS = {name: list(opts) for name, opts in HIGH_QUALITY_OPTIONS.items()}


def ffmpeg():
    exe = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
    except ImportError:
        raise ValueError(
            "Install FFmpeg or set FFMPEG_BINARY to its executable"
        ) from None
    return imageio_ffmpeg.get_ffmpeg_exe()


def call(args, cwd=None):
    p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip()[-2400:])
    return p.stdout


def transcode(args, cwd=None):
    return call(
        [ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args], cwd
    )


def _parse_rate(value):
    if value in (None, "", "0", "0/0", "N/A"):
        return None
    try:
        frac = Fraction(str(value))
        return float(frac) if frac > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _enrich_metadata(data, source):
    """Ensure video streams always carry accurate fps, nb_frames, is_vfr and bit_rate."""
    fmt = data.setdefault("format", {})
    try:
        file_size = Path(source).stat().st_size
    except OSError:
        file_size = None
    if file_size is not None and not fmt.get("size"):
        fmt["size"] = file_size
    fmt_dur = None
    try:
        raw_dur = float(fmt.get("duration") or 0)
        if math.isfinite(raw_dur) and raw_dur > 0:
            fmt_dur = raw_dur
    except (TypeError, ValueError):
        pass
    if not fmt.get("bit_rate") and file_size and fmt_dur:
        fmt["bit_rate"] = int(file_size * 8 / fmt_dur)
    for stream in data.get("streams") or []:
        if stream.get("codec_type") != "video":
            continue
        avg_fps = _parse_rate(stream.get("avg_frame_rate"))
        r_fps = _parse_rate(stream.get("r_frame_rate"))
        nb_frames = None
        try:
            raw_nb = int(stream.get("nb_frames") or 0)
            if raw_nb > 0:
                nb_frames = raw_nb
                stream["nb_frames"] = raw_nb
        except (TypeError, ValueError):
            pass
        dur = None
        for candidate in (stream.get("duration"), fmt_dur):
            try:
                val = float(candidate or 0)
                if math.isfinite(val) and val > 0:
                    dur = val
                    break
            except (TypeError, ValueError):
                pass
        fps = avg_fps or ((nb_frames / dur) if nb_frames and dur else None) or r_fps
        if fps is not None:
            stream["fps"] = round(fps, 6)
        # Detect variable frame rate when avg_frame_rate diverges cleanly from r_frame_rate
        # (ignoring high tbn clocks like 90000/1 which ffprobe/PyAV sometimes expose as base_rate).
        if avg_fps and r_fps and r_fps <= 240:
            stream["is_vfr"] = abs(avg_fps - r_fps) / max(avg_fps, r_fps) > 0.01
        else:
            stream.setdefault("is_vfr", False)
    return data


def _probe_metadata(source):
    probe = os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
    if not probe:
        try:
            exe = Path(ffmpeg())
            sibling = exe.with_name("ffprobe" + exe.suffix)
            if sibling.is_file():
                probe = str(sibling)
        except (OSError, RuntimeError, ValueError):
            # PyAV can inspect the source without an FFmpeg executable.
            pass
    if probe:
        return _enrich_metadata(
            json.loads(
                call(
                    [
                        probe,
                        "-v",
                        "error",
                        "-of",
                        "json",
                        "-show_format",
                        "-show_streams",
                        str(source),
                    ]
                )
            ),
            source,
        )
    try:
        import av
    except ImportError:
        raise ValueError("Metadata requires ffprobe or PyAV (pip install av)") from None
    with av.open(str(source)) as container:
        streams = []
        for stream in container.streams:
            cc = stream.codec_context
            info = {
                "index": stream.index,
                "codec_type": stream.type,
                "codec_name": cc.name if cc else None,
                "time_base": str(stream.time_base),
            }
            if cc is not None:
                br = getattr(cc, "bit_rate", None) or getattr(stream, "bit_rate", None)
                if br:
                    info["bit_rate"] = int(br)
                prof = getattr(cc, "profile", None)
                if prof:
                    info["profile"] = str(prof)
            for key in ("start_time", "duration"):
                value = getattr(stream, key)
                if value is not None and stream.time_base:
                    info[key] = float(value * stream.time_base)
            if stream.type == "video":
                info.update(
                    width=cc.width,
                    height=cc.height,
                    avg_frame_rate=str(stream.average_rate or "0/0"),
                    pix_fmt=cc.format.name if cc.format else None,
                )
                if stream.frames:
                    info["nb_frames"] = int(stream.frames)
                base_rate = getattr(stream, "base_rate", None)
                if base_rate:
                    info["r_frame_rate"] = str(base_rate)
                disposition = getattr(stream, "disposition", None)
                attached = getattr(type(disposition), "attached_pic", None)
                if attached is not None:
                    info["disposition"] = {
                        "attached_pic": int(bool(disposition & attached))
                    }
                for output_key, codec_key in (
                    ("color_range", "color_range"),
                    ("color_space", "colorspace"),
                    ("color_transfer", "color_trc"),
                    ("color_primaries", "color_primaries"),
                    ("chroma_location", "chroma_sample_location"),
                ):
                    value = getattr(cc, codec_key, None)
                    if value is not None:
                        info[output_key] = int(value)
            elif stream.type == "audio":
                info.update(sample_rate=cc.sample_rate, channels=cc.channels, tags=stream.metadata)
            streams.append(info)
        return _enrich_metadata(
            {
                "format": {
                    "format_name": container.format.name,
                    "tags": container.metadata,
                    "bit_rate": int(container.bit_rate) if container.bit_rate else None,
                    "start_time": container.start_time / av.time_base
                    if container.start_time is not None
                    else None,
                    "duration": container.duration / av.time_base
                    if container.duration
                    else None,
                },
                "streams": streams,
            },
            source,
        )


def metadata(source, *, use_cache=True):
    path = Path(source)
    if not use_cache:
        return _probe_metadata(path)
    return cached_metadata(path, _probe_metadata, source_cache(path))


def cpu_threads():
    if hasattr(os, "process_cpu_count"):
        return os.process_cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0)) or 1
    if os.name == "nt":
        import ctypes

        process_mask = ctypes.c_size_t()
        system_mask = ctypes.c_size_t()
        if (
            ctypes.windll.kernel32.GetProcessAffinityMask(
                ctypes.c_void_p(-1),
                ctypes.byref(process_mask),
                ctypes.byref(system_mask),
            )
            and process_mask.value
        ):
            return process_mask.value.bit_count()
    return os.cpu_count() or 1


def codec_args(name, *, quality_mode=DEFAULT_QUALITY_MODE, codec=None):
    return list(
        build_routes(
            name, "picture", ENCODERS, cpu_threads(),
            codec=codec, quality_mode=quality_mode,
        )[0].output_args
    )


def _with_x265_color_vui(output_args, color_tags):
    """Mirror validated BT.709/TV color tags into -x265-params so HEVC SPS VUI never stays unspecified."""
    args = list(output_args)
    if "-x265-params" not in args or not color_tags:
        return args
    tag_map = {}
    i = 0
    while i + 1 < len(color_tags):
        tag_map[color_tags[i]] = str(color_tags[i + 1]).lower()
        i += 2
    idx = args.index("-x265-params") + 1
    if idx >= len(args):
        return args
    existing = [p for p in args[idx].split(":") if p]
    keys = {p.split("=", 1)[0] for p in existing}
    additions = []
    if tag_map.get("-color_primaries") == "bt709" and "colorprim" not in keys:
        additions.append("colorprim=bt709")
    if tag_map.get("-color_trc") == "bt709" and "transfer" not in keys:
        additions.append("transfer=bt709")
    if tag_map.get("-colorspace") == "bt709" and "colormatrix" not in keys:
        additions.append("colormatrix=bt709")
    if tag_map.get("-color_range") == "tv" and "range" not in keys:
        additions.append("range=limited")
    elif tag_map.get("-color_range") == "pc" and "range" not in keys:
        additions.append("range=full")
    if additions:
        args[idx] = ":".join([*existing, *additions])
    return args


def _smart_audio_bitrate(audio_source, *, channels=2, quality_mode=DEFAULT_QUALITY_MODE):
    """Avoid bloating 128k lossy AAC sources to 320k while keeping lossless/high-rate mixes crisp."""
    mono = channels == 1
    if quality_mode == "master":
        return "192k" if mono else "320k"
    codec = None
    bps = None
    try:
        info = metadata(audio_source)
        astream = next((s for s in info.get("streams") or [] if s.get("codec_type") == "audio"), None)
        if astream:
            codec = str(astream.get("codec_name") or "").lower()
            raw_bps = astream.get("bit_rate")
            if raw_bps:
                bps = int(float(raw_bps))
            if astream.get("channels"):
                mono = int(astream["channels"]) == 1
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    if codec and (codec.startswith("pcm") or codec in {"flac", "alac", "wavpack"}):
        return "192k" if mono else "320k"
    if bps is not None:
        if bps <= 165_000:
            return "128k" if mono else "192k"
        if bps <= 224_000:
            return "160k" if mono else "256k"
        return "192k" if mono else "320k"
    return "160k" if mono else "256k"


def _is_10bit_pix_fmt(pix_fmt):
    if not pix_fmt:
        return False
    text = str(pix_fmt).lower()
    return "10" in text or "12" in text or "16" in text or "p010" in text


def build_quality_report(
    source_bitrate_bps,
    output_path_obj,
    *,
    quality_mode,
    encoder,
    route_id,
    calibration=None,
    stream_copied=False,
    color_tags=None,
    source_pix_fmt=None,
    smart_cut_copied_ratio=None,
):
    """Inspect rendered MP4 metrics so bitrate collapse, bloat, or missing color tags are immediately visible."""
    out_bps = None
    out_pix_fmt = None
    out_codec = None
    out_color = list(color_tags or [])
    try:
        out_meta = metadata(output_path_obj, use_cache=False)
        vstream = next(
            (s for s in out_meta.get("streams", []) if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
            None,
        )
        out_bps = probe_source_bitrate_bps(out_meta, output_path_obj, vstream)
        if vstream:
            out_pix_fmt = vstream.get("pix_fmt")
            out_codec = vstream.get("codec_name")
            probed_color = _color_args(vstream, default_hd_bt709=False)
            if probed_color:
                out_color = probed_color
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    ratio = round(out_bps / source_bitrate_bps, 3) if (source_bitrate_bps and out_bps) else None
    cal_ssim = None
    cal_psnr = None
    cal_env = None
    if isinstance(calibration, dict):
        cal_env = calibration.get("environment")
        for row in calibration.get("results") or []:
            if row.get("id") == route_id:
                cal_ssim = row.get("ssim")
                cal_psnr = row.get("psnr")
                break
    warnings = []
    if not stream_copied and ratio is not None and ratio < 0.65 and quality_mode != "balanced":
        warnings.append(
            f"Output video bitrate ({out_bps} bps) is {ratio:.2f}x of source ({source_bitrate_bps} bps); "
            "verify detail preservation or switch to quality_mode='master'."
        )
    if not stream_copied and ratio is not None and ratio > 2.8 and quality_mode != "master":
        warnings.append(
            f"Output video bitrate ({out_bps} bps) is {ratio:.2f}x of source ({source_bitrate_bps} bps); "
            "consider Smart-Cut stream copy or codec='hevc' / quality_mode='balanced' to avoid bloat."
        )
    return {
        "quality_mode": quality_mode,
        "codec": out_codec or encoder_family(encoder),
        "encoder": encoder,
        "route": route_id,
        **({"environment": cal_env} if cal_env else {}),
        "stream_copied": bool(stream_copied),
        **({"smart_cut_copied_ratio": round(float(smart_cut_copied_ratio), 4)} if smart_cut_copied_ratio is not None else {}),
        "source_bitrate_bps": source_bitrate_bps,
        "output_bitrate_bps": out_bps,
        "bitrate_ratio": ratio,
        "pix_fmt": out_pix_fmt,
        **({"source_pix_fmt": source_pix_fmt} if source_pix_fmt else {}),
        "color_tags": out_color,
        **({"calibration_ssim": cal_ssim} if cal_ssim is not None else {}),
        **({"calibration_psnr": cal_psnr} if cal_psnr is not None else {}),
        "warnings": warnings,
    }


def encoder_routes(
    requested,
    source,
    workload,
    duration=None,
    video_index=None,
    start=0,
    media=None,
    *,
    faststart=True,
    quality_mode=DEFAULT_QUALITY_MODE,
    codec=DEFAULT_CODEC,
):
    mode = validate_quality_mode(quality_mode)
    use_codec = "h264" if (workload == "proxy" and codec is None) else validate_codec(codec)
    threads = cpu_threads()
    source_bitrate_bps = None
    stream = None
    try:
        if media is None and source is not None and Path(source).is_file():
            media = metadata(source)
        if media is not None:
            stream = next(
                (
                    item
                    for item in media["streams"]
                    if item["codec_type"] == "video"
                    and (video_index is None or item["index"] == video_index)
                ),
                None,
            )
            source_bitrate_bps = probe_source_bitrate_bps(media, source, stream)
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    routes = build_routes(
        requested,
        workload,
        ENCODERS,
        threads,
        codec=use_codec,
        source_codec=stream.get("codec_name") if stream else None,
        source_bitrate_bps=source_bitrate_bps,
        width=stream.get("width") if stream else None,
        height=stream.get("height") if stream else None,
        fps=stream.get("fps") if stream else None,
        quality_mode=mode,
        source_pix_fmt=stream.get("pix_fmt") if stream else None,
    )
    if requested != "auto" or len(routes) <= 1:
        env_label = "cpu_only" if not has_usable_gpu_device() else "direct"
        return routes, {
            "status": "direct",
            "environment": env_label,
            "quality_mode": mode,
            "codec": routes[0].codec_family,
        } if requested == "auto" else None
    try:
        if media is None:
            media = metadata(source)
        if stream is None:
            stream = next(
                item
                for item in media["streams"]
                if item["codec_type"] == "video"
                and (video_index is None or item["index"] == video_index)
            )
        remaining = None
        for value in (stream.get("duration"), media["format"].get("duration")):
            try:
                available = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(available) and available > 0:
                remaining = max(0, available - start)
                break
        if remaining is not None:
            duration = remaining if duration is None else min(duration, remaining)
        if remaining == 0:
            return routes[:1], {"status": "no sample at requested start", "quality_mode": mode}
        exe = shutil.which(ffmpeg()) or ffmpeg()
    except (OSError, RuntimeError, ValueError, KeyError, StopIteration) as error:
        return routes[:1], {"status": "calibration unavailable", "detail": str(error), "quality_mode": mode}
    return calibrated_routes(
        exe, source, routes, stream, workload, threads, start, duration, faststart=faststart, quality_mode=mode
    )


def decoded_index(source, cache, stage, fingerprint, *, source_sha256=None, source_identity=None):
    from media_index import source_cache, source_stamp

    # Presentations with B frames, edit lists or VFR cannot be indexed by packet ordinal.
    source_identity = source_identity if source_identity is not None else source_stamp(source)
    binary = Path(shutil.which(ffmpeg()) or ffmpeg()).resolve()
    stat = binary.stat()
    key = json.dumps(
        [
            1,
            source_sha256 if source_sha256 is not None else digest(source, cache, fingerprint),
            str(binary),
            stat.st_size,
            stat.st_mtime_ns,
        ]
    )
    identifier = hashlib.sha256(key.encode()).hexdigest()
    name = f"f-{identifier[:24]}.pts.z"
    compact = cache / name
    common = source_cache(source)

    def publish(route, scale, pts):
        if source_stamp(source) != source_identity:
            raise ValueError("Source changed while indexing frames")
        for folder in dict.fromkeys(folder for folder in (cache, common) if folder is not None):
            try:
                folder.mkdir(parents=True, exist_ok=True)
                write_index(folder / name, route, scale, pts)
            except OSError:
                # The verified timestamp index can still serve this request.
                pass
        return route, scale, pts

    for folder in dict.fromkeys(folder for folder in (cache, common) if folder is not None):
        for candidate in (folder / name, folder / f"frames-{identifier}.pts.z"):
            try:
                found = read_index(candidate)
            except (OSError, ValueError, OverflowError, ZeroDivisionError, zlib.error):
                continue
            if candidate == compact:
                if source_stamp(source) != source_identity:
                    raise ValueError("Source changed while reusing the frame index")
                return found
            return publish(*found)
        try:  # Existing 0.1.39 cache stores a JSON timestamp list.
            record = json.loads((folder / f"frames-{identifier}.json").read_bytes())
            return publish("decoded-index", Fraction(record["time_base"]), record["pts"])
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError):
            pass
    try:
        quick = packet_index(source)
    except (OSError, ValueError, AttributeError):
        quick = None
    if quick is not None:
        unit, stamps = quick
        return publish("packet-index", unit, stamps)
    transcode(
        [
            "-copyts",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-an",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "demux",
            "-c:v",
            "wrapped_avframe",
            "-stats_enc_pre",
            "pts.txt",
            "-stats_enc_pre_fmt",
            "{pts} {tb}",
            "-f",
            "null",
            "-",
        ],
        stage,
    )
    stamps = array("q")
    scale = None
    with (stage / "pts.txt").open(encoding="ascii") as stream:
        for line in stream:
            value, unit = line.split()
            pts = int(value)
            if (scale is not None and unit != scale) or (stamps and pts <= stamps[-1]):
                raise ValueError("Presentation timestamps are not uniquely seekable")
            stamps.append(pts)
            scale = unit
    if scale is None:
        raise ValueError("No decoded video timestamps")
    return publish("decoded-index", Fraction(scale), stamps)


def write_frames(source, pattern, select, width, count, before=(), *, image_filter=None,
                 filter_cwd=None, png_format=None):
    shrink = f"scale='min(iw,{width})':-1" if width is not None else None
    graph = ",".join(item for item in (select, image_filter, shrink) if item)
    original_png = ["-noautoscale", "-pix_fmt", png_format] if png_format else []
    fast_png = ["-compression_level", "1"] if str(pattern).lower().endswith(".png") else []
    transcode(
        [
            *before,
            "-i",
            str(source.resolve()) if filter_cwd is not None else str(source),
            "-map",
            "0:v:0",
            "-vf",
            graph,
            "-an",
            "-fps_mode",
            "vfr",
            "-frames:v",
            str(count),
            *original_png,
            *fast_png,
            "-threads",
            str(min(count, cpu_threads())),
            str(pattern.absolute()) if filter_cwd is not None else str(pattern),
        ],
        cwd=filter_cwd,
    )


def seek_frames(source, stage, wanted, width, cache, fingerprint, *, index_data=None,
                source_sha256=None, source_identity=None, frame_options=None):
    route, unit, pts = index_data if index_data is not None else decoded_index(
        source, cache, stage, fingerprint, source_sha256=source_sha256, source_identity=source_identity
    )
    if wanted[-1] >= len(pts):
        return route, []
    groups = []
    for n in wanted:
        if not groups or (pts[n] - pts[groups[-1][-1]]) * unit > 2:
            groups.append([])
        groups[-1].append(n)
    files = []
    for i, group in enumerate(groups):
        start = float(pts[group[0]] * unit) - 1
        before = ["-copyts"]
        if start > 0:
            before.extend(
                ["-seek_timestamp", "1", "-noaccurate_seek", "-ss", f"{start:.6f}"]
            )
        expr = "+".join(f"eq(pts,{pts[n]})" for n in group)
        write_frames(
            source,
            stage / f"seek-{i}-%08d.png",
            f"settb={unit},select='{expr}'",
            width,
            len(group),
            before,
            **(frame_options or {}),
        )
        batch = sorted(stage.glob(f"seek-{i}-*.png"))
        if len(batch) != len(group):
            raise ValueError("Container seek did not yield every timestamp")
        files.extend(batch)
    return route, files


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _tag_png_color(path, codes):
    # PNG cICP describes the RGB samples without changing the compressed image data.
    image = path.read_bytes()
    if not image.startswith(_PNG_SIGNATURE) or image[8:16] != b"\0\0\0\x0dIHDR":
        raise ValueError(f"Invalid screenshot PNG: {path}")
    body = b"cICP" + codes
    chunk = len(codes).to_bytes(4, "big") + body + zlib.crc32(body).to_bytes(4, "big")
    offset = 33  # Signature and the complete IHDR chunk.
    while offset + 12 <= len(image):
        size = int.from_bytes(image[offset:offset + 4], "big") + 12
        kind = image[offset + 4:offset + 8]
        if kind == b"cICP":
            if image[offset:offset + size] != chunk:
                path.write_bytes(image[:offset] + chunk + image[offset + size:])
            return
        if kind in {b"PLTE", b"IDAT"}:
            path.write_bytes(image[:33] + chunk + image[33:])
            return
        offset += size
    raise ValueError(f"Invalid screenshot PNG chunk table: {path}")


def frames(args, *, image_filter=None, filter_cwd=None, source_identity=None,
           source_sha256=None, png_format=None, png_color=None):
    wanted = sorted(set(args.frame))
    if not wanted or wanted[0] < 0 or (args.width is not None and args.width < 1):
        raise ValueError("Frame indices must be nonnegative and width positive")
    parent = args.directory
    cache = getattr(args, "index", None)
    parent.mkdir(parents=True, exist_ok=True)
    targets = [parent / f"frame-{n:08}.png" for n in wanted]
    if any(p.exists() for p in targets):
        raise ValueError("Choose an empty destination for the requested frames")
    output_width = args.width
    frame_options = {"image_filter": image_filter, "filter_cwd": filter_cwd, "png_format": png_format}
    with tempfile.TemporaryDirectory(prefix=".f-", dir=getattr(args, "work_dir", parent)) as work:
        stage = Path(work)
        route = "sequential"
        files = None
        if cache is not None:
            try:
                route, files = seek_frames(
                    args.source.resolve(strict=True), stage, wanted, output_width, cache,
                    getattr(args, "fingerprint", "strict"),
                    index_data=getattr(args, "index_data", None),
                    source_sha256=source_sha256, source_identity=source_identity,
                    frame_options=frame_options,
                )
            except (RuntimeError, ValueError):
                pass
        else:
            try:
                resolved_src = args.source.resolve(strict=True)
                quick = packet_index(resolved_src)
                if quick is not None:
                    unit, pts = quick
                    route, files = seek_frames(
                        resolved_src, stage, wanted, output_width, None,
                        getattr(args, "fingerprint", "strict"),
                        index_data=("packet-index", unit, pts),
                        source_sha256=source_sha256, source_identity=source_identity,
                        frame_options=frame_options,
                    )
            except (OSError, RuntimeError, ValueError, AttributeError):
                files = None
        if files is None:
            expr = "+".join(f"eq(n,{n})" for n in wanted)
            write_frames(args.source, stage / "%08d.png", f"select='{expr}'",
                         output_width, len(wanted), **frame_options)
            files = sorted(stage.glob("[0-9]*.png"))
        files = files or []
        if len(files) != len(wanted):
            raise ValueError("At least one requested frame is past the end of the video")
        resolved = dict(zip(wanted, files))
        if source_identity is not None and source_stamp(args.source) != source_identity:
            raise ValueError("Original changed while extracting frames")
        if png_color is not None:
            for picture in resolved.values():
                _tag_png_color(picture, png_color)
        published = []
        try:
            for n, target in zip(wanted, targets):
                frame = resolved[n]
                if png_format is None:
                    frame.replace(target)
                else:
                    identity = frame.stat()
                    if os.name == "nt":
                        frame.rename(target)
                    else:
                        os.link(frame, target)
                    published.append((target, identity))
        except OSError:
            for target, identity in published:
                try:
                    if os.path.samestat(target.lstat(), identity):
                        target.unlink()
                except OSError:
                    pass
            raise
    return {
        "frame_indices": wanted,
        "files": [str(path) for path in targets],
        "route": route,
        "cached_frames": 0,
    }


def _resolve_time_frames(source, times, window, step, args, source_identity, source_sha256):
    """Resolve real playback seconds or a time window into exact zero-based frame indices via PTS index."""
    requested_times = list(times or [])
    if window is not None:
        start_s, end_s = window
        if not (math.isfinite(float(start_s)) and math.isfinite(float(end_s)) and 0 <= start_s <= end_s):
            raise ValueError("--window requires 0 <= START <= END")
        if step is not None and (not math.isfinite(float(step)) or step <= 0):
            raise ValueError("--step must be a positive number of seconds")
    with tempfile.TemporaryDirectory(prefix="minimax-pts-") as temp:
        stage = Path(temp)
        cache = getattr(args, "index", None) or source_cache(source) or stage / "index"
        sha = source_sha256 or digest(source, cache, getattr(args, "fingerprint", "strict"))
        index_data = decoded_index(
            source, cache, stage, getattr(args, "fingerprint", "strict"),
            source_sha256=sha, source_identity=source_identity,
        )
    _, unit, pts = index_data
    if not pts:
        raise ValueError("Source does not contain a decoded picture")
    origin = pts[0] * unit
    end_t = terminal_time(source, unit, pts)
    max_sec = float((end_t if end_t is not None else pts[-1] * unit) - origin)
    indices = []
    if window is not None:
        start_s, end_s = window
        if step is None:
            lo = bisect_left(pts, (origin + start_s) / unit)
            hi = bisect_right(pts, (origin + end_s) / unit)
            if lo == hi and lo > 0:
                lo = max(0, lo - 1)
                hi = min(len(pts), lo + 1)
            indices.extend(range(max(0, lo), min(len(pts), hi)))
        else:
            t = start_s
            while t <= end_s + Fraction(1, 100000):
                requested_times.append(t)
                t += step
    for seconds in requested_times:
        requested = origin + seconds
        if seconds < 0 or (requested >= end_t if end_t is not None else requested > pts[-1] * unit):
            raise ValueError(f"Requested time {float(seconds):g}s is outside the video (duration {max_sec:.3f}s)")
        visible = max(0, min(len(pts) - 1, bisect_right(pts, requested / unit) - 1))
        indices.append(visible)
    wanted = sorted(set(indices))
    if not wanted:
        raise ValueError("No frames matched the requested time selection")
    frame_seconds = {n: round(float(pts[n] * unit - origin), 6) for n in wanted}
    return wanted, index_data, sha, frame_seconds


def extract_frames(args, *, source_identity=None, source_sha256=None):
    """Extract selected video frames cleanly at requested width or native PNG precision."""
    source = args.source.resolve(strict=True)
    original = source_stamp(source) if source_identity is None else source_identity
    time_points = getattr(args, "times", None)
    time_window = getattr(args, "window", None)
    time_step = getattr(args, "step", None)
    frame_seconds = None
    if not getattr(args, "screenshot", False) and (time_points or time_window is not None):
        if getattr(args, "frame", None):
            raise ValueError("Provide either frame numbers or --time/--window, not both")
        wanted, idx_data, sha, frame_seconds = _resolve_time_frames(
            source, time_points, time_window, time_step, args, original, source_sha256
        )
        args.frame = wanted
        args.index_data = idx_data
        if source_sha256 is None:
            source_sha256 = sha
    elif not getattr(args, "frame", None):
        raise ValueError("Provide at least one frame index, --time, or --window")
    probe_fps = None
    probe_vfr = None
    try:
        info = metadata(source)
        v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        if v:
            probe_fps = v.get("fps")
            probe_vfr = v.get("is_vfr")
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    native = args.width is None
    screenshot = getattr(args, "screenshot", False)
    png_format, png_color = (
        original_png_settings(
            source,
            output_8bit=screenshot and args.bit_depth == 8,
            force_16bit=screenshot and args.bit_depth == 16,
        )
        if native or screenshot
        else (None, None)
    )
    result = frames(
        args,
        source_identity=original,
        source_sha256=source_sha256,
        png_format=png_format,
        png_color=png_color,
    )
    if probe_fps is not None:
        result["fps"] = probe_fps
        result["is_vfr"] = bool(probe_vfr)
    if frame_seconds is not None:
        result["frame_seconds"] = frame_seconds
    return result


def original_png_settings(source, *, output_8bit=False, force_16bit=False):
    """Choose PNG precision and the known color signaling for RGB output."""
    import av

    with av.open(str(source)) as container:
        if not container.streams.video:
            raise ValueError("Source does not contain a video stream")
        stream = container.streams.video[0]
        codec = stream.codec_context
        pixel = codec.format
        if pixel is None:
            first = next(container.decode(stream), None)
            if first is None:
                raise ValueError("Source does not contain a decoded picture")
            pixel = first.format
        alpha = pixel.name == "pal8" or any(component.is_alpha for component in pixel.components)
        high_depth = any(component.bits > 8 for component in pixel.components)
        primaries, transfer = codec.color_primaries, codec.color_trc
        full_range = not (pixel.is_rgb and codec.color_range == 1)
    if primaries not in {None, 0, 2, 3} and transfer not in {None, 0, 2, 3}:
        color = bytes((primaries, transfer, 0, full_range))
    else:
        color = None
    if (high_depth or force_16bit) and not output_8bit:
        return ("rgba64be" if alpha else "rgb48be"), color
    return ("rgba" if alpha else "rgb24"), color


def export_screenshots(args):
    """Export source-resolution PNGs selected by ordinal or visible presentation time."""
    source = args.source.resolve(strict=True)
    original = source_stamp(source)
    args.width = None if args.times is None else args.preview_width
    args.screenshot = True
    selections = []
    sha = None
    with tempfile.TemporaryDirectory(prefix="minimax-shot-") as temporary:
        if args.times is not None:
            stage = Path(temporary)
            args.index = args.index or source_cache(source) or stage / "index"
            sha = digest(source, args.index, args.fingerprint)
            args.index_data = decoded_index(source, args.index, stage, args.fingerprint,
                                            source_sha256=sha, source_identity=original)
            _, unit, pts = args.index_data
            if not pts:
                raise ValueError("Source does not contain a decoded picture")
            origin = pts[0] * unit
            end = terminal_time(source, unit, pts)
            for seconds in args.times:
                requested = origin + seconds
                if seconds < 0 or (requested >= end if end is not None else requested > pts[-1] * unit):
                    raise ValueError(f"Screenshot time {float(seconds):g} is outside the video")
                lo = bisect_left(pts, (requested - Fraction(1, 5)) / unit)
                hi = bisect_right(pts, (requested + Fraction(1, 5)) / unit)
                visible = bisect_right(pts, requested / unit) - 1
                indices = sorted({visible, *range(lo, hi)})
                selections.append({"requested_seconds": float(seconds), "frames": indices})
            args.frame = sorted({n for selection in selections for n in selection["frames"]})
            args.directory.mkdir(parents=True, exist_ok=True)
            args.directory = Path(tempfile.mkdtemp(prefix="screenshot-candidates-", dir=args.directory))
        result = extract_frames(args, source_identity=original, source_sha256=sha)
    pictures = []
    for number, filename in zip(result["frame_indices"], result["files"]):
        with Path(filename).open("rb") as stream:
            header = stream.read(25)
        if not header.startswith(_PNG_SIGNATURE) or len(header) != 25:
            raise ValueError(f"Invalid screenshot PNG: {filename}")
        pictures.append({"frame": number, "path": filename,
                         "width": int.from_bytes(header[16:20], "big"),
                         "height": int.from_bytes(header[20:24], "big"), "bit_depth": header[24]})
    first = pictures[0]
    contact_sheet = None
    if selections:
        for picture in pictures:
            picture["frame_seconds"] = float(pts[picture["frame"]] * unit - origin)
        contact_sheet = _candidate_contact_sheet(args.directory, pictures)
    report = {**result, "source": str(source), "format": "png", "width": first["width"],
              "height": first["height"], "bit_depth": first["bit_depth"],
              "mode": "candidates" if selections else "final", "screenshots": pictures,
              "time_selections": selections}
    if contact_sheet is not None:
        report["contact_sheet"] = str(contact_sheet)
    return report


def _candidate_contact_sheet(directory, pictures):
    """Build one lightweight numbered JPEG contact sheet so agents can triage candidates in one read."""
    if not pictures:
        return None
    try:
        from PIL import Image, ImageDraw, ImageOps
    except ImportError:
        return None
    cols = min(4, len(pictures))
    rows = math.ceil(len(pictures) / cols)
    cell_w, cell_h, header_h = 448, 280, 28
    thumb_box = (cell_w - 8, cell_h - header_h - 6)

    def load_thumb(entry):
        with Image.open(entry["path"]) as img:
            return ImageOps.contain(img.convert("RGB"), thumb_box, Image.Resampling.LANCZOS)

    workers = min(4, len(pictures), cpu_threads())
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            thumbs = list(pool.map(load_thumb, pictures))
    else:
        thumbs = [load_thumb(entry) for entry in pictures]

    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), "#141414")
    draw = ImageDraw.Draw(sheet)
    for idx, (entry, thumb) in enumerate(zip(pictures, thumbs)):
        x, y = (idx % cols) * cell_w, (idx // cols) * cell_h
        sheet.paste(thumb, (x + (cell_w - thumb.width) // 2, y + header_h + 2))
        sec = entry.get("frame_seconds")
        label = f"#{entry['frame']}  {sec:.3f}s" if sec is not None else f"#{entry['frame']}"
        draw.text((x + 10, y + 6), label, fill="#ffe066")
    out_path = Path(directory) / "contact-sheet.jpg"
    sheet.save(out_path, quality=88)
    return out_path


def overview(args):
    if not 1 <= args.count <= 64 or not 1 <= args.width <= 1920:
        raise ValueError("Choose 1 to 64 samples and a thumbnail width from 1 to 1920")
    info = metadata(args.source)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    if not video:
        raise ValueError("No video stream")
    duration = float(video.get("duration") or info["format"].get("duration") or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Unknown picture duration")
    # Seek relative to the input start. Medial sample points avoid probing the end boundary.
    offset = float(video.get("start_time") or 0) - float(
        info["format"].get("start_time") or 0
    )
    if args.directory.exists():
        raise ValueError("Choose a new directory for the timeline overview")
    args.directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.directory.parent) as work:
        output = Path(work) / "images"
        output.mkdir()
        requested_times = [duration * (i + 0.5) / args.count for i in range(args.count)]

        def render_sample(item):
            idx, seconds = item
            tmp_name = f"raw-{idx + 1:02d}.jpg"
            # Pick the displayed frame near this time even for still/low-frame-rate footage.
            transcode(
                [
                    "-ss",
                    str(max(0, offset + seconds)),
                    "-i",
                    str(args.source),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-vf",
                    f"scale='min(iw,{args.width})':-1",
                    "-frames:v",
                    "1",
                    "-threads",
                    "1",
                    str(output / tmp_name),
                ]
            )
            return seconds, output / tmp_name

        workers = min(4, args.count, cpu_threads())
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rendered = list(pool.map(render_sample, enumerate(requested_times)))
        else:
            rendered = [render_sample(item) for item in enumerate(requested_times)]

        samples = []
        video_fps = video.get("fps")
        for seconds, raw_path in rendered:
            if not raw_path.is_file():
                continue
            name = f"sample-{len(samples) + 1:02d}.jpg"
            raw_path.rename(output / name)
            entry = {"requested_seconds": round(seconds, 6), "file": name}
            if video_fps:
                entry["estimated_frame"] = round(seconds * video_fps)
            samples.append(entry)
        if not samples:
            raise ValueError("No preview frames at the requested sample times")
        columns = min(4, len(samples))
        rows = math.ceil(len(samples) / columns)
        transcode(
            [
                "-i",
                str(output / "sample-%02d.jpg"),
                "-vf",
                f"tile={columns}x{rows}",
                "-frames:v",
                "1",
                "-threads",
                "1",
                str(output / "overview.jpg"),
            ]
        )
        (output / "timeline.json").write_text(json.dumps(samples, indent=2), "utf-8")
        output.rename(args.directory)
    return {
        "directory": str(args.directory),
        "samples": samples,
        "duration": round(duration, 6),
        "fps": video_fps,
        "is_vfr": bool(video.get("is_vfr")),
        "nb_frames": video.get("nb_frames"),
    }


def overlays(sheet, rate):
    """Decode each PNG once and clone just the frames its cue actually needs."""
    fps = Fraction(rate)
    if not 0 < fps <= 240:
        raise ValueError("Invalid overlay frame rate")
    inputs, steps, assets = [], [], []
    previous = "base"
    cues = json.loads(sheet.read_text(encoding="utf-8-sig"))
    for idx, cue in enumerate(cues, 1):
        start, end = float(cue["start"]), float(cue["end"])
        fade_in, fade_out = float(cue.get("fade_in", 0)), float(cue.get("fade_out", 0))
        if not (
            0 <= start < end
            and math.isfinite(end)
            and 0 <= fade_in <= end - start
            and 0 <= fade_out <= end - start
        ):
            raise ValueError(f"Invalid time or fade in cue {idx}")
        image = (sheet.parent / cue["path"]).resolve(strict=True)
        assets.append(image)
        first = math.floor(start * fps)
        count = math.ceil(end * fps) - first + 2
        inputs += ["-threads", "1", "-framerate", str(fps), "-i", str(image)]
        layer = f"[{idx}:v]format=rgba,loop=loop={count}:size=1:start=0,setpts=(N+{first})/(({fps})*TB)"
        if fade_in:
            layer += f",fade=t=in:st={start}:d={fade_in}:alpha=1"
        if fade_out:
            layer += f",fade=t=out:st={end - fade_out}:d={fade_out}:alpha=1"
        steps.append(layer + f"[art{idx}]")
        x, y = int(cue.get("x", 0)), int(cue.get("y", 0))
        steps.append(
            f"[{previous}][art{idx}]overlay={x}:{y}:enable='between(t,{start},{end})'[v{idx}]"
        )
        previous = f"v{idx}"
    return inputs, steps, previous, assets


def output_path(path, sources, suffix=".mp4"):
    target = path.resolve()
    if target.suffix.lower() != suffix:
        raise ValueError(f"Choose a {suffix} output")
    if any(
        target == src.resolve() or (target.exists() and target.samefile(src))
        for src in sources
    ):
        raise ValueError("Output must be separate from input files")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def segment_cache_paths(args, routes, dependencies, target, faststart, quality_mode):
    # Source pixels, cue files, encoder settings and the local software build define a clean segment.
    # Styled text can depend on installed fonts, so it is deliberately outside this cache.
    cache_paths = {}
    if dependencies:
        stat = Path(shutil.which(ffmpeg()) or ffmpeg()).stat()
        payload = [
            3,
            dependencies,
            args.start,
            args.duration,
            args.fps,
            quality_mode,
            ffmpeg(),
            stat.st_size,
            stat.st_mtime_ns,
        ]
        if not faststart:
            payload.append("mdat-first")
        for route in routes:
            encoding = [*payload, list(route.output_args)]
            if route.input_args or route.video_filter:
                encoding.extend([route.input_args, route.video_filter])
            key = hashlib.sha256(json.dumps(encoding).encode()).hexdigest()
            cache_paths[route] = args.cache / (key + ".mp4")
        if any(path.resolve() == target for path in cache_paths.values()):
            raise ValueError("Output must be outside the cache entry")
    return cache_paths


def segment(args):
    if not math.isfinite(args.start) or args.start < 0:
        raise ValueError("--start must be finite and nonnegative")
    if args.duration is not None and (
        not math.isfinite(args.duration) or args.duration <= 0
    ):
        raise ValueError("--duration must be finite and positive")
    quality_mode = validate_quality_mode(getattr(args, "quality_mode", DEFAULT_QUALITY_MODE))
    source = args.source.resolve(strict=True)
    if args.cues and not args.fps:
        raise ValueError(
            "Provide the picture frame rate with --fps when using PNG cues"
        )
    input_stamps = {source: source_stamp(source)}
    if args.cues:
        input_stamps[args.cues] = source_stamp(args.cues)
    ins, steps, label, assets = (
        overlays(args.cues, args.fps) if args.cues else ([], [], "base", [])
    )
    for asset in dict.fromkeys(assets):
        input_stamps[asset] = source_stamp(asset)
    deps = [source, *assets]
    if args.cues:
        deps.append(args.cues.resolve(strict=True))
    if args.ass:
        deps.append(args.ass.resolve(strict=True))
        input_stamps[args.ass] = source_stamp(args.ass)

    def verify_inputs():
        for path, stamp in input_stamps.items():
            if source_stamp(path) != stamp:
                name = "Source" if path == source else "Segment input"
                raise ValueError(f"{name} changed during segment rendering: {path}")

    target = output_path(args.output, deps)
    cache_root = args.cache if args.cache and not args.ass else None
    dependencies = []
    if cache_root is not None:
        cache_root.mkdir(parents=True, exist_ok=True)
        fingerprint = getattr(args, "fingerprint", "strict")
        dependencies = [(str(path), digest(path, cache_root, fingerprint)) for path in deps]

    src_meta = metadata(source)
    src_video = next(
        (s for s in src_meta["streams"] if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")),
        None,
    )
    if not src_video:
        raise ValueError(f"No video stream in {source}")
    src_bps = probe_source_bitrate_bps(src_meta, source, src_video)
    color_tags = _color_args(src_video, default_hd_bt709=True)
    src_is_10bit = _is_10bit_pix_fmt(src_video.get("pix_fmt"))

    attempts = []
    faststart = not getattr(args, "no_faststart", False)
    workload = (
        "subtitle+overlay"
        if args.ass and args.cues
        else ("subtitle" if args.ass else "overlay" if args.cues else "picture")
    )
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        stage = Path(stage)
        req_codec = validate_codec(getattr(args, "codec", DEFAULT_CODEC))
        routes, calibration = encoder_routes(
            args.encoder, source, workload, duration=args.duration, start=args.start,
            media=src_meta, faststart=faststart, quality_mode=quality_mode, codec=req_codec,
        )
        cache_paths = segment_cache_paths(args, routes, dependencies, target, faststart, quality_mode)
        result = stage / "render.mp4"
        for route, cached in cache_paths.items():
            try:
                if not cached.is_file() or not cached.stat().st_size:
                    continue
                shutil.copyfile(cached, result)
            except FileNotFoundError:
                continue
            verify_inputs()
            result.replace(target)
            qrep = build_quality_report(
                src_bps, target, quality_mode=quality_mode, encoder=route.name, route_id=route.id,
                calibration=calibration, color_tags=color_tags, source_pix_fmt=src_video.get("pix_fmt"),
            )
            return {
                "output": str(target),
                "encoder": route.name,
                "route": route.id,
                "quality_mode": quality_mode,
                "cache": "hit",
                "attempts": [],
                "calibration": calibration,
                "quality_report": qrep,
            }
        if args.ass:
            shutil.copyfile(args.ass, stage / "subtitle.ass")
        ff_exe = ffmpeg()
        base_steps = []
        # Avoid setpts=PTS-STARTPTS on passthrough streams: FFmpeg 7 resets outlink frame_rate to 0/1
        # after setpts, causing HEVC/VBV encoders to fall back to 1/time_base and starve bitrate.
        # Input seeking (-ss before -i) already zeros timestamps while preserving frame_rate and durations.
        if args.ass:
            base_steps.append("[0:v:0]null[pre_sub]")
            base_steps.append(subtitle_overlay_graph("pre_sub", "base", "subtitle.ass", ffmpeg_exe=ff_exe, tag="seg"))
        else:
            base_steps.append("[0:v:0]null[base]")
        before = ["-abort_on", "empty_output", "-ss", str(args.start)]
        if args.duration is not None:
            before.extend(["-t", str(args.duration)])
        before.extend(["-i", str(source), *ins, "-filter_complex_threads", "4"])
        for i, route in enumerate(routes):
            graph = [*base_steps, *steps]
            output_label = label
            dither_prefix = ""
            if src_is_10bit and "yuv420p10le" not in route.output_args:
                dither_prefix = ",scale=flags=accurate_rnd+full_chroma_int:sws_dither=ed"
            sp_filter = _setparams_filter(color_tags)
            sp_prefix = f",{sp_filter}" if sp_filter else ""
            route_filters = dither_prefix + sp_prefix + route.video_filter
            if route_filters:
                graph.append(f"[{label}]{route_filters.lstrip(',')}[encoded]")
                output_label = "encoded"
            try:
                transcode(
                    [
                        *route.input_args,
                        *before,
                        "-filter_complex",
                        ";".join(graph),
                        "-map",
                        f"[{output_label}]",
                        "-an",
                        "-fps_mode",
                        "passthrough",
                        *(["-t", str(args.duration)] if args.duration is not None else []),
                        *_with_x265_color_vui(route.output_args, color_tags),
                        *color_tags,
                        *(["-movflags", "+faststart"] if faststart else []),
                        str(result),
                    ],
                    stage,
                )
                break
            except RuntimeError as error:
                if i == len(routes) - 1:
                    raise
                attempts.append(
                    {
                        "encoder": route.name,
                        "route": route.id,
                        "render_error": str(error),
                    }
                )
                mark_route_failed(route, calibration, error)
        verify_inputs()
        cached = cache_paths.get(route)
        if cached:
            with tempfile.TemporaryDirectory(dir=args.cache) as staging_cache:
                tmp = Path(staging_cache) / "picture.mp4"
                if os.name == "nt" and sys.version_info >= (3, 12):
                    shutil.copy2(result, tmp)
                else:
                    shutil.copyfile(result, tmp)
                try:
                    tmp.replace(cached)
                except PermissionError:
                    if not cached.is_file() or not cached.stat().st_size:
                        raise
        result.replace(target)
    qrep = build_quality_report(
        src_bps, target, quality_mode=quality_mode, encoder=route.name, route_id=route.id,
        calibration=calibration, color_tags=color_tags, source_pix_fmt=src_video.get("pix_fmt"),
    )
    return {
        "output": str(target),
        "encoder": route.name,
        "route": route.id,
        "quality_mode": quality_mode,
        "cache": "stored" if cached else "off",
        "attempts": attempts,
        "calibration": calibration,
        "quality_report": qrep,
    }


def proxy(args):
    """Create an optional small SDR working copy with the source's audio tracks."""
    source = args.source.resolve(strict=True)
    target = output_path(args.output, [source])
    routes, calibration = encoder_routes(
        getattr(args, "encoder", "auto"), source, "proxy",
        codec=getattr(args, "codec", None) or "h264",
    )
    attempts = []
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        preview = Path(work) / "preview.mp4"
        for i, route in enumerate(routes):
            try:
                transcode(
                    [
                        *route.input_args,
                        "-abort_on",
                        "empty_output",
                        "-i",
                        str(source),
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a?",
                        "-vf",
                        PROXY_SCALE + route.video_filter,
                        "-fps_mode",
                        "passthrough",
                        *route.output_args,
                        "-c:a",
                        "aac",
                        "-b:a",
                        "96k",
                        "-movflags",
                        "+faststart",
                        str(preview),
                    ]
                )
                break
            except RuntimeError as error:
                if i == len(routes) - 1:
                    raise
                attempts.append(
                    {
                        "encoder": route.name,
                        "route": route.id,
                        "render_error": str(error),
                    }
                )
                mark_route_failed(route, calibration, error)
        preview.replace(target)
    return {
        "output": str(target),
        "purpose": "SDR viewing proxy",
        "encoder": route.name,
        "route": route.id,
        "attempts": attempts,
        "calibration": calibration,
    }


def audio_window(args):
    source = args.source.resolve(strict=True)
    if args.start < 0 or args.sample_rate <= 0 or args.channels <= 0:
        raise ValueError("Use a nonnegative start and positive sample rate and channel count")
    if args.stream is not None and args.stream < 0:
        raise ValueError("Use a nonnegative source stream index")
    # Quantize once to the mix sample grid, with half-sample ties rounding up.
    half_sample = Fraction(1, 2)
    start = math.floor(args.start * args.sample_rate + half_sample)
    count = args.samples
    if count is None:
        count = math.floor(args.duration * args.sample_rate + half_sample)
    if count <= 0:
        raise ValueError("The requested window must contain at least one sample frame")
    target = output_path(args.output, [source], ".wav")
    stream = "0:a:0" if args.stream is None else f"0:{args.stream}"
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        raw = Path(stage) / "window.f32"
        ready = Path(stage) / "window.wav"
        trim = f"atrim=start_sample={start}:end_sample={start + count}"
        transcode(
            [
                "-i", str(source), "-map", stream, "-vn", "-sn", "-dn",
                "-af", f"aresample={args.sample_rate},{trim}",
                "-ac", str(args.channels), "-c:a", "pcm_f32le", "-f", "f32le", str(raw),
            ]
        )
        frames, partial_bytes = divmod(raw.stat().st_size, args.channels * 4)
        if partial_bytes or frames != count:
            raise ValueError(
                f"Audio window at sample {start} requested {count} sample frames, got {frames}"
            )
        transcode(
            [
                "-f", "f32le", "-ar", str(args.sample_rate), "-ac", str(args.channels),
                "-i", str(raw), "-c:a", "copy", str(ready),
            ]
        )
        ready.replace(target)
    return {
        "output": str(target),
        "start_sample": start,
        "sample_frames": count,
        "sample_rate": args.sample_rate,
        "channels": args.channels,
    }


_INVALID_COMMON_COLOR = {"", "unknown", "unspecified", "reserved", "n/a", "none", "0"}
_INVALID_CICP_COLOR = _INVALID_COMMON_COLOR | {"2", "3"}


_CICP_NAMES = {
    "color_range": {"1": "tv", "2": "pc"},
    "color_space": {"0": "gbr", "1": "bt709", "4": "fcc", "5": "bt470bg", "6": "smpte170m",
                    "7": "smpte240m", "9": "bt2020nc", "10": "bt2020c"},
    "color_transfer": {"1": "bt709", "4": "gamma22", "5": "gamma28", "6": "smpte170m", "7": "smpte240m",
                       "8": "linear", "13": "iec61966-2-1", "14": "bt2020-10", "15": "bt2020-12",
                       "16": "smpte2084", "18": "arib-std-b67"},
    "color_primaries": {"1": "bt709", "4": "bt470m", "5": "bt470bg", "6": "smpte170m", "7": "smpte240m",
                        "8": "film", "9": "bt2020", "11": "smpte431", "12": "smpte432"},
    "chroma_location": {"1": "left", "2": "center", "3": "topleft", "4": "top", "5": "bottomleft", "6": "bottom"},
}
_BT709_NAMES = {"bt709", "1"}


def _color_args(video, *, default_hd_bt709=False):
    """Build safe FFmpeg color signaling flags, stripping reserved/unset codes like 0 or 2 that crash x264.

    Numeric PyAV codes are normalized to FFmpeg names. For HD SDR sources whose present CICP fields are
    all BT.709 (or absent), ``default_hd_bt709`` fills each missing field with BT.709 individually so players
    never guess BT.601 and shift colors.
    """
    args = []
    present = {}
    pix_fmt = str(video.get("pix_fmt") or "").lower()
    is_yuv = not pix_fmt or "yuv" in pix_fmt or "nv12" in pix_fmt or "p010" in pix_fmt
    has_cicp = False
    for key, flag, invalid in (
        ("color_range", "-color_range", _INVALID_COMMON_COLOR),
        ("color_space", "-colorspace", _INVALID_CICP_COLOR | ({"rgb", "gbr"} if is_yuv else set())),
        ("color_transfer", "-color_trc", _INVALID_CICP_COLOR),
        ("color_primaries", "-color_primaries", _INVALID_CICP_COLOR),
        ("chroma_location", "-chroma_sample_location", _INVALID_COMMON_COLOR),
    ):
        value = video.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text.lower() in invalid:
            continue
        text = _CICP_NAMES.get(key, {}).get(text, text)
        args.extend([flag, text])
        present[key] = text.lower()
        if key in {"color_space", "color_transfer", "color_primaries"}:
            has_cicp = True
    if default_hd_bt709:
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        cicp = [present[k] for k in ("color_space", "color_transfer", "color_primaries") if k in present]
        if max(width, height) >= 720 and all(v in _BT709_NAMES for v in cicp):
            if "color_range" not in present:
                args.extend(["-color_range", "tv"])
            for key, flag in (("color_space", "-colorspace"), ("color_transfer", "-color_trc"),
                              ("color_primaries", "-color_primaries")):
                if key not in present:
                    args.extend([flag, "bt709"])
    return args


def _setparams_filter(color_tags):
    """Build an FFmpeg ``setparams=...`` filter mirroring validated color tags onto frame metadata."""
    mapping = {
        "-color_range": "range",
        "-colorspace": "colorspace",
        "-color_trc": "color_trc",
        "-color_primaries": "color_primaries",
    }
    parts = []
    i = 0
    while i + 1 < len(color_tags):
        key = mapping.get(color_tags[i])
        if key:
            parts.append(f"{key}={color_tags[i + 1]}")
        i += 2
    return f"setparams={':'.join(parts)}" if parts else ""


def _has_invalid_color_tags(video):
    for key in ("color_space", "color_transfer", "color_primaries"):
        value = video.get(key)
        if value is not None and str(value).strip().lower() in _INVALID_CICP_COLOR:
            return True
    return False


def _normalize_video_profile(profile):
    if not profile:
        return None
    text = str(profile).strip().lower()
    if "main 10" in text or "main10" in text:
        return "main10"
    if "constrained baseline" in text or "baseline" in text:
        return "baseline"
    if "high 10" in text or "high10" in text:
        return "high10"
    if "high" in text:
        return "high"
    if "main" in text:
        return "main"
    return None


def _format_video_level(level, codec_name="h264"):
    if level in (None, "", 0, -99):
        return None
    try:
        val = int(level)
        if val <= 0:
            return None
        if codec_name == "hevc":
            # HEVC level_idc is 30 * level (e.g. 93 -> 3.1, 120 -> 4.0, 150 -> 5.0)
            if val >= 30:
                major = val // 30
                minor = (val % 30) // 3
                return f"{major}.{minor}"
            return str(val)
        if val >= 10:
            return f"{val // 10}.{val % 10}"
        return str(val)
    except (TypeError, ValueError):
        text = str(level).strip()
        return text if re.fullmatch(r"\d+(?:\.\d+)?", text) else None


def _inspect_concat_clip(source):
    """Inspect container, H.264 profile/level/SPS-PPS extradata, color and audio for smart concat."""
    import av

    info = metadata(source)
    video_meta = next(
        (s for s in info["streams"] if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")),
        None,
    )
    if not video_meta:
        raise ValueError(f"No video stream in {source}")
    audio_meta = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    extradata_sha = None
    level_val = video_meta.get("level")
    profile_val = video_meta.get("profile")
    timescale = None
    nb_frames = video_meta.get("nb_frames")
    with av.open(str(source)) as container:
        vstream = container.streams.video[0]
        vcc = vstream.codec_context
        if getattr(vcc, "extradata", None):
            extradata_sha = hashlib.sha256(bytes(vcc.extradata)).hexdigest()
        if not profile_val and getattr(vcc, "profile", None):
            profile_val = str(vcc.profile)
        if level_val in (None, -99):
            raw_lvl = getattr(vcc, "level", None)
            if raw_lvl is not None and raw_lvl > 0:
                level_val = int(raw_lvl)
        if vstream.time_base and vstream.time_base.numerator == 1:
            timescale = int(vstream.time_base.denominator)
        if not nb_frames:
            nb_frames = vstream.frames or sum(1 for _ in container.decode(vstream))
    fps = video_meta.get("fps") or _parse_rate(video_meta.get("avg_frame_rate")) or _parse_rate(video_meta.get("r_frame_rate"))
    duration = float(video_meta.get("duration") or info["format"].get("duration") or 0)
    color_args = _color_args(video_meta, default_hd_bt709=False)
    has_valid_color = "-colorspace" in color_args and "-color_primaries" in color_args and "-color_trc" in color_args
    cname = video_meta.get("codec_name")
    return {
        "source": source,
        "size_bytes": source.stat().st_size,
        "codec_name": cname,
        "profile": _normalize_video_profile(profile_val),
        "raw_profile": profile_val,
        "level": _format_video_level(level_val, cname),
        "width": int(video_meta["width"]),
        "height": int(video_meta["height"]),
        "pix_fmt": video_meta.get("pix_fmt") or "yuv420p",
        "fps": fps,
        "avg_frame_rate": video_meta.get("avg_frame_rate"),
        "timescale": timescale,
        "extradata_sha256": extradata_sha,
        "color_args": color_args,
        "has_valid_color": has_valid_color,
        "has_invalid_color": _has_invalid_color_tags(video_meta),
        "bit_rate": probe_source_bitrate_bps(info, source, video_meta),
        "nb_frames": int(nb_frames),
        "duration": duration,
        "has_audio": audio_meta is not None,
        "audio_codec": audio_meta.get("codec_name") if audio_meta else None,
        "audio_sample_rate": int(audio_meta["sample_rate"]) if audio_meta and audio_meta.get("sample_rate") else None,
        "audio_channels": int(audio_meta["channels"]) if audio_meta and audio_meta.get("channels") else None,
        "video_meta": video_meta,
    }


def _clip_mismatch_reasons(clip, anchor):
    reasons = []
    if clip["codec_name"] != anchor["codec_name"]:
        reasons.append(f"codec:{clip['codec_name']}!={anchor['codec_name']}")
    if (clip["width"], clip["height"]) != (anchor["width"], anchor["height"]):
        reasons.append(f"size:{clip['width']}x{clip['height']}!={anchor['width']}x{anchor['height']}")
    if clip["pix_fmt"] != anchor["pix_fmt"]:
        reasons.append(f"pix_fmt:{clip['pix_fmt']}!={anchor['pix_fmt']}")
    if clip["profile"] != anchor["profile"]:
        reasons.append(f"profile:{clip['profile']}!={anchor['profile']}")
    if clip["level"] != anchor["level"]:
        reasons.append(f"level:{clip['level']}!={anchor['level']}")
    if clip["fps"] and anchor["fps"] and abs(clip["fps"] - anchor["fps"]) > 0.05:
        reasons.append(f"fps:{clip['fps']:.3f}!={anchor['fps']:.3f}")
    if clip["has_invalid_color"] and anchor["has_valid_color"]:
        reasons.append("invalid_color_tags")
    elif clip["color_args"] != anchor["color_args"]:
        reasons.append("color_tags_mismatch")
    if clip["extradata_sha256"] and anchor["extradata_sha256"] and clip["extradata_sha256"] != anchor["extradata_sha256"]:
        reasons.append("sps_pps_extradata_mismatch")
    if clip["has_audio"] != anchor["has_audio"]:
        reasons.append("audio_presence_mismatch")
    elif clip["has_audio"] and (
        clip["audio_codec"] != anchor["audio_codec"]
        or clip["audio_sample_rate"] != anchor["audio_sample_rate"]
        or clip["audio_channels"] != anchor["audio_channels"]
    ):
        reasons.append("audio_spec_mismatch")
    return reasons


def _verify_decoded_video(path, expected_frames, expected_shape):
    """Decode every frame with PyAV to prove clean seam playback without SPS/PPS corruption."""
    import av

    count = 0
    shape = None
    try:
        with av.open(str(path)) as container:
            if not container.streams.video:
                return False, 0, None
            stream = container.streams.video[0]
            shape = (stream.codec_context.width, stream.codec_context.height)
            for frame in container.decode(stream):
                if frame.width != expected_shape[0] or frame.height != expected_shape[1]:
                    return False, count, (frame.width, frame.height)
                count += 1
    except Exception:
        return False, count, shape
    return (count == expected_frames and shape == expected_shape), count, shape


def _write_concat_list(list_path, paths):
    lines = []
    for path in paths:
        escaped = str(path.resolve()).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _join_stream_copy(paths, destination, stage, *, annexb=False, codec_name="h264"):
    tag_args = ["-tag:v", "hvc1"] if codec_name == "hevc" else []
    if not annexb:
        list_file = stage / "concat-mp4.txt"
        _write_concat_list(list_file, paths)
        transcode(
            [
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                "-c", "copy", *tag_args, "-movflags", "+faststart", str(destination),
            ],
            stage,
        )
        return
    # MPEG-TS Annex-B remux injects in-band VPS/SPS/PPS at every IDR without re-encoding pixels!
    bsf = "hevc_mp4toannexb" if codec_name == "hevc" else "h264_mp4toannexb"
    ts_files = []
    has_audio = False
    for idx, src in enumerate(paths):
        ts_path = stage / f"part-{idx:03d}.ts"
        probe = metadata(src)
        clip_audio = any(s["codec_type"] == "audio" for s in probe["streams"])
        has_audio = has_audio or clip_audio
        args = ["-i", str(src), "-map", "0:v:0", "-c:v", "copy", "-bsf:v", bsf]
        if clip_audio:
            args += ["-map", "0:a:0", "-c:a", "copy"]
        else:
            args += ["-an"]
        args += ["-f", "mpegts", str(ts_path)]
        transcode(args, stage)
        ts_files.append(ts_path)
    list_file = stage / "concat-ts.txt"
    _write_concat_list(list_file, ts_files)
    mux_args = ["-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", *tag_args]
    if has_audio:
        mux_args += ["-bsf:a", "aac_adtstoasc"]
    mux_args += ["-movflags", "+faststart", str(destination)]
    transcode(mux_args, stage)


def concat(args):
    """Join local MP4 clips (HEVC or H.264) with zero re-encoding when compatible, or re-encode ONLY mismatched clips to anchor spec."""
    sources = [Path(p).resolve(strict=True) for p in args.sources]
    if len(sources) < 2:
        raise ValueError("concat requires at least two input video files")
    target = output_path(args.output, sources)
    clips = [_inspect_concat_clip(src) for src in sources]
    anchor_index = getattr(args, "anchor", None)
    if anchor_index is not None:
        if not 0 <= anchor_index < len(clips):
            raise ValueError(f"--anchor must be between 0 and {len(clips) - 1}")
    else:
        # Prefer valid explicit color tags, largest matching spec group, HEVC/High profile, longer duration.
        spec_counts = {}
        for c in clips:
            key = (c["codec_name"], c["profile"], c["level"], c["width"], c["height"], c["pix_fmt"])
            spec_counts[key] = spec_counts.get(key, 0) + 1
        def anchor_score(idx):
            c = clips[idx]
            key = (c["codec_name"], c["profile"], c["level"], c["width"], c["height"], c["pix_fmt"])
            return (
                1 if c["has_valid_color"] and not c["has_invalid_color"] else 0,
                spec_counts[key],
                1 if c["codec_name"] == "hevc" else 0,
                1 if c["profile"] in {"high", "main", "main10"} else 0,
                c["duration"],
            )
        anchor_index = max(range(len(clips)), key=anchor_score)

    anchor = clips[anchor_index]
    anchor_codec = "hevc" if anchor["codec_name"] == "hevc" else "h264"
    expected_shape = (anchor["width"], anchor["height"])
    anchor_color = list(anchor["color_args"]) or _color_args(anchor["video_meta"], default_hd_bt709=True)
    target_fps = anchor["fps"] or 24.0
    fps_str = f"{target_fps:.6f}".rstrip("0").rstrip(".")
    any_audio = any(c["has_audio"] for c in clips)
    target_sr = anchor["audio_sample_rate"] or next((c["audio_sample_rate"] for c in clips if c["audio_sample_rate"]), 48000)
    target_ch = anchor["audio_channels"] or next((c["audio_channels"] for c in clips if c["audio_channels"]), 2)
    target_layout = "mono" if target_ch == 1 else "stereo"
    qmode = validate_quality_mode(getattr(args, "quality_mode", DEFAULT_QUALITY_MODE))
    req_encoder = getattr(args, "encoder", "auto")

    per_clip_reports = []
    used_encoder = "copy"
    with tempfile.TemporaryDirectory(dir=target.parent) as stage_dir:
        stage = Path(stage_dir)
        prepared_paths = []
        prepared_frame_counts = []
        reencoded_count = 0
        for idx, clip in enumerate(clips):
            reasons = [] if idx == anchor_index else _clip_mismatch_reasons(clip, anchor)
            if not reasons and (not any_audio or clip["has_audio"]):
                prepared_paths.append(clip["source"])
                prepared_frame_counts.append(clip["nb_frames"])
                per_clip_reports.append({
                    "source": str(clip["source"]),
                    "action": "stream_copy",
                    "reasons": [],
                    "color_sanitized": False,
                    "profile": clip["profile"],
                    "level": clip["level"],
                    "bit_rate": clip["bit_rate"],
                })
                continue
            # Re-encode ONLY this mismatched clip to match the anchor specification (HEVC or H.264) cleanly.
            reencoded_count += 1
            norm_path = stage / f"norm-{idx:03d}.mp4"
            enc_req = req_encoder if (req_encoder == "auto" or encoder_family(req_encoder) == anchor_codec) else "auto"
            clip_routes, _ = encoder_routes(
                enc_req, clip["source"], "picture",
                duration=clip["duration"], quality_mode=qmode, codec=anchor_codec,
            )
            chosen_route = clip_routes[0]
            used_encoder = chosen_route.name
            v_out_args = _with_x265_color_vui(chosen_route.output_args, anchor_color)
            vf_parts = []
            if (clip["width"], clip["height"]) != expected_shape:
                vf_parts.append(f"scale={expected_shape[0]}:{expected_shape[1]}:flags=lanczos+accurate_rnd+full_chroma_int")
            elif _is_10bit_pix_fmt(clip["pix_fmt"]) and not _is_10bit_pix_fmt(anchor["pix_fmt"]):
                vf_parts.append("scale=flags=accurate_rnd+full_chroma_int:sws_dither=ed")
            sp_filter = _setparams_filter(anchor_color)
            if sp_filter:
                vf_parts.append(sp_filter)
            vf_parts.append(f"format={anchor['pix_fmt']}")
            if chosen_route.video_filter:
                vf_parts.append(chosen_route.video_filter.lstrip(","))
            cmd = [*chosen_route.input_args, "-i", str(clip["source"])]
            if any_audio and not clip["has_audio"]:
                cmd += ["-f", "lavfi", "-i", f"anullsrc=r={target_sr}:cl={target_layout}"]
            cmd += ["-map", "0:v:0", "-vf", ",".join(vf_parts)]
            if clip["fps"] and abs(clip["fps"] - target_fps) > 0.05:
                cmd += ["-r", fps_str, "-fps_mode", "cfr"]
            else:
                cmd += ["-fps_mode", "passthrough"]
            cmd += [*v_out_args]
            if anchor_codec == "h264" and anchor["profile"] in {"baseline", "main", "high", "high10"} and "-profile:v" not in v_out_args:
                cmd += ["-profile:v", anchor["profile"]]
            if anchor_codec == "h264" and anchor["level"] and "-level:v" not in v_out_args:
                cmd += ["-level:v", anchor["level"]]
            if anchor["timescale"]:
                cmd += ["-video_track_timescale", str(anchor["timescale"])]
            cmd += [*anchor_color]
            if any_audio:
                if clip["has_audio"]:
                    if (
                        clip["audio_codec"] == "aac"
                        and clip["audio_sample_rate"] == target_sr
                        and clip["audio_channels"] == target_ch
                    ):
                        cmd += ["-map", "0:a:0", "-c:a", "copy"]
                    else:
                        a_br = _smart_audio_bitrate(clip["source"], channels=target_ch, quality_mode=qmode)
                        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", a_br, "-ar", str(target_sr), "-ac", str(target_ch)]
                else:
                    cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"]
            else:
                cmd += ["-an"]
            cmd += ["-movflags", "+faststart", str(norm_path)]
            transcode(cmd, stage)
            norm_frames, _ = _count_rendered_frames(norm_path)
            prepared_paths.append(norm_path)
            prepared_frame_counts.append(norm_frames if norm_frames is not None else clip["nb_frames"])
            per_clip_reports.append({
                "source": str(clip["source"]),
                "action": "reencoded",
                "reasons": reasons or ["add_silent_audio_for_anchor"],
                "color_sanitized": clip["has_invalid_color"],
                "profile": anchor["profile"],
                "level": anchor["level"],
                "bit_rate": clip["bit_rate"],
            })

        expected_frames = sum(prepared_frame_counts)
        joined = stage / "joined.mp4"
        join_method = "mp4_concat_copy"
        _join_stream_copy(prepared_paths, joined, stage, annexb=False, codec_name=anchor_codec)
        ok, decoded_frames, decoded_shape = _verify_decoded_video(joined, expected_frames, expected_shape)
        if not ok and anchor_codec in {"h264", "hevc"}:
            # In-band Annex-B VPS/SPS/PPS join resolves differing parameter-set IDs with ZERO pixel re-encoding of anchor!
            joined_ts = stage / "joined-annexb.mp4"
            _join_stream_copy(prepared_paths, joined_ts, stage, annexb=True, codec_name=anchor_codec)
            ok2, decoded_frames2, decoded_shape2 = _verify_decoded_video(joined_ts, expected_frames, expected_shape)
            if ok2 or decoded_frames2 > decoded_frames:
                joined = joined_ts
                join_method = "annexb_ts_copy"
                ok, decoded_frames, decoded_shape = ok2, decoded_frames2, decoded_shape2
        if not ok:
            raise RuntimeError(
                f"Joined video verification failed: expected {expected_frames} frames at {expected_shape}, "
                f"decoded {decoded_frames} frames at {decoded_shape}"
            )
        joined.replace(target)

    mode = "stream_copy" if reencoded_count == 0 else "minimal_reencode"
    qrep = build_quality_report(
        anchor["bit_rate"], target, quality_mode=qmode,
        encoder="copy" if reencoded_count == 0 else used_encoder,
        route_id="stream_copy" if reencoded_count == 0 else used_encoder,
        stream_copied=(reencoded_count == 0), color_tags=anchor_color,
    )
    return {
        "output": str(target),
        "mode": mode,
        "codec": anchor_codec,
        "quality_mode": qmode,
        "join_method": join_method,
        "anchor_index": anchor_index,
        "reencoded_clips": reencoded_count,
        "stream_copied_clips": len(clips) - reencoded_count,
        "total_frames": decoded_frames,
        "width": expected_shape[0],
        "height": expected_shape[1],
        "size_bytes": target.stat().st_size,
        "input_total_bytes": sum(c["size_bytes"] for c in clips),
        "clips": per_clip_reports,
        "quality_report": qrep,
    }


def _split_route_input_args(input_args):
    """Separate global device options (e.g. -vaapi_device) from per-input decoder flags."""
    global_args, per_input_args = [], []
    i = 0
    while i < len(input_args):
        flag = input_args[i]
        pair = [flag, input_args[i + 1]] if i + 1 < len(input_args) else [flag]
        if flag == "-hwaccel" or flag.startswith("-hwaccel_"):
            per_input_args.extend(pair)
        else:
            global_args.extend(pair)
        i += len(pair)
    return global_args, per_input_args


def _count_rendered_frames(path):
    try:
        import av
    except ImportError:
        probe = metadata(path)
        video = next((s for s in probe["streams"] if s["codec_type"] == "video"), None)
        if not video:
            return 0, None
        nb = video.get("nb_frames")
        if nb is not None and str(nb).isdigit():
            return int(nb), (video.get("width"), video.get("height"))
        return None, (video.get("width"), video.get("height"))
    with av.open(str(path)) as container:
        if not container.streams.video:
            return 0, None
        stream = container.streams.video[0]
        count = stream.frames or sum(1 for _ in container.decode(stream))
        return count, (stream.codec_context.width, stream.codec_context.height)


def _probe_source_keyframes(source):
    """Return (codec_name, nb_frames, timescale, keyframe_indices, unit, pts_list) via PyAV packet demux."""
    try:
        import av
    except ImportError:
        return None
    with av.open(str(source)) as container:
        if not container.streams.video:
            return None
        vstream = container.streams.video[0]
        cname = vstream.codec_context.name
        if cname not in {"h264", "hevc"}:
            return None
        unit = vstream.time_base
        if not unit or unit <= 0:
            return None
        timescale = int(unit.denominator) if unit.numerator == 1 else None
        pkt_rows = []
        for pkt in container.demux(vstream):
            if pkt.dts is None or pkt.pts is None:
                continue
            pkt_rows.append((int(pkt.pts), bool(pkt.is_keyframe)))
    if len(pkt_rows) < 2:
        return None
    pkt_rows.sort(key=lambda item: item[0])
    pts = [row[0] for row in pkt_rows]
    # Reject duplicate presentation timestamps (ambiguous frame mapping).
    if any(pts[i] <= pts[i - 1] for i in range(1, len(pts))):
        return None
    keyframes = [idx for idx, (_, is_kf) in enumerate(pkt_rows) if is_kf]
    if not keyframes:
        return None
    return cname, len(pts), timescale, keyframes, unit, pts


def _try_smart_cut_assemble(
    clips, *, probes, shape, fps_expr, expected_duration, total_frames,
    audio_path, color, route, faststart, quality_mode, stage,
):
    """Stream-copy untouched full GOPs and re-encode ONLY non-keyframe partial GOP edges, verified frame-exact."""
    source_info = {}
    common_codec = None
    common_pix = None
    common_timescale = None
    for clip in clips:
        src = clip["source"]
        if src not in source_info:
            videos = [
                s for s in probes[src]["streams"]
                if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
            ]
            vinfo = videos[clip["video_stream"]]
            if vinfo.get("is_vfr"):
                return None
            kf_data = _probe_source_keyframes(src)
            if kf_data is None:
                return None
            cname, nb_frames, timescale, kfs, unit, pts = kf_data
            if common_codec is None:
                common_codec = cname
                common_pix = vinfo.get("pix_fmt") or "yuv420p"
                common_timescale = timescale
            elif cname != common_codec or (vinfo.get("pix_fmt") or "yuv420p") != common_pix:
                return None
            source_info[src] = {
                "codec": cname,
                "nb_frames": nb_frames,
                "timescale": timescale,
                "keyframes": kfs,
                "unit": unit,
                "pts": pts,
                "video_stream": clip["video_stream"],
            }

    if common_codec not in {"hevc", "h264"}:
        return None
    # Ensure partial-GOP edge encoder matches the untouched stream codec!
    edge_route = route
    if edge_route.codec_family != common_codec:
        edge_routes, _ = encoder_routes(
            "auto", clips[0]["source"], "picture",
            duration=3.0, quality_mode=quality_mode, codec=common_codec,
        )
        edge_route = edge_routes[0]

    tag_args = ["-tag:v", "hvc1"] if common_codec == "hevc" else []
    v_out_args = _with_x265_color_vui(edge_route.output_args, color)
    sp_filter = _setparams_filter(color)
    sp_prefix = f"{sp_filter}," if sp_filter else ""
    parts = []
    copied_frames = 0
    reencoded_frames = 0

    def render_edge(src, v_idx, f0, f1, out_path):
        global_in, per_in = _split_route_input_args(edge_route.input_args)
        vf = (
            f"trim=start_frame={f0}:end_frame={f1},"
            f"setpts=PTS-STARTPTS,fps={fps_expr},{sp_prefix}format={common_pix}"
            + (f",{edge_route.video_filter.lstrip(',')}" if edge_route.video_filter else "")
        )
        cmd = [
            "-abort_on", "empty_output", *global_in, *per_in, "-i", str(src),
            "-map", f"0:v:{v_idx}", "-an", "-vf", vf,
            "-r", fps_expr, "-fps_mode", "cfr",
            *v_out_args, *color,
            *(["-video_track_timescale", str(common_timescale)] if common_timescale else []),
            str(out_path),
        ]
        transcode(cmd, stage)
        cnt, _ = _count_rendered_frames(out_path)
        return cnt == (f1 - f0)

    def copy_gops(src, v_idx, k0, k1, info, out_path):
        nb = info["nb_frames"]
        pts = info["pts"]
        unit = info["unit"]
        if k0 == 0 and k1 == nb:
            cmd = ["-i", str(src), "-map", f"0:v:{v_idx}", "-an", "-c:v", "copy", *tag_args, str(out_path)]
        else:
            # -noaccurate_seek snaps to the last IDR <= t0, so add +2ms epsilon to land cleanly on k0!
            t0 = max(0.0, float((pts[k0] - pts[0]) * unit) + (0.002 if k0 > 0 else 0.0))
            cmd = ["-noaccurate_seek", "-ss", f"{t0:.6f}", "-i", str(src), "-map", f"0:v:{v_idx}", "-an"]
            if k1 < nb:
                dur_s = float((pts[k1] - pts[k0]) * unit) - 0.002
                if dur_s <= 0:
                    return False
                cmd += ["-t", f"{dur_s:.6f}"]
            cmd += ["-c:v", "copy", *tag_args, str(out_path)]
        transcode(cmd, stage)
        cnt, _ = _count_rendered_frames(out_path)
        return cnt == (k1 - k0)

    for cidx, clip in enumerate(clips):
        src = clip["source"]
        info = source_info[src]
        f0, f1 = clip["start_frame"], clip["end_frame"]
        kfs = info["keyframes"]
        nb = info["nb_frames"]
        v_idx = clip["video_stream"]

        # Partition [f0, f1) into [f0, k_start) edge + [k_start, k_end) stream copy + [k_end, f1) edge.
        k_start = next((k for k in kfs if k >= f0), None)
        k_end = nb if f1 == nb else next((k for k in reversed(kfs) if k <= f1), None)
        can_copy_mid = (
            k_start is not None and k_end is not None and k_end > k_start
            and (k_end - k_start) >= 24
        )
        if not can_copy_mid:
            edge_p = stage / f"sc-{cidx:03d}-full.mp4"
            if not render_edge(src, v_idx, f0, f1, edge_p):
                return None
            parts.append(edge_p)
            reencoded_frames += f1 - f0
            continue

        if f0 < k_start:
            head_p = stage / f"sc-{cidx:03d}-head.mp4"
            if not render_edge(src, v_idx, f0, k_start, head_p):
                return None
            parts.append(head_p)
            reencoded_frames += k_start - f0

        mid_p = stage / f"sc-{cidx:03d}-copy.mp4"
        if not copy_gops(src, v_idx, k_start, k_end, info, mid_p):
            return None
        parts.append(mid_p)
        copied_frames += k_end - k_start

        if k_end < f1:
            tail_p = stage / f"sc-{cidx:03d}-tail.mp4"
            if not render_edge(src, v_idx, k_end, f1, tail_p):
                return None
            parts.append(tail_p)
            reencoded_frames += f1 - k_end

    # Only use Smart-Cut when it actually saved meaningful re-encoding work.
    if copied_frames == 0:
        return None

    joined_video = stage / "sc-video.mp4"
    if len(parts) == 1:
        joined_video = parts[0]
        join_method = "single_part_copy"
    else:
        join_method = "mp4_concat_copy"
        _join_stream_copy(parts, joined_video, stage, annexb=False, codec_name=common_codec)
        ok, dec_frames, dec_shape = _verify_decoded_video(joined_video, total_frames, shape)
        if not ok:
            joined_ts = stage / "sc-video-annexb.mp4"
            _join_stream_copy(parts, joined_ts, stage, annexb=True, codec_name=common_codec)
            ok2, dec_frames2, dec_shape2 = _verify_decoded_video(joined_ts, total_frames, shape)
            if not ok2:
                return None
            joined_video = joined_ts
            join_method = "annexb_ts_copy"
        elif dec_frames != total_frames or dec_shape != shape:
            return None

    if len(parts) == 1:
        ok, dec_frames, dec_shape = _verify_decoded_video(joined_video, total_frames, shape)
        if not ok:
            return None

    out_ready = stage / "sc-final.mp4"
    if audio_path is not None:
        a_br = _smart_audio_bitrate(audio_path, quality_mode=quality_mode)
        transcode(
            [
                "-i", str(joined_video), "-i", str(audio_path),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", *tag_args,
                "-c:a", "aac", "-b:a", a_br, "-ar", "48000",
                "-af", f"apad,atrim=duration={float(expected_duration):.9f}",
                *(["-movflags", "+faststart"] if faststart else []),
                str(out_ready),
            ],
            stage,
        )
    else:
        if faststart:
            transcode(["-i", str(joined_video), "-c", "copy", *tag_args, "-movflags", "+faststart", str(out_ready)], stage)
        else:
            shutil.copyfile(joined_video, out_ready)

    return {
        "result_path": out_ready,
        "codec": common_codec,
        "encoder": "copy" if reencoded_frames == 0 else edge_route.name,
        "route_id": "stream_copy" if reencoded_frames == 0 else edge_route.id,
        "join_method": join_method,
        "copied_frames": copied_frames,
        "reencoded_frames": reencoded_frames,
        "copied_ratio": copied_frames / max(1, total_frames),
    }


def assemble(args):
    """Join frame-exact SDR clip intervals via GOP-boundary Smart-Cut (when lossless-eligible) or native YUV420P HEVC/H.264 filter graph."""
    from media_index import source_stamp

    plan_path = args.plan.resolve(strict=True)
    raw_plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    raw_clips = raw_plan["clips"] if isinstance(raw_plan, dict) and "clips" in raw_plan else raw_plan
    if not isinstance(raw_clips, list) or not raw_clips:
        raise ValueError("Assemble plan must contain a nonempty clips list")

    clips = []
    deps = [plan_path]
    input_stamps = {plan_path: source_stamp(plan_path)}
    for idx, entry in enumerate(raw_clips, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"Clip {idx} must be a JSON object")
        src_raw = entry.get("source")
        start_f = entry.get("start_frame")
        end_f = entry.get("end_frame")
        v_stream = entry.get("video_stream", 0)
        if not isinstance(src_raw, str) or not src_raw.strip():
            raise ValueError(f"Clip {idx} requires a source path")
        if (
            type(start_f) is not int
            or type(end_f) is not int
            or start_f < 0
            or end_f <= start_f
        ):
            raise ValueError(f"Clip {idx} requires integer 0 <= start_frame < end_frame")
        if type(v_stream) is not int or v_stream < 0:
            raise ValueError(f"Clip {idx} requires a nonnegative integer video_stream")
        src_path = Path(src_raw)
        if not src_path.is_absolute():
            src_path = plan_path.parent / src_path
        src_path = src_path.resolve(strict=True)
        if src_path not in input_stamps:
            input_stamps[src_path] = source_stamp(src_path)
            deps.append(src_path)
        clips.append({
            "source": src_path,
            "start_frame": start_f,
            "end_frame": end_f,
            "video_stream": v_stream,
        })

    audio_path = None
    if args.audio:
        audio_path = args.audio.resolve(strict=True)
        deps.append(audio_path)
        input_stamps[audio_path] = source_stamp(audio_path)

    ass_path = None
    if args.ass:
        ass_path = args.ass.resolve(strict=True)
        if ass_path.suffix.lower() not in {".ass", ".ssa"}:
            raise ValueError("Provide ASS or SSA subtitles")
        deps.append(ass_path)
        input_stamps[ass_path] = source_stamp(ass_path)

    target = output_path(args.output, deps)

    probes = {}
    shape = None
    primary_probe = None
    primary_video = None
    for clip in clips:
        src = clip["source"]
        if src not in probes:
            probes[src] = metadata(src)
        probe = probes[src]
        videos = [
            s for s in probe["streams"]
            if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
        ]
        if clip["video_stream"] >= len(videos):
            raise ValueError(f"Missing video stream {clip['video_stream']} in {src}")
        vinfo = videos[clip["video_stream"]]
        if str(vinfo.get("color_transfer")) in {"smpte2084", "arib-std-b67", "16", "18"}:
            raise ValueError(f"Native 8-bit yuv420p assemble requires SDR input: {src}")
        dims = (vinfo.get("width"), vinfo.get("height"))
        if not dims[0] or not dims[1]:
            raise ValueError(f"Unknown picture dimensions in {src}")
        if shape is None:
            shape = dims
            primary_probe = probe
            primary_video = vinfo
        elif dims != shape:
            raise ValueError(f"Clip dimensions {dims} do not match primary {shape}: {src}")

    if args.fps:
        fps = Fraction(str(args.fps))
    else:
        rate_str = primary_video.get("avg_frame_rate") or primary_video.get("r_frame_rate") or "0/0"
        if rate_str in {"0/0", "0", ""}:
            rate_str = primary_video.get("r_frame_rate") or "0/0"
        if rate_str in {"0/0", "0", ""}:
            raise ValueError("Could not determine picture frame rate; pass --fps")
        fps = Fraction(str(rate_str))
    if not 0 < fps <= 240:
        raise ValueError("Invalid picture frame rate")
    fps_expr = f"{fps.numerator}/{fps.denominator}" if fps.denominator != 1 else str(fps.numerator)

    total_frames = sum(clip["end_frame"] - clip["start_frame"] for clip in clips)
    expected_duration = Fraction(total_frames, 1) / fps
    faststart = not getattr(args, "no_faststart", False)
    quality_mode = validate_quality_mode(getattr(args, "quality_mode", DEFAULT_QUALITY_MODE))
    explicit_codec = getattr(args, "codec", None)
    req_codec = validate_codec(explicit_codec) if explicit_codec is not None else DEFAULT_CODEC
    no_smart_cut = bool(getattr(args, "no_smart_cut", False))
    workload = "subtitle-export" if ass_path else "picture"
    routes, calibration = encoder_routes(
        args.encoder,
        clips[0]["source"],
        workload,
        duration=float(expected_duration),
        video_index=primary_video["index"],
        media=primary_probe,
        faststart=faststart,
        quality_mode=quality_mode,
        codec=req_codec,
    )
    color = _color_args(primary_video, default_hd_bt709=True)
    primary_bps = probe_source_bitrate_bps(primary_probe, clips[0]["source"], primary_video)
    any_10bit = any(
        _is_10bit_pix_fmt(
            [s for s in probes[c["source"]]["streams"] if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")][c["video_stream"]].get("pix_fmt")
        )
        for c in clips
    )

    def verify_inputs():
        for path, stamp in input_stamps.items():
            if source_stamp(path) != stamp:
                raise ValueError(f"Assemble input changed during rendering: {path}")

    ff_exe = ffmpeg()
    attempts = []
    smart_cut_info = None
    with tempfile.TemporaryDirectory(dir=target.parent) as stage_dir:
        stage = Path(stage_dir)
        if ass_path is not None:
            shutil.copyfile(ass_path, stage / "subtitle.ass")
        result = stage / "assembled.mp4"

        # Layer 1 fast path: keyframe-boundary Smart-Cut + stream copy when no pixels are modified!
        primary_src_codec = str(primary_video.get("codec_name") or "").lower()
        codec_allows_smart_cut = (
            explicit_codec is None
            or explicit_codec == "auto"
            or validate_codec(explicit_codec) == primary_src_codec
        )
        if not no_smart_cut and ass_path is None and args.fps is None and codec_allows_smart_cut:
            try:
                smart_cut_info = _try_smart_cut_assemble(
                    clips,
                    probes=probes,
                    shape=shape,
                    fps_expr=fps_expr,
                    expected_duration=expected_duration,
                    total_frames=total_frames,
                    audio_path=audio_path,
                    color=color,
                    route=routes[0],
                    faststart=faststart,
                    quality_mode=quality_mode,
                    stage=stage,
                )
            except (OSError, RuntimeError, ValueError):
                smart_cut_info = None

        if smart_cut_info is not None:
            result = smart_cut_info["result_path"]
            route = routes[0]
        else:
            sp_filter = _setparams_filter(color)
            sp_prefix = f"{sp_filter}," if sp_filter else ""
            for i, route in enumerate(routes):
                preserve_10bit = "yuv420p10le" in route.output_args or "p010le" in route.output_args
                target_fmt = "yuv420p10le" if preserve_10bit else "yuv420p"
                dither = "scale=flags=accurate_rnd+full_chroma_int:sws_dither=ed," if (any_10bit and not preserve_10bit) else ""
                global_in, per_in = _split_route_input_args(route.input_args)
                input_flags = [*global_in]
                graph = []
                for idx, clip in enumerate(clips):
                    input_flags.extend([*per_in, "-i", str(clip["source"])])
                    out_lbl = "joined" if len(clips) == 1 else f"v{idx}"
                    graph.append(
                        f"[{idx}:v:{clip['video_stream']}]"
                        f"trim=start_frame={clip['start_frame']}:end_frame={clip['end_frame']},"
                        f"setpts=PTS-STARTPTS,fps={fps_expr},{sp_prefix}{dither}format={target_fmt}[{out_lbl}]"
                    )
                if len(clips) > 1:
                    inputs_cat = "".join(f"[v{idx}]" for idx in range(len(clips)))
                    graph.append(f"{inputs_cat}concat=n={len(clips)}:v=1:a=0[joined]")

                cur_lbl = "joined"
                if ass_path is not None:
                    graph.append(subtitle_overlay_graph(cur_lbl, "subtitled", "subtitle.ass", ffmpeg_exe=ff_exe, tag="asm", is_10bit=preserve_10bit))
                    cur_lbl = "subtitled"
                if route.video_filter:
                    graph.append(f"[{cur_lbl}]{route.video_filter.lstrip(',')}[vout]")
                    cur_lbl = "vout"
                v_map = f"[{cur_lbl}]"

                audio_flags = ["-an"]
                if audio_path is not None:
                    audio_idx = len(clips)
                    input_flags.extend(["-i", str(audio_path)])
                    a_br = _smart_audio_bitrate(audio_path, quality_mode=quality_mode)
                    audio_flags = [
                        "-map",
                        f"{audio_idx}:a:0",
                        "-c:a",
                        "aac",
                        "-b:a",
                        a_br,
                        "-ar",
                        "48000",
                        "-af",
                        f"apad,atrim=duration={float(expected_duration):.9f}",
                    ]

                try:
                    transcode(
                        [
                            "-abort_on",
                            "empty_output",
                            *input_flags,
                            "-filter_complex_threads",
                            "4",
                            "-filter_complex",
                            ";".join(graph),
                            "-map",
                            v_map,
                            *audio_flags,
                            "-r",
                            fps_expr,
                            "-fps_mode",
                            "cfr",
                            *_with_x265_color_vui(route.output_args, color),
                            *color,
                            *(["-movflags", "+faststart"] if faststart else []),
                            str(result),
                        ],
                        stage,
                    )
                    break
                except RuntimeError as error:
                    if i == len(routes) - 1:
                        raise
                    attempts.append(
                        {
                            "encoder": route.name,
                            "route": route.id,
                            "render_error": str(error),
                        }
                    )
                    mark_route_failed(route, calibration, error)

        verify_inputs()
        observed_frames, observed_shape = _count_rendered_frames(result)
        if observed_shape != shape:
            raise ValueError(f"Assembled dimensions {observed_shape} did not match {shape}")
        if observed_frames is not None and observed_frames != total_frames:
            raise ValueError(
                f"Assembled frame count {observed_frames} did not match planned {total_frames}"
            )
        if audio_path is not None:
            rendered_meta = metadata(result, use_cache=False)
            if not any(s["codec_type"] == "audio" for s in rendered_meta["streams"]):
                raise ValueError("Assembled output is missing the requested audio stream")
        result.replace(target)

    used_encoder = smart_cut_info["encoder"] if smart_cut_info else route.name
    used_route_id = smart_cut_info["route_id"] if smart_cut_info else route.id
    qrep = build_quality_report(
        primary_bps, target, quality_mode=quality_mode, encoder=used_encoder, route_id=used_route_id,
        calibration=calibration,
        stream_copied=(smart_cut_info is not None and smart_cut_info["reencoded_frames"] == 0),
        color_tags=color,
        smart_cut_copied_ratio=(smart_cut_info["copied_ratio"] if smart_cut_info else None),
    )
    return {
        "output": str(target),
        "pipeline": "smart_cut_gop_copy" if smart_cut_info else "native_yuv420p_filter_complex",
        "codec": smart_cut_info["codec"] if smart_cut_info else route.codec_family,
        "quality_mode": quality_mode,
        "clips": len(clips),
        "total_frames": total_frames,
        "fps": fps_expr,
        "duration_seconds": float(expected_duration),
        "width": shape[0],
        "height": shape[1],
        "encoder": used_encoder,
        "route": used_route_id,
        **({
            "smart_cut": {
                "join_method": smart_cut_info["join_method"],
                "copied_frames": smart_cut_info["copied_frames"],
                "reencoded_frames": smart_cut_info["reencoded_frames"],
                "copied_ratio": round(smart_cut_info["copied_ratio"], 4),
            }
        } if smart_cut_info else {}),
        "audio": "aac" if audio_path is not None else "none",
        "subtitles": str(ass_path) if ass_path is not None else None,
        "attempts": attempts,
        "calibration": calibration,
        "quality_report": qrep,
    }


def remux(args):
    sources = [args.source.resolve(strict=True), args.audio.resolve(strict=True)]
    target = output_path(args.output, sources)
    videos = [
        stream
        for stream in metadata(sources[0])["streams"]
        if stream["codec_type"] == "video"
    ]
    if not videos or any(not stream.get("duration") for stream in videos):
        raise ValueError("Could not determine the picture duration for this remux")
    duration = max(float(stream["duration"]) for stream in videos)
    a_br = _smart_audio_bitrate(sources[1])
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        ready = Path(stage) / "delivery.mp4"
        # Keep subtitles/chapters and all video packets. Fill a shorter final mix with silence.
        transcode(
            [
                "-i",
                str(sources[0]),
                "-i",
                str(sources[1]),
                "-map",
                "0:v",
                "-map",
                "1:a:0",
                "-map",
                "0:s?",
                "-map_chapters",
                "0",
                "-map_metadata",
                "0",
                "-c",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                a_br,
                "-af",
                f"apad,atrim=duration={duration}",
                "-movflags",
                "+faststart",
                str(ready),
            ]
        )
        ready.replace(target)
    return {"output": str(target), "video": "stream copy", "audio": "aac"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(required=True, dest="action")
    probe = subs.add_parser("metadata")
    probe.add_argument("source", type=Path)
    inspect = subs.add_parser("frames")
    inspect.add_argument("source", type=Path)
    inspect.add_argument("directory", type=Path)
    inspect.add_argument("frame", nargs="*", type=int)
    inspect.add_argument(
        "--time", dest="times", nargs="+", type=Fraction,
        help="exact playback timestamps in seconds (PTS-indexed, safe for 59fps/VFR)",
    )
    inspect.add_argument(
        "--window", nargs=2, type=Fraction, metavar=("START", "END"),
        help="extract frames across [START, END] seconds using real PTS timestamps",
    )
    inspect.add_argument(
        "--step", type=Fraction,
        help="optional interval in seconds when using --window (omit to extract every frame in window)",
    )
    inspect.add_argument("--width", type=int, default=640)
    inspect.add_argument(
        "--index",
        type=Path,
        help="reuse decoded presentation timestamps for long sources",
    )
    screenshots = subs.add_parser("screenshot", help="export lossless PNGs at source resolution")
    screenshots.add_argument("source", type=Path)
    screenshots.add_argument("directory", type=Path)
    points = screenshots.add_mutually_exclusive_group(required=True)
    points.add_argument("--frame", nargs="+", type=int, help="zero-based source frame numbers")
    points.add_argument("--time", dest="times", nargs="+", type=Fraction,
                        help="seconds from the first displayed picture")
    screenshots.add_argument("--bit-depth", type=int, choices=(8, 16), default=8)
    screenshots.add_argument("--preview-width", type=int, default=1920, choices=range(64, 3841), metavar="64..3840", help="maximum width of candidate previews")
    screenshots.add_argument("--index", type=Path, help="reuse a local timestamp index")
    screenshots.add_argument("--fingerprint", choices=("strict", "trusted-local"), default="trusted-local")
    thumbnails = subs.add_parser(
        "overview", help="sample a bounded number of times for a timeline preview"
    )
    thumbnails.add_argument("source", type=Path)
    thumbnails.add_argument("directory", type=Path)
    thumbnails.add_argument("--count", type=int, default=12)
    thumbnails.add_argument("--width", type=int, default=320)
    cli_encoders = ["auto", *(name for name in ENCODERS if name not in {"h264_vaapi", "hevc_vaapi"})]
    render = subs.add_parser(
        "segment", help="render a silent HEVC/H.264 SDR picture segment"
    )
    render.add_argument("source", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument("--start", type=float, default=0)
    render.add_argument("--duration", type=float)
    render.add_argument("--ass", type=Path)
    render.add_argument("--cues", type=Path)
    render.add_argument("--fps", help="overlay frame rate, such as 24000/1001")
    render.add_argument(
        "--cache",
        type=Path,
        help="per-project cache directory for clean picture segments",
    )
    render.add_argument(
        "--codec",
        choices=list(CODECS),
        default=DEFAULT_CODEC,
        help="hevc (default hvc1), h264, or auto (follow source codec)",
    )
    render.add_argument(
        "--encoder",
        choices=cli_encoders,
        default="auto",
    )
    render.add_argument(
        "--quality-mode",
        choices=list(QUALITY_MODES),
        default=DEFAULT_QUALITY_MODE,
        help="high (default source-aware visually lossless), master (archival / 10-bit), or balanced",
    )
    render.add_argument(
        "--no-faststart",
        action="store_true",
        help="skip relocating MP4 metadata for a local intermediate segment",
    )
    proxy_parser = subs.add_parser(
        "proxy", help="create a small SDR viewing copy"
    )
    proxy_parser.add_argument("source", type=Path)
    proxy_parser.add_argument("output", type=Path)
    proxy_parser.add_argument(
        "--codec",
        choices=list(CODECS),
        default="h264",
    )
    proxy_parser.add_argument(
        "--encoder",
        choices=cli_encoders,
        default="auto",
    )
    for command in (inspect, render):
        command.add_argument(
            "--fingerprint",
            choices=["strict", "trusted-local"],
            default="strict",
            help="strict rehashes content; trusted-local allows filesystem change metadata on local disks",
        )
    audio = subs.add_parser("audio-window", help="decode an exact mix window into float PCM WAV")
    audio.add_argument("source", type=Path)
    audio.add_argument("output", type=Path)
    audio.add_argument("--start", type=Fraction, default=Fraction(0), help="seconds from the first decoded sample")
    length = audio.add_mutually_exclusive_group(required=True)
    length.add_argument("--duration", type=Fraction, help="decimal or rational seconds, e.g. 761/24")
    length.add_argument("--samples", type=int, help="number of sample frames at the output sample rate")
    audio.add_argument("--sample-rate", type=int, required=True)
    audio.add_argument("--channels", type=int, default=2)
    audio.add_argument("--stream", type=int, help="absolute source stream index; defaults to the first audio stream")
    mux = subs.add_parser("remux-audio")
    mux.add_argument("source", type=Path)
    mux.add_argument("audio", type=Path)
    mux.add_argument("output", type=Path)
    join = subs.add_parser(
        "assemble",
        help="join frame-exact SDR clip intervals via GOP-boundary Smart-Cut or native YUV420P HEVC/H.264 filter graph",
    )
    join.add_argument("plan", type=Path, help="JSON list or {\"clips\": [...]} of {source, start_frame, end_frame}")
    join.add_argument("output", type=Path)
    join.add_argument("--audio", type=Path, help="optional master audio track to mux as AAC")
    join.add_argument("--ass", type=Path, help="optional ASS/SSA subtitles burned at 2x supersampling")
    join.add_argument("--fps", help="override output frame rate, e.g. 24 or 24000/1001")
    join.add_argument(
        "--codec",
        choices=list(CODECS),
        default=None,
        help="hevc (default hvc1), h264, or auto (follow source codec); omit to allow Smart-Cut stream copy",
    )
    join.add_argument(
        "--no-smart-cut",
        action="store_true",
        help="force full filter-graph re-encode instead of GOP-boundary Smart-Cut",
    )
    join.add_argument(
        "--encoder",
        choices=cli_encoders,
        default="auto",
    )
    join.add_argument(
        "--quality-mode",
        choices=list(QUALITY_MODES),
        default=DEFAULT_QUALITY_MODE,
        help="high (default source-aware visually lossless), master (archival / 10-bit), or balanced",
    )
    join.add_argument(
        "--no-faststart",
        action="store_true",
        help="skip relocating MP4 metadata for an intermediate local assembly",
    )
    smart_cat = subs.add_parser(
        "concat",
        help="join local MP4 clips (HEVC or H.264) with stream copy when compatible or minimal single-clip re-encode",
    )
    smart_cat.add_argument("output", type=Path)
    smart_cat.add_argument("sources", nargs="+", type=Path)
    smart_cat.add_argument("--anchor", type=int, help="0-based clip index to keep as untouched anchor spec")
    smart_cat.add_argument(
        "--encoder",
        choices=cli_encoders,
        default="auto",
    )
    smart_cat.add_argument(
        "--quality-mode",
        choices=list(QUALITY_MODES),
        default=DEFAULT_QUALITY_MODE,
        help="high (default source-aware visually lossless), master (archival / 10-bit), or balanced",
    )
    args = parser.parse_args()
    try:
        if args.action == "metadata":
            report = metadata(args.source)
        else:
            report = {
                "frames": extract_frames,
                "screenshot": export_screenshots,
                "overview": overview,
                "proxy": proxy,
                "segment": segment,
                "assemble": assemble,
                "concat": concat,
                "audio-window": audio_window,
                "remux-audio": remux,
            }[args.action](args)
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, RuntimeError, KeyError, ImportError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
