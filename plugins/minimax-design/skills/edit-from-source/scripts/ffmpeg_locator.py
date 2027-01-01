"""Portable FFmpeg / FFprobe discovery shared by the media scripts.

Resolution order (first hit wins):

1. `FFMPEG_BINARY` / `FFPROBE_BINARY` environment variables
2. `MINIMAX_DESIGN_FFMPEG_DIR` (a directory holding both executables)
3. `PATH` (`shutil.which`)
4. `imageio_ffmpeg`'s bundled binary (FFmpeg only)
5. application-bundled directories of the MiniMax Design desktop app, searched
   per platform

Nothing here is machine specific: every candidate comes from environment
variables, the platform, or the location of this file.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ENV_FFMPEG = "FFMPEG_BINARY"
ENV_FFPROBE = "FFPROBE_BINARY"
ENV_DIR = "MINIMAX_DESIGN_FFMPEG_DIR"

_APP_DIR_NAMES = ("MiniMax Design", "MiniMaxDesign", "minimax-design")


def _exe(stem: str) -> str:
    return f"{stem}.exe" if os.name == "nt" else stem


def _from_dir(directory, stem: str):
    if not directory:
        return None
    candidate = Path(directory) / _exe(stem)
    return str(candidate) if candidate.is_file() else None


def _bundled_dirs():
    """Yield candidate directories that may hold an application-bundled FFmpeg."""
    override = os.environ.get(ENV_DIR)
    if override:
        yield override

    here = Path(__file__).resolve()
    for parent in here.parents:
        yield str(parent / "resources" / "ffmpeg")
        yield str(parent / "ffmpeg")

    if os.name == "nt":
        roots = [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES"),
                 os.environ.get("PROGRAMFILES(X86)")]
        for root in roots:
            if not root:
                continue
            for name in _APP_DIR_NAMES:
                base = Path(root) / "Programs" / name
                yield str(base / "current" / "resources" / "ffmpeg")
                yield str(base / "resources" / "ffmpeg")
                if base.is_dir():
                    for child in sorted(base.iterdir()):
                        yield str(child / "resources" / "ffmpeg")
    elif sys.platform == "darwin":
        yield "/Applications/MiniMax Design.app/Contents/Resources/ffmpeg"
        yield str(Path.home() / "Applications" / "MiniMax Design.app" / "Contents" / "Resources" / "ffmpeg")
    else:
        for root in ("/opt/minimax-design", "/usr/lib/minimax-design", "/usr/local/lib/minimax-design"):
            yield f"{root}/resources/ffmpeg"
        yield str(Path.home() / ".local" / "share" / "minimax-design" / "resources" / "ffmpeg")


def _resolve(stem: str, env_name: str, *, allow_imageio: bool):
    override = os.environ.get(env_name)
    if override and Path(override).is_file():
        return override, "env"
    from_dir = _from_dir(os.environ.get(ENV_DIR), stem)
    if from_dir:
        return from_dir, "env-dir"
    found = shutil.which(stem)
    if found:
        return found, "path"
    if allow_imageio:
        try:
            import imageio_ffmpeg
        except ImportError:
            pass
        else:
            try:
                return imageio_ffmpeg.get_ffmpeg_exe(), "imageio"
            except Exception:
                pass
    for directory in _bundled_dirs():
        candidate = _from_dir(directory, stem)
        if candidate:
            return candidate, "bundled"
    return None, "missing"


def ffmpeg_path():
    """Return `(path, source)` for FFmpeg or raise a actionable error."""
    path, source = _resolve("ffmpeg", ENV_FFMPEG, allow_imageio=True)
    if path is None:
        raise ValueError(
            "FFmpeg was not found. Install FFmpeg, install imageio-ffmpeg, or set "
            f"{ENV_FFMPEG} (or {ENV_DIR}) to a working executable."
        )
    return path, source


def ffprobe_path():
    """Return `(path, source)` for FFprobe, or `(None, "missing")` when absent."""
    return _resolve("ffprobe", ENV_FFPROBE, allow_imageio=False)


def ffmpeg_info() -> dict:
    """Describe what was resolved; used by tools and documentation."""
    try:
        ffmpeg, ffmpeg_source = ffmpeg_path()
    except ValueError:
        ffmpeg, ffmpeg_source = None, "missing"
    ffprobe, ffprobe_source = ffprobe_path()
    return {
        "ffmpeg": ffmpeg,
        "ffmpeg_source": ffmpeg_source,
        "ffprobe": ffprobe,
        "ffprobe_source": ffprobe_source,
    }
