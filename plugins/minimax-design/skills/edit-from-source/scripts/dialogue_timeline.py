"""Place approved source-time dialogue on a cut recorded by edit-project.json."""

import argparse
from fractions import Fraction
import json
from pathlib import Path
import re

from media_index import digest


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def clock(value):
    return float(Fraction(str(value)))


def subtitle_time(value):
    hour, minute, second = value.strip().replace(",", ".").split(":")
    return 3600 * int(hour) + 60 * int(minute) + clock(second)


def ass_cues(text):
    events = False
    fields = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            events = line.lower() == "[events]"
        elif events and line.lower().startswith("format:"):
            fields = [
                value.strip().lower() for value in line.split(":", 1)[1].split(",")
            ]
        elif events and line.lower().startswith("dialogue:"):
            if (
                not fields
                or fields[-1] != "text"
                or not {"start", "end"} <= set(fields)
            ):
                raise ValueError(
                    "ASS events require Start, End, and a final Text field"
                )
            event = dict(
                zip(fields, line.split(":", 1)[1].lstrip().split(",", len(fields) - 1))
            )
            caption = (
                re.sub(r"\{[^}]*\}", "", event["text"])
                .replace(r"\N", "\n")
                .replace(r"\n", "\n")
            )
            yield {
                "start": subtitle_time(event["start"]),
                "end": subtitle_time(event["end"]),
                "text": caption,
            }


def srt_cues(text):
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if " --> " in line:
                start, end = line.split(" --> ", 1)
                caption = "\n".join(lines[index + 1 :])
                yield {
                    "start": subtitle_time(start),
                    "end": subtitle_time(end.split()[0]),
                    "text": caption,
                }
                break


def validate_cues(cues):
    if not isinstance(cues, list):
        raise ValueError("Dialogue captions must be an array")
    checked = []
    for cue in cues:
        start, end = clock(cue["start"]), clock(cue["end"])
        if not 0 <= start < end or not str(cue.get("text", "")).strip():
            raise ValueError("Each subtitle needs text and 0 <= start < end")
        checked.append({**cue, "start": start, "end": end})
    return checked


def _file_digest(path, memo=None, policy="trusted-local"):
    resolved = Path(path).resolve(strict=True)
    if memo is not None and resolved in memo:
        return memo[resolved]
    value = digest(resolved, policy=policy)
    if memo is not None:
        memo[resolved] = value
    return value


def load_captions(path, source_media=None, *, memo=None, fingerprint="trusted-local"):
    suffix = path.suffix.lower()
    if suffix in {".ass", ".srt"}:
        text = path.read_text(encoding="utf-8-sig")
        values = list((ass_cues if suffix == ".ass" else srt_cues)(text))
        if not values:
            raise ValueError(f"No dialogue captions in {path}")
        return validate_cues(values), "approved"
    if suffix == ".json":
        values = read_json(path)
        if isinstance(values, dict) and values.get("status") == "draft":
            return validate_cues(values["full"]["segments"]), "draft"
        if isinstance(values, dict) and values.get("schema") == "minimax-dialogue-approval-v1":
            if (values.get("status") != "approved" or not values.get("draft_sha256")
                    or not str(values.get("user_request", "")).strip()):
                raise ValueError("Caption approval is incomplete")
            if source_media is not None and values.get("source_sha256"):
                if _file_digest(source_media, memo, fingerprint) != values["source_sha256"]:
                    raise ValueError("Approved captions belong to another source revision")
            settings = {"audio_stream": values["audio_stream"]} if "audio_stream" in values else {}
            return [{**settings, **row} for row in validate_cues(values["subtitles"])], "approved"
        return validate_cues(values), "approved"
    raise ValueError("Choose a source-time ASS, SRT or dialogue JSON file")


def project_subtitles(project, path):
    timeline = project["timeline"]
    captions = timeline.get("subtitles", [])
    draft = timeline.get("subtitle_status") == "draft"
    if isinstance(captions, list):
        return validate_cues(captions), "draft" if draft else "project"
    if isinstance(captions, dict):
        if "file" in captions:
            file = captions["file"]
        else:
            file = project["sources"][captions["source"]]["path"]
        values, status = load_captions(path.parent / file)
        settings = {
            key: captions[key]
            for key in ("language", "languages", "placement", "mode")
            if key in captions
        }
        return [{**settings, **cue} for cue in values], "draft" if draft else status
    raise ValueError("Project subtitles must be an array or a caption file reference")


def segments_for(project, source_ids=None):
    timeline = project["timeline"]
    music = {cue.get("music") for cue in timeline.get("music_labels", [])}
    segments = []
    for clip in timeline.get("audio", timeline.get("video", [])):
        source_id = clip["source"]
        role = str(clip.get("role", "")).lower().replace("_", " ")
        if not role and source_id.lower() in {"bgm", "music", "song"}:
            # Earlier projects used these source IDs for unlabelled background tracks.
            continue
        if source_id in music or role in {
            "bgm",
            "music",
            "sound effect",
            "sfx",
            "ambience",
        }:
            continue
        if source_ids is not None and source_id not in source_ids:
            continue
        if (
            any(clip.get(key, 1) != 1 for key in ("speed", "rate"))
            or clip.get("reverse")
            or clip.get("warp")
        ):
            raise ValueError(
                f"Audio clip of {source_id} requires a mapped original-speed span"
            )
        if all(key in clip for key in ("in", "out", "at")):
            start, stop, base = (clock(clip[key]) for key in ("in", "out", "at"))
        elif all(key in clip for key in ("in_frame", "out_frame", "at_frame")):
            fps = Fraction(str(clip.get("fps", project.get("fps", 0))))
            if fps <= 0:
                raise ValueError(
                    "A positive fps is required for frame-based timeline spans"
                )
            start, stop, base = (
                float(Fraction(str(clip[key])) / fps)
                for key in ("in_frame", "out_frame", "at_frame")
            )
        else:
            raise ValueError(f"Incomplete timeline span for {source_id}")
        if not (0 <= start < stop and base >= 0):
            raise ValueError(f"Invalid timeline span for {source_id}")
        segments.append((source_id, clip.get("stream"), start, stop, base))
    return segments


def cue_on_span(cue, origin, stop, target):
    start, end = max(cue["start"], origin), min(cue["end"], stop)
    if start >= end:
        return None
    mapped = {
        **cue,
        "start": round(target + start - origin, 6),
        "end": round(target + end - origin, 6),
    }
    if "words" in cue:
        mapped["words"] = [
            word
            for item in cue["words"]
            if (word := cue_on_span(item, origin, stop, target))
        ]
    return mapped if mapped["start"] < mapped["end"] else None


def map_source_cues(project, project_path, source_cues):
    """Project-relative cue results, plus the registered sources with cues unavailable."""
    registered = set(project["sources"])
    if unknown := set(source_cues) - registered:
        raise ValueError(f"Unregistered source IDs: {', '.join(sorted(unknown))}")
    spans = segments_for(project)
    mapped = {}
    for source_id, stream, start, stop, base in spans:
        for cue in source_cues.get(source_id, []):
            if cue.get("audio_stream") is not None and cue["audio_stream"] != (0 if stream is None else stream):
                continue
            if result := cue_on_span(cue, start, stop, base):
                result["audio_source"] = source_id
                if stream is not None:
                    result["audio_stream"] = stream
                key = (
                    result["start"],
                    result["end"],
                    result["text"],
                    result.get("translation"),
                    source_id,
                )
                mapped[key] = result
    missing = sorted({source_id for source_id, *_ in spans} - set(source_cues))
    return {
        "subtitles": sorted(
            mapped.values(), key=lambda cue: (cue["start"], cue["end"])
        ),
        "unmapped_sources": missing,
    }


def source_path(project, project_path, source_id):
    return (project_path.parent / project["sources"][source_id]["path"]).resolve(
        strict=True
    )


def invert_approved_cues(project, project_path):
    spans = segments_for(project)
    results = {}
    captions, status = project_subtitles(project, project_path)
    for cue in captions:
        covered = []
        for source_id, stream, start, stop, base in spans:
            if cue.get("audio_source") is not None and cue["audio_source"] != source_id:
                continue
            if cue.get("audio_stream") is not None and cue["audio_stream"] != (0 if stream is None else stream):
                continue
            end = base + stop - start
            overlap = (max(base, cue["start"]), min(end, cue["end"]))
            if overlap[0] >= overlap[1]:
                continue
            if any(
                max(lo, overlap[0]) < min(hi, overlap[1]) - 1e-6 for lo, hi in covered
            ):
                raise ValueError(
                    "Overlapping source audio under an approved cue. Set audio_source and audio_stream for that cue."
                )
            covered.append(overlap)
            restored = cue_on_span(cue, base, end, start)
            if restored is None:
                continue
            restored.pop("source", None)
            restored.pop("audio_source", None)
            restored["audio_stream"] = cue.get("audio_stream") if stream is None else stream
            results.setdefault(source_id, []).append(restored)
    return results, status


def restore_for_cut(project, path, reference, reference_path, *, memo=None, fingerprint="trusted-local"):
    cues, status = invert_approved_cues(reference, reference_path)
    if not cues:
        raise ValueError("The reference subtitle project has no source-aligned cues")
    checked = {}
    reference_files = {
        source_id: source_path(reference, reference_path, source_id)
        for source_id in cues
    }
    signatures = {} if memo is None else memo
    for source_id in dict.fromkeys(span[0] for span in segments_for(project)):
        try:
            media = source_path(project, path, source_id)
        except FileNotFoundError:
            continue
        for ref_id, ref_path in reference_files.items():
            same = media.samefile(ref_path)
            recorded = reference["sources"][ref_id].get("sha256")
            if not same and (
                recorded or media.stat().st_size == ref_path.stat().st_size
            ):
                for file in (media, ref_path):
                    _file_digest(file, signatures, fingerprint)
                same = signatures[media] == (recorded or signatures[ref_path])
            if same:
                if recorded:
                    if _file_digest(media, signatures, fingerprint) != recorded:
                        raise ValueError(
                            f"Source no longer matches the approved fingerprint: {source_id}"
                        )
                checked.setdefault(source_id, []).extend(cues[ref_id])
    return checked, status


def matched_cut(project, path, source_id, receipt, *, memo=None, fingerprint="trusted-local"):
    entry = read_json(receipt)
    if entry["schema"] != 1:
        raise ValueError("Unsupported match receipt version")
    media = source_path(project, path, source_id)
    for expected, actual in (
        (entry["source"], media),
        (entry["clip"], Path(entry["clip"]["path"]).resolve(strict=True)),
    ):
        if (
            not actual.samefile(expected["path"])
            or _file_digest(actual, memo, fingerprint) != expected["sha256"]
        ):
            raise ValueError(f"Matched file has changed since alignment: {actual}")
    span = {
        "source": source_id,
        "in": entry["source_in"],
        "out": entry["source_out"],
        "at": 0,
    }
    streams = {
        stream
        for _, stream, *_ in segments_for(project, {source_id})
        if stream is not None
    }
    if len(streams) > 1:
        raise ValueError("The matched source has more than one registered audio stream")
    if streams:
        span["stream"] = streams.pop()
    return {**project, "timeline": {**project["timeline"], "audio": [span]}}


def assigned_path(spec):
    source_id, sep, file = spec.partition("=")
    if not sep or not source_id or not file:
        raise argparse.ArgumentTypeError("Use SOURCE_ID=PATH")
    return source_id, Path(file)


def align_dialogue(
    project_path,
    *,
    captions=(),
    from_project=None,
    matched_clip=None,
    memo=None,
    fingerprint="trusted-local",
):
    path = Path(project_path).resolve(strict=True)
    project = read_json(path)
    if matched_clip and not (captions or from_project):
        raise ValueError("--matched-clip requires --captions or --from-project")
    if captions or from_project:
        if matched_clip:
            project = matched_cut(project, path, *matched_clip, memo=memo, fingerprint=fingerprint)
        status = "approved"
        if from_project:
            reference = Path(from_project).resolve(strict=True)
            cues, confidence = restore_for_cut(
                project, path, read_json(reference), reference, memo=memo, fingerprint=fingerprint
            )
            if confidence == "draft":
                status = confidence
        else:
            cues = {}
        for source_id, file in captions:
            source = project["sources"].get(source_id)
            media = path.parent / source["path"] if source is not None else None
            cues[source_id], confidence = load_captions(
                Path(file), media, memo=memo, fingerprint=fingerprint
            )
            if confidence == "draft":
                status = confidence
        result = map_source_cues(project, path, cues)
        result["status"] = status
        result["mode"] = "mapped"
        return result
    existing, confidence = project_subtitles(project, path)
    return {
        "mode": "existing",
        "status": "draft" if confidence == "draft" else "project",
        "subtitles": existing,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--captions", action="append", type=assigned_path, default=[])
    parser.add_argument(
        "--from-project",
        type=Path,
        help="Earlier edit-project.json with approved subtitles",
    )
    parser.add_argument(
        "--matched-clip",
        type=assigned_path,
        help="Map an independent original-speed clip at time zero",
    )
    parser.add_argument(
        "--fingerprint",
        choices=("strict", "trusted-local"),
        default="trusted-local",
        help="trusted-local reuses verified local SHA-256 cache; strict forces full rehash",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Save result JSON separately from the supplied project",
    )
    args = parser.parse_args()
    try:
        result = align_dialogue(
            args.project,
            captions=args.captions,
            from_project=args.from_project,
            matched_clip=args.matched_clip,
            fingerprint=args.fingerprint,
        )
        encoded = json.dumps(result, indent=2)
        if args.output:
            target = args.output.resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("x", encoding="utf-8") as stream:
                stream.write(encoded + "\n")
        print(encoded)
    except (OSError, ValueError, TypeError, KeyError, ZeroDivisionError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
