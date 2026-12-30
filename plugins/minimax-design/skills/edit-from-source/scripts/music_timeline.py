"""Map approved music, titles and lyrics to a new cut of verified source picture."""

import argparse
from dataclasses import dataclass, replace
from fractions import Fraction
import json
from pathlib import Path

from dialogue_timeline import (
    assigned_path,
    clock,
    cue_on_span,
    matched_cut,
    read_json,
    source_path,
)
from fast_media import metadata
from media_index import digest


TOLERANCE = 0.000001
MUSIC_ROLES = {"bgm", "music", "song", "background music", "配乐", "背景音乐"}


@dataclass(frozen=True)
class Span:
    source: str
    path: Path
    stream: int | None
    start: float
    stop: float
    at: float

    @property
    def end(self):
        return self.at + self.stop - self.start


@dataclass(frozen=True)
class Window:
    start: float
    stop: float
    at: float


@dataclass(frozen=True)
class Fade:
    direction: str
    start: float
    end: float
    curve: str
    clip_edge: bool


@dataclass(frozen=True)
class Music:
    span: Span
    gain_db: float
    fades: tuple
    lineage: tuple


def _span(project, project_path, clip, memo):
    source = clip["source"]
    if any(clock(clip.get(key, 1)) != 1 for key in ("speed", "rate")) or any(
        clip.get(key) for key in ("reverse", "warp")
    ):
        raise ValueError(f"Only original-speed spans can be mapped: {source}")
    if all(key in clip for key in ("in", "out", "at")):
        start, stop, at = (clock(clip[key]) for key in ("in", "out", "at"))
    elif all(key in clip for key in ("in_frame", "out_frame", "at_frame")):
        fps = Fraction(str(clip.get("fps", project.get("fps", 0))))
        if fps <= 0:
            raise ValueError(f"A positive fps is required for {source}")
        start, stop, at = (
            float(Fraction(str(clip[key])) / fps)
            for key in ("in_frame", "out_frame", "at_frame")
        )
    else:
        raise ValueError(f"Incomplete span for {source}")
    if not 0 <= start < stop or at < 0:
        raise ValueError(f"Invalid timeline span for {source}")
    path = source_path(project, project_path, source)
    if expected := project["sources"][source].get("sha256"):
        if path not in memo:
            memo[path] = digest(path, policy=memo.get("_fingerprint", "trusted-local"))
        if memo[path] != expected:
            raise ValueError(f"Source fingerprint changed: {source}")
    return Span(source, path, clip.get("stream"), start, stop, at)


def _picture(project, project_path, memo, stack=()):
    if project_path in stack:
        raise ValueError(f"Nested picture project cycle at {project_path}")
    spans = []
    for clip in project["timeline"]["video"]:
        span = _span(project, project_path, clip, memo)
        if span.path.suffix.lower() != ".json":
            spans.append(span)
            continue
        for nested in _picture(
            read_json(span.path), span.path, memo, (*stack, project_path)
        ):
            start, stop = max(span.start, nested.at), min(span.stop, nested.end)
            if stop - start > TOLERANCE:
                spans.append(
                    replace(
                        nested,
                        start=nested.start + start - nested.at,
                        stop=nested.start + stop - nested.at,
                        at=span.at + start - span.start,
                    )
                )
    spans.sort(key=lambda span: span.at)
    for a, b in zip(spans, spans[1:]):
        if b.at < a.end - TOLERANCE:
            raise ValueError(
                "Overlapping picture layers need an explicit alignment track"
            )
    if not spans:
        raise ValueError("No source picture spans found")
    return spans


def _same_media(a, b, memo):
    if a == b or a.samefile(b):
        return True
    # A recorded SHA can verify byte-for-byte copies without trusting their names.
    if a in memo or b in memo:
        policy = memo.get("_fingerprint", "trusted-local")
        for path in (a, b):
            if path not in memo:
                memo[path] = digest(path, policy=policy)
        return memo[a] == memo[b]
    return False


def _picture_windows(old, new, memo):
    windows = []
    unmatched = []
    for span in new:
        matches = []
        for ref in old:
            if (
                span.stream is not None
                and ref.stream is not None
                and span.stream != ref.stream
            ):
                continue
            start, stop = max(span.start, ref.start), min(span.stop, ref.stop)
            if stop - start <= TOLERANCE or not _same_media(span.path, ref.path, memo):
                continue
            offset = ref.at - ref.start
            matches.append(
                Window(start + offset, stop + offset, span.at + start - span.start)
            )
        matches.sort(key=lambda item: item.at)
        cursor = span.at
        for item in matches:
            if item.at < cursor - TOLERANCE:
                raise ValueError(
                    "Retained picture occurs more than once in the approved cut"
                )
            if item.at - cursor > TOLERANCE:
                unmatched.append([round(cursor, 6), round(item.at, 6)])
            cursor = item.at + item.stop - item.start
        if span.end - cursor > TOLERANCE:
            unmatched.append([round(cursor, 6), round(span.end, 6)])
        windows.extend(matches)
    if not windows:
        raise ValueError("No verified picture ranges match the approved cut")
    combined = []
    for window in windows:
        if combined:
            previous = combined[-1]
            end = previous.at + previous.stop - previous.start
            if (
                abs(end - window.at) <= TOLERANCE
                and abs(previous.stop - window.start) <= TOLERANCE
            ):
                combined[-1] = replace(previous, stop=window.stop)
                continue
        combined.append(window)
    return combined, unmatched


def _music_role(project, clip, declared):
    source = clip["source"]
    role = str(clip.get("role", "")).lower().replace("_", " ")
    kind = str(project["sources"][source].get("role", "")).lower().replace("_", " ")
    return (
        role in MUSIC_ROLES
        or source in declared
        or (not role and (kind in MUSIC_ROLES or source.lower() in MUSIC_ROLES))
    )


def _track_fades(clip, span):
    fades = []
    for direction in ("in", "out"):
        length = clock(clip.get(f"fade_{direction}", 0))
        if length < 0:
            raise ValueError(f"Negative fade duration for {span.source}")
        if not length:
            continue
        explicit = clip.get("fade_start" if direction == "in" else "fade_end")
        edge = span.start if direction == "in" else span.stop
        if explicit is not None:
            edge = span.start + clock(explicit) - span.at
        start, end = (
            (edge, edge + length) if direction == "in" else (edge - length, edge)
        )
        if start < span.start - TOLERANCE or end > span.stop + TOLERANCE:
            raise ValueError(f"Fade falls outside the approved track: {span.source}")
        fades.append(
            Fade(
                direction,
                start,
                end,
                clip.get(f"fade_{direction}_curve", "tri"),
                explicit is None,
            )
        )
    return tuple(fades)


def _register(paths, requested, path):
    if paths.get(requested) == str(path):
        return requested
    key = requested
    sequence = 2
    while key in paths and paths[key] != str(path):
        key = f"{requested}-{sequence}"
        sequence += 1
    paths[key] = str(path)
    return key


def _approved(paths, memo):
    old_picture, music, cues = [], [], []
    assets = {}
    offset = 0.0
    for path in paths:
        project = read_json(path)
        picture = _picture(project, path, memo)
        picture_end = max(span.end for span in picture)
        old_picture.extend(replace(span, at=span.at + offset) for span in picture)
        timeline = project["timeline"]
        named_music = {
            cue["music"]
            for kind in ("music_labels", "lyrics")
            for cue in timeline.get(kind, [])
            if cue.get("music")
        }
        local_tracks = []
        for clip in timeline.get("audio", []):
            if not _music_role(project, clip, named_music):
                continue
            if any(
                key in clip for key in ("gain_envelope", "automation", "pan", "filters")
            ):
                raise ValueError(
                    f"Normalize custom audio processing before mapping {clip['source']}"
                )
            span = _span(project, path, clip, memo)
            fades = _track_fades(clip, span)
            if len(paths) > 1 and span.end > picture_end:
                # Each independently approved file is joined at its picture
                # boundary. A short AAC tail must not create a fake overlap.
                if picture_end - span.at <= TOLERANCE:
                    continue
                span = replace(span, stop=span.start + picture_end - span.at)
            canonical = _register(assets, span.source, span.path)
            local_tracks.append(
                (
                    span.source,
                    Music(
                        replace(span, source=canonical, at=span.at + offset),
                        clock(clip.get("gain_db", 0)),
                        fades,
                        (len(music) + len(local_tracks),),
                    ),
                )
            )
        if not local_tracks and project.get("versions") and not music:
            raise ValueError(
                "Record the approved legacy music arrangement in timeline.audio before mapping it"
            )
        music.extend(track for _, track in local_tracks)
        for kind in ("music_labels", "lyrics"):
            for cue in timeline.get(kind, []):
                start, stop = clock(cue["start"]) + offset, clock(cue["end"]) + offset
                if not 0 <= start < stop:
                    raise ValueError("Music overlays require 0 <= start < end")
                matches = [
                    track
                    for name, track in local_tracks
                    if cue.get("music") in (None, name)
                    and min(stop, track.span.end) - max(start, track.span.at)
                    > TOLERANCE
                ]
                for i, a in enumerate(matches):
                    for b in matches[i + 1 :]:
                        if (
                            min(stop, a.span.end, b.span.end)
                            - max(start, a.span.at, b.span.at)
                            > TOLERANCE
                        ):
                            raise ValueError(
                                "A music overlay overlaps multiple tracks. Set its music source ID."
                            )
                mapped = {**cue, "start": start, "end": stop}
                if "words" in cue:
                    mapped["words"] = [
                        {
                            **word,
                            "start": clock(word["start"]) + offset,
                            "end": clock(word["end"]) + offset,
                        }
                        for word in cue["words"]
                    ]
                if "artwork" in mapped:
                    mapped["artwork"] = str(
                        (path.parent / mapped["artwork"]).resolve(strict=True)
                    )
                for key in ("icon", "source"):
                    if mapped.get(key) in project["sources"]:
                        mapped[key] = _register(
                            assets, mapped[key], source_path(project, path, mapped[key])
                        )
                cues.extend((kind, mapped, track) for track in matches)
        offset += picture_end
    if not music:
        raise ValueError("No approved BGM tracks in timeline.audio")
    return old_picture, music, cues, assets


def _map_music(track, window):
    span = track.span
    start, stop = max(span.at, window.start), min(span.end, window.stop)
    if stop - start <= TOLERANCE:
        return None
    return replace(
        track,
        span=replace(
            span,
            start=span.start + start - span.at,
            stop=span.start + stop - span.at,
            at=window.at + start - window.start,
        ),
    )


def _source_duration(span):
    info = metadata(span.path)
    stream = next(
        (
            row
            for row in info["streams"]
            if row["codec_type"] == "audio" and span.stream in (None, row["index"])
        ),
        None,
    )
    if stream is None:
        raise ValueError(f"No matching audio stream: {span.path}")
    value = stream.get("duration") or info["format"].get("duration")
    if value in (None, "N/A"):
        raise ValueError(f"Cannot verify continuous music length: {span.path}")
    return clock(value)


def _merge_music(tracks, continuous, memo):
    merged = []
    bounded = {}
    for item in sorted(tracks, key=lambda track: track.span.at):
        if not merged:
            merged.append(item)
            continue
        previous = merged[-1]
        left, right = previous.span, item.span
        if not (
            abs(left.end - right.at) <= TOLERANCE
            and left.stream == right.stream
            and previous.gain_db == item.gain_db
            and (continuous or abs(left.stop - right.start) <= TOLERANCE)
            and _same_media(left.path, right.path, memo)
            and not any(
                f.direction == "out" and not f.clip_edge for f in previous.fades
            )
        ):
            merged.append(item)
            continue
        shift = left.stop - right.start
        if abs(shift) <= TOLERANCE:
            shift = 0
        stop = right.stop + shift
        if shift and stop > max(left.stop, right.stop) + TOLERANCE:
            key = (left.path, left.stream)
            if key not in bounded:
                bounded[key] = _source_duration(left)
            if stop > bounded[key] + TOLERANCE:
                raise ValueError(
                    f"The approved song is too short to bridge the preview seam: {left.source}"
                )
        fades = [
            f
            for f in previous.fades
            if not (
                f.direction == "out"
                and f.clip_edge
                and previous.lineage != item.lineage
                and f.end >= left.stop - TOLERANCE
            )
        ] + [
            replace(f, start=f.start + shift, end=f.end + shift)
            for f in item.fades
            if not (
                f.direction == "in"
                and f.clip_edge
                and abs(f.start - right.start) <= TOLERANCE
            )
        ]
        merged[-1] = Music(
            replace(left, stop=stop),
            previous.gain_db,
            tuple(dict.fromkeys(fades)),
            previous.lineage + item.lineage,
        )
    return merged


def _mapping_window(windows, approved, duration):
    anchors = [
        (window.at + start - window.start, start)
        for window in windows
        for track in approved
        if (start := max(window.start, track.span.at))
        < min(window.stop, track.span.end) - TOLERANCE
    ]
    if not anchors:
        raise ValueError("No retained picture overlaps the approved BGM")
    at, start = min(anchors)
    return Window(start, start + duration - at, at)


def _fade_report(track):
    def fade_item(fade):
        return {
            "direction": fade.direction,
            "start": round(fade.start, 6),
            "end": round(fade.end, 6),
            "curve": fade.curve,
        }

    span = track.span
    return {
        "source": span.source,
        "stream": span.stream,
        "role": "bgm",
        "in": round(span.start, 6),
        "out": round(span.stop, 6),
        "at": round(span.at, 6),
        "gain_db": track.gain_db,
        "fades_before_trim": [fade_item(fade) for fade in track.fades],
    }


def _map_overlays(cues, windows, tracks, continuous):
    result = {"music_labels": [], "lyrics": []}
    for kind, cue, owner in cues:
        if continuous:
            old = owner.span
            cue = cue_on_span(cue, old.at, old.end, old.start)
            if cue is None:
                continue
            local = [
                (track, track.span.start, track.span.stop, track.span.at)
                for track in tracks
                if owner.lineage[0] in track.lineage
            ]
        else:
            local = [
                (owner, start, stop, window.at + start - window.start)
                for window in windows
                if (start := max(window.start, owner.span.at))
                < (stop := min(window.stop, owner.span.end)) - TOLERANCE
            ]
        for track, start, stop, at in local:
            if mapped := cue_on_span(cue, start, stop, at):
                mapped["music"] = track.span.source
                if mapped not in result[kind]:
                    result[kind].append(mapped)
    for items in result.values():
        items.sort(key=lambda cue: (cue["start"], cue["end"]))
    return result


def align(target_path, reference_paths, mode, matched_clip=None, *, memo=None, fingerprint="trusted-local"):
    memo = {} if memo is None else memo
    memo["_fingerprint"] = fingerprint
    original, approved, cues, assets = _approved(reference_paths, memo)
    project = read_json(target_path)
    if matched_clip:
        source_id, receipt = matched_clip
        validated = matched_cut(project, target_path, source_id, receipt, memo=memo, fingerprint=fingerprint)
        span = validated["timeline"]["audio"][0].copy()
        span.pop("stream", None)
        streams = {
            clip["stream"]
            for clip in project["timeline"]["video"]
            if clip["source"] == source_id and clip.get("stream") is not None
        }
        if len(streams) > 1:
            raise ValueError(
                "The matched source has more than one registered picture stream"
            )
        if streams:
            span["stream"] = streams.pop()
        project = {**project, "timeline": {**project["timeline"], "video": [span]}}
    target = _picture(project, target_path, memo)
    windows, unmatched = _picture_windows(original, target, memo)
    continuous = mode == "continuous"
    if continuous:
        windows = [_mapping_window(windows, approved, max(clip.end for clip in target))]
        approved = _merge_music(approved, continuous=True, memo=memo)
    music = [
        mapped
        for window in windows
        for track in approved
        if (mapped := _map_music(track, window))
    ]
    music = _merge_music(music, continuous=False, memo=memo)
    if not music:
        raise ValueError("No approved music remains under matching picture")
    return {
        "schema": 1,
        "mode": mode,
        "time_basis": "target timeline seconds; fades_before_trim use music source seconds",
        "sources": {name: {"path": path} for name, path in assets.items()},
        "audio": [_fade_report(track) for track in music],
        **_map_overlays(cues, windows, music, continuous),
        "picture_without_reference": unmatched,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("project", type=Path)
    cli.add_argument(
        "--from-project",
        action="append",
        type=Path,
        required=True,
        help="Approved cut, in assembly order when repeated",
    )
    cli.add_argument(
        "--mode", choices=("follow-picture", "continuous"), default="follow-picture"
    )
    cli.add_argument(
        "--matched-clip",
        type=assigned_path,
        help="Align an independent original-speed clip at time zero using SOURCE_ID=MATCH.json",
    )
    cli.add_argument(
        "--fingerprint",
        choices=("strict", "trusted-local"),
        default="trusted-local",
        help="trusted-local reuses verified local SHA-256 cache; strict forces full rehash",
    )
    cli.add_argument("--output", type=Path, help="Write a separate alignment plan")
    args = cli.parse_args()
    try:
        report = align(
            args.project.resolve(strict=True),
            [path.resolve(strict=True) for path in args.from_project],
            args.mode,
            args.matched_clip,
            fingerprint=args.fingerprint,
        )
        result = json.dumps(report, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as file:
                file.write(result + "\n")
        print(result)
    except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError) as error:
        cli.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
