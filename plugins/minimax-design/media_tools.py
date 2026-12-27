"""Native local MCP entry points for reusing edit decisions."""

from functools import lru_cache
from pathlib import Path
import json
import math
import os
import shutil
import subprocess
import sys


SCRIPTS = Path(__file__).parent / "skills" / "edit-from-source" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.append(str(SCRIPTS))


@lru_cache(maxsize=8)
def media_python(required):
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    if not override and not required:
        return sys.executable
    candidates = [override] if override else [sys.executable]
    if not override:
        # uv prepends its managed Python to PATH. Inspect later entries too,
        # where the user may already have installed the media dependencies.
        candidates.extend(
            shutil.which(name, path=entry)
            for entry in os.get_exec_path()
            if entry
            for name in ("python", "python3")
        )
    check = (
        "import importlib.util as u,sys; "
        "sys.exit(not all(u.find_spec(name) for name in sys.argv[1:]))"
    )
    for command in dict.fromkeys(candidate for candidate in candidates if candidate):
        try:
            if not override and os.name == "nt" and Path(command).stat().st_size == 0:
                # Skip unconfigured Windows Store execution aliases.
                continue
            found = (
                subprocess.run(
                    [command, "-c", check, *required],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    timeout=5,
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if found:
            return command
    detail = ", ".join(required) or "Python 3"
    raise ValueError(
        f"Local media processing needs an interpreter with {detail}. "
        "Set MINIMAX_MEDIA_PYTHON to its executable."
    )


def python_for(script, action=None):
    modules = ()
    if script in {"burn_subtitles.py", "fast_media.py"}:
        ffmpeg = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
        ffprobe = os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
        if not ffprobe and ffmpeg:
            executable = Path(ffmpeg)
            ffprobe = executable.with_name("ffprobe" + executable.suffix).is_file()
        if script == "fast_media.py" and action not in {"segment", "screenshot", "assemble", "concat"}:
            # The MCP caller uses only the metadata subcommand, which can use PyAV alone.
            return media_python(()) if ffprobe else media_python(("av",))
        if not ffmpeg:
            modules = ("imageio_ffmpeg",)
        if not ffprobe or script == "fast_media.py":
            modules += ("av",)
    elif script == "transcribe_dialogue.py":
        modules = ("faster_whisper", "numpy")
    elif script == "h3_edit_cli.py":
        if not (os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")):
            modules = ("av",)
        if not (os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")):
            modules += ("imageio_ffmpeg",)
    elif script == "interactive_drama.py":
        ffmpeg = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
        ffprobe = os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
        if not ffmpeg:
            modules += ("imageio_ffmpeg",)
        if not ffprobe:
            modules += ("av",)
    elif script == "locate_source_clip.py":
        modules = ("numpy",)
        if not (os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")):
            modules += ("av",)
    if modules and "imageio_ffmpeg" not in modules and not (os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")):
        modules += ("imageio_ffmpeg",)
    if script == "music_timeline.py" and not (
        os.environ.get("FFPROBE_BINARY") or shutil.which("ffprobe")
    ):
        try:
            return media_python(("av",))
        except ValueError:
            # Many projects already record all durations and need no media probe.
            pass
    return media_python(modules)


def run_media_tool(script, args, timeout=55):
    process = subprocess.run(
        [python_for(script, args[0] if args else None), "-X", "utf8", "-B", str(SCRIPTS / script), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=timeout,
    )
    if process.returncode:
        summary = f"{script} exited with code {process.returncode}"
        details = process.stderr.strip()
        raise ValueError(f"{summary}\n{details}" if details else summary)
    return json.loads(process.stdout)


def probe_edit_media(source):
    if not Path(source).is_absolute():
        raise ValueError("source must be an absolute local file path")
    # Fast in-process path: hits shared source-cache (~7ms) or in-process PyAV/ffprobe (~35ms)
    # without paying Python subprocess cold-start latency (~570-820ms on Windows).
    # Falls back to media_python subprocess only if the server interpreter lacks ffprobe & PyAV
    # on a cold cache miss, or when MINIMAX_MEDIA_PYTHON explicitly pins another interpreter.
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))
    if same_python:
        from fast_media import metadata
        try:
            return metadata(source)
        except ValueError as error:
            if "Metadata requires ffprobe or PyAV" not in str(error):
                raise
    return run_media_tool("fast_media.py", ["metadata", source])


def render_edit_segment(source, output, start=0, duration=None, cache=None, encoder="auto",
                        quality_mode="high", codec="hevc", fingerprint="strict"):
    if not (Path(source).is_absolute() and Path(output).is_absolute()):
        raise ValueError("Provide absolute source and output paths")
    args = ["segment", source, output, "--start", str(start), "--encoder", encoder,
            "--quality-mode", quality_mode, "--codec", codec, "--fingerprint", fingerprint]
    if duration is not None:
        args += ["--duration", str(duration)]
    if cache is not None:
        args += ["--cache", cache]
    return run_media_tool("fast_media.py", args, timeout=600)


def assemble_edit_video(output, clips=None, plan=None, audio=None, ass=None, fps=None,
                        codec=None, encoder="auto", quality_mode="high", no_smart_cut=False):
    """Single-pass frame-exact assembly directly from original source intervals via Smart-Cut or HEVC/H.264 GPU."""
    import tempfile

    if (clips is None) == (plan is None):
        raise ValueError("Provide either inline clips list or an absolute plan JSON path")
    if not isinstance(output, str) or not Path(output).is_absolute():
        raise ValueError("Provide an absolute local output .mp4 path")
    for label, p in (("plan", plan), ("audio", audio), ("ass", ass)):
        if p is not None and (not isinstance(p, str) or not Path(p).is_absolute()):
            raise ValueError(f"{label} must be an absolute local path")

    def _invoke(plan_file):
        args = ["assemble", str(plan_file), output, "--encoder", encoder, "--quality-mode", quality_mode]
        if audio is not None:
            args += ["--audio", audio]
        if ass is not None:
            args += ["--ass", ass]
        if fps is not None:
            args += ["--fps", str(fps)]
        if codec is not None:
            args += ["--codec", codec]
        if no_smart_cut:
            args.append("--no-smart-cut")
        return run_media_tool("fast_media.py", args, timeout=600)

    if plan is not None:
        return _invoke(plan)
    if not isinstance(clips, list) or not clips:
        raise ValueError("clips must be a nonempty list of {source, start_frame, end_frame}")
    for entry in clips:
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str) or not Path(entry["source"]).is_absolute():
            raise ValueError("Each clip requires an absolute local source path")
    with tempfile.TemporaryDirectory(prefix="minimax-asm-plan-") as td:
        tmp_plan = Path(td) / "assemble-plan.json"
        tmp_plan.write_text(json.dumps({"clips": clips}, ensure_ascii=False, indent=2), encoding="utf-8")
        return _invoke(tmp_plan)


def concat_edit_videos(sources, output, anchor_index=None, encoder="auto", quality_mode="high"):
    """Join local MP4 clips with pure stream copy when compatible, or minimal single-clip re-encode on SPS/PPS/profile/color mismatch."""
    if not isinstance(sources, list) or len(sources) < 2 or any(not isinstance(s, str) or not Path(s).is_absolute() for s in sources):
        raise ValueError("Provide at least two absolute local source video paths")
    if not isinstance(output, str) or not Path(output).is_absolute():
        raise ValueError("Provide an absolute local output .mp4 path")
    args = ["concat", output, *sources, "--encoder", encoder, "--quality-mode", quality_mode]
    if anchor_index is not None:
        args += ["--anchor", str(anchor_index)]
    return run_media_tool("fast_media.py", args, timeout=600)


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
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))
    matched_pair = (matched_source, Path(matched_receipt)) if matched_receipt else None
    shared_memo = {}

    if tracks in {"dialogue", "both"}:
        if same_python:
            import dialogue_timeline
            result["dialogue"] = dialogue_timeline.align_dialogue(
                project,
                captions=[(src_id, Path(fn)) for src_id, fn in (captions or {}).items()],
                from_project=reference_project,
                matched_clip=matched_pair,
                memo=shared_memo,
            )
        else:
            args = [project]
            if reference_project:
                args += ["--from-project", reference_project]
            for source_id, filename in (captions or {}).items():
                args += ["--captions", f"{source_id}={filename}"]
            if matched_receipt:
                args += ["--matched-clip", f"{matched_source}={matched_receipt}"]
            result["dialogue"] = run_media_tool("dialogue_timeline.py", args)
    if tracks in {"bgm", "both"}:
        in_process_ok = False
        if same_python:
            import music_timeline
            try:
                result["music"] = music_timeline.align(
                    Path(project).resolve(strict=True),
                    [Path(approved).resolve(strict=True) for approved in music_inputs],
                    music_mode,
                    matched_pair,
                    memo=shared_memo,
                )
                in_process_ok = True
            except ValueError as error:
                if "Metadata requires ffprobe or PyAV" not in str(error):
                    raise
        if not in_process_ok:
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


def export_video_screenshots(source, directory, frames=None, times=None,
                             fingerprint="trusted-local", preview_width=1920, bit_depth=8):
    if not all(Path(path).is_absolute() for path in (source, directory)):
        raise ValueError("Provide absolute source and screenshot directory paths")
    if (frames is None) == (times is None):
        raise ValueError("Provide either frame numbers or times")
    if frames is not None:
        if not isinstance(frames, list) or not frames or any(type(n) is not int or n < 0 for n in frames):
            raise ValueError("Frame numbers must be a nonempty list of nonnegative integers")
        selection = ["--frame", *map(str, frames)]
    else:
        if not isinstance(times, list) or not times or any(
            type(t) not in (int, float) or not math.isfinite(t) or t < 0 for t in times
        ):
            raise ValueError("Times must be a nonempty list of nonnegative finite seconds")
        selection = ["--time", *map(str, times)]
    if type(preview_width) is not int or not 64 <= preview_width <= 3840 or bit_depth not in (8, 16):
        raise ValueError("Preview width must be 64..3840 and bit depth must be 8 or 16")
    args = ["screenshot", source, directory, *selection, "--fingerprint", fingerprint,
            "--preview-width", str(preview_width), "--bit-depth", str(bit_depth)]
    return run_media_tool("fast_media.py", args, timeout=300)


def export_subtitles(source, ass, output, user_request, encoder="auto", video_stream=None,
                     music_icon=None, quality_mode="high", codec="hevc"):
    """Burn captions for a direct local edit request, without a review receipt."""
    if not isinstance(user_request, str) or not user_request.strip():
        raise ValueError("Provide the user's request to add subtitles")
    paths = [Path(item) for item in (source, ass, output)]
    if not all(path.is_absolute() for path in paths):
        raise ValueError("Provide absolute source, subtitle and output paths")
    args = [*map(str, paths), f"--user-request={user_request}", "--encoder", encoder,
            "--quality-mode", quality_mode, "--codec", codec]
    if video_stream is not None:
        args.extend(["--video-stream", str(video_stream)])
    if music_icon is not None:
        args.extend(["--music-icon", json.dumps(music_icon, allow_nan=False)])
    return run_media_tool("burn_subtitles.py", args, timeout=600)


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


def interactive_drama_edit(
    action,
    source=None,
    output=None,
    audio_source=None,
    captions=None,
    cuts=None,
    distribution="general",
    codec=None,
    gate_jump_frames=None,
    crf=None,
    preset=None,
    audio_bitrate_kbps=None,
    audio_copy=None,
    zones=None,
    max_video_bytes=None,
    two_pass=None,
    target_video_kbps=None,
    quality_first=None,
    aq_mode=None,
    quality_mode="high",
    measure_quality=True,
    threshold=24.0,
    min_gap_frames=10,
    tail_sec=0.5,
    export_gate_frames_dir=None,
    include_audio_audit=True,
    lead_s=0.05,
    hold_s=0.35,
    cut_margin_s=0.02,
    id_prefix="ln",
    package_path=None,
    output_zip=None,
    master_video=None,
    font_src_dir=None,
    extra_chars_by_weight=None,
    image_sources=None,
    paper_max_height=1200,
    paper_quality=82,
    max_zip_bytes=None,
    output_dir=None,
):
    """Run interactive short-drama cut analysis, HTML dialogue cue export, gate-keyframe encode, or distribution packaging."""
    path_params = {
        "source": source,
        "output": output,
        "audio_source": audio_source,
        "export_gate_frames_dir": export_gate_frames_dir,
        "package_path": package_path,
        "output_zip": output_zip,
        "master_video": master_video,
        "font_src_dir": font_src_dir,
        "output_dir": output_dir,
    }
    if isinstance(captions, str):
        path_params["captions"] = captions
    for label, val in path_params.items():
        if val is not None and (not isinstance(val, str) or not Path(val).is_absolute()):
            raise ValueError(f"{label} must be an absolute local path")
    if image_sources is not None:
        if not isinstance(image_sources, dict) or any(
            not isinstance(v, str) or not Path(v).is_absolute() for v in image_sources.values()
        ):
            raise ValueError("image_sources must map relative package paths to absolute local file paths")

    payload = {
        "action": action,
        "source": source,
        "output": output,
        "audio_source": audio_source,
        "captions": captions,
        "cuts": cuts,
        "distribution": distribution,
        "codec": codec,
        "gate_jump_frames": gate_jump_frames,
        "crf": crf,
        "preset": preset,
        "audio_bitrate_kbps": audio_bitrate_kbps,
        "audio_copy": audio_copy,
        "zones": zones,
        "max_video_bytes": max_video_bytes,
        "two_pass": two_pass,
        "target_video_kbps": target_video_kbps,
        "quality_first": quality_first,
        "aq_mode": aq_mode,
        "quality_mode": quality_mode,
        "measure_quality": measure_quality,
        "threshold": threshold,
        "min_gap_frames": min_gap_frames,
        "tail_sec": tail_sec,
        "export_gate_frames_dir": export_gate_frames_dir,
        "include_audio_audit": include_audio_audit,
        "lead_s": lead_s,
        "hold_s": hold_s,
        "cut_margin_s": cut_margin_s,
        "id_prefix": id_prefix,
        "package_path": package_path,
        "output_zip": output_zip,
        "master_video": master_video,
        "font_src_dir": font_src_dir,
        "extra_chars_by_weight": extra_chars_by_weight,
        "image_sources": image_sources,
        "paper_max_height": paper_max_height,
        "paper_quality": paper_quality,
        "max_zip_bytes": max_zip_bytes,
        "output_dir": output_dir,
    }
    cleaned = {k: v for k, v in payload.items() if v is not None}

    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))
    if same_python:
        import interactive_drama
        try:
            act = cleaned.pop("action")
            return interactive_drama.interactive_drama_edit(act, **cleaned)
        except ValueError as error:
            if "Install FFmpeg" not in str(error) and "Metadata requires ffprobe or PyAV" not in str(error):
                raise
            cleaned["action"] = action
    return run_media_tool(
        "interactive_drama.py",
        ["--payload-json", json.dumps(cleaned, ensure_ascii=False)],
        timeout=600,
    )
