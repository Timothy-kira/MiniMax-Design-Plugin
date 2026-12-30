"""Inspect the H3 frame clock and render an exact-length local edit copy."""

from fractions import Fraction
import json
import math
import os
from pathlib import Path
import shutil

from fast_media import _smart_audio_bitrate, _with_x265_color_vui, build_quality_report, call, encoder_routes, ffmpeg, metadata
from media_acceleration import DEFAULT_CODEC, DEFAULT_QUALITY_MODE, adapt_codec_options, probe_source_bitrate_bps, resolve_codec, validate_quality_mode
from media_index import digest

FPS = 24
FRAME_TICK = Fraction(1, FPS)
PICTURE_CODEC = ("-c:v", "libx264", "-preset", "medium", "-crf", "14")
COLOR_TAGS = ("-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709")
SETPARAMS_BT709 = "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"


def picture_codec_route(sources, *, width=None, height=None, quality_mode=DEFAULT_QUALITY_MODE, codec=DEFAULT_CODEC, encoder="auto"):
    """Select calibrated HEVC/H.264 route preserving visual quality without VBV choking or bitrate bloat."""
    mode = validate_quality_mode(quality_mode)
    primary = Path(sources[0]) if sources else None
    src_meta = None
    src_codec = None
    if primary is not None:
        try:
            src_meta = metadata(primary)
            v = next((s for s in src_meta.get("streams") or [] if s.get("codec_type") == "video"), None)
            if v:
                src_codec = v.get("codec_name")
        except (OSError, RuntimeError, ValueError):
            src_meta = None
    resolved = resolve_codec(codec, requested_encoder=encoder, source_codec=src_codec, width=width, height=height)
    routes, calibration = encoder_routes(
        encoder, primary, "picture", media=src_meta, quality_mode=mode, codec=resolved,
    )
    route = routes[0]
    out_args = _with_x265_color_vui(route.output_args, COLOR_TAGS[2:])
    return route, (*out_args, *COLOR_TAGS[2:]), calibration


def picture_codec_args(sources, *, width=None, height=None, quality_mode=DEFAULT_QUALITY_MODE, codec=DEFAULT_CODEC, encoder="auto"):
    """Select faithful studio codec flags preserving crisp visual quality without tight VBV choking."""
    _, args, _ = picture_codec_route(
        sources, width=width, height=height, quality_mode=quality_mode, codec=codec, encoder=encoder,
    )
    return args


def _ffprobe():
    executable = os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
    if executable:
        return executable
    encoder = Path(ffmpeg())
    sibling = encoder.with_name("ffprobe" + encoder.suffix)
    return str(sibling) if sibling.is_file() else None


def _probe_ffprobe(source, executable):
    mode = (
        "stream=codec_type,width,height,time_base,start_pts,duration_ts,sample_rate,channels"
        ":frame=media_type,best_effort_timestamp,width,height"
    )
    result = json.loads(call([
        executable, "-v", "error", "-of", "json", "-show_streams", "-show_frames",
        "-show_entries", mode, str(source),
    ]))
    video = [stream for stream in result["streams"] if stream["codec_type"] == "video"]
    audio = [stream for stream in result["streams"] if stream["codec_type"] == "audio"]
    _check_streams(video, audio)
    stream = video[0]
    tick = Fraction(stream["time_base"])
    frames = [
        (int(frame["best_effort_timestamp"]) * tick, frame["width"], frame["height"])
        for frame in result.get("frames", []) if frame["media_type"] == "video"
    ]
    sound = None
    if audio:
        stream = audio[0]
        time_base = Fraction(stream["time_base"])
        sound = (
            int(stream["start_pts"]) * time_base, int(stream["duration_ts"]) * time_base,
            int(stream["sample_rate"]), stream["channels"],
        )
    return frames, tick, sound


def _probe_pyav(source):
    try:
        import av
    except ImportError:
        raise ValueError("H3 frame verification requires ffprobe or PyAV (pip install av)") from None
    with av.open(str(source)) as container:
        video = container.streams.video
        audio = container.streams.audio
        _check_streams(video, audio)
        tick = Fraction(video[0].time_base)
        frames = [
            (frame.pts * frame.time_base, frame.width, frame.height)
            for frame in container.decode(video=0)
        ]
        sound = None
        if audio:
            stream = audio[0]
            sound = (
                stream.start_time * stream.time_base, stream.duration * stream.time_base,
                stream.codec_context.sample_rate, stream.codec_context.channels,
            )
    return frames, tick, sound


def _check_streams(video, audio):
    if len(video) != 1 or len(audio) > 1:
        raise ValueError("A H3 edit source needs one video and at most one audio stream")


def probe_video(source):
    """Decode presentation timestamps instead of trusting the MP4 frame-count header."""
    executable = _ffprobe()
    try:
        frames, tick, sound = (
            _probe_ffprobe(source, executable) if executable else _probe_pyav(source)
        )
    except (KeyError, TypeError, ZeroDivisionError) as error:
        raise ValueError("Cannot verify the source frame or audio timestamps") from error
    if not frames or tick <= 0 or tick > FRAME_TICK:
        raise ValueError("Cannot verify the H3 24 fps frame clock")
    first_time, width, height = frames[0]
    last_time = first_time - FRAME_TICK
    for index, (timestamp, frame_width, frame_height) in enumerate(frames):
        # A muxer may round timestamps to its time base. Allow that rounding,
        # while detecting duplicated timestamps, discontinuities and VFR cuts.
        if timestamp <= last_time or abs(timestamp - first_time - index * FRAME_TICK) >= tick:
            raise ValueError("H3 edits require a continuous 24 fps presentation clock")
        if (width, height) != (frame_width, frame_height):
            raise ValueError("H3 frame dimensions changed within the segment")
        last_time = timestamp
    audio_start, audio_duration, sample_rate, channels = sound or (None, None, None, None)
    if sound and (audio_duration <= 0 or sample_rate <= 0 or channels <= 0):
        raise ValueError("Cannot verify the source audio timeline")
    return {
        "frames": len(frames), "fps": FPS, "width": width, "height": height,
        "video_start": first_time, "has_audio": sound is not None,
        "audio_start": audio_start, "audio_duration": audio_duration,
        "sample_rate": sample_rate, "channels": channels,
        "audio_samples": round(audio_duration * sample_rate) if sound else None,
    }


def video_interval(probe, start_frame, end_frame):
    origin = probe["video_start"]
    return origin + start_frame * FRAME_TICK, origin + end_frame * FRAME_TICK


def audio_filter(probe, start_frame, end_frame):
    """Trim on the input sample clock under -copyts and keep the authored delay."""
    start, end = video_interval(probe, start_frame, end_frame)
    rate = probe["sample_rate"]
    first_sample = math.ceil(start * rate)
    end_sample = math.ceil(end * rate)
    return (f"asettb=1/{rate},atrim=start_pts={first_sample}:end_pts={end_sample},"
            f"asetpts=PTS-({first_sample})")


def _audio_overlap(probe, start, end):
    if not probe["has_audio"]:
        return None
    audio_start = max(start, probe["audio_start"])
    audio_end = min(end, probe["audio_start"] + probe["audio_duration"])
    if audio_start < audio_end:
        return audio_start - start, audio_end - start


def media_receipt(target, probe):
    return {
        "video_path": str(target), "sha256": digest(target), "size_bytes": target.stat().st_size,
        **{key: probe[key] for key in ("frames", "fps", "width", "height", "has_audio", "sample_rate", "channels")},
        "audio_start": float(probe["audio_start"]) if probe["has_audio"] else None,
        "audio_duration": float(probe["audio_duration"]) if probe["has_audio"] else None,
    }


def _verify_trim_audio(source, rendered, overlap):
    if rendered["has_audio"] != (overlap is not None):
        raise ValueError("H3 trim changed the expected audio layout")
    if overlap is None:
        return
    if (rendered["sample_rate"], rendered["channels"]) != (source["sample_rate"], source["channels"]):
        raise ValueError("H3 trim changed the source audio format")
    start = rendered["audio_start"] - rendered["video_start"]
    end = start + rendered["audio_duration"]
    # The output renders delayed sound onto the common clock as leading silence.
    # MP4 edit-list times can round even with sample-aligned cut timestamps.
    tolerance = Fraction(2, 1000)
    if abs(start) > tolerance or abs(end - overlap[1]) > tolerance:
        raise ValueError("H3 trim did not preserve the planned audio timestamps")


def trim_segment(segment, output, *, codec=DEFAULT_CODEC, encoder="auto", quality_mode=DEFAULT_QUALITY_MODE):
    source = Path(segment["source"]).resolve(strict=True)
    target = Path(output).absolute()
    if target.suffix.lower() != ".mp4" or target.exists() or target.is_symlink():
        raise ValueError("Choose a new MP4 output for the H3 trim")
    source_probe = probe_video(source)
    expected, wanted = segment["frames"], segment["edit_frames"]
    if type(expected) is not int or type(wanted) is not int or not 0 < wanted <= expected:
        raise ValueError("H3 plan has invalid source or edit frame counts")
    if source_probe["frames"] != expected:
        raise ValueError(f"H3 source has {source_probe['frames']} frames, expected {expected} from its plan")
    start, end = video_interval(source_probe, 0, wanted)
    overlap = _audio_overlap(source_probe, start, end)
    audio = ["-an"]
    if overlap is not None:
        audio_bitrate = _smart_audio_bitrate(source, channels=source_probe["channels"], quality_mode=quality_mode)
        audio = ["-map", "0:a:0", "-af", audio_filter(source_probe, 0, wanted)
                 + f",aresample={source_probe['sample_rate']}:first_pts=0", "-c:a", "aac", "-b:a", audio_bitrate]
    route, v_args, calibration = picture_codec_route(
        [source], width=source_probe["width"], height=source_probe["height"],
        quality_mode=quality_mode, codec=codec, encoder=encoder,
    )
    # Restore exact 24fps link framerate after setpts so FFmpeg 7 HEVC/VBV rate control never falls back to 1/time_base.
    vf = f"trim=end_frame={wanted},setpts=PTS-STARTPTS,fps={FPS},{SETPARAMS_BT709}"
    if route.video_filter:
        vf += f",{route.video_filter.lstrip(',')}"
    call([
        ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-xerror",
        "-copyts", *route.input_args, "-i", str(source), "-map", "0:v:0", "-vf", vf,
        "-r", str(FPS), "-fps_mode", "cfr",
        *v_args,
        *audio, "-movflags", "+faststart", str(target),
    ])
    rendered = probe_video(target)
    if (rendered["frames"], rendered["width"], rendered["height"], rendered["video_start"]) != (
        wanted, source_probe["width"], source_probe["height"], 0,
    ):
        raise ValueError("H3 trim output did not match the planned frame range or dimensions")
    _verify_trim_audio(source_probe, rendered, overlap)
    src_bps = probe_source_bitrate_bps(metadata(source), source)
    qrep = build_quality_report(
        src_bps, target, quality_mode=quality_mode, encoder=route.name, route_id=route.id,
        calibration=calibration, color_tags=list(COLOR_TAGS[2:]),
    )
    return {**media_receipt(target, rendered), "source_frames": expected, "trimmed_frames": expected - wanted,
            "audio_silence_prefix_seconds": float(overlap[0]) if overlap is not None else None,
            "quality_report": qrep}
