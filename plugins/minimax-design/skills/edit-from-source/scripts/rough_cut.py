"""Preview original presentation frames, then render a source-bound cut."""

import argparse
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace

import av
from PIL import Image, ImageDraw, ImageOps

from capture_color_lut import LUT_FILTER, REC709_TAGS, prepare_lut, stage_lut
from fast_media import cpu_threads, decoded_index, frames, metadata, transcode
from media_acceleration import adapt_codec_options, probe_source_bitrate_bps
from media_index import (FINGERPRINTS, PROJECT_INDEX, cached_capture, digest, source_cache,
                         source_stamp, terminal_time)


def absolute(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("Use absolute paths for the original and edit folders")
    return path.resolve()


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _window(pts, unit, target, radius, terminal=None):
    lo = bisect_left(pts, pts[0] + (target - radius) / unit)
    hi = bisect_right(pts, pts[0] + (target + radius) / unit)
    if lo == hi:
        raise ValueError("No presentation frames in the requested window")
    return [
        {
            "frame": i,
            "source_pts": str(pts[i] * unit),
            "time_seconds": float((pts[i] - pts[0]) * unit),
            "following_pts": str(pts[i + 1] * unit) if i + 1 < len(pts) else (
                str(terminal) if terminal is not None else None
            ),
        }
        for i in range(lo, hi)
    ]


def _contact_sheets(review, windows):
    sheets = {}
    workers = min(4, cpu_threads())

    def load_thumb(entry):
        with Image.open(entry["image"]) as image:
            return ImageOps.contain(image.convert("RGB"), (218, 128), Image.Resampling.LANCZOS)

    for edge, entries in windows.items():
        sheets[edge] = []
        for offset in range(0, len(entries), 30):
            page = entries[offset:offset + 30]
            if workers > 1 and len(page) > 1:
                with ThreadPoolExecutor(max_workers=min(workers, len(page))) as pool:
                    thumbs = list(pool.map(load_thumb, page))
            else:
                thumbs = [load_thumb(entry) for entry in page]
            sheet = Image.new("RGB", (5 * 224, ((len(page) + 4) // 5) * 156), "#141414")
            draw = ImageDraw.Draw(sheet)
            for tile, (entry, thumb) in enumerate(zip(page, thumbs)):
                x, y = (tile % 5) * 224, (tile // 5) * 156
                sheet.paste(thumb, (x + (224 - thumb.width) // 2, y + 2))
                draw.text((x + 8, y + 135),
                          f"#{entry['frame']}  {entry['time_seconds']:.4f} s", fill="white")
            path = review / f"{edge}-{offset // 30 + 1}.jpg"
            sheet.save(path, quality=88)
            sheets[edge].append(str(path))
    return sheets


def preview(source, edit_directory, start, end, radius=0.2, width=640, dlog_lut=None, auto_dlog=True,
            fingerprint="trusted-local", accurate_preview=False):
    source = absolute(source)
    edit = absolute(edit_directory)
    if not source.is_file() or source.is_relative_to(edit):
        raise ValueError("Use a local original and a separate edit directory")
    start, end, radius = map(lambda n: Fraction(str(n)), (start, end, radius))
    if not 0 <= start < end or not 0 < radius <= 2 or not 64 <= width <= 1920:
        raise ValueError("Require 0 <= start < end, radius in (0, 2], and width from 64 to 1920")
    edit.mkdir(parents=True, exist_ok=True)
    review = Path(tempfile.mkdtemp(prefix="rough-cut-", dir=edit))
    try:
        original = source_stamp(source)
        cache = edit / PROJECT_INDEX
        sha = digest(source, cache, fingerprint)
        capture = cached_capture(source, source_cache(source), sha)
        with tempfile.TemporaryDirectory(prefix=".r-", dir=edit) as scratch:
            scratch = Path(scratch)
            capture, lut, color_action = prepare_lut(source, scratch, dlog_lut, auto_dlog, capture=capture)
            index = decoded_index(source, cache, scratch, fingerprint,
                                  source_sha256=sha, source_identity=original)
            _, unit, pts = index
            terminal = terminal_time(source, unit, pts)
            if end > ((terminal if terminal is not None else pts[-1] * unit) - pts[0] * unit):
                raise ValueError("Approximate end is beyond the original picture")
            windows = {
                "start": _window(pts, unit, start, radius, terminal),
                "end": _window(pts, unit, end, radius, terminal),
            }
            indices = sorted({entry["frame"] for window in windows.values() for entry in window})
            exported = frames(
                SimpleNamespace(source=source, directory=review / "frames", frame=indices, work_dir=edit,
                                width=width, index=cache, index_data=index),
                image_filter=LUT_FILTER if lut else None, filter_cwd=scratch if lut else None,
                source_identity=original, source_sha256=sha,
                lut_sha256=lut["sha256"] if lut else None,
                quick_color=lut is not None and not accurate_preview,
            )
        if source_stamp(source) != original:
            raise OSError("Original changed during frame review")
        images = dict(zip(exported["frame_indices"], exported["files"]))
        for window in windows.values():
            for entry in window:
                entry["image"] = images[entry["frame"]]
        receipt = review / "frame-review.json"
        details = {
            "format": "minimax-rough-cut-v1", "receipt": str(receipt),
            "source": str(source), "sha256": sha, "fingerprint": fingerprint, "origin_pts": str(pts[0] * unit),
            "requested": {"start": float(start), "end": float(end), "radius": float(radius)},
            "windows": windows, "contact_sheets": _contact_sheets(review, windows),
            "out_point": "last retained frame, inclusive",
            "capture_color": capture, "color_action": color_action,
            "cached_frames": exported["cached_frames"],
        }
        if lut is not None:
            details["dlog_lut"] = lut
            details["preview_color_order"] = "lut-then-resize" if accurate_preview else "resize-then-lut"
        write_json(receipt, details)
        return details
    except BaseException:
        shutil.rmtree(review)
        raise


def _decimal(seconds):
    whole, remainder = divmod(abs(seconds.numerator) * 1_000_000_000, seconds.denominator)
    rounded = whole + (2 * remainder >= seconds.denominator)
    return f"{'-' if seconds < 0 else ''}{rounded // 1_000_000_000}.{rounded % 1_000_000_000:09d}"


def _render(source, output, first, last, start, stop, lut_dir=None):
    with av.open(str(source)) as container:
        video_index = container.streams.video[0].index
        audio_indices = [stream.index for stream in container.streams.audio]
    grade = (
        f",{LUT_FILTER},scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le,"
        "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
    ) if lut_dir else ""
    filters = [
        f"[0:{video_index}]trim=start_frame={first['frame']}:end_frame={last['frame'] + 1},"
        f"setpts=PTS-STARTPTS{grade}[v]"
    ]
    maps = ["-map", "[v]"]
    for number, index in enumerate(audio_indices):
        filters.append(
            f"[0:{index}]atrim=start={_decimal(start)}:end={_decimal(stop)},"
            f"asetpts=PTS-({start.numerator}/{start.denominator})/TB[a{number}]"
        )
        maps.extend(["-map", f"[a{number}]"])
    last_start = Fraction(last["source_pts"])
    final_hold = (
        "setts=duration='if("
        f"eq(PTS,round({_decimal(last_start - start)}/TB)),"
        f"round({_decimal(stop - last_start)}/TB),DURATION)'"
    )
    codec_opts = ["-preset", "veryfast", "-crf", "15"]
    if not lut_dir:
        try:
            src_bps = probe_source_bitrate_bps(metadata(source), source)
            codec_opts = adapt_codec_options("libx264", codec_opts, "picture", source_bitrate_bps=src_bps)
        except (OSError, RuntimeError, ValueError):
            pass
    transcode([
        "-xerror", "-copyts", "-i", str(source), "-filter_complex", ";".join(filters),
        *maps, "-fps_mode", "passthrough", "-enc_time_base:v", "filter",
        "-c:v", "libx264", *codec_opts, "-bf", "0", "-bsf:v", final_hold,
        *(REC709_TAGS if lut_dir else ()),
        "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(output),
    ], cwd=lut_dir)
    with av.open(str(output)) as container:
        stream = container.streams.video[0]
        count = stream.frames or sum(1 for _ in container.decode(stream))
        if count != last["frame"] - first["frame"] + 1 or len(container.streams.audio) != len(audio_indices):
            raise ValueError("Rendered cut does not match the selected frames or original audio streams")
        if stream.duration is None or abs(stream.duration * stream.time_base - (stop - start)) > stream.time_base:
            raise ValueError("Rendered cut did not preserve the final frame's presentation duration")
        if lut_dir:
            codec = stream.codec_context
            observed = (codec.format.name, codec.colorspace, codec.color_primaries, codec.color_trc, codec.color_range)
            if observed != ("yuv420p10le", 1, 1, 1, 1):
                raise ValueError(f"Expected a 10-bit limited-range Rec.709 export; observed {observed}")
    return video_index, audio_indices


def _relative(source, directory):
    try:
        return os.path.relpath(source, directory)
    except ValueError:  # Local originals may be on another Windows volume.
        return str(source)


def _cleanup_review(review, details):
    files = {review / "frames" / f"frame-{entry['frame']:08}.png"
             for entries in details["windows"].values() for entry in entries}
    for edge in ("start", "end"):
        files.update(review / f"{edge}-{number}.jpg"
                     for number, _ in enumerate(details["contact_sheets"][edge], 1))
    report = {"removed": 0, "errors": []}
    for path in sorted(files):
        # The frames directory is ours. Do not dereference a substituted directory.
        if path.parent != review and path.parent.resolve() != path.parent:
            report["errors"].append({"path": str(path), "error": "Preview directory moved"})
            continue
        try:
            path.unlink()
            report["removed"] += 1
        except FileNotFoundError:
            pass
        except OSError as error:
            report["errors"].append({"path": str(path), "error": str(error)})
    try:
        (review / "frames").rmdir()
    except OSError:
        pass
    return report


def confirm(receipt, start_frame, end_frame, user_request, fingerprint=None):
    receipt = absolute(receipt)
    details = json.loads(receipt.read_bytes())
    if details["format"] != "minimax-rough-cut-v1" or receipt != absolute(details["receipt"]):
        raise ValueError("Choose an original frame-review receipt")
    if not user_request.strip() or not 0 <= start_frame <= end_frame:
        raise ValueError("Record the user's chosen start and last retained frames")
    first = next((e for e in details["windows"]["start"] if e["frame"] == start_frame), None)
    last = next((e for e in details["windows"]["end"] if e["frame"] == end_frame), None)
    if first is None or last is None or last["following_pts"] is None:
        raise ValueError("Choose reviewed frames with a known original out-point")
    source = absolute(details["source"])
    origin = Fraction(details["origin_pts"])
    start, stop = Fraction(first["source_pts"]), Fraction(last["following_pts"])
    if stop <= start:
        raise ValueError("The reviewed source interval is invalid")
    original = source_stamp(source)
    policy = fingerprint or details.get("fingerprint", "strict")
    if digest(source, receipt.parent.parent / PROJECT_INDEX, policy) != details["sha256"] or source_stamp(source) != original:
        raise ValueError("Original changed since frame review; review the current file first")
    finished = receipt.parent / "confirmed"
    if os.path.lexists(finished):
        raise FileExistsError("This review already has a cut; make a fresh review for a revision")
    with tempfile.TemporaryDirectory(prefix=".r-", dir=receipt.parent.parent) as temporary:
        temporary = Path(temporary)
        stage = temporary / "cut"
        stage.mkdir()
        lut = details.get("dlog_lut")
        if lut is not None:
            lut = stage_lut(lut["path"], temporary, expected=lut["sha256"])
        video, audio = _render(source, stage / "rough-cut.mp4", first, last, start, stop,
                               lut_dir=temporary if lut else None)
        if source_stamp(source) != original:
            raise OSError("Original changed while rendering")
        span = {"source": "camera", "in": float(start - origin), "out": float(stop - origin),
                "at": 0, "link": "camera-rough-cut"}
        project = {
            "version": "A",
            "sources": {"camera": {"path": _relative(source, finished), "sha256": details["sha256"]}},
            "timeline": {
                "video": [{**span, "stream": video, "in_frame": start_frame,
                           "out_frame_exclusive": end_frame + 1}],
                "audio": [{**span, "stream": index, "role": "production_mix"} for index in audio],
            },
            "output": {"path": "rough-cut.mp4"},
            "rough_cut": {
                "selection": user_request.strip(), "review": "../frame-review.json",
                "source_pts_in": str(start), "source_pts_out_exclusive": str(stop),
            },
        }
        if lut is not None:
            project["rough_cut"]["dlog_lut"] = lut
        if "capture_color" in details:
            project["rough_cut"]["capture_color"] = details["capture_color"]
            project["rough_cut"]["color_action"] = details["color_action"]
        write_json(stage / "edit-project.json", project)
        stage.rename(finished)
    cleanup = _cleanup_review(receipt.parent, details)
    result = {"project": str(finished / "edit-project.json"), "output": str(finished / "rough-cut.mp4"),
              "source": str(source), "source_sha256": details["sha256"],
              "start_frame": start_frame, "end_frame_inclusive": end_frame,
              "in_seconds": span["in"], "out_seconds_exclusive": span["out"], "cleanup": cleanup}
    if lut is not None:
        result["dlog_lut"] = lut
    if "capture_color" in details:
        result["capture_color"] = details["capture_color"]
        result["color_action"] = details["color_action"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    inspect = commands.add_parser("preview")
    inspect.add_argument("source")
    inspect.add_argument("edit_directory")
    inspect.add_argument("start", type=float)
    inspect.add_argument("end", type=float)
    inspect.add_argument("--radius", type=float, default=0.2)
    inspect.add_argument("--width", type=int, default=640)
    inspect.add_argument("--dlog-lut")
    inspect.add_argument("--no-auto-dlog", dest="auto_dlog", action="store_false",
                         help="Keep the recorded color unless a LUT is explicitly provided")
    inspect.add_argument("--fingerprint", choices=FINGERPRINTS, default="trusted-local")
    inspect.add_argument("--accurate-preview", action="store_true",
                         help="apply LUT before downsizing the frame-review images")
    apply = commands.add_parser("confirm")
    apply.add_argument("receipt")
    apply.add_argument("start_frame", type=int)
    apply.add_argument("end_frame", type=int)
    apply.add_argument("--user-request", required=True)
    apply.add_argument("--fingerprint", choices=FINGERPRINTS)
    args = vars(parser.parse_args())
    action = args.pop("action")
    result = preview(**args) if action == "preview" else confirm(**args)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
