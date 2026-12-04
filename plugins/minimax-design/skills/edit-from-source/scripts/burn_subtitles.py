"""Burn ASS captions into one full video and copy the original audio into MP4."""

import argparse
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from fast_media import (
    ENCODERS,
    encoder_routes,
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


def _color_args(video):
    args = []
    for key, flag, unspecified in (
        ("color_range", "-color_range", "0"),
        ("color_space", "-colorspace", "2"),
        ("color_transfer", "-color_trc", "2"),
        ("color_primaries", "-color_primaries", "2"),
        ("chroma_location", "-chroma_sample_location", "0"),
    ):
        value = video.get(key)
        if value is not None and str(value) not in {
            "unknown",
            "unspecified",
            "reserved",
            "N/A",
            unspecified,
        }:
            args.extend([flag, str(value)])
    return args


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


def burn(args):
    source = args.source.resolve(strict=True)
    subtitles = args.ass.resolve(strict=True)
    if subtitles.suffix.lower() not in {".ass", ".ssa"}:
        raise ValueError("Provide ASS or SSA subtitles")
    receipt = getattr(args, "approval", None)
    user_request = getattr(args, "user_request", None)
    if user_request is not None and (receipt or not user_request.strip()):
        raise ValueError("Provide a nonempty subtitle request without an approval receipt")
    inputs = [source, subtitles]
    provenance = {}
    if receipt:
        receipt = receipt.resolve(strict=True)
        approved, exact_captions = _approved_export(receipt, source, subtitles)
        inputs.append(receipt)
        source_sha256 = approved["source_sha256"]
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
    if video.get("pix_fmt") != "yuv420p" or str(video.get("color_transfer")) in {
        "smpte2084",
        "arib-std-b67",
        "16",
        "18",
    }:
        raise ValueError("This H.264 subtitle export requires 8-bit yuv420p SDR")

    time_base = Fraction(video["time_base"])
    offset = _start_offset(probe)
    routes, calibration = encoder_routes(
        args.encoder, source, "subtitle-export", video_index=video["index"], media=probe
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
        f"0:{video['index']}",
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
    color = _color_args(video)
    attempts = []
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp)
        staged_subtitles = stage / "subtitle.ass"
        if provenance:
            staged_subtitles.write_bytes(exact_captions)
        else:
            shutil.copyfile(subtitles, staged_subtitles)
        ready = stage / "delivery.mp4"
        for route in routes:
            try:
                transcode(
                    [
                        *timing,
                        *route.input_args,
                        "-i",
                        str(source),
                        "-vf",
                        "ass=subtitle.ass" + route.video_filter,
                        *mapping,
                        *route.output_args,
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
                return {
                    "output": str(target),
                    "encoder": route.name,
                    "route": route.id,
                    "audio": "stream copy",
                    "attempts": attempts,
                    "calibration": calibration,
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
    authorization = parser.add_mutually_exclusive_group()
    authorization.add_argument("--approval", type=Path, help="Exact-file approval receipt for a reviewed final export")
    authorization.add_argument("--user-request", help="User's direct request to export local subtitles")
    parser.add_argument(
        "--encoder",
        choices=["auto", *(name for name in ENCODERS if name != "h264_vaapi")],
        default="auto",
    )
    args = parser.parse_args()
    try:
        print(json.dumps(burn(args), ensure_ascii=True, indent=2))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
