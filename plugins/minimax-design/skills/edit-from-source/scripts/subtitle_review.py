"""Make a timed subtitle contact sheet and audit a subtitle-only export."""

from argparse import ArgumentParser
from collections import deque
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory


def ass_seconds(value):
    hours, minutes, seconds = value.strip().split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def boundary_times(path, limit, duration, frame_period):
    """Include frames on both sides of sampled subtitle events."""
    if not path:
        return []
    events = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.lower().startswith("dialogue:"):
            fields = line.split(":", 1)[1].split(",", 9)
            if len(fields) != 10:
                raise ValueError("Invalid ASS dialogue event")
            start, end = map(ass_seconds, fields[1:3])
            if 0 <= start < end and start < duration:
                events.append((start, end))
    events.sort()
    if len(events) > limit:
        events = [
            events[round(i * (len(events) - 1) / (limit - 1))] for i in range(limit)
        ]
    return [
        max(0.0, min(t, duration - frame_period))
        for start, end in events
        for t in (start - frame_period, start, end - frame_period, end)
    ]


def locate_video(container, stream_index):
    if stream_index is None:
        return container.streams.video[0]
    return next(
        stream for stream in container.streams.video if stream.index == stream_index
    )


def video_signature(stream):
    codec = stream.codec_context
    return {
        "size": [codec.width, codec.height],
        "frames": stream.frames or None,
        "avg_rate": str(stream.average_rate or ""),
        "start": str((stream.start_time or 0) * stream.time_base),
        "duration": str(stream.duration * stream.time_base)
        if stream.duration
        else None,
        "colors": [
            codec.color_range,
            codec.colorspace,
            codec.color_trc,
            codec.color_primaries,
        ],
    }


def audio_signature(container):
    tracks = container.streams.audio
    hashes = {stream.index: hashlib.sha256() for stream in tracks}
    counts = dict.fromkeys(hashes, 0)
    if hashes:
        for packet in container.demux(*tracks):
            index = packet.stream.index
            if not packet.size:
                continue
            times = [
                None if ts is None else str(ts * packet.time_base)
                for ts in (packet.pts, packet.dts, packet.duration)
            ]
            hashes[index].update(json.dumps([packet.size, *times]).encode("ascii"))
            hashes[index].update(bytes(packet))
            counts[index] += 1
    return [
        {
            "codec": stream.codec_context.name,
            "packets": counts[stream.index],
            "payload_and_timestamps": hashes[stream.index].hexdigest(),
        }
        for stream in tracks
    ]


def sample_frames(container, stream, requested, width, duration):
    """Scale only selected frames, and seek between distant groups on long footage."""
    codec = stream.codec_context
    width = min(width, codec.width)
    height = max(1, round(codec.height * width / codec.width))
    origin = (
        Fraction(container.start_time, 1_000_000)
        if container.start_time is not None
        else ((stream.start_time or 0) * stream.time_base)
    )
    groups = []
    for seconds in requested:
        if not groups or (duration > 60 and seconds - groups[-1][-1] > 8):
            groups.append([])
        groups[-1].append(seconds)
    captured = []
    for group in groups:
        todo = deque(group)
        if duration > 60 and group[0] > 2:
            try:
                container.seek(
                    math.floor((origin + group[0] - 0.5) / stream.time_base),
                    stream=stream,
                    backward=True,
                )
            except (OSError, ValueError):
                container.seek(math.floor(origin / stream.time_base), stream=stream)
        last = None
        for frame in container.decode(stream):
            if frame.pts is None:
                continue
            actual = float(frame.pts * frame.time_base - origin)
            last = (actual, frame)
            if todo[0] > actual + 1e-7:
                continue
            thumb = frame.reformat(
                width=width, height=height, format="rgb24"
            ).to_image()
            while todo and todo[0] <= actual + 1e-7:
                captured.append((todo.popleft(), actual, thumb))
            if not todo:
                break
        if last and todo:
            actual, frame = last
            thumb = frame.reformat(
                width=width, height=height, format="rgb24"
            ).to_image()
            captured.extend((time, actual, thumb) for time in todo)
    return captured


def review(
    source, sheet, export=None, ass=None, at=(), width=270, limit=4, video_stream=None
):
    import av
    from PIL import Image, ImageDraw

    shown = export or source
    with av.open(str(shown)) as container:
        video = locate_video(container, None if export else video_stream)
        video.thread_type = "AUTO"
        output_video = video_signature(video)
        duration = float((video.duration or 0) * video.time_base)
        effective_fps = float(
            video.average_rate
            or ((video.frames / duration) if video.frames and duration > 0 else 0)
            or video.base_rate
            or 24
        )
        period = 1 / effective_fps
        if not duration or not 2 <= limit <= 12 or not 16 <= width <= 1920:
            raise ValueError(
                "Expected a timed video, width 16–1920 and 2–12 ASS events"
            )
        if any(not math.isfinite(t) or not 0 <= t < duration for t in at):
            raise ValueError("Review times must be inside the video")
        if not at and not ass:
            at = (0.0, duration / 2, max(0, duration - period))
        requested = sorted(
            set(
                round(t, 7)
                for t in (*at, *boundary_times(ass, limit, duration, period))
            )
        )
        if not requested:
            raise ValueError("No sample times or ASS subtitle events")
        frames = sample_frames(container, video, requested, width, duration)
    if len(frames) != len(requested):
        raise ValueError("Could not extract all requested review frames")
    tile_w, tile_h = frames[0][2].size
    columns = min(4, len(frames))
    row_h = tile_h + 18
    contact = Image.new(
        "RGB", (tile_w * columns, row_h * math.ceil(len(frames) / columns)), "black"
    )
    draw = ImageDraw.Draw(contact)
    for index, (requested_time, actual, thumb) in enumerate(frames):
        x, y = index % columns * tile_w, index // columns * row_h
        contact.paste(thumb, (x, y))
        draw.text(
            (x + 6, y + tile_h + 1),
            f"{requested_time:.3f} -> {actual:.3f}s",
            fill="white",
        )
    sheet = sheet.resolve()
    if sheet.suffix.lower() != ".png" or any(
        sheet == item.resolve() or (sheet.exists() and sheet.samefile(item))
        for item in (source, export, ass)
        if item
    ):
        raise ValueError("Choose a separate .png file for the review sheet")
    sheet.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=sheet.parent) as tmp:
        staged = Path(tmp) / "sheet.png"
        contact.save(staged)
        staged.replace(sheet)

    result = {
        "sheet": str(sheet),
        "samples": [
            {"requested": time, "actual": actual} for time, actual, _ in frames
        ],
        "video": output_video,
    }
    if export:
        with av.open(str(source)) as original, av.open(str(export)) as rendered:
            source_video = video_signature(locate_video(original, video_stream))
            audio_original = audio_signature(original)
            audio_export = audio_signature(rendered)
        result["audit"] = {
            "picture_matches": source_video == output_video,
            "audio_packets_and_timestamps_match": audio_original == audio_export,
            "source_picture": source_video,
            "original_audio_packet_counts": [
                track["packets"] for track in audio_original
            ],
        }
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("sheet", type=Path)
    parser.add_argument("--export", type=Path)
    parser.add_argument("--ass", type=Path)
    parser.add_argument("--at", type=float, nargs="+", default=[])
    parser.add_argument("--width", type=int, default=270)
    parser.add_argument("--limit", type=int, default=4, help="ASS events to sample")
    parser.add_argument("--video-stream", type=int)
    args = parser.parse_args()
    result = review(
        args.source,
        args.sheet,
        args.export,
        args.ass,
        args.at,
        args.width,
        args.limit,
        args.video_stream,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    audit = result.get("audit")
    if audit and not (
        audit["picture_matches"] and audit["audio_packets_and_timestamps_match"]
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
