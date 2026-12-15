"""Assemble native H3 sources on the frozen picture clock and measure each cut."""

from array import array
from fractions import Fraction
import math
from pathlib import Path
import sys

from fast_media import call, ffmpeg
from h3_edit_trim import (
    FPS,
    FRAME_TICK,
    PICTURE_CODEC,
    audio_filter,
    media_receipt,
    picture_codec_args,
    probe_video,
    video_interval,
)


AUDIO_RATE = 48000
SAMPLES_PER_FRAME = AUDIO_RATE // FPS
QUIET_PEAK = round(32768 * 10 ** (-48 / 20))


def decode_frames(source, probe, indexes):
    indexes = sorted(set(indexes))
    if not indexes:
        return {}
    selector = "+".join(f"eq(n\\,{index})" for index in indexes)
    raw = call([
        ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-filter_threads", "2",
        "-i", str(source), "-map", "0:v:0", "-an", "-vf", f"select={selector}",
        "-frames:v", str(len(indexes)), "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
        "-f", "rawvideo", "-threads", "1", "pipe:1",
    ])
    size = probe["width"] * probe["height"] * 3
    if len(raw) != len(indexes) * size:
        raise ValueError("Could not decode each exact H3 seam frame")
    return {index: raw[offset * size:(offset + 1) * size] for offset, index in enumerate(indexes)}


def inspect_seams(segments, probes, *, preserve_duration=False):
    pictures = []
    for index, (segment, probe) in enumerate(zip(segments, probes)):
        end = segment["edit_frames"]
        indexes = []
        if index > 0:
            indexes.extend(range(min(2, end)))
        if index + 1 < len(segments):
            indexes.extend(range(max(0, end - 2), end))
        pictures.append(decode_frames(segment["source"], probe, indexes))

    starts = [0]
    joins = []
    for left, right, a, b in zip(segments, segments[1:], pictures, pictures[1:]):
        end = left["edit_frames"]
        last, first = a[end - 1], b[0]
        exact = last == first
        # An exact match surrounded by movement is a single shared seam frame.
        # Retain matches in a still hold, or where the neighbours are unknown.
        remove = int(not preserve_duration and exact and end >= 2 and right["edit_frames"] >= 2
                     and a[end - 2] != last and b[1] != first)
        starts.append(remove)
        joins.append({
            "from": left["id"], "to": right["id"], "exact_rgb_match": exact,
            "mean_rgb_difference": 0.0 if exact else round(sum(abs(x - y) for x, y in zip(last, first)) / len(last), 6),
            "removed_incoming_frames": remove,
        })
    return starts, joins


def audio_range(probe, start_frame, end_frame):
    start, end = video_interval(probe, start_frame, end_frame)
    if not probe["has_audio"]:
        return start, end, None
    audio_start = max(start, probe["audio_start"])
    audio_end = min(end, probe["audio_start"] + probe["audio_duration"])
    return start, end, (audio_start, audio_end) if audio_start < audio_end else None


def sample_filter(probe, start_frame, end_frame, layout):
    samples = int((end_frame - start_frame) * SAMPLES_PER_FRAME)
    return (f"{audio_filter(probe, start_frame, end_frame)},"
            f"aresample={AUDIO_RATE}:first_pts=0,aformat=sample_fmts=fltp:channel_layouts={layout},"
            f"apad=whole_len={samples},atrim=end_sample={samples},asetpts=N/SR/TB")


def pcm(data):
    samples = array("h")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def handle_peak(source, probe, begin, end, layout, channels):
    start, stop, overlap = audio_range(probe, begin, end)
    if overlap != (start, stop):
        return None
    raw = call([
        ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-copyts",
        "-i", str(source), "-map", "0:a:0", "-vn", "-af", sample_filter(probe, begin, end, layout),
        "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
    ])
    expected = int((end - begin) * SAMPLES_PER_FRAME) * channels * 2
    return max(map(abs, pcm(raw))) if len(raw) == expected else None


def select_crossfade(segments, probes, starts, joins, requested_ms, layout, channels):
    windows = {}
    for index, join in enumerate(joins):
        join["audio_crossfade"] = {"status": "off", "requested_ms": requested_ms}
        if not requested_ms:
            continue
        detail = join["audio_crossfade"]
        detail.update(status="skipped", reason="missing_clean_handles")
        if not channels:
            continue
        left, right = segments[index:index + 2]
        length = Fraction(requested_ms * FPS, 1000)
        out_frame, in_frame = left["edit_frames"], starts[index + 1]
        if out_frame + length > left["frames"] or in_frame + length >= right["edit_frames"]:
            continue
        a = handle_peak(left["source"], probes[index], out_frame, out_frame + length, layout, channels)
        b = handle_peak(right["source"], probes[index + 1], in_frame, in_frame + length, layout, channels)
        if a is None or b is None:
            continue
        detail.update(outgoing_handle_peak=round(a / 32768, 6), incoming_handle_peak=round(b / 32768, 6))
        if max(a, b) > QUIET_PEAK:
            detail["reason"] = "handles_above_quiet_threshold"
            continue
        detail.pop("reason")
        detail.update(status="applied", applied_ms=requested_ms, quiet_peak_threshold_dbfs=-48)
        windows[index] = length
    return windows


def audio_segment_graph(index, probe, start, end, layout, crossfades):
    start_time, end_time, overlap = audio_range(probe, start, end)
    length = (end - start) * SAMPLES_PER_FRAME
    if overlap is None:
        source = f"anullsrc=r={AUDIO_RATE}:cl={layout},atrim=end_sample={length},asetpts=N/SR/TB[a{index}]"
        return [source], float(end_time - start_time), 0.0

    filters = []
    audio_in = f"[{index}:a:0]"
    if index in crossfades:
        tail = sample_filter(probe, end, end + crossfades[index], layout)
        filters.extend([f"{audio_in}asplit=2[main{index}][tail{index}]", f"[tail{index}]{tail}[handle{index}]"])
        audio_in = f"[main{index}]"
    main = sample_filter(probe, start, end, layout)
    if index - 1 not in crossfades:
        filters.append(f"{audio_in}{main}[a{index}]")
    else:
        n = int(crossfades[index - 1] * SAMPLES_PER_FRAME)
        filters.extend([
            f"{audio_in}{main},asplit=2[head{index}][rest{index}]",
            f"[head{index}]atrim=end_sample={n},asetpts=N/SR/TB[begin{index}]",
            f"[rest{index}]atrim=start_sample={n},asetpts=N/SR/TB[after{index}]",
            f"[handle{index - 1}][begin{index}]acrossfade=ns={n}:c1=tri:c2=tri[blend{index}]",
            f"[blend{index}][after{index}]concat=n=2:v=0:a=1,asetpts=N/SR/TB[a{index}]",
        ])
    return filters, float(overlap[0] - start_time), float(end_time - overlap[1])


def measure_audio_seams(output, joins, total_frames, channels):
    audio = pcm(call([
        ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-i", str(output),
        "-map", "0:a:0", "-vn", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
    ]))
    expected = total_frames * SAMPLES_PER_FRAME
    measured = len(audio) // channels
    # AAC terminal padding is at most one packet and does not change seam sampling.
    if not expected <= measured <= expected + 1024:
        raise ValueError("The joined audio does not cover its picture duration on the sample clock")
    window = AUDIO_RATE // 100 * channels  # A 10-ms window per side.
    for join in joins:
        cut = join["at_frame"] * SAMPLES_PER_FRAME * channels
        before = audio[max(0, cut - window):cut]
        after = audio[cut:cut + window]
        jump = max(abs(x - y) for x, y in zip(before[-channels:], after[:channels]))
        join["audio_measurement"] = {
            "at_sample": cut // channels, "peak_sample_jump": round(jump / 32768, 6),
            "left_rms": round(math.sqrt(sum(value * value for value in before) / len(before)) / 32768, 6),
            "right_rms": round(math.sqrt(sum(value * value for value in after) / len(after)) / 32768, 6),
        }


def concat_segments(segments, output, *, crossfade_ms=0, preserve_duration=False):
    """Render a single take directly from its original downloads into a fresh staging file."""
    if len(segments) < 2 or len({segment["take"] for segment in segments}) != 1:
        raise ValueError("Join at least two ordered H3 segments of the same take")
    if len({segment["id"] for segment in segments}) != len(segments):
        raise ValueError("Each H3 source segment may appear only once in a join")
    if type(crossfade_ms) is not int or not 0 <= crossfade_ms <= 100:
        raise ValueError("Set crossfade_ms to a whole number between 0 and 100")
    output = Path(output).absolute()
    if output.suffix.lower() != ".mp4" or output.exists() or output.is_symlink():
        raise ValueError("Choose a new MP4 output for the H3 join")

    probes = [probe_video(Path(segment["source"])) for segment in segments]
    shape = probes[0]["width"], probes[0]["height"]
    for segment, probe in zip(segments, probes):
        frozen, wanted = segment["frames"], segment["edit_frames"]
        if type(frozen) is not int or type(wanted) is not int or not 0 < wanted <= frozen:
            raise ValueError("H3 plan has invalid source or edit frame counts")
        if probe["frames"] != frozen or (probe["width"], probe["height"]) != shape:
            raise ValueError(f"H3 source does not match its frozen frame count or common dimensions: {segment['id']}")
    channels = max((probe["channels"] for probe in probes if probe["has_audio"]), default=0)
    if channels > 2:
        raise ValueError("H3 joins support native mono or stereo audio")
    layout = "mono" if channels == 1 else "stereo"
    starts, joins = inspect_seams(segments, probes, preserve_duration=preserve_duration)
    crossfades = select_crossfade(segments, probes, starts, joins, crossfade_ms, layout, channels)

    filters, spans = [], []
    frames = 0
    for index, (segment, probe, start) in enumerate(zip(segments, probes, starts)):
        end = segment["edit_frames"]
        filters.append(f"[{index}:v:0]trim=start_frame={start}:end_frame={end},"
                       f"settb=expr=1/{FPS},setpts=N,format=yuv420p[v{index}]")
        audio = None
        if channels:
            local, leading, trailing = audio_segment_graph(index, probe, start, end, layout, crossfades)
            filters.extend(local)
            audio = {"leading_silence_seconds": leading, "trailing_silence_seconds": trailing}
        spans.append({**segment, "source_in_frame": start, "source_out_frame_exclusive": end,
                      "at_frame": frames, "frames_used": end - start, "audio": audio})
        if index:
            joins[index - 1].update(at_frame=frames, at_seconds=float(frames * FRAME_TICK))
        frames += end - start

    count = len(segments)
    filters.append("".join(f"[v{i}]" for i in range(count))
                   + f"concat=n={count}:v=1:a=0,settb=expr=1/{FPS},setpts=N[picture]")
    audio_args = ["-an"]
    if channels:
        filters.append("".join(f"[a{i}]" for i in range(count))
                       + f"concat=n={count}:v=0:a=1,asetpts=N/SR/TB[sound]")
        audio_args = ["-map", "[sound]", "-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", str(channels)]
    inputs = [value for segment in segments for value in ("-i", str(segment["source"]))]
    call([
        ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-xerror", "-copyts", *inputs,
        "-filter_complex_threads", "4", "-filter_complex", ";".join(filters), "-map", "[picture]",
        "-r", str(FPS), "-fps_mode", "cfr", *picture_codec_args([segment["source"] for segment in segments]), *audio_args,
        "-movflags", "+faststart", str(output),
    ])
    observed = probe_video(output)
    if (observed["frames"], observed["width"], observed["height"], observed["video_start"]) != (frames, *shape, 0):
        raise ValueError("The joined output did not match its exact picture clock and frame count")
    if observed["has_audio"] != bool(channels):
        raise ValueError("The joined output did not preserve its expected audio presence")
    if channels:
        if (observed["sample_rate"], observed["channels"]) != (AUDIO_RATE, channels):
            raise ValueError("The joined output did not match its planned audio format")
        if abs(observed["audio_start"]) > Fraction(2, 1000):
            raise ValueError("The joined audio did not start on the picture timeline")
        if abs(observed["audio_duration"] - frames * FRAME_TICK) > Fraction(1024, AUDIO_RATE):
            raise ValueError("The joined audio duration did not match the picture timeline")
        measure_audio_seams(output, joins, frames, channels)
    return {**media_receipt(output, observed), "segments": spans, "seams": joins,
            "audio": {"mode": "source_with_verified_handles" if crossfades else "source", "sample_rate": observed["sample_rate"]}}
