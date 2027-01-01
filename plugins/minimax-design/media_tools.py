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


def _call_log():
    """Return the call log module, or None when it cannot be imported."""
    try:
        import call_log
    except Exception:
        return None
    return call_log


def _timed_inprocess(tool, args):
    """Timed log entry for a media tool that ran in this process."""
    log = _call_log()
    if log is None:
        return None
    try:
        return log.timed(source="tool_inprocess", server="minimax-design-compute",
                         tool=tool, args=args)
    except Exception:
        return None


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
        if script == "fast_media.py" and action == "assemble":
            modules += ("numpy",)
    elif script == "inspect_media.py":
        modules = ("av", "numpy", "PIL")
    elif script == "inspect_audio.py":
        modules = ("numpy",)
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


def run_media_tool(script, args, timeout=55, *, resource_mode=None):
    from media_input import subprocess_priority_kwargs, wrap_polite_command

    log = _call_log()
    entry = None
    if log is not None:
        try:
            entry = log.timed(source="skill_script", server="minimax-design-compute",
                              tool=script, args=args, via="mcp_tool")
        except Exception:
            entry = None
    env = dict(os.environ)
    if resource_mode is not None:
        env["MINIMAX_RESOURCE_MODE"] = str(resource_mode)
    if entry is not None:
        # The child CLI must not log the same script a second time.
        env[log.ENV_PARENT] = "1"
    cmd = wrap_polite_command(
        [python_for(script, args[0] if args else None), "-X", "utf8", "-B", str(SCRIPTS / script), *args],
        resource_mode,
    )
    try:
        process = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            **subprocess_priority_kwargs(resource_mode),
        )
        if process.returncode:
            summary = f"{script} exited with code {process.returncode}"
            details = process.stderr.strip()
            raise ValueError(f"{summary}\n{details}" if details else summary)
        result = json.loads(process.stdout)
    except Exception as error:
        if entry is not None:
            entry.fail(error)
        raise
    else:
        if entry is not None:
            entry.ok()
        return result
    finally:
        if entry is not None:
            entry.close()


def probe_edit_media(source):
    from media_input import resolve_media_input

    resolved = str(resolve_media_input(source, label="source"))
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))
    rep = None
    if same_python:
        from fast_media import metadata
        entry = _timed_inprocess("probe_edit_media", {"source": source})
        try:
            rep = metadata(resolved)
            if entry is not None:
                entry.ok()
        except ValueError as error:
            if "Metadata requires ffprobe or PyAV" not in str(error):
                if entry is not None:
                    entry.fail(error)
                raise
            if entry is not None:
                entry.skipped("in-process metadata unavailable; falling back to the CLI")
        finally:
            if entry is not None:
                entry.close()
    if rep is None:
        rep = run_media_tool("fast_media.py", ["metadata", resolved])
    try:
        import inspect_media

        cached = inspect_media.load_cached_shot_index(resolved)
        if cached is not None:
            rep["cached_shots"] = {
                "cut_source": cached["cut_source"],
                "cut_frames": cached["effective_cuts"],
                "shot_count": len(cached["shots"]),
                "shots": cached["shots"],
            }
    except Exception:
        pass
    return rep


def inspect_edit_audio(
    source,
    start_s=None,
    end_s=None,
    start_frame=None,
    end_frame=None,
    audio_stream=0,
    min_silence_ms=60,
    transcribe=False,
    language=None,
    model=None,
    trim_silences=False,
    keep_pad_ms=70,
):
    """Structured 1D audio perception (speech VAD, breath/mouth noise, transient SFX, silence cut valleys; zero images)."""
    import importlib.util
    from media_input import resolve_media_input

    resolved = str(resolve_media_input(source, label="source"))
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))
    needed_mods = ("numpy", "faster_whisper") if transcribe else ("numpy",)
    if same_python and all(importlib.util.find_spec(m) is not None for m in needed_mods):
        import inspect_audio

        entry = _timed_inprocess("inspect_edit_audio", {
            "source": source, "start_s": start_s, "end_s": end_s,
            "start_frame": start_frame, "end_frame": end_frame,
            "transcribe": bool(transcribe),
        })
        try:
            result = inspect_audio.inspect_edit_audio(
                resolved,
                start_s=start_s,
                end_s=end_s,
                start_frame=start_frame,
                end_frame=end_frame,
                audio_stream=audio_stream,
                min_silence_ms=min_silence_ms,
                transcribe=bool(transcribe),
                language=language,
                model=model,
                trim_silences=bool(trim_silences),
                keep_pad_ms=keep_pad_ms,
            )
        except Exception as error:
            if entry is not None:
                entry.fail(error)
            raise
        else:
            if entry is not None:
                entry.ok()
            return result
        finally:
            if entry is not None:
                entry.close()

    cli_args = [resolved, "--audio-stream", str(audio_stream), "--min-silence-ms", str(min_silence_ms), "--keep-pad-ms", str(keep_pad_ms)]
    if start_s is not None:
        cli_args += ["--start-s", str(start_s)]
    if end_s is not None:
        cli_args += ["--end-s", str(end_s)]
    if start_frame is not None:
        cli_args += ["--start-frame", str(start_frame)]
    if end_frame is not None:
        cli_args += ["--end-frame", str(end_frame)]
    if transcribe:
        cli_args.append("--transcribe")
    if language:
        cli_args += ["--language", str(language)]
    if model:
        cli_args += ["--model", str(model)]
    if trim_silences:
        cli_args.append("--trim-silences")
    return run_media_tool("inspect_audio.py", cli_args, timeout=180)


def inspect_edit_media(
    source,
    view="shots",
    start_frame=None,
    end_frame=None,
    start_s=None,
    end_s=None,
    step=None,
    frames=None,
    crop=None,
    cut_frames=None,
    save_cuts=False,
    reset_cuts=False,
    refresh_cuts=False,
    expected_frames=None,
    max_pages=2,
    output_dir=None,
):
    """VLM-native shot/audio/range/crop/seam inspection with <=1536x1152 bold-labeled JPEG sheets and persistent cut cache."""
    import importlib.util

    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))
    if same_python and all(importlib.util.find_spec(m) is not None for m in ("av", "numpy", "PIL")):
        import inspect_media

        entry = _timed_inprocess("inspect_edit_media", {
            "source": source, "view": view, "start_frame": start_frame, "end_frame": end_frame,
            "start_s": start_s, "end_s": end_s, "step": step, "frames": frames, "crop": crop,
        })
        try:
            result = inspect_media.inspect_edit_media(
                source=source,
                view=view,
                start_frame=start_frame,
                end_frame=end_frame,
                start_s=start_s,
                end_s=end_s,
                step=step,
                frames=frames,
                crop=crop,
                cut_frames=cut_frames,
                save_cuts=bool(save_cuts),
                reset_cuts=bool(reset_cuts),
                refresh_cuts=bool(refresh_cuts),
                expected_frames=expected_frames,
                max_pages=max_pages,
                output_dir=output_dir,
            )
        except Exception as error:
            if entry is not None:
                entry.fail(error)
            raise
        else:
            if entry is not None:
                entry.ok()
            return result
        finally:
            if entry is not None:
                entry.close()

    payload = {
        "source": source,
        "view": view,
        "start_frame": start_frame,
        "end_frame": end_frame,
        "start_s": start_s,
        "end_s": end_s,
        "step": step,
        "frames": frames,
        "crop": crop,
        "cut_frames": cut_frames,
        "save_cuts": bool(save_cuts),
        "reset_cuts": bool(reset_cuts),
        "refresh_cuts": bool(refresh_cuts),
        "expected_frames": expected_frames,
        "max_pages": max_pages,
        "output_dir": output_dir,
    }
    py = media_python(("av", "numpy", "PIL"))
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import inspect_media; "
        "kw = json.loads(sys.argv[1]); "
        "print(json.dumps(inspect_media.inspect_edit_media(**kw), ensure_ascii=False))"
    )
    log = _call_log()
    entry = None
    if log is not None:
        try:
            entry = log.timed(source="skill_script", server="minimax-design-compute",
                              tool="inspect_media.py", args=payload, via="mcp_tool")
        except Exception:
            entry = None
    try:
        proc = subprocess.run(
            [py, "-X", "utf8", "-B", "-c", code, json.dumps(payload, ensure_ascii=False)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=180,
        )
        if proc.returncode:
            raise ValueError(f"inspect_edit_media failed:\n{proc.stderr.strip() or proc.stdout.strip()}")
        result = json.loads(proc.stdout)
    except Exception as error:
        if entry is not None:
            entry.fail(error)
        raise
    else:
        if entry is not None:
            entry.ok()
        return result
    finally:
        if entry is not None:
            entry.close()


def render_edit_segment(source, output, start=0, duration=None, cache=None, encoder="auto",
                        quality_mode="high", codec="hevc", fingerprint="strict"):
    from media_input import resolve_media_input

    resolved_src = str(resolve_media_input(source, label="source"))
    if not Path(output).is_absolute():
        raise ValueError("Provide absolute output path")
    args = ["segment", resolved_src, output, "--start", str(start), "--encoder", encoder,
            "--quality-mode", quality_mode, "--codec", codec, "--fingerprint", fingerprint]
    if duration is not None:
        args += ["--duration", str(duration)]
    if cache is not None:
        args += ["--cache", cache]
    return run_media_tool("fast_media.py", args, timeout=600)


def assemble_edit_video(
    output,
    clips=None,
    plan=None,
    audio=None,
    audio_mode=None,
    audio_events=None,
    ass=None,
    letterbox=None,
    fit="auto",
    width=None,
    height=None,
    fps=None,
    codec=None,
    encoder="auto",
    quality_mode="high",
    resource_mode=None,
    no_smart_cut=False,
    use_segment_cache=True,
):
    """Single-pass frame-exact assembly directly from original source intervals with synced audio, auto-fit, and segment cache."""
    import tempfile
    from media_input import resolve_media_input

    if (clips is None) == (plan is None):
        raise ValueError("Provide either inline clips list or an absolute plan JSON path")
    if not isinstance(output, str) or not Path(output).is_absolute():
        raise ValueError("Provide an absolute local output .mp4 path")
    resolved_plan = str(resolve_media_input(plan, label="plan")) if plan is not None else None
    resolved_audio = str(resolve_media_input(audio, label="audio")) if audio is not None else None
    resolved_ass = str(resolve_media_input(ass, label="ass")) if ass is not None else None
    eff_audio_mode = audio_mode if audio_mode is not None else ("external" if resolved_audio else "source")

    def _invoke(plan_file):
        args = [
            "assemble", str(plan_file), output,
            "--encoder", encoder,
            "--quality-mode", quality_mode,
            "--fit", fit,
            "--audio-mode", eff_audio_mode,
        ]
        if resolved_audio is not None:
            args += ["--audio", resolved_audio]
        if resolved_ass is not None:
            args += ["--ass", resolved_ass]
        if width is not None:
            args += ["--width", str(int(width))]
        if height is not None:
            args += ["--height", str(int(height))]
        if fps is not None:
            args += ["--fps", str(fps)]
        if codec is not None:
            args += ["--codec", codec]
        if no_smart_cut:
            args.append("--no-smart-cut")
        if use_segment_cache:
            args.append("--use-segment-cache")
        else:
            args.append("--no-segment-cache")
        return run_media_tool("fast_media.py", args, timeout=600, resource_mode=resource_mode)

    if resolved_plan is not None and not audio_events and letterbox is None:
        return _invoke(resolved_plan)
    loaded_plan_dict = {}
    if resolved_plan is not None and (audio_events or letterbox is not None):
        loaded_plan = json.loads(Path(resolved_plan).read_text(encoding="utf-8-sig"))
        if isinstance(loaded_plan, dict):
            loaded_plan_dict = loaded_plan
            clips = loaded_plan.get("clips")
        else:
            clips = loaded_plan

    if not isinstance(clips, list) or not clips:
        raise ValueError("clips must be a nonempty list of {source, start_frame/start_s or shot/shots}")
    norm_clips = []
    for i, entry in enumerate(clips, 1):
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str) or not entry["source"].strip():
            raise ValueError(f"Clip {i} requires a source path, https:// URL, or Studio Vault ast-... ID")
        resolved_clip_src = str(resolve_media_input(entry["source"], label=f"clips[{i - 1}].source"))
        norm_clips.append({**entry, "source": resolved_clip_src})

    raw_events = audio_events if audio_events is not None else loaded_plan_dict.get("audio_events")
    norm_events = []
    for i, ev in enumerate(raw_events or []):
        if not isinstance(ev, dict) or not isinstance(ev.get("source"), str) or not ev["source"].strip():
            raise ValueError(f"audio_events[{i}] requires a source path, https:// URL, or Studio Vault ast-... ID")
        norm_events.append({**ev, "source": str(resolve_media_input(ev["source"], label=f"audio_events[{i}].source"))})

    eff_letterbox = letterbox if letterbox is not None else loaded_plan_dict.get("letterbox")
    with tempfile.TemporaryDirectory(prefix="minimax-asm-plan-") as td:
        tmp_plan = Path(td) / "assemble-plan.json"
        plan_body = {"clips": norm_clips}
        if norm_events:
            plan_body["audio_events"] = norm_events
        if eff_letterbox is not None:
            plan_body["letterbox"] = eff_letterbox
        tmp_plan.write_text(json.dumps(plan_body, ensure_ascii=False, indent=2), encoding="utf-8")
        rep = _invoke(tmp_plan)

    try:
        import asset_vault

        ws_info = asset_vault.check_deliverable_workspace(
            output,
            reference_paths=[c.get("source") for c in norm_clips],
            target_kind="deliverable",
        )
        if ws_info.get("canonical_project"):
            rep["canonical_project"] = ws_info["canonical_project"]
        if ws_info.get("workspace_warning"):
            rep["workspace_warning"] = ws_info["workspace_warning"]
            rep["suggested_canonical_path"] = ws_info.get("suggested_canonical_path")
    except Exception:
        pass
    return rep


def concat_edit_videos(sources, output, anchor_index=None, encoder="auto", quality_mode="high"):
    """Join local MP4 clips with pure stream copy when compatible, or minimal single-clip re-encode on SPS/PPS/profile/color mismatch."""
    from media_input import resolve_media_input

    if not isinstance(sources, list) or len(sources) < 2 or any(not isinstance(s, str) or not s.strip() for s in sources):
        raise ValueError("Provide at least two source video paths, https:// URLs, or ast-... IDs")
    if not isinstance(output, str) or not Path(output).is_absolute():
        raise ValueError("Provide an absolute local output .mp4 path")
    resolved_sources = [str(resolve_media_input(s, label=f"sources[{i}]")) for i, s in enumerate(sources)]
    args = ["concat", output, *resolved_sources, "--encoder", encoder, "--quality-mode", quality_mode]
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
    from media_input import resolve_media_input

    resolved_src = str(resolve_media_input(source, label="source"))
    resolved_clip = str(resolve_media_input(clip, label="clip"))
    return run_media_tool("locate_source_clip.py", [resolved_src, resolved_clip, "--receipt", receipt])


def export_video_screenshots(source, directory, frames=None, times=None,
                             fingerprint="trusted-local", preview_width=1920, bit_depth=8):
    from media_input import resolve_media_input

    resolved_src = str(resolve_media_input(source, label="source"))
    if not Path(directory).is_absolute():
        raise ValueError("Provide an absolute screenshot directory path")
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
    args = ["screenshot", resolved_src, directory, *selection, "--fingerprint", fingerprint,
            "--preview-width", str(preview_width), "--bit-depth", str(bit_depth)]
    return run_media_tool("fast_media.py", args, timeout=300)


def export_subtitles(source, ass, output, user_request, encoder="auto", video_stream=None,
                     music_icon=None, quality_mode="high", codec="hevc"):
    """Burn captions for a direct local edit request, without a review receipt."""
    from media_input import resolve_media_input

    if not isinstance(user_request, str) or not user_request.strip():
        raise ValueError("Provide the user's request to add subtitles")
    resolved_src = resolve_media_input(source, label="source", must_exist=False)
    resolved_ass = resolve_media_input(ass, label="ass", must_exist=False)
    out_path = Path(output)
    if not out_path.is_absolute():
        raise ValueError("Provide absolute output path")
    args = [str(resolved_src), str(resolved_ass), str(out_path), f"--user-request={user_request}", "--encoder", encoder,
            "--quality-mode", quality_mode, "--codec", codec]
    if video_stream is not None:
        args.extend(["--video-stream", str(video_stream)])
    if music_icon is not None:
        args.extend(["--music-icon", json.dumps(music_icon, allow_nan=False)])
    return run_media_tool("burn_subtitles.py", args, timeout=600)


def extract_dialogue(
    source,
    model="auto",
    cache=None,
    script=None,
    audio_stream=0,
    language=None,
    review=None,
    beam_size=3,
    output=None,
):
    import importlib.util
    from media_input import resolve_media_input

    if review is not None and (
        not isinstance(review, list)
        or any(not isinstance(window, list) or len(window) != 2 for window in review)
    ):
        raise ValueError("review must be a list of start/end pairs in source seconds")
    resolved_src = str(resolve_media_input(source, label="source"))
    resolved_script = str(resolve_media_input(script, label="script")) if script else None
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    same_python = not override or os.path.normcase(os.path.abspath(override)) == os.path.normcase(os.path.abspath(sys.executable))

    # Run in-process when faster_whisper is present so consecutive calls share the warm 180s LRU model (0.00s reload)!
    if same_python and importlib.util.find_spec("faster_whisper") is not None and importlib.util.find_spec("numpy") is not None:
        import transcribe_dialogue

        eff_cache = Path(cache).expanduser().resolve() if cache else transcribe_dialogue.default_asr_cache()
        res = transcribe_dialogue.transcribe(
            resolved_src,
            model=model,
            cache=eff_cache,
            stream=audio_stream,
            language=language,
            beam_size=beam_size,
            reviews=[tuple(w) for w in (review or [])],
            fingerprint="trusted-local",
            output=output,
        )
        if resolved_script:
            from script_dialogue import compare_script

            res["script_alignment"] = compare_script(
                Path(resolved_script).resolve(strict=True),
                res["full"],
                res["reviews"],
                eff_cache,
            )
            if output and Path(output).suffix.lower() == ".json":
                from media_index import atomic_write

                atomic_write(Path(output).expanduser().resolve(), json.dumps(res, ensure_ascii=False, indent=2).encode("utf-8"))
        return res

    args = [
        resolved_src,
        "--model",
        str(model or "auto"),
        "--audio-stream",
        str(audio_stream),
        "--beam-size",
        str(beam_size),
    ]
    if cache:
        args += ["--cache", str(cache)]
    if resolved_script:
        args += ["--script", resolved_script]
    if language:
        args += ["--language", language]
    if output:
        args += ["--output", str(output)]
    for start, end in review or []:
        args += ["--review", str(start), str(end)]
    return run_media_tool("transcribe_dialogue.py", args, timeout=300)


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
    from media_input import resolve_media_input

    if source is not None:
        source = str(resolve_media_input(source, label="source"))
    if audio_source is not None:
        audio_source = str(resolve_media_input(audio_source, label="audio_source"))
    if master_video is not None:
        master_video = str(resolve_media_input(master_video, label="master_video"))
    if isinstance(captions, str):
        captions = str(resolve_media_input(captions, label="captions"))
    if isinstance(image_sources, dict):
        image_sources = {
            k: str(resolve_media_input(v, label=f"image_sources[{k!r}]"))
            for k, v in image_sources.items()
        }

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
