"""Local FFmpeg shortcuts for inspection, exact-frame previews, picture segments and remuxing."""

import argparse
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

ENCODERS = {
    "libx264": ["-preset", "veryfast", "-crf", "15", "-threads", "6"],
    "h264_nvenc": ["-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", "18", "-b:v", "0"],
    "h264_qsv": ["-global_quality", "18"],
    "h264_amf": ["-quality", "balanced", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20"],
    "h264_videotoolbox": ["-q:v", "65", "-allow_sw", "0"],
}


def ffmpeg():
    exe = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
    except ImportError:
        raise ValueError("Install FFmpeg or set FFMPEG_BINARY to its executable") from None
    return imageio_ffmpeg.get_ffmpeg_exe()


def call(args, cwd=None):
    p = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip()[-2400:])
    return p.stdout


def transcode(args, cwd=None):
    return call([ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args], cwd)


def metadata(source):
    probe = os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
    if not probe:
        exe = Path(ffmpeg())
        sibling = exe.with_name("ffprobe" + exe.suffix)
        if sibling.is_file():
            probe = str(sibling)
    if probe:
        return json.loads(
            call(
                [probe, "-v", "error", "-of", "json", "-show_format", "-show_streams", str(source)]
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
            elif stream.type == "audio":
                info.update(sample_rate=cc.sample_rate, channels=cc.channels)
            streams.append(info)
        return {
            "format": {
                "format_name": container.format.name,
                "duration": container.duration / av.time_base if container.duration else None,
            },
            "streams": streams,
        }


def encoder_order(requested):
    if requested == "auto":
        if sys.platform == "darwin":
            return ["h264_videotoolbox", "libx264"]
        return ["h264_nvenc", "h264_qsv", "h264_amf", "libx264"]
    return [requested] if requested == "libx264" else [requested, "libx264"]


def codec_args(name):
    return ["-c:v", name, *ENCODERS[name], "-pix_fmt", "yuv420p"]


def select_encoder(requested, attempts):
    for name in encoder_order(requested):
        if name == "libx264":
            return name
        try:
            transcode(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "color=s=320x180:r=24",
                    "-frames:v",
                    "3",
                    *codec_args(name),
                    "-f",
                    "null",
                    "-",
                ]
            )
        except RuntimeError as error:
            attempts.append({"encoder": name, "probe_error": str(error)})
            continue
        return name


def frames(args):
    wanted = sorted(set(args.frame))
    if wanted[0] < 0 or args.width < 1:
        raise ValueError("Frame indices must be nonnegative and width positive")
    parent = args.directory
    parent.mkdir(parents=True, exist_ok=True)
    targets = [parent / f"frame-{n:08}.png" for n in wanted]
    if any(p.exists() for p in targets):
        raise ValueError("Choose an empty destination for the requested frames")
    expression = "+".join(f"eq(n,{n})" for n in wanted)
    filters = f"select='{expression}',scale='min(iw,{args.width})':-1"
    with tempfile.TemporaryDirectory(dir=parent) as stage:
        transcode(
            [
                "-i",
                str(args.source),
                "-map",
                "0:v:0",
                "-vf",
                filters,
                "-an",
                "-fps_mode",
                "vfr",
                "-frames:v",
                str(len(wanted)),
                "-threads",
                "1",
                str(Path(stage) / "%08d.png"),
            ]
        )
        files = sorted(Path(stage).glob("*.png"))
        if len(files) != len(wanted):
            raise ValueError("At least one requested frame is past the end of the video")
        for source, target in zip(files, targets):
            source.replace(target)
    return {"frame_indices": wanted, "files": [str(path) for path in targets]}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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
        layer = (
            f"[{idx}:v]format=rgba,loop=loop={count}:size=1:start=0,setpts=(N+{first})/(({fps})*TB)"
        )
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


def output_path(path, sources):
    target = path.resolve()
    if target.suffix.lower() != ".mp4":
        raise ValueError("Choose a .mp4 output")
    if any(
        target == src.resolve() or (target.exists() and target.samefile(src)) for src in sources
    ):
        raise ValueError("Output must be separate from input files")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def segment(args):
    if not math.isfinite(args.start) or args.start < 0:
        raise ValueError("--start must be finite and nonnegative")
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
        raise ValueError("--duration must be finite and positive")
    source = args.source.resolve(strict=True)
    if args.cues and not args.fps:
        raise ValueError("Provide the picture frame rate with --fps when using PNG cues")
    ins, steps, label, assets = overlays(args.cues, args.fps) if args.cues else ([], [], "base", [])
    deps = [source, *assets]
    if args.cues:
        deps.append(args.cues.resolve(strict=True))
    if args.ass:
        deps.append(args.ass.resolve(strict=True))
    target = output_path(args.output, deps)
    attempts = []
    # Source pixels, cue files, encoder settings and the local software build define a clean segment.
    # Styled text can depend on installed fonts, so it is deliberately outside this cache.
    cache_paths = {}
    if args.cache and not args.ass:
        args.cache.mkdir(parents=True, exist_ok=True)
        stat = Path(shutil.which(ffmpeg()) or ffmpeg()).stat()
        payload = [
            2,
            [(str(p), digest(p)) for p in deps],
            args.start,
            args.duration,
            args.fps,
            ffmpeg(),
            stat.st_size,
            stat.st_mtime_ns,
        ]
        for candidate in encoder_order(args.encoder):
            key = hashlib.sha256(json.dumps([*payload, codec_args(candidate)]).encode()).hexdigest()
            cache_paths[candidate] = args.cache / (key + ".mp4")
        if any(path.resolve() == target for path in cache_paths.values()):
            raise ValueError("Output must be outside the cache entry")
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        stage = Path(stage)
        result = stage / "render.mp4"
        for encoder, cached in cache_paths.items():
            if cached.is_file() and cached.stat().st_size:
                shutil.copyfile(cached, result)
                result.replace(target)
                return {"output": str(target), "encoder": encoder, "cache": "hit", "attempts": []}
        encoder = select_encoder(args.encoder, attempts)
        if args.ass:
            shutil.copyfile(args.ass, stage / "subtitle.ass")
        vf = "[0:v:0]setpts=PTS-STARTPTS" + (",ass=subtitle.ass" if args.ass else "") + "[base]"
        before = ["-abort_on", "empty_output", "-ss", str(args.start)]
        if args.duration is not None:
            before.extend(["-t", str(args.duration)])
        before.extend(
            [
                "-i",
                str(source),
                *ins,
                "-filter_complex_threads",
                "4",
                "-filter_complex",
                ";".join([vf, *steps]),
                "-map",
                f"[{label}]",
                "-an",
                "-fps_mode",
                "passthrough",
            ]
        )
        if args.duration is not None:
            before.extend(["-t", str(args.duration)])
        try:
            transcode(
                [*before, *codec_args(encoder), "-movflags", "+faststart", str(result)], stage
            )
        except RuntimeError as error:
            if encoder == "libx264":
                raise
            attempts.append({"encoder": encoder, "render_error": str(error)})
            encoder = "libx264"
            transcode(
                [*before, *codec_args(encoder), "-movflags", "+faststart", str(result)], stage
            )
        cached = cache_paths.get(encoder)
        if cached:
            with tempfile.TemporaryDirectory(dir=args.cache) as staging_cache:
                tmp = Path(staging_cache) / "picture.mp4"
                shutil.copyfile(result, tmp)
                tmp.replace(cached)
        result.replace(target)
    return {
        "output": str(target),
        "encoder": encoder,
        "cache": "stored" if cached else "off",
        "attempts": attempts,
    }


def remux(args):
    sources = [args.source.resolve(strict=True), args.audio.resolve(strict=True)]
    target = output_path(args.output, sources)
    videos = [
        stream for stream in metadata(sources[0])["streams"] if stream["codec_type"] == "video"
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
    render = subs.add_parser("segment", help="render a silent H.264 SDR picture segment")
    render.add_argument("source", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument("--start", type=float, default=0)
    render.add_argument("--duration", type=float)
    render.add_argument("--ass", type=Path)
    render.add_argument("--cues", type=Path)
    render.add_argument("--fps", help="overlay frame rate, such as 24000/1001")
    render.add_argument(
        "--cache", type=Path, help="per-project cache directory for clean picture segments"
    )
    render.add_argument("--encoder", choices=["auto", *ENCODERS], default="auto")
    mux = subs.add_parser("remux-audio")
    mux.add_argument("source", type=Path)
    mux.add_argument("audio", type=Path)
    mux.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "metadata":
            report = metadata(args.source)
        else:
            report = {"frames": frames, "segment": segment, "remux-audio": remux}[args.action](args)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
