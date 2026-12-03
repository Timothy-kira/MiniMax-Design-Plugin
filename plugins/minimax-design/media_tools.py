"""Native local MCP entry points for reusing edit decisions."""

from pathlib import Path
import json
import os
import subprocess
import sys


SCRIPTS = Path(__file__).parent / "skills" / "edit-from-source" / "scripts"


def run_media_tool(script, args):
    process = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", str(SCRIPTS / script), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=55,
    )
    if process.returncode:
        message = process.stderr.strip().splitlines()
        raise ValueError(
            message[-1] if message else f"Local media tool exited {process.returncode}"
        )
    return json.loads(process.stdout)


def align_timeline(
    project,
    reference_project=None,
    tracks="dialogue",
    captions=None,
    matched_source=None,
    matched_receipt=None,
    music_mode="follow-picture",
    music_projects=None,
    output=None,
):
    if tracks not in {"dialogue", "bgm", "both"}:
        raise ValueError("Choose dialogue, bgm, or both")
    if bool(matched_source) != bool(matched_receipt):
        raise ValueError("Provide matched_source and matched_receipt together")
    if music_projects is not None and (
        not isinstance(music_projects, list)
        or any(not isinstance(path, str) for path in music_projects)
    ):
        raise ValueError("music_projects must be a list of project paths")
    music_inputs = music_projects or ([reference_project] if reference_project else [])
    if tracks in {"bgm", "both"} and not music_inputs:
        raise ValueError(
            "BGM alignment needs a reference edit-project with approved music"
        )
    if tracks == "bgm" and captions:
        raise ValueError("Caption files require dialogue alignment")
    if music_mode not in {"follow-picture", "continuous"}:
        raise ValueError("Choose follow-picture or continuous")
    if captions is not None and not isinstance(captions, dict):
        raise ValueError("captions must map source IDs to source-time subtitle paths")

    result = {}
    inputs = [project]
    if reference_project:
        inputs += ["--from-project", reference_project]
    if tracks in {"dialogue", "both"}:
        args = list(inputs)
        for source_id, filename in (captions or {}).items():
            args += ["--captions", f"{source_id}={filename}"]
        if matched_receipt:
            args += ["--matched-clip", f"{matched_source}={matched_receipt}"]
        result["dialogue"] = run_media_tool("dialogue_timeline.py", args)
    if tracks in {"bgm", "both"}:
        args = [project, "--mode", music_mode]
        for approved in music_inputs:
            args += ["--from-project", approved]
        if matched_receipt:
            args += ["--matched-clip", f"{matched_source}={matched_receipt}"]
        result["music"] = run_media_tool("music_timeline.py", args)
    if output:
        path = Path(output).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        result["saved_to"] = str(path)
    return result


def match_clip(source, clip, receipt):
    return run_media_tool("locate_source_clip.py", [source, clip, "--receipt", receipt])


def extract_dialogue(
    source, model, cache, script=None, audio_stream=0, language=None, review=None
):
    if review is not None and (
        not isinstance(review, list)
        or any(not isinstance(window, list) or len(window) != 2 for window in review)
    ):
        raise ValueError("review must be a list of start/end pairs in source seconds")
    args = [
        source,
        "--model",
        model,
        "--cache",
        cache,
        "--audio-stream",
        str(audio_stream),
    ]
    if script:
        args += ["--script", script]
    if language:
        args += ["--language", language]
    for start, end in review or []:
        args += ["--review", str(start), str(end)]
    return run_media_tool("transcribe_dialogue.py", args)
