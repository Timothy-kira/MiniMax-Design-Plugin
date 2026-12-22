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
    PROXY_SCALE,
    adapt_codec_options,
    build_routes,
    calibrated_routes,
    mark_route_failed,
    probe_source_bitrate_bps,
    subtitle_filter,
)
from media_index import (GRADED_FRAME_PATTERN, atomic_write, cached_metadata, digest, packet_index,
                         read_index, source_cache, source_stamp, terminal_time, write_index)

ENCODERS = {
    "libx264": ["-preset", "fast", "-crf", "15"],
    "h264_nvenc": [
        "-preset",
        "p5",
        "-tune",
        "hq",
        "-rc",
        "vbr",
        "-cq",
        "15",
        "-b:v",
        "0",
    ],
    "h264_qsv": ["-global_quality", "15"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "15", "-qp_p", "16"],
    "h264_videotoolbox": ["-q:v", "82", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "15"],
}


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


def codec_args(name):
    return list(build_routes(name, "picture", ENCODERS, cpu_threads())[0].output_args)


def encoder_routes(
    requested, source, workload, duration=None, video_index=None, start=0, media=None, *, lut=None, faststart=True
):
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
            if lut is None:
                source_bitrate_bps = probe_source_bitrate_bps(media, source, stream)
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    routes = build_routes(
        requested,
        workload,
        ENCODERS,
        threads,
        source_bitrate_bps=source_bitrate_bps,
        width=stream.get("width") if stream else None,
        height=stream.get("height") if stream else None,
    )
    if requested != "auto":
        return routes, None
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
            return routes[:1], {"status": "no sample at requested start"}
        exe = shutil.which(ffmpeg()) or ffmpeg()
    except (OSError, RuntimeError, ValueError, KeyError, StopIteration) as error:
        return routes[:1], {"status": "calibration unavailable", "detail": str(error)}
    return calibrated_routes(
        exe, source, routes, stream, workload, threads, start, duration, lut=lut, faststart=faststart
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


_GRADED_FRAME_MAX = 8 * 1024**2
_GRADED_CACHE_BYTES = 96 * 1024**2
_GRADED_CACHE_COUNT = 256
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _graded_cache_directory(path):
    candidate = Path(os.path.abspath(path))
    if candidate.resolve() != candidate:
        return None
    try:
        info = candidate.lstat()
    except FileNotFoundError:
        return candidate
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return None
    return candidate


def graded_frame_key(source_sha256, lut_sha256, width, *, quick=False, png_format=None):
    binary = Path(shutil.which(ffmpeg()) or ffmpeg()).resolve()
    build = binary.stat()
    key = [1, source_sha256, lut_sha256, width, str(binary), build.st_size, build.st_mtime_ns]
    if quick:
        key.append("resize-before-lut")
    if png_format is not None:
        key.append(["png", png_format])
    return json.dumps(key)


def _read_graded_frame(path, destination):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
        with path.open("rb") as stream:
            checksum = stream.read(4)
            pixels = stream.read(_GRADED_FRAME_MAX + 1)
        if (len(pixels) > _GRADED_FRAME_MAX or not pixels.startswith(_PNG_SIGNATURE)
                or checksum != zlib.crc32(pixels).to_bytes(4, "big")):
            return False
        destination.write_bytes(pixels)
        return True
    except OSError:
        return False


def _store_graded_frames(cache, entries):
    """Keep exact, rebuildable previews with a bounded footprint per project."""
    try:
        if _graded_cache_directory(cache) != cache:
            return
        cache.mkdir(parents=True, exist_ok=True)
        if _graded_cache_directory(cache) != cache:
            return
        added = 0
        for frame, path in entries:
            length = frame.stat().st_size
            if length > _GRADED_FRAME_MAX or added + length > _GRADED_CACHE_BYTES:
                continue
            pixels = frame.read_bytes()
            atomic_write(path, zlib.crc32(pixels).to_bytes(4, "big") + pixels)
            added += length
        records = []
        for path in cache.glob("g-*.pngc"):
            if not re.fullmatch(GRADED_FRAME_PATTERN, path.name) or not path.is_file() or path.is_symlink():
                continue
            try:
                info = path.stat()
            except FileNotFoundError:
                continue  # Another preview may have reclaimed the entry.
            records.append((info.st_mtime_ns, info.st_size, path))
        size = 0
        for count, (_, length, path) in enumerate(sorted(records, reverse=True), 1):
            size += length
            if count > _GRADED_CACHE_COUNT or size > _GRADED_CACHE_BYTES:
                if _graded_cache_directory(cache) != cache:
                    break
                path.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        pass  # Frame images can still be published when the project cache is unavailable.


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
           source_sha256=None, lut_sha256=None, png_format=None, png_color=None, quick_color=False):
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
    if quick_color:
        from capture_color_lut import LUT_NAME

        pixel = "gbrap16le" if png_format in {"rgba64be", "rgba"} else "gbrp16le"
        image_filter = f"scale=w='min(iw,{args.width})':h=-1:out_range=full,format={pixel},lut3d=file={LUT_NAME}"
        output_width = None  # The first scale both sets the preview size and converts to full range.
    frame_options = {"image_filter": image_filter, "filter_cwd": filter_cwd, "png_format": png_format}
    keys = {}
    graded_cache = None
    if args.width is not None and cache is not None and source_sha256 and lut_sha256:
        try:
            graded_cache = _graded_cache_directory(cache)
            if graded_cache is not None:
                key = graded_frame_key(source_sha256, lut_sha256, args.width, quick=quick_color, png_format=png_format)
                keys = {
                    n: graded_cache / ("g-" + hashlib.sha256(f"{key}/{n}".encode()).hexdigest()[:24] + ".pngc")
                    for n in wanted
                }
        except (OSError, RuntimeError):
            pass  # Frame extraction does not require a writable preview cache.
    with tempfile.TemporaryDirectory(prefix=".f-", dir=getattr(args, "work_dir", parent)) as work:
        stage = Path(work)
        resolved = {}
        for n, path in keys.items():
            reused = stage / f"cached-{n:08}.png"
            if _read_graded_frame(path, reused):
                resolved[n] = reused
        missing = [n for n in wanted if n not in resolved]
        route = "sequential" if missing else "graded-cache"
        files = None
        if missing and cache is not None:
            try:
                route, files = seek_frames(
                    args.source.resolve(strict=True), stage, missing, output_width, cache,
                    getattr(args, "fingerprint", "strict"),
                    index_data=getattr(args, "index_data", None),
                    source_sha256=source_sha256, source_identity=source_identity,
                    frame_options=frame_options,
                )
            except (RuntimeError, ValueError):
                # Unsupported FFmpeg build or ambiguous/discontinuous timestamps.
                pass
        elif missing:
            # Even without a disk --index cache, try fast in-memory container packet_index()
            # for exact PTS keyframe seeking (byte-identical to sequential decode on conforming CFR MP4s).
            try:
                resolved_src = args.source.resolve(strict=True)
                quick = packet_index(resolved_src)
                if quick is not None:
                    unit, pts = quick
                    route, files = seek_frames(
                        resolved_src, stage, missing, output_width, None,
                        getattr(args, "fingerprint", "strict"),
                        index_data=("packet-index", unit, pts),
                        source_sha256=source_sha256, source_identity=source_identity,
                        frame_options=frame_options,
                    )
            except (OSError, RuntimeError, ValueError, AttributeError):
                files = None
        if missing and files is None:
            expr = "+".join(f"eq(n,{n})" for n in missing)
            write_frames(args.source, stage / "%08d.png", f"select='{expr}'",
                         output_width, len(missing), **frame_options)
            files = sorted(stage.glob("[0-9]*.png"))
        files = files or []
        if len(files) != len(missing):
            raise ValueError("At least one requested frame is past the end of the video")
        generated = dict(zip(missing, files))
        if source_identity is not None and source_stamp(args.source) != source_identity:
            raise ValueError("Original changed while extracting frames")
        if keys and generated:
            _store_graded_frames(graded_cache, ((frame, keys[n]) for n, frame in generated.items()))
        resolved.update(generated)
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
        "cached_frames": len(wanted) - len(missing),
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
    """Resolve the capture profile before writing the selected frames."""
    from capture_color_lut import LUT_FILTER, prepare_lut
    from media_index import cached_capture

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
    capture = cached_capture(source, source_cache(source), source_sha256)
    with tempfile.TemporaryDirectory(prefix="minimax-lut-") as temporary:
        stage = Path(temporary)
        _, lut, action = prepare_lut(
            source, stage, args.dlog_lut, not args.no_auto_dlog, capture=capture
        )
        native = args.width is None
        screenshot = getattr(args, "screenshot", False)
        if source_sha256 is None and lut is not None and args.index is not None and not native:
            source_sha256 = digest(source, args.index, args.fingerprint)
        png_format, png_color = original_png_settings(source, graded=lut is not None, output_8bit=screenshot and args.bit_depth == 8, force_16bit=screenshot and args.bit_depth == 16) if native or screenshot else (None, None)
        image_filter = LUT_FILTER if lut else None
        if lut and png_format in {"rgba64be", "rgba"}:
            image_filter = LUT_FILTER.replace("format=gbrp16le", "format=gbrap16le")
        quick_color = lut is not None and screenshot and not native and not getattr(args, "accurate_preview", False)
        result = frames(
            args, image_filter=image_filter, filter_cwd=stage if lut else None,
            source_identity=original, source_sha256=source_sha256,
            lut_sha256=lut["sha256"] if lut else None, png_format=png_format, png_color=png_color,
            quick_color=quick_color,
        )
    if lut is not None and not native:
        result["preview_color_order"] = "resize-then-lut" if quick_color else "lut-then-resize"
    if probe_fps is not None:
        result["fps"] = probe_fps
        result["is_vfr"] = bool(probe_vfr)
    if frame_seconds is not None:
        result["frame_seconds"] = frame_seconds
    return {**result, "capture_color": capture, "color_action": action, "dlog_lut": lut}


def original_png_settings(source, *, graded, output_8bit=False, force_16bit=False):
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
        high_depth = graded or any(component.bits > 8 for component in pixel.components)
        primaries, transfer = codec.color_primaries, codec.color_trc
        full_range = not (pixel.is_rgb and codec.color_range == 1)
    if graded:
        color = bytes((1, 1, 0, 1))  # The selected LUT outputs full-range Rec.709 RGB.
    elif primaries not in {None, 0, 2, 3} and transfer not in {None, 0, 2, 3}:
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


def segment_cache_paths(args, routes, dependencies, target, faststart, lut):
    # Source pixels, cue files, encoder settings and the local software build define a clean segment.
    # Styled text can depend on installed fonts, so it is deliberately outside this cache.
    cache_paths = {}
    if dependencies:
        stat = Path(shutil.which(ffmpeg()) or ffmpeg()).stat()
        payload = [
            2,
            dependencies,
            args.start,
            args.duration,
            args.fps,
            ffmpeg(),
            stat.st_size,
            stat.st_mtime_ns,
        ]
        if not faststart:
            payload.append("mdat-first")
        if lut is not None:
            payload.append(["dlog-to-rec709-8bit", lut["sha256"]])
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
    from capture_color_lut import (REC709_FRAME_FILTER, REC709_TAGS, SEGMENT_LUT_FILTER, resolve_lut, stage_lut)
    from media_index import cached_capture, source_cache, source_stamp

    if not math.isfinite(args.start) or args.start < 0:
        raise ValueError("--start must be finite and nonnegative")
    if args.duration is not None and (
        not math.isfinite(args.duration) or args.duration <= 0
    ):
        raise ValueError("--duration must be finite and positive")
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
    source_digest = dependencies[0][1] if dependencies else None
    color_cache = source_cache(source) if source_digest is not None else None
    capture = cached_capture(source, color_cache, source_digest)
    attempts = []
    faststart = not getattr(args, "no_faststart", False)
    workload = (
        "subtitle+overlay"
        if args.ass and args.cues
        else ("subtitle" if args.ass else "overlay" if args.cues else "picture")
    )
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        stage = Path(stage)
        auto_dlog = not getattr(args, "no_auto_dlog", False)
        lut, action = resolve_lut(
            capture, explicit=getattr(args, "dlog_lut", None), enabled=auto_dlog,
            stage=stage if cache_root is None else None,
        )
        if auto_dlog and capture["profile"] == "d-log" and lut is None:
            raise ValueError(
                f"Confirmed D-Log source cannot be rendered without a verified Rec.709 LUT ({action}): {source}. "
                "Provide the matching official LUT with --dlog-lut."
            )
        color = {"capture_color": capture, "color_action": action, "dlog_lut": lut}
        routes, calibration = encoder_routes(
            args.encoder, source, workload, duration=args.duration, start=args.start, lut=lut, faststart=faststart
        )
        cache_paths = segment_cache_paths(args, routes, dependencies, target, faststart, lut)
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
            return {
                "output": str(target),
                "encoder": route.name,
                "route": route.id,
                "cache": "hit",
                "attempts": [],
                "calibration": calibration,
                **color,
            }
        if cache_root is not None and lut is not None:
            stage_lut(lut["path"], stage, expected=lut["sha256"])
        if args.ass:
            shutil.copyfile(args.ass, stage / "subtitle.ass")
        grade = "," + SEGMENT_LUT_FILTER if lut is not None else ""
        vf = (
            "[0:v:0]setpts=PTS-STARTPTS"
            + grade
            + ("," + subtitle_filter("subtitle.ass") if args.ass else "")
            + "[base]"
        )
        before = ["-abort_on", "empty_output", "-ss", str(args.start)]
        if args.duration is not None:
            before.extend(["-t", str(args.duration)])
        before.extend(["-i", str(source), *ins, "-filter_complex_threads", "4"])
        for i, route in enumerate(routes):
            graph = [vf, *steps]
            output_label = label
            frame_metadata = "," + REC709_FRAME_FILTER if lut is not None else ""
            route_filters = frame_metadata + route.video_filter
            if route_filters:
                graph.append(f"[{label}]{route_filters[1:]}[encoded]")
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
                        *(
                            ["-t", str(args.duration)]
                            if args.duration is not None
                            else []
                        ),
                        *route.output_args,
                        *(REC709_TAGS if lut is not None else []),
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
                # The source is our freshly encoded file. On Windows 3.12+ copy2
                # uses the native CopyFile2 API and keeps the cache independently editable.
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
    return {
        "output": str(target),
        "encoder": route.name,
        "route": route.id,
        "cache": "stored" if cached else "off",
        "attempts": attempts,
        "calibration": calibration,
        **color,
    }


def proxy(args):
    """Create an optional small SDR working copy with the source's audio tracks."""
    source = args.source.resolve(strict=True)
    target = output_path(args.output, [source])
    routes, calibration = encoder_routes(
        getattr(args, "encoder", "auto"), source, "proxy"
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


def _color_args(video, *, default_hd_bt709=False):
    """Build safe FFmpeg color signaling flags, stripping reserved/unset codes like 0 or 2 that crash x264."""
    args = []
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
        args.extend([flag, text])
        if key in {"color_space", "color_transfer", "color_primaries"}:
            has_cicp = True
    if default_hd_bt709 and not has_cicp:
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        if max(width, height) >= 720:
            if "-color_range" not in args:
                args.extend(["-color_range", "tv"])
            args.extend(["-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709"])
    return args


def _has_invalid_color_tags(video):
    for key in ("color_space", "color_transfer", "color_primaries"):
        value = video.get(key)
        if value is not None and str(value).strip().lower() in _INVALID_CICP_COLOR:
            return True
    return False


def _normalize_h264_profile(profile):
    if not profile:
        return None
    text = str(profile).strip().lower()
    if "constrained baseline" in text or "baseline" in text:
        return "baseline"
    if "high 10" in text or "high10" in text:
        return "high10"
    if "high" in text:
        return "high"
    if "main" in text:
        return "main"
    return None


def _format_h264_level(level):
    if level in (None, "", 0, -99):
        return None
    try:
        val = int(level)
        if val <= 0:
            return None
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
    return {
        "source": source,
        "size_bytes": source.stat().st_size,
        "codec_name": video_meta.get("codec_name"),
        "profile": _normalize_h264_profile(profile_val),
        "raw_profile": profile_val,
        "level": _format_h264_level(level_val),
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


def _join_stream_copy(paths, destination, stage, *, annexb=False):
    if not annexb:
        list_file = stage / "concat-mp4.txt"
        _write_concat_list(list_file, paths)
        transcode(
            [
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                "-c", "copy", "-movflags", "+faststart", str(destination),
            ],
            stage,
        )
        return
    # MPEG-TS Annex-B remux injects in-band SPS/PPS at every IDR without re-encoding pixels!
    ts_files = []
    has_audio = False
    for idx, src in enumerate(paths):
        ts_path = stage / f"part-{idx:03d}.ts"
        probe = metadata(src)
        clip_audio = any(s["codec_type"] == "audio" for s in probe["streams"])
        has_audio = has_audio or clip_audio
        args = ["-i", str(src), "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "h264_mp4toannexb"]
        if clip_audio:
            args += ["-map", "0:a:0", "-c:a", "copy"]
        else:
            args += ["-an"]
        args += ["-f", "mpegts", str(ts_path)]
        transcode(args, stage)
        ts_files.append(ts_path)
    list_file = stage / "concat-ts.txt"
    _write_concat_list(list_file, ts_files)
    mux_args = ["-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy"]
    if has_audio:
        mux_args += ["-bsf:a", "aac_adtstoasc"]
    mux_args += ["-movflags", "+faststart", str(destination)]
    transcode(mux_args, stage)


def concat(args):
    """Join local MP4 clips with zero re-encoding when compatible, or re-encode ONLY mismatched clips to anchor spec."""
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
        # Prefer valid explicit color tags (e.g. bt709), largest matching spec group, High profile, longer duration.
        spec_counts = {}
        for c in clips:
            key = (c["codec_name"], c["profile"], c["level"], c["width"], c["height"], c["pix_fmt"])
            spec_counts[key] = spec_counts.get(key, 0) + 1
        def anchor_score(idx):
            c = clips[idx]
            key = (c["codec_name"], c["profile"], c["level"], c["width"], c["height"], c["pix_fmt"])
            return (
                1 if c["has_valid_color"] and not c["has_invalid_color"] else 0,
                1 if c["codec_name"] == "h264" else 0,
                spec_counts[key],
                1 if c["profile"] == "high" else 0,
                c["duration"],
            )
        anchor_index = max(range(len(clips)), key=anchor_score)

    anchor = clips[anchor_index]
    expected_shape = (anchor["width"], anchor["height"])
    anchor_color = list(anchor["color_args"]) or _color_args(anchor["video_meta"], default_hd_bt709=True)
    target_fps = anchor["fps"] or 24.0
    fps_str = f"{target_fps:.6f}".rstrip("0").rstrip(".")
    any_audio = any(c["has_audio"] for c in clips)
    target_sr = anchor["audio_sample_rate"] or next((c["audio_sample_rate"] for c in clips if c["audio_sample_rate"]), 48000)
    target_ch = anchor["audio_channels"] or next((c["audio_channels"] for c in clips if c["audio_channels"]), 2)
    target_layout = "mono" if target_ch == 1 else "stereo"

    per_clip_reports = []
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
            # Re-encode ONLY this mismatched clip to match the anchor specification cleanly without size bloat.
            reencoded_count += 1
            norm_path = stage / f"norm-{idx:03d}.mp4"
            codec_opts = adapt_codec_options(
                "libx264",
                ["-preset", "fast", "-crf", "15"],
                "picture",
                source_bitrate_bps=clip["bit_rate"] or anchor["bit_rate"],
                width=expected_shape[0],
                height=expected_shape[1],
            )
            vf_parts = []
            if (clip["width"], clip["height"]) != expected_shape:
                vf_parts.append(f"scale={expected_shape[0]}:{expected_shape[1]}:flags=lanczos")
            vf_parts.append(f"format={anchor['pix_fmt']}")
            cmd = ["-i", str(clip["source"])]
            if any_audio and not clip["has_audio"]:
                cmd += ["-f", "lavfi", "-i", f"anullsrc=r={target_sr}:cl={target_layout}"]
            cmd += ["-map", "0:v:0", "-vf", ",".join(vf_parts)]
            if clip["fps"] and abs(clip["fps"] - target_fps) > 0.05:
                cmd += ["-r", fps_str, "-fps_mode", "cfr"]
            else:
                cmd += ["-fps_mode", "passthrough"]
            cmd += ["-c:v", "libx264", *codec_opts, "-pix_fmt", anchor["pix_fmt"]]
            if anchor["profile"] in {"baseline", "main", "high"}:
                cmd += ["-profile:v", anchor["profile"]]
            if anchor["level"]:
                cmd += ["-level:v", anchor["level"]]
            cmd += ["-threads", str(cpu_threads())]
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
                        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "256k", "-ar", str(target_sr), "-ac", str(target_ch)]
                else:
                    cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "256k", "-shortest"]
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
        _join_stream_copy(prepared_paths, joined, stage, annexb=False)
        ok, decoded_frames, decoded_shape = _verify_decoded_video(joined, expected_frames, expected_shape)
        if not ok and anchor["codec_name"] == "h264":
            # In-band Annex-B SPS/PPS join resolves differing H.264 PPS IDs with ZERO pixel re-encoding of anchor!
            joined_ts = stage / "joined-annexb.mp4"
            _join_stream_copy(prepared_paths, joined_ts, stage, annexb=True)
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
    return {
        "output": str(target),
        "mode": mode,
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


def assemble(args):
    """Join frame-exact SDR clip intervals in a native YUV420P FFmpeg filter graph."""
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
    workload = "subtitle-export" if ass_path else "picture"
    routes, calibration = encoder_routes(
        args.encoder,
        clips[0]["source"],
        workload,
        duration=float(expected_duration),
        video_index=primary_video["index"],
        media=primary_probe,
        faststart=faststart,
    )
    color = _color_args(primary_video)

    def verify_inputs():
        for path, stamp in input_stamps.items():
            if source_stamp(path) != stamp:
                raise ValueError(f"Assemble input changed during rendering: {path}")

    attempts = []
    with tempfile.TemporaryDirectory(dir=target.parent) as stage_dir:
        stage = Path(stage_dir)
        if ass_path is not None:
            shutil.copyfile(ass_path, stage / "subtitle.ass")
        result = stage / "assembled.mp4"
        for i, route in enumerate(routes):
            global_in, per_in = _split_route_input_args(route.input_args)
            input_flags = [*global_in]
            graph = []
            for idx, clip in enumerate(clips):
                input_flags.extend([*per_in, "-i", str(clip["source"])])
                out_lbl = "joined" if len(clips) == 1 else f"v{idx}"
                graph.append(
                    f"[{idx}:v:{clip['video_stream']}]"
                    f"trim=start_frame={clip['start_frame']}:end_frame={clip['end_frame']},"
                    f"setpts=PTS-STARTPTS,fps={fps_expr},format=yuv420p[{out_lbl}]"
                )
            if len(clips) > 1:
                inputs_cat = "".join(f"[v{idx}]" for idx in range(len(clips)))
                graph.append(f"{inputs_cat}concat=n={len(clips)}:v=1:a=0[joined]")

            post_filters = []
            if ass_path is not None:
                post_filters.append(subtitle_filter("subtitle.ass"))
            if route.video_filter:
                post_filters.append(route.video_filter.lstrip(","))
            if post_filters:
                graph.append(f"[joined]{','.join(post_filters)}[vout]")
                v_map = "[vout]"
            else:
                v_map = "[joined]"

            audio_flags = ["-an"]
            if audio_path is not None:
                audio_idx = len(clips)
                input_flags.extend(["-i", str(audio_path)])
                audio_flags = [
                    "-map",
                    f"{audio_idx}:a:0",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "256k",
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
                        *route.output_args,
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
            rendered_meta = metadata(result)
            if not any(s["codec_type"] == "audio" for s in rendered_meta["streams"]):
                raise ValueError("Assembled output is missing the requested audio stream")
        result.replace(target)

    return {
        "output": str(target),
        "pipeline": "native_yuv420p_filter_complex",
        "clips": len(clips),
        "total_frames": total_frames,
        "fps": fps_expr,
        "duration_seconds": float(expected_duration),
        "width": shape[0],
        "height": shape[1],
        "encoder": route.name,
        "route": route.id,
        "audio": "aac" if audio_path is not None else "none",
        "subtitles": str(ass_path) if ass_path is not None else None,
        "attempts": attempts,
        "calibration": calibration,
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
                "256k",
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
    inspect.add_argument("--dlog-lut", type=Path, help="explicit local D-Log to Rec.709 .cube")
    inspect.add_argument(
        "--no-auto-dlog", action="store_true", help="turn off automatic source D-Log conversion",
    )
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
    screenshots.add_argument("--accurate-preview", action="store_true",
                             help="apply LUT before downsizing time-based candidates")
    screenshots.add_argument("--index", type=Path, help="reuse a local timestamp index")
    screenshots.add_argument("--dlog-lut", type=Path, help="explicit local D-Log to Rec.709 .cube")
    screenshots.add_argument("--no-auto-dlog", action="store_true", help="keep the recorded color")
    screenshots.add_argument("--fingerprint", choices=("strict", "trusted-local"), default="trusted-local")
    thumbnails = subs.add_parser(
        "overview", help="sample a bounded number of times for a timeline preview"
    )
    thumbnails.add_argument("source", type=Path)
    thumbnails.add_argument("directory", type=Path)
    thumbnails.add_argument("--count", type=int, default=12)
    thumbnails.add_argument("--width", type=int, default=320)
    render = subs.add_parser(
        "segment", help="render a silent H.264 SDR picture segment"
    )
    render.add_argument("source", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument("--start", type=float, default=0)
    render.add_argument("--duration", type=float)
    render.add_argument("--dlog-lut", type=Path, help="explicit local D-Log to Rec.709 .cube")
    render.add_argument(
        "--no-auto-dlog", action="store_true", help="turn off automatic source D-Log conversion",
    )
    render.add_argument("--ass", type=Path)
    render.add_argument("--cues", type=Path)
    render.add_argument("--fps", help="overlay frame rate, such as 24000/1001")
    render.add_argument(
        "--cache",
        type=Path,
        help="per-project cache directory for clean picture segments",
    )
    render.add_argument(
        "--encoder",
        choices=["auto", *(name for name in ENCODERS if name != "h264_vaapi")],
        default="auto",
    )
    render.add_argument(
        "--no-faststart",
        action="store_true",
        help="skip relocating MP4 metadata for a local intermediate segment",
    )
    proxy_parser = subs.add_parser(
        "proxy", help="create a small H.264 SDR viewing copy"
    )
    proxy_parser.add_argument("source", type=Path)
    proxy_parser.add_argument("output", type=Path)
    proxy_parser.add_argument(
        "--encoder",
        choices=["auto", *(name for name in ENCODERS if name != "h264_vaapi")],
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
        help="join frame-exact SDR clip intervals in a native YUV420P filter graph",
    )
    join.add_argument("plan", type=Path, help="JSON list or {\"clips\": [...]} of {source, start_frame, end_frame}")
    join.add_argument("output", type=Path)
    join.add_argument("--audio", type=Path, help="optional master audio track to mux as AAC")
    join.add_argument("--ass", type=Path, help="optional ASS/SSA subtitles burned at 2x supersampling")
    join.add_argument("--fps", help="override output frame rate, e.g. 24 or 24000/1001")
    join.add_argument(
        "--encoder",
        choices=["auto", *(name for name in ENCODERS if name != "h264_vaapi")],
        default="auto",
    )
    join.add_argument(
        "--no-faststart",
        action="store_true",
        help="skip relocating MP4 metadata for an intermediate local assembly",
    )
    smart_cat = subs.add_parser(
        "concat",
        help="join local MP4 clips with stream copy when compatible or minimal single-clip re-encode on SPS/PPS/color mismatch",
    )
    smart_cat.add_argument("output", type=Path)
    smart_cat.add_argument("sources", nargs="+", type=Path)
    smart_cat.add_argument("--anchor", type=int, help="0-based clip index to keep as untouched anchor spec")
    smart_cat.add_argument(
        "--encoder",
        choices=["auto", *(name for name in ENCODERS if name != "h264_vaapi")],
        default="auto",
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
