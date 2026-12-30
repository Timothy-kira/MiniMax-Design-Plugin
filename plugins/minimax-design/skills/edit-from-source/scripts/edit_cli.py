"""Official standalone & self-bootstrapping CLI for MiniMax Design local editing, audio & inspection.

Works reliably across ALL Agent hosts and execution environments — including Doubao Work's
`<技能目录>/scripts/edit_cli.py` (where only `skills/` is packaged inside the ZIP or cloud VM/sbox!),
bare system Python lacking PyAV/Pillow/NumPy, Windows PowerShell 5.1, macOS, and Linux.

Examples:
  python edit_cli.py audio "<path_or_https_url>" [--transcribe] [--trim-silences]
  python edit_cli.py transcribe "<path_or_https_url>" [--output "C:/out/draft.ass"]
  python edit_cli.py inspect "<path_or_https_url>" --view shots
  python edit_cli.py inspect "<path_or_https_url>" --view range --start-frame 168 --end-frame 222 --crop 0.48,0.02,0.95,0.5
  python edit_cli.py assemble "C:/out/final.mp4" --clip "a.mp4:0..92" --clip "b.mp4:41..309"
  python edit_cli.py assemble "C:/out/final.mp4" --clips @plan.json
  python edit_cli.py inspect "C:/out/final.mp4" --view seams
  python edit_cli.py call <any_mcp_tool_name> @args.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent


def _discover_plugin_root() -> Path | None:
    """Locate the full plugin root (`media_tools.py`, `tool_registry.py`) if installed on this host."""
    candidates: list[Path] = []
    if len(SCRIPTS_DIR.parents) >= 3:
        candidates.append(SCRIPTS_DIR.parents[2])
    env_root = os.environ.get("MINIMAX_DESIGN_PLUGIN_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser())
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        candidates.append(local_app / "MiniMaxDesign" / "installer" / "doubao-work")
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Caches" / "MiniMaxDesign" / "installer" / "doubao-work")
    else:
        xdg = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        candidates.append(xdg / "MiniMaxDesign" / "installer" / "doubao-work")
    candidates.extend([
        Path.home() / ".gemini" / "config" / "plugins" / "minimax-design",
        Path.home() / ".minimax" / "plugins" / "minimax-design",
        Path.home() / ".codex" / "plugins" / "minimax-design",
    ])
    for cand in candidates:
        try:
            if (cand / "media_tools.py").is_file() and (cand / "tool_registry.py").is_file():
                return cand.resolve()
        except OSError:
            continue
    return None


PLUGIN_ROOT = _discover_plugin_root()
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if PLUGIN_ROOT is not None and str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(1, str(PLUGIN_ROOT))


def _find_python_with_modules(required: tuple[str, ...]) -> str | None:
    if not required:
        return sys.executable
    if PLUGIN_ROOT is not None:
        try:
            import media_tools

            return media_tools.media_python(required)
        except Exception:
            pass
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    candidates = [override] if override else [sys.executable]
    if not override:
        candidates.extend(
            shutil.which(name, path=entry)
            for entry in os.get_exec_path()
            if entry
            for name in ("python", "python3")
        )
    check = "import importlib.util as u,sys; sys.exit(not all(u.find_spec(n) for n in sys.argv[1:]))"
    for cmd in dict.fromkeys(c for c in candidates if c):
        try:
            if not override and os.name == "nt" and Path(cmd).stat().st_size == 0:
                continue
            ok = (
                subprocess.run(
                    [cmd, "-c", check, *required],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    timeout=5,
                ).returncode
                == 0
            )
            if ok:
                return cmd
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def _needs_reexec(command: str, *, transcribe_flag: bool = False) -> tuple[str, ...]:
    if os.environ.get("_MINIMAX_EDIT_CLI_BOOTSTRAPPED") == "1":
        return ()
    if command == "inspect":
        wanted = ("av", "PIL", "numpy")
    elif command == "assemble":
        wanted = ("av", "numpy")
    elif command == "probe":
        wanted = () if shutil.which("ffprobe") else ("av",)
    elif command == "audio":
        wanted = ("numpy", "faster_whisper") if transcribe_flag else ("numpy",)
    elif command == "transcribe":
        wanted = ("numpy", "faster_whisper")
    else:
        wanted = ()
    return tuple(m for m in wanted if importlib.util.find_spec(m) is None)


def _maybe_bootstrap(argv: list[str], command: str, *, transcribe_flag: bool = False) -> int | None:
    missing = _needs_reexec(command, transcribe_flag=transcribe_flag)
    if not missing:
        return None
    target_py = _find_python_with_modules(missing)
    if not target_py or os.path.normcase(os.path.abspath(target_py)) == os.path.normcase(os.path.abspath(sys.executable)):
        return None
    env = dict(os.environ)
    env["_MINIMAX_EDIT_CLI_BOOTSTRAPPED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [target_py, "-X", "utf8", "-B", str(Path(__file__).resolve()), *argv],
        env=env,
    )
    return int(proc.returncode)


def _load_json_arg(raw: str) -> Any:
    text = raw.strip()
    if text == "-":
        return json.loads(sys.stdin.read())
    if text.startswith("@"):
        return json.loads(Path(text[1:]).expanduser().read_text(encoding="utf-8-sig"))
    candidate = Path(text).expanduser()
    if not text.startswith(("{", "[")) and candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8-sig"))
    return json.loads(text)


_CLIP_SPEC_RE = re.compile(r"^(?P<src>.+):(?P<a>\d+(?:\.\d+)?)(?P<ua>s)?\.\.(?P<b>\d+(?:\.\d+)?)(?P<ub>s)?$")
_CLIP_SHOT_RE = re.compile(r"^(?P<src>.+):shots?(?P<idx>-?\d+(?:,-?\d+)*)$")


def _parse_shorthand_clip(spec: str) -> dict[str, Any]:
    """Parse `--clip "video.mp4:0..92"`, `"video.mp4:1.2s..4.5s"`, `"video.mp4:shot0"`, or `"video.mp4:shots0,3"`."""
    ms = _CLIP_SHOT_RE.match(spec.strip())
    if ms:
        src = ms.group("src").strip()
        indices = [int(x) for x in ms.group("idx").split(",") if x.strip()]
        return {"source": src, "shot": indices[0]} if len(indices) == 1 else {"source": src, "shots": indices}
    m = _CLIP_SPEC_RE.match(spec.strip())
    if not m:
        raise ValueError(
            f"Invalid --clip spec {spec!r}; expected '<path_or_url>:<start_frame>..<end_frame>', "
            "'<path_or_url>:<start_s>s..<end_s>s', or '<path_or_url>:shot<N>' / ':shots<N0,N1>'"
        )
    src = m.group("src").strip()
    a_raw, b_raw = m.group("a"), m.group("b")
    is_sec = bool(m.group("ua") or m.group("ub") or ("." in a_raw) or ("." in b_raw))
    if is_sec:
        return {"source": src, "start_s": float(a_raw), "end_s": float(b_raw)}
    return {"source": src, "start_frame": int(a_raw), "end_frame": int(b_raw)}


def _parse_crop(raw: str | None) -> list[float] | None:
    if not raw:
        return None
    parts = [float(x.strip()) for x in raw.split(",") if x.strip()]
    if len(parts) != 4:
        raise ValueError("--crop expects 4 comma-separated numbers: x0,y0,x1,y1")
    return parts


def _parse_int_list(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def _standalone_assemble(**kwargs) -> dict[str, Any]:
    """Execute `fast_media.assemble` directly from `SCRIPTS_DIR` when `media_tools.py` is absent (ZIP/sbox mode)."""
    import fast_media
    from media_input import resolve_media_input

    clips = [
        {**c, "source": str(resolve_media_input(c["source"], label=f"clips[{idx}].source"))}
        for idx, c in enumerate(kwargs["clips"])
    ]
    events = [
        {**e, "source": str(resolve_media_input(e["source"], label=f"audio_events[{idx}].source"))}
        for idx, e in enumerate(kwargs.get("audio_events") or [])
    ]
    eff_audio = str(resolve_media_input(kwargs["audio"], label="audio")) if kwargs.get("audio") else None
    eff_ass = str(resolve_media_input(kwargs["ass"], label="ass")) if kwargs.get("ass") else None
    eff_mode = kwargs.get("audio_mode") or ("external" if eff_audio else "source")

    with tempfile.TemporaryDirectory(prefix="minimax-cli-plan-") as td:
        plan_file = Path(td) / "assemble-plan.json"
        body: dict[str, Any] = {"clips": clips}
        if events:
            body["audio_events"] = events
        if kwargs.get("letterbox") is not None:
            body["letterbox"] = kwargs["letterbox"]
        plan_file.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        ns = argparse.Namespace(
            plan=plan_file,
            output=Path(kwargs["output"]),
            audio=Path(eff_audio) if eff_audio else None,
            audio_mode=eff_mode,
            ass=Path(eff_ass) if eff_ass else None,
            fit=kwargs.get("fit") or "auto",
            width=kwargs.get("width"),
            height=kwargs.get("height"),
            fps=kwargs.get("fps"),
            codec=kwargs.get("codec"),
            encoder=kwargs.get("encoder") or "auto",
            quality_mode=kwargs.get("quality_mode") or "high",
            no_smart_cut=bool(kwargs.get("no_smart_cut", False)),
            use_segment_cache=bool(kwargs.get("use_segment_cache", True)),
            no_segment_cache=not bool(kwargs.get("use_segment_cache", True)),
            no_faststart=False,
        )
        return fast_media.assemble(ns)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="MiniMax Design standalone & self-bootstrapping media CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="Probe media metadata (path, https:// URL, or ast-... ID)")
    p_probe.add_argument("source")

    p_aud = sub.add_parser("audio", help="Structured 1D audio/speech/breath/SFX/silence cut analyzer (zero images)")
    p_aud.add_argument("source")
    p_aud.add_argument("--start-s", type=float, default=None)
    p_aud.add_argument("--end-s", type=float, default=None)
    p_aud.add_argument("--start-frame", type=int, default=None)
    p_aud.add_argument("--end-frame", type=int, default=None)
    p_aud.add_argument("--audio-stream", type=int, default=0)
    p_aud.add_argument("--min-silence-ms", type=int, default=60)
    p_aud.add_argument("--transcribe", action="store_true", help="Attach zero-config faster-whisper word timestamps")
    p_aud.add_argument("--language", default=None)
    p_aud.add_argument("--model", default=None)
    p_aud.add_argument("--trim-silences", action="store_true", help="Emit suggested_keep_clips for assemble")
    p_aud.add_argument("--keep-pad-ms", type=int, default=70)

    p_tr = sub.add_parser("transcribe", help="Zero-config GPU/VAD faster-whisper speech transcription & SRT/ASS draft")
    p_tr.add_argument("source")
    p_tr.add_argument("--model", default="auto")
    p_tr.add_argument("--cache", default=None)
    p_tr.add_argument("--script", default=None)
    p_tr.add_argument("--audio-stream", type=int, default=0)
    p_tr.add_argument("--language", default=None)
    p_tr.add_argument("--beam-size", type=int, default=3)
    p_tr.add_argument("--output", default=None, help="Optional .json, .srt, or optically-centered 1080p .ass")

    p_ins = sub.add_parser("inspect", help="VLM-friendly shot/range/crop/seam visual inspection")
    p_ins.add_argument("source")
    p_ins.add_argument("--view", choices=("shots", "range", "seams"), default="shots")
    p_ins.add_argument("--start-frame", type=int, default=None)
    p_ins.add_argument("--end-frame", type=int, default=None)
    p_ins.add_argument("--start-s", type=float, default=None)
    p_ins.add_argument("--end-s", type=float, default=None)
    p_ins.add_argument("--step", type=int, default=None)
    p_ins.add_argument("--frames", default=None, help="Comma-separated explicit frame indices")
    p_ins.add_argument("--crop", default=None, help="x0,y0,x1,y1 (normalized 0..1 or pixel coords)")
    p_ins.add_argument("--cut-frames", default=None, help="Comma-separated cut frames for --view shots/seams")
    p_ins.add_argument("--save-cuts", action="store_true", help="Persist --cut-frames into the video's shot index")
    p_ins.add_argument("--reset-cuts", action="store_true", help="Clear saved custom cuts back to auto-detected cuts")
    p_ins.add_argument("--refresh-cuts", action="store_true", help="Re-scan video frames and refresh cached shot index")
    p_ins.add_argument("--expected-frames", type=int, default=None)
    p_ins.add_argument("--max-pages", type=int, default=2)
    p_ins.add_argument("--output-dir", default=None)

    p_asm = sub.add_parser("assemble", help="Assemble frame-exact clips with synced source audio & Smart-Cut")
    p_asm.add_argument("output")
    p_asm.add_argument("--clips", default=None, help="Inline JSON array/object, @plan.json path, or '-' for stdin")
    p_asm.add_argument("--clip", action="append", default=[], help="PowerShell-safe shorthand '<src>:<start>..<end>'")
    p_asm.add_argument("--audio", default=None)
    p_asm.add_argument("--audio-mode", choices=("source", "none", "external"), default=None)
    p_asm.add_argument("--audio-events", default=None, help="Inline JSON array or @events.json for SFX/BGM")
    p_asm.add_argument("--ass", default=None)
    p_asm.add_argument("--letterbox", default=None, help="Bar height px (e.g. 138) or JSON/@file for animated bars")
    p_asm.add_argument("--fit", choices=("auto", "cover", "contain", "stretch", "strict"), default="auto")
    p_asm.add_argument("--width", type=int, default=None)
    p_asm.add_argument("--height", type=int, default=None)
    p_asm.add_argument("--fps", default=None)
    p_asm.add_argument("--codec", choices=("hevc", "h264", "auto"), default=None)
    p_asm.add_argument("--encoder", default="auto")
    p_asm.add_argument("--quality-mode", choices=("high", "master", "balanced"), default="high")
    p_asm.add_argument("--resource-mode", choices=("polite", "performance"), default=None)
    p_asm.add_argument("--no-smart-cut", action="store_true")
    p_asm.add_argument("--no-segment-cache", action="store_true")

    p_call = sub.add_parser("call", help="Directly invoke any plugin MCP tool in-process")
    p_call.add_argument("tool_name")
    p_call.add_argument("arguments", nargs="?", default="{}")

    p_list = sub.add_parser("tools", help="List available plugin tool names")
    p_list.add_argument("--filter", default="")

    args = parser.parse_args(raw_argv)
    reexec_rc = _maybe_bootstrap(
        raw_argv,
        args.command,
        transcribe_flag=bool(getattr(args, "transcribe", False)),
    )
    if reexec_rc is not None:
        return reexec_rc

    try:
        if args.command == "probe":
            if PLUGIN_ROOT is not None:
                import media_tools

                res = media_tools.probe_edit_media(args.source)
            else:
                import fast_media
                from media_input import resolve_media_input

                res = fast_media.metadata(resolve_media_input(args.source, label="source"))
        elif args.command == "audio":
            import inspect_audio

            res = inspect_audio.inspect_edit_audio(
                args.source,
                start_s=args.start_s,
                end_s=args.end_s,
                start_frame=args.start_frame,
                end_frame=args.end_frame,
                audio_stream=args.audio_stream,
                min_silence_ms=args.min_silence_ms,
                transcribe=bool(args.transcribe),
                language=args.language,
                model=args.model,
                trim_silences=bool(args.trim_silences),
                keep_pad_ms=args.keep_pad_ms,
            )
        elif args.command == "transcribe":
            if PLUGIN_ROOT is not None:
                import media_tools

                res = media_tools.extract_dialogue(
                    args.source,
                    model=args.model,
                    cache=args.cache,
                    script=args.script,
                    audio_stream=args.audio_stream,
                    language=args.language,
                    beam_size=args.beam_size,
                    output=args.output,
                )
            else:
                import transcribe_dialogue

                res = transcribe_dialogue.transcribe(
                    args.source,
                    model=args.model,
                    cache=args.cache,
                    stream=args.audio_stream,
                    language=args.language,
                    beam_size=args.beam_size,
                    output=args.output,
                )
        elif args.command == "inspect":
            kwargs = {
                "source": args.source,
                "view": args.view,
                "start_frame": args.start_frame,
                "end_frame": args.end_frame,
                "start_s": args.start_s,
                "end_s": args.end_s,
                "step": args.step,
                "frames": _parse_int_list(args.frames),
                "crop": _parse_crop(args.crop),
                "cut_frames": _parse_int_list(args.cut_frames),
                "save_cuts": True if args.save_cuts else None,
                "reset_cuts": True if args.reset_cuts else None,
                "refresh_cuts": True if args.refresh_cuts else None,
                "expected_frames": args.expected_frames,
                "max_pages": args.max_pages,
                "output_dir": args.output_dir,
            }
            clean_kw = {k: v for k, v in kwargs.items() if v is not None}
            if PLUGIN_ROOT is not None:
                import media_tools

                res = media_tools.inspect_edit_media(**clean_kw)
            else:
                import inspect_media

                res = inspect_media.inspect_edit_media(**clean_kw)
        elif args.command == "assemble":
            if not args.clips and not args.clip:
                raise ValueError("Provide either --clips (@plan.json / JSON) or one or more --clip '<src>:<start>..<end>'")
            loaded = _load_json_arg(args.clips) if args.clips else []
            clips = list(loaded["clips"] if isinstance(loaded, dict) and "clips" in loaded else loaded)
            for spec in args.clip:
                clips.append(_parse_shorthand_clip(spec))
            events = _load_json_arg(args.audio_events) if args.audio_events else (
                loaded.get("audio_events") if isinstance(loaded, dict) else None
            )
            lb_arg = None
            if args.letterbox is not None:
                raw_lb = args.letterbox.strip()
                lb_arg = int(raw_lb) if raw_lb.isdigit() else _load_json_arg(raw_lb)
            elif isinstance(loaded, dict) and loaded.get("letterbox") is not None:
                lb_arg = loaded["letterbox"]
            kwargs = {
                "output": str(Path(args.output).expanduser().resolve()),
                "clips": clips,
                "audio": args.audio,
                "audio_mode": args.audio_mode,
                "audio_events": events,
                "ass": args.ass,
                "letterbox": lb_arg,
                "fit": args.fit,
                "width": args.width,
                "height": args.height,
                "fps": args.fps,
                "codec": args.codec,
                "encoder": args.encoder,
                "quality_mode": args.quality_mode,
                "resource_mode": args.resource_mode,
                "no_smart_cut": args.no_smart_cut,
                "use_segment_cache": not args.no_segment_cache,
            }
            clean_kw = {k: v for k, v in kwargs.items() if v is not None}
            if PLUGIN_ROOT is not None:
                import media_tools

                res = media_tools.assemble_edit_video(**clean_kw)
            else:
                res = _standalone_assemble(**clean_kw)
        elif args.command in {"call", "tools"}:
            if PLUGIN_ROOT is None:
                raise ValueError(
                    f"`edit_cli.py {args.command}` requires full local plugin installation "
                    "(use `probe`, `audio`, `transcribe`, `inspect`, or `assemble` in standalone skill mode)."
                )
            import studio_server
            import tool_registry

            if args.command == "call":
                tool_args = _load_json_arg(args.arguments)
                if not isinstance(tool_args, dict):
                    raise ValueError("Tool arguments must decode to a JSON object")
                if args.tool_name in tool_registry.TOOLS:
                    handler, schema = tool_registry.TOOLS[args.tool_name]
                    err = tool_registry.explain_argument_error(schema, tool_args, tool_name=args.tool_name)
                    if err:
                        raise ValueError(err)
                    res = handler(**tool_args)
                elif args.tool_name in studio_server.STUDIO_TOOLS:
                    handler, schema = studio_server.STUDIO_TOOLS[args.tool_name]
                    err = tool_registry.explain_argument_error(schema, tool_args, tool_name=args.tool_name)
                    if err:
                        raise ValueError(err)
                    res = handler(**tool_args)
                else:
                    raise ValueError(f"Unknown tool {args.tool_name!r}. Run `edit_cli.py tools` to list available tools.")
            else:
                flt = args.filter.lower()
                hidden = getattr(tool_registry, "LEGACY_HIDDEN_TOOLS", frozenset())
                compute = sorted(k for k in tool_registry.TOOLS if k not in hidden and flt in k.lower())
                studio = sorted(k for k in studio_server.STUDIO_TOOLS if flt in k.lower())
                res = {"compute_tools": compute, "studio_tools": studio}
        else:
            raise ValueError(f"Unsupported command: {args.command}")

        sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
