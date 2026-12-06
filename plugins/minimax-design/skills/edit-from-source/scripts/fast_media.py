"""Local FFmpeg helpers for media inspection, frame and audio windows, and export."""

import argparse
from array import array
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zlib

from media_acceleration import (
    PROXY_SCALE,
    build_routes,
    calibrated_routes,
    mark_route_failed,
    subtitle_filter,
)
from media_index import digest, packet_index, read_index, write_index

ENCODERS = {
    "libx264": ["-preset", "veryfast", "-crf", "15"],
    "h264_nvenc": [
        "-preset",
        "p4",
        "-tune",
        "hq",
        "-rc",
        "vbr",
        "-cq",
        "18",
        "-b:v",
        "0",
    ],
    "h264_qsv": ["-global_quality", "18"],
    "h264_amf": ["-quality", "balanced", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20"],
    "h264_videotoolbox": ["-q:v", "65", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "18"],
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


def metadata(source):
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
        return json.loads(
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
        return {
            "format": {
                "format_name": container.format.name,
                "tags": container.metadata,
                "start_time": container.start_time / av.time_base
                if container.start_time is not None
                else None,
                "duration": container.duration / av.time_base
                if container.duration
                else None,
            },
            "streams": streams,
        }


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
    requested, source, workload, duration=None, video_index=None, start=0, media=None
):
    threads = cpu_threads()
    routes = build_routes(requested, workload, ENCODERS, threads)
    if requested != "auto":
        return routes, None
    try:
        if media is None:
            media = metadata(source)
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
        exe, source, routes, stream, workload, threads, start, duration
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


def write_frames(source, pattern, select, width, count, before=(), *, image_filter=None, filter_cwd=None):
    graph = ",".join(item for item in (select, image_filter, f"scale='min(iw,{width})':-1") if item)
    transcode(
        [
            *before,
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-vf",
            graph,
            "-an",
            "-fps_mode",
            "vfr",
            "-frames:v",
            str(count),
            "-threads",
            str(min(count, cpu_threads())),
            str(pattern),
        ],
        cwd=filter_cwd,
    )


def seek_frames(source, stage, wanted, width, cache, fingerprint, *, index_data=None, frame_options=None):
    route, unit, pts = index_data if index_data is not None else decoded_index(source, cache, stage, fingerprint)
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


def frames(args):
    wanted = sorted(set(args.frame))
    if wanted[0] < 0 or args.width < 1:
        raise ValueError("Frame indices must be nonnegative and width positive")
    parent = args.directory
    parent.mkdir(parents=True, exist_ok=True)
    targets = [parent / f"frame-{n:08}.png" for n in wanted]
    if any(p.exists() for p in targets):
        raise ValueError("Choose an empty destination for the requested frames")
    route = "sequential"
    frame_options = {
        "image_filter": getattr(args, "image_filter", None),
        "filter_cwd": getattr(args, "filter_cwd", None),
    }
    with tempfile.TemporaryDirectory(prefix=".f-", dir=getattr(args, "work_dir", parent)) as work:
        stage = Path(work)
        files = None
        if getattr(args, "index", None):
            try:
                route, files = seek_frames(
                    args.source.resolve(strict=True),
                    stage,
                    wanted,
                    args.width,
                    args.index,
                    getattr(args, "fingerprint", "strict"),
                    index_data=getattr(args, "index_data", None),
                    frame_options=frame_options,
                )
            except (RuntimeError, ValueError):
                # Unsupported FFmpeg build or ambiguous/discontinuous timestamps.
                pass
        if files is None:
            expr = "+".join(f"eq(n,{n})" for n in wanted)
            write_frames(
                args.source,
                stage / "%08d.png",
                f"select='{expr}'",
                args.width,
                len(wanted),
                **frame_options,
            )
            files = sorted(stage.glob("[0-9]*.png"))
        if len(files) != len(wanted):
            raise ValueError(
                "At least one requested frame is past the end of the video"
            )
        for source, target in zip(files, targets):
            source.replace(target)
    return {
        "frame_indices": wanted,
        "files": [str(path) for path in targets],
        "route": route,
    }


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
        samples = []
        for i in range(args.count):
            seconds = duration * (i + 0.5) / args.count
            name = f"sample-{len(samples) + 1:02d}.jpg"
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
                    str(output / name),
                ]
            )
            if not (output / name).is_file():
                continue
            samples.append({"requested_seconds": round(seconds, 6), "file": name})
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
    return {"directory": str(args.directory), "samples": samples}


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
    from capture_color_lut import LUT_FILTER, REC709_TAGS, resolve_lut, stage_lut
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
            args.encoder, source, workload, duration=args.duration, start=args.start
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
        grade = (
            f",{LUT_FILTER},scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
            if lut is not None else ""
        )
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
            frame_metadata = (
                ",setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
                if lut is not None else ""
            )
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
    inspect.add_argument("frame", nargs="+", type=int)
    inspect.add_argument("--width", type=int, default=640)
    inspect.add_argument(
        "--index",
        type=Path,
        help="reuse decoded presentation timestamps for long sources",
    )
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
    args = parser.parse_args()
    try:
        if args.action == "metadata":
            report = metadata(args.source)
        else:
            report = {
                "frames": frames,
                "overview": overview,
                "proxy": proxy,
                "segment": segment,
                "audio-window": audio_window,
                "remux-audio": remux,
            }[args.action](args)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
