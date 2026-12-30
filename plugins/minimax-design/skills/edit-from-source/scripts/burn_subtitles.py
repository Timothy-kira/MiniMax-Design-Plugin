"""Burn ASS captions into one full video and copy the original audio into MP4."""

import argparse
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import struct
import tempfile

from media_input import record_media_provenance, trace_media_provenance

from media_acceleration import (
    CODECS,
    DEFAULT_CODEC,
    DEFAULT_QUALITY_MODE,
    QUALITY_MODES,
    optically_center_ass_bytes,
    probe_source_bitrate_bps,
    subtitle_overlay_graph,
    validate_codec,
    validate_quality_mode,
)

from fast_media import (
    ENCODERS,
    _color_args,
    _is_10bit_pix_fmt,
    _setparams_filter,
    _with_x265_color_vui,
    build_quality_report,
    encoder_routes,
    ffmpeg,
    mark_route_failed,
    metadata,
    output_path,
    transcode,
)


def _start_offset(probe):
    """Return the authored playback origin in seconds."""
    raw = probe["format"].get("start_time")
    if raw in (None, "N/A"):
        return Fraction(0)
    return Fraction(str(raw))


def _audio_timing(probe, offset):
    args = []
    if "mp4" not in probe["format"].get("format_name", "").split(","):
        return args
    tracks = [s for s in probe["streams"] if s["codec_type"] == "audio"]
    for index, stream in enumerate(tracks):
        if stream.get("codec_name") != "aac":
            continue
        start = stream.get("start_time")
        duration = stream.get("duration")
        if start in (None, "N/A") or duration in (None, "N/A"):
            continue
        if Fraction(str(start)) <= 0 or Fraction(str(duration)) <= 0:
            continue
        # A delayed MP4 AAC track can end inside the final AAC frame. During
        # stream copy FFmpeg may infer its full length from codec frame size.
        # Preserve the authored track end without changing compressed samples.
        time_base = Fraction(stream["time_base"])
        end = round((Fraction(str(start)) + Fraction(str(duration))) / time_base)
        end -= round(offset / time_base)
        args.extend(
            [
                f"-bsf:a:{index}",
                rf"setts=duration=min(DURATION\,{end}-PTS)",
            ]
        )
    return args


def _file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _approved_export(receipt, source, subtitles):
    approval = json.loads(receipt.read_bytes())
    if (not isinstance(approval, dict) or approval.get("schema") != "minimax-subtitle-export-v1"
            or not isinstance(approval.get("user_request"), str) or not approval["user_request"].strip()
            or approval.get("source_path") != str(source) or approval.get("ass_path") != str(subtitles)):
        raise ValueError("Subtitle export approval does not match the exact source and subtitle paths")
    captions = subtitles.read_bytes()
    if (hashlib.sha256(captions).hexdigest() != approval.get("ass_sha256")
            or _file_sha(source) != approval.get("source_sha256")):
        raise ValueError("Source or subtitles changed after export approval")
    dialogue = approval.get("dialogue_approval")
    if dialogue is not None and _file_sha(Path(dialogue["path"])) != dialogue["sha256"]:
        raise ValueError("The approved dialogue changed after export approval")
    return approval, captions


def _music_icon(spec, approved=False):
    required = {"intervals", "x"}
    if approved:
        required.add("sha256")
    if (not isinstance(spec, dict) or not required <= spec.keys()
            or spec.keys() - required - {"path", "y", "lyric_center_y", "width"}):
        raise ValueError("Provide music icon intervals and x with optional width and PNG path")
    if ("y" in spec) == ("lyric_center_y" in spec):
        raise ValueError("Provide exactly one of music icon y or lyric_center_y")
    vertical = "y" if "y" in spec else "lyric_center_y"
    if any(type(spec[key]) is not int or spec[key] < 0 for key in ("x", vertical)):
        raise ValueError("Music icon coordinates must be nonnegative integers")
    if "width" in spec and (type(spec["width"]) is not int or spec["width"] < 1):
        raise ValueError("Music icon width must be a positive integer")
    if "path" in spec:
        if not isinstance(spec["path"], str):
            raise ValueError("Provide an absolute music icon path")
        path = Path(spec["path"])
    else:
        path = Path(__file__).resolve().parents[1] / "assets/outlined-music-note.png"
    if not path.is_absolute() or path.suffix.lower() != ".png":
        raise ValueError("Choose an absolute path to the music icon PNG")
    path = path.resolve(strict=True)
    intervals = spec["intervals"]
    if not isinstance(intervals, list) or not intervals or any(
        not isinstance(pair, list)
        or len(pair) != 2
        or any(type(second) not in (int, float) or not math.isfinite(second) for second in pair)
        or not 0 <= pair[0] < pair[1]
        for pair in intervals
    ):
        raise ValueError("Music icon intervals must contain finite, increasing start and end seconds")
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("The music icon is not a PNG")
    digest = hashlib.sha256(data).hexdigest()
    if approved and spec["sha256"] != digest:
        raise ValueError("The music icon changed after export approval")
    return path, data, {**spec, "path": str(path), "sha256": digest}


def _place_music_icon(icon, png, video_height):
    if "y" in icon and "width" in icon:
        return icon

    # PNG's mandatory IHDR starts with the native width and height.
    if len(png) < 24 or png[8:16] != b"\x00\x00\x00\x0dIHDR":
        raise ValueError("Music icon PNG is missing its image dimensions")
    native_width, native_height = struct.unpack_from(">II", png, 16)
    if not native_width or not native_height:
        raise ValueError("Music icon PNG must have positive dimensions")

    if "width" in icon:
        width = icon["width"]
        height = max(1, round(width * native_height / native_width))
    else:
        height = max(1, round(32 * video_height / 1080))
        width = max(1, round(height * native_width / native_height))

    y = icon["y"] if "y" in icon else round(
        icon["lyric_center_y"] - height / 2 - 4 * video_height / 1080
    )
    return {**icon, "width": width, "height": height, "y": y}


def _video_filter(index, route, music_icon, *, src_is_10bit=False, ffmpeg_exe=None, color_tags=None):
    preserve_10bit = "yuv420p10le" in route.output_args or "p010le" in route.output_args
    pre_in = f"0:{index}"
    steps = []
    sp_filter = _setparams_filter(color_tags or [])
    if src_is_10bit and not preserve_10bit:
        sp_part = f",{sp_filter}" if sp_filter else ""
        steps.append(f"[0:{index}]scale=flags=accurate_rnd+full_chroma_int:sws_dither=ed{sp_part},format=yuv420p[src8]")
        pre_in = "src8"
    elif sp_filter:
        steps.append(f"[0:{index}]{sp_filter}[src_tagged]")
        pre_in = "src_tagged"
    steps.append(subtitle_overlay_graph(pre_in, "captioned", "subtitle.ass", ffmpeg_exe=ffmpeg_exe, tag="sub", is_10bit=preserve_10bit))
    cur = "captioned"
    extra_inputs = []
    if music_icon is not None:
        windows = "+".join(
            f"gte(t,{start})*lt(t,{end})" for start, end in music_icon["intervals"]
        )
        steps.append(
            f"[1:v]trim=end_frame=1,scale={music_icon['width']}:{music_icon.get('height', -1)}:flags=lanczos[icon]"
        )
        steps.append(
            f"[{cur}][icon]overlay={music_icon['x']}:{music_icon['y']}:enable='{windows}':format=auto[with_icon]"
        )
        cur = "with_icon"
        extra_inputs = ["-threads", "1", "-i", "music-icon.png"]
    if route.video_filter:
        steps.append(f"[{cur}]{route.video_filter.lstrip(',')}[composed]")
        cur = "composed"
    return [
        *extra_inputs,
        "-filter_complex_threads", "4",
        "-filter_complex", ";".join(steps),
    ], f"[{cur}]"


def burn(args):
    source = args.source.resolve(strict=True)
    subtitles = args.ass.resolve(strict=True)
    if subtitles.suffix.lower() not in {".ass", ".ssa"}:
        raise ValueError("Provide ASS or SSA subtitles")
    receipt = getattr(args, "approval", None)
    user_request = getattr(args, "user_request", None)
    if user_request is not None and (receipt or not user_request.strip()):
        raise ValueError("Provide a nonempty subtitle request without an approval receipt")
    icon_spec = getattr(args, "music_icon", None)
    if receipt and icon_spec is not None:
        raise ValueError("Approved exports use the music icon recorded in the approval receipt")
    inputs = [source, subtitles]
    provenance = {}
    if receipt:
        receipt = receipt.resolve(strict=True)
        approved, exact_captions = _approved_export(receipt, source, subtitles)
        inputs.append(receipt)
        source_sha256 = approved["source_sha256"]
        icon_spec = approved.get("music_icon")
        provenance = {"approval": str(receipt), "ass_sha256": approved["ass_sha256"]}
    elif user_request is not None:
        exact_captions = subtitles.read_bytes()
        source_sha256 = _file_sha(source)
        provenance = {
            "authorization": "direct_local_request",
            "user_request": user_request,
            "source_sha256": source_sha256,
            "ass_sha256": hashlib.sha256(exact_captions).hexdigest(),
        }
    icon = None
    if icon_spec is not None:
        icon_path, icon_data, icon = _music_icon(icon_spec, approved=bool(receipt))
        inputs.append(icon_path)
    target = output_path(args.output, inputs)
    if receipt and target.exists():
        raise FileExistsError(f"Approved export requires a new output path: {target}")
    if user_request is not None and target.exists():
        raise FileExistsError(f"Subtitle export requires a new output path: {target}")

    probe = metadata(source)
    video = next(
        (
            stream
            for stream in probe["streams"]
            if stream["codec_type"] == "video"
            and not stream.get("disposition", {}).get("attached_pic")
            and (args.video_stream is None or stream["index"] == args.video_stream)
        ),
        None,
    )
    if not video:
        raise ValueError("Could not find the requested picture stream")
    pix_fmt = str(video.get("pix_fmt") or "")
    if str(video.get("color_transfer")) in {"smpte2084", "arib-std-b67", "16", "18"} or (
        pix_fmt not in {"yuv420p", "yuv420p10le", "nv12", "p010le"}
    ):
        raise ValueError("This H.264 subtitle export requires 8-bit or 10-bit SDR (yuv420p / yuv420p10le)")

    quality_mode = validate_quality_mode(getattr(args, "quality_mode", DEFAULT_QUALITY_MODE))
    req_codec = validate_codec(getattr(args, "codec", DEFAULT_CODEC))
    src_is_10bit = _is_10bit_pix_fmt(pix_fmt)
    src_bps = probe_source_bitrate_bps(probe, source, video)

    if icon is not None:
        icon = _place_music_icon(icon, icon_data, video["height"])
        if icon["x"] + icon["width"] > video["width"] or not 0 <= icon["y"] < video["height"]:
            raise ValueError("Place the music icon within the output picture")

    time_base = Fraction(video["time_base"])
    offset = _start_offset(probe)
    workload = "subtitle-export+overlay" if icon is not None else "subtitle-export"
    routes, calibration = encoder_routes(
        args.encoder, source, workload, video_index=video["index"], media=probe,
        quality_mode=quality_mode, codec=req_codec,
    )

    timing = [
        "-copyts",
        "-abort_on",
        "empty_output",
    ]
    # Let libass see playback-relative times, then restore the authored offset
    # at the muxer. Rewriting picture PTS with setpts loses its frame durations.
    if offset:
        timing.extend(["-itsoffset", f"{-float(offset):.6f}"])
    mapping = [
        "-map",
        "0:a?",
        "-map",
        "0:s?",
        "-map_chapters",
        "0",
        "-map_metadata",
        "0",
        "-fps_mode",
        "passthrough",
        "-enc_time_base:v",
        f"{time_base.numerator}:{time_base.denominator}",
        "-video_track_timescale",
        str(time_base.denominator),
        "-c:a",
        "copy",
        *_audio_timing(probe, offset),
        "-c:s",
        "copy",
        "-avoid_negative_ts",
        "disabled",
        "-movflags",
        "+faststart",
    ]
    if offset:
        mapping.extend(["-output_ts_offset", f"{float(offset):.6f}"])
    color = _color_args(video, default_hd_bt709=True)
    ff_exe = ffmpeg()
    attempts = []
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp)
        staged_subtitles = stage / "subtitle.ass"
        raw_ass_bytes = exact_captions if provenance else subtitles.read_bytes()
        staged_subtitles.write_bytes(optically_center_ass_bytes(raw_ass_bytes))
        if icon is not None:
            (stage / "music-icon.png").write_bytes(icon_data)
        ready = stage / "delivery.mp4"
        for route in routes:
            picture_filter, video_map = _video_filter(
                video["index"], route, icon, src_is_10bit=src_is_10bit, ffmpeg_exe=ff_exe, color_tags=color
            )
            try:
                transcode(
                    [
                        *timing,
                        *route.input_args,
                        "-i",
                        str(source),
                        *picture_filter,
                        "-map",
                        video_map,
                        *mapping,
                        *_with_x265_color_vui(route.output_args, color),
                        *color,
                        ready.name,
                    ],
                    stage,
                )
            except RuntimeError as error:
                attempts.append({"route": route.id, "render_error": str(error)})
                mark_route_failed(route, calibration, error)
            else:
                if provenance:
                    if _file_sha(source) != source_sha256:
                        raise ValueError("Source changed during the subtitle export")
                    os.link(ready, target)
                else:
                    ready.replace(target)
                qrep = build_quality_report(
                    src_bps, target, quality_mode=quality_mode, encoder=route.name, route_id=route.id,
                    calibration=calibration, color_tags=color,
                )
                prov_parents = [
                    {"path": str(source), "role": "video_source"},
                    {"path": str(subtitles), "role": "subtitles"},
                ]
                if icon is not None and icon.get("path"):
                    prov_parents.append({"path": str(icon["path"]), "role": "music_icon"})
                record_media_provenance(target, operation="burn_subtitles", parents=prov_parents)
                lin = trace_media_provenance(target)
                return {
                    "output": str(target),
                    "encoder": route.name,
                    "route": route.id,
                    "quality_mode": quality_mode,
                    "audio": "stream copy",
                    "attempts": attempts,
                    "calibration": calibration,
                    "quality_report": qrep,
                    **(
                        {
                            "source_lineage": {
                                "max_generation_depth": lin["max_generation_depth"],
                                "root_sources": lin["root_sources"],
                                "intermediate_sources": lin["intermediate_sources"],
                            }
                        }
                        if lin.get("tracked")
                        else {}
                    ),
                    **({"music_icon": icon} if icon is not None else {}),
                    **provenance,
                }
    failures = "\n".join(f"{a['route']}: {a['render_error']}" for a in attempts)
    raise RuntimeError(f"Subtitle render failed\n{failures}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("ass", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--video-stream", type=int, help="absolute source stream index")
    parser.add_argument(
        "--music-icon",
        type=json.loads,
        help="JSON object with display intervals, x, either y or lyric_center_y, and optional width and PNG path",
    )
    authorization = parser.add_mutually_exclusive_group()
    authorization.add_argument("--approval", type=Path, help="Exact-file approval receipt for a reviewed final export")
    authorization.add_argument("--user-request", help="User's direct request to export local subtitles")
    parser.add_argument(
        "--codec",
        choices=list(CODECS),
        default=DEFAULT_CODEC,
        help="hevc (default hvc1), h264, or auto (follow source codec)",
    )
    parser.add_argument(
        "--encoder",
        choices=["auto", *(name for name in ENCODERS if name not in {"h264_vaapi", "hevc_vaapi"})],
        default="auto",
    )
    parser.add_argument(
        "--quality-mode",
        choices=list(QUALITY_MODES),
        default=DEFAULT_QUALITY_MODE,
        help="high (default source-aware visually lossless), master (archival / 10-bit), or balanced",
    )
    args = parser.parse_args()
    try:
        print(json.dumps(burn(args), ensure_ascii=True, indent=2))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
