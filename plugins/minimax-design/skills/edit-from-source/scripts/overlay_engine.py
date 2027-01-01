"""General overlay, mask and effect compositing engine.

Every visual element is a parameterized primitive. Nothing in this module knows
about a specific effect: a layer has a `kind` from `KINDS`, a position (static
coordinates, keyframes, or a tracked point), and parameter values for blend,
fade and mask. Layers are composited in list order; `blur` and `mosaic`
operate on the picture produced by the layers before them.

Kinds
    image   still image with an alpha channel (PNG, WebP with transparency, ...)
    video   video with an alpha channel, decoded to RGBA and started at the
            layer's `start` time
    radial  soft-edged disc from `radius`, `softness` and `color`
    rect    filled rectangle from `width`, `height`, `color` (optional rotation)
    solid   opaque colour block; same geometry as `rect`
    blur    Gaussian blur of the underlying picture inside a rectangle mask
    mosaic  block pixelation of the underlying picture inside a rectangle mask

Positions
    {"x": .., "y": ..}
    {"keyframes": [{"t": seconds | "frame": index, "x": .., "y": ..,
                    "scale": .., "rotation": .., "opacity": ..}, ...]}
    {"track": {"anchors": [{"frame": 0, "x": .., "y": ..}, ...],
               "offset": {"x": .., "y": ..}, "backend": "auto",
               "patch_px": 48, "search_px": 48, "min_confidence": 0.5,
               "snap_to_anchors": true, "on_missing": "ask"}}

Coordinates are pixels with the origin at the top-left corner of the first
pixel. `anchor="topleft"` puts the layer's top-left corner at `(x, y)`;
`anchor="center"` puts the layer's centre at `(x, y)`. Keyframe times are
interpolated linearly; frames outside the keyframe range hold the first or last
keyframe. Properties omitted from a keyframe fall back to the layer-level value.
`rotation` is in degrees, clockwise as displayed.

Blend formulas (0..255 floats, `a` is pixel alpha times opacity and fades):
    normal    out = base * (1 - a) + color * a
    screen    out = base * (1 - a) + (255 - (255 - base) * (255 - color) / 255) * a
    add       out = base + color * a
    multiply  out = base * (1 - a) + (base * color / 255) * a
Results are clipped to 0..255.

`feather` is the Gaussian blur radius (pixels) applied to the layer's alpha
mask. `fade_in` / `fade_out` are seconds relative to the layer's `start` /
`end` times and multiply the opacity.

Streaming: source frames are decoded through an FFmpeg pipe, composited one at
a time with numpy/PIL, and piped straight into an FFmpeg encoder. The whole
video is never held in memory. Tracking reuses `overlay_track`; OpenCV stays
optional there and is never imported here. When a requested tracking backend
needs a package this machine lacks, `overlay_track.DependencyMissing` carries
the question; the CLI prints that payload unchanged and exits with code 3.
Nothing is ever installed automatically.

CLI
    python overlay_engine.py --source <video> --layers <layers.json> \
        --output <out.mp4> [--preview-frames 0,24,48] \
        [--anchor-check <dir>] [--on-missing ask|fallback|error] \
        [--crf 16] [--preset medium] [--pix-fmt yuv420p]
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import ffmpeg_locator
import overlay_track
from ffmpeg_locator import ffmpeg_path, ffprobe_path

KINDS = ("image", "video", "radial", "rect", "blur", "mosaic", "solid")
BLENDS = ("normal", "screen", "add", "multiply")
ANCHORS = ("center", "topleft")

DEFAULT_WIDTH = 200.0
DEFAULT_HEIGHT = 120.0
DEFAULT_RADIUS = 120.0
DEFAULT_SOFTNESS = 0.6
DEFAULT_COLOR = "#ffffff"
DEFAULT_STRENGTH = 12.0
DEFAULT_BLOCK = 16
DEFAULT_CRF = 16
DEFAULT_PRESET = "medium"
DEFAULT_PIX_FMT = "yuv420p"

_ALPHA_PIX_FMT_HINTS = (
    "yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ayuv", "ya8", "ya16", "pal8",
)

try:
    _BICUBIC = Image.Resampling.BICUBIC
except AttributeError:  # older Pillow
    _BICUBIC = Image.BICUBIC


class OverlayError(ValueError):
    """Raised when a layer spec, source material or render step is unusable."""


def _round_half_up(value) -> int:
    return int(math.floor(float(value) + 0.5))


def _fmt_rate(fps: float) -> str:
    text = f"{float(fps):.6f}".rstrip("0").rstrip(".")
    return text or "0"


def parse_color(value) -> tuple[float, float, float]:
    """Parse '#rgb', '#rrggbb' or a 3-item list/tuple into 0..255 floats."""
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            rgb = tuple(float(part) for part in value)
        except (TypeError, ValueError):
            rgb = None
        if rgb is not None and all(math.isfinite(part) and 0.0 <= part <= 255.0 for part in rgb):
            return rgb
        raise OverlayError(f"color must be three numbers in 0..255, got {value!r}")
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        if len(text) == 3 and re.fullmatch(r"[0-9a-fA-F]{3}", text):
            text = "".join(ch * 2 for ch in text)
        if len(text) == 6 and re.fullmatch(r"[0-9a-fA-F]{6}", text):
            return (float(int(text[0:2], 16)), float(int(text[2:4], 16)), float(int(text[4:6], 16)))
    raise OverlayError(f"color must be '#rrggbb', '#rgb' or three numbers in 0..255, got {value!r}")


def _format_color(color) -> str:
    channels = [max(0, min(255, _round_half_up(part))) for part in color]
    return "#{:02x}{:02x}{:02x}".format(*channels)


def apply_blend(base, color, alpha, mode: str = "normal"):
    """Blend `color` onto `base` (both 0..255 floats) with `alpha` in 0..1.

    `base` is `(..., 3)`, `color` is `(..., 3)` or a single `(3,)` tuple, and
    `alpha` is `(...)` (without the channel axis). The result is clipped to
    0..255 and returned as float32.
    """
    base_arr = np.asarray(base, dtype=np.float32)
    color_arr = np.asarray(color, dtype=np.float32)
    alpha_arr = np.asarray(alpha, dtype=np.float32)
    if alpha_arr.ndim == base_arr.ndim - 1:
        alpha_arr = alpha_arr[..., None]
    if mode == "normal":
        out = base_arr * (1.0 - alpha_arr) + color_arr * alpha_arr
    elif mode == "screen":
        screen = 255.0 - (255.0 - base_arr) * (255.0 - color_arr) / 255.0
        out = base_arr * (1.0 - alpha_arr) + screen * alpha_arr
    elif mode == "add":
        out = base_arr + color_arr * alpha_arr
    elif mode == "multiply":
        out = base_arr * (1.0 - alpha_arr) + (base_arr * color_arr / 255.0) * alpha_arr
    else:
        raise OverlayError(f"blend must be one of {', '.join(BLENDS)}, got {mode!r}")
    return np.clip(out, 0.0, 255.0).astype(np.float32)


def _blur_mask(alpha: np.ndarray, radius: float) -> np.ndarray:
    if radius <= 0:
        return alpha.astype(np.float32)
    mask = Image.fromarray(np.clip(np.rint(alpha * 255.0), 0, 255).astype(np.uint8))
    blurred = mask.filter(ImageFilter.GaussianBlur(radius=float(radius)))
    return np.asarray(blurred, dtype=np.float32) / 255.0


def blur_frame_rgb(frame_rgb: np.ndarray, strength: float) -> np.ndarray:
    """Gaussian blur a uint8 RGB frame with radius `strength` pixels."""
    if strength <= 0:
        return np.array(frame_rgb, dtype=np.uint8, copy=True)
    image = Image.fromarray(np.asarray(frame_rgb, dtype=np.uint8))
    blurred = image.filter(ImageFilter.GaussianBlur(radius=float(strength)))
    return np.asarray(blurred, dtype=np.uint8)


def mosaic_frame_rgb(frame_rgb: np.ndarray, block: int) -> np.ndarray:
    """Pixelate a uint8 RGB frame with `block` x `block` cells anchored at 0,0."""
    block = int(block)
    frame = np.asarray(frame_rgb, dtype=np.uint8)
    if block <= 1:
        return np.array(frame, dtype=np.uint8, copy=True)
    height, width = frame.shape[:2]
    out = frame.copy()
    for y0 in range(0, height, block):
        y1 = min(height, y0 + block)
        for x0 in range(0, width, block):
            x1 = min(width, x0 + block)
            cell = frame[y0:y1, x0:x1].reshape(-1, 3).astype(np.float32)
            mean = np.clip(np.rint(cell.mean(axis=0)), 0, 255).astype(np.uint8)
            out[y0:y1, x0:x1] = mean
    return out


def _parse_fraction_rate(text):
    if text in (None, ""):
        return None
    raw = str(text).strip()
    try:
        if "/" in raw:
            num, den = raw.split("/", 1)
            numerator, denominator = float(num), float(den)
            if denominator == 0:
                return None
            value = numerator / denominator
        else:
            value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _pix_fmt_has_alpha(pix_fmt) -> bool:
    token = (pix_fmt or "").lower()
    return bool(token) and any(hint in token for hint in _ALPHA_PIX_FMT_HINTS)


def probe_video(path) -> dict:
    """Return geometry, fps, pixel format and alpha capability for a video file.

    Prefers FFprobe (when the locator finds one) and falls back to parsing
    FFmpeg's stream banner so a machine with only FFmpeg still works.
    """
    path = Path(path)
    if not path.is_file():
        raise OverlayError(f"video file not found: {path}. Check the path or pass an existing file.")
    ffprobe, _ = ffprobe_path()
    if ffprobe:
        command = [
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=width,height,pix_fmt,r_frame_rate,avg_frame_rate,nb_frames,duration:format=duration",
            "-of", "json", str(path),
        ]
        process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, errors="replace")
        if process.returncode == 0:
            try:
                data = json.loads(process.stdout or "{}")
            except ValueError:
                data = {}
            streams = data.get("streams") or []
            if streams:
                stream = streams[0]
                width = stream.get("width")
                height = stream.get("height")
                fps = (_parse_fraction_rate(stream.get("avg_frame_rate"))
                       or _parse_fraction_rate(stream.get("r_frame_rate")))
                if width and height and fps:
                    pix_fmt = str(stream.get("pix_fmt") or "").lower() or None
                    total = None
                    exact = False
                    nb_frames = stream.get("nb_frames")
                    if nb_frames not in (None, "", "N/A"):
                        try:
                            total = int(nb_frames)
                            exact = True
                        except (TypeError, ValueError):
                            total = None
                    duration = None
                    for candidate in (stream.get("duration"), (data.get("format") or {}).get("duration")):
                        if candidate in (None, "", "N/A"):
                            continue
                        try:
                            duration = float(candidate)
                            break
                        except (TypeError, ValueError):
                            continue
                    if total is None and duration is not None:
                        total = int(round(duration * fps))
                    return {
                        "path": str(path), "width": int(width), "height": int(height),
                        "fps": float(fps), "pix_fmt": pix_fmt,
                        "has_alpha": _pix_fmt_has_alpha(pix_fmt),
                        "total_frames": total, "total_frames_exact": exact,
                        "probe": "ffprobe",
                    }

    ffmpeg, _ = ffmpeg_path()
    process = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
    )
    text = process.stderr or ""
    video_line = ""
    for line in text.splitlines():
        if "Video:" in line:
            video_line = line
            break
    size_match = re.search(r"(\d{2,5})x(\d{2,5})", video_line) or re.search(r"(\d{2,5})x(\d{2,5})", text)
    fps_match = re.search(r"([\d.]+)\s*fps", video_line) or re.search(r"([\d.]+)\s*fps", text)
    if not size_match or not fps_match:
        raise OverlayError(
            f"could not read video geometry from {path}. FFprobe is unavailable and FFmpeg did not "
            "report a video stream; check that the file is a readable video (or set FFPROBE_BINARY)."
        )
    width = int(size_match.group(1))
    height = int(size_match.group(2))
    fps = float(fps_match.group(1))
    pix_fmt = None
    for token in re.findall(r"[a-z0-9_]+", video_line.lower()):
        if _pix_fmt_has_alpha(token):
            pix_fmt = token
            break
    if pix_fmt is None and video_line:
        match = re.search(r"Video:\s*[^,]+,\s*([a-z0-9_]+)", video_line.lower())
        if match:
            pix_fmt = match.group(1)
    total = None
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", text)
    if duration_match:
        seconds = (int(duration_match.group(1)) * 3600 + int(duration_match.group(2)) * 60
                   + float(duration_match.group(3)))
        total = int(round(seconds * fps)) if seconds > 0 else None
    return {
        "path": str(path), "width": width, "height": height, "fps": fps,
        "pix_fmt": pix_fmt, "has_alpha": _pix_fmt_has_alpha(pix_fmt),
        "total_frames": total, "total_frames_exact": False, "probe": "ffmpeg",
    }


def parse_preview_frames(value):
    """Normalise '0,24,48' (or a list) into unique non-negative frame numbers."""
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = [part.strip() for part in str(value).split(",") if part.strip() != ""]
    frames = []
    for item in items:
        if isinstance(item, bool):
            raise OverlayError(f"invalid preview frame {item!r}; expected non-negative integers like '0,24,48'")
        try:
            frame = int(item)
        except (TypeError, ValueError):
            raise OverlayError(f"invalid preview frame {item!r}; expected comma-separated non-negative integers like '0,24,48'")
        if frame < 0:
            raise OverlayError(f"invalid preview frame {frame}; frame numbers must be non-negative")
        if frame not in frames:
            frames.append(frame)
    return frames


def _number(value, label: str, *, layer_id: str, minimum=None, maximum=None, exclusive_minimum=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OverlayError(f"layer {layer_id!r}: {label} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise OverlayError(f"layer {layer_id!r}: {label} must be finite, got {value!r}")
    if exclusive_minimum is not None and number <= exclusive_minimum:
        raise OverlayError(f"layer {layer_id!r}: {label} must be greater than {exclusive_minimum}, got {value!r}")
    if minimum is not None and number < minimum:
        raise OverlayError(f"layer {layer_id!r}: {label} must be at least {minimum}, got {value!r}")
    if maximum is not None and number > maximum:
        raise OverlayError(f"layer {layer_id!r}: {label} must be at most {maximum}, got {value!r}")
    return number


def normalize_spec(data, base_dir=None) -> dict:
    """Validate a layers document and fill defaults without touching any media."""
    if not isinstance(data, dict):
        raise OverlayError("layers JSON must be an object containing a 'layers' list")
    base = Path(base_dir) if base_dir is not None else Path.cwd()
    start_frame = data.get("start_frame", 0)
    if isinstance(start_frame, bool) or not isinstance(start_frame, int) or start_frame < 0:
        raise OverlayError(f"start_frame must be a non-negative integer, got {start_frame!r}")
    end_frame = data.get("end_frame")
    if end_frame is not None:
        if isinstance(end_frame, bool) or not isinstance(end_frame, int):
            raise OverlayError(f"end_frame must be an integer or null, got {end_frame!r}")
        if end_frame < start_frame:
            raise OverlayError(f"end_frame ({end_frame}) must be >= start_frame ({start_frame})")
    fps = data.get("fps")
    if fps is not None:
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not math.isfinite(float(fps)) or float(fps) <= 0:
            raise OverlayError(f"fps must be a positive number or null, got {fps!r}")
        fps = float(fps)
    raw_layers = data.get("layers")
    if not isinstance(raw_layers, list):
        raise OverlayError("'layers' must be a list of layer objects")
    layers = []
    seen = set()
    for index, raw in enumerate(raw_layers):
        layer = _normalize_layer(raw, index, base)
        if layer["id"] in seen:
            raise OverlayError(f"duplicate layer id {layer['id']!r}; every layer needs a unique id")
        seen.add(layer["id"])
        layers.append(layer)
    return {"start_frame": start_frame, "end_frame": end_frame, "fps": fps, "layers": layers}


def _normalize_layer(raw, index: int, base: Path) -> dict:
    if not isinstance(raw, dict):
        raise OverlayError(f"layer #{index} must be an object")
    raw_id = raw.get("id")
    if raw_id is None or raw_id == "":
        layer_id = f"layer_{index}"
    elif isinstance(raw_id, str):
        layer_id = raw_id
    else:
        layer_id = str(raw_id)
    kind = raw.get("kind")
    if kind not in KINDS:
        raise OverlayError(
            f"layer {layer_id!r}: kind must be one of {', '.join(KINDS)}, got {kind!r}"
        )
    source = None
    if kind in ("image", "video"):
        raw_source = raw.get("source")
        if not isinstance(raw_source, str) or not raw_source.strip():
            raise OverlayError(
                f"layer {layer_id!r}: kind {kind!r} requires a 'source' file path"
            )
        candidate = Path(raw_source)
        if not candidate.is_absolute():
            candidate = base / candidate
        if not candidate.is_file():
            raise OverlayError(
                f"layer {layer_id!r}: source file not found: {candidate}. "
                "Paths are resolved relative to the layers JSON file."
            )
        source = str(candidate.resolve())

    start = raw.get("start", 0.0)
    start = 0.0 if start is None else _number(start, "start", layer_id=layer_id, minimum=0.0)
    end = raw.get("end")
    if end is not None:
        end = _number(end, "end", layer_id=layer_id)
        if end <= start:
            raise OverlayError(
                f"layer {layer_id!r}: end ({end}) must be greater than start ({start})"
            )

    anchor = str(raw.get("anchor", "center")).lower()
    if anchor not in ANCHORS:
        raise OverlayError(f"layer {layer_id!r}: anchor must be one of {', '.join(ANCHORS)}, got {anchor!r}")
    blend = str(raw.get("blend", "normal")).lower()
    if blend not in BLENDS:
        raise OverlayError(f"layer {layer_id!r}: blend must be one of {', '.join(BLENDS)}, got {blend!r}")
    scale = _number(raw.get("scale", 1.0), "scale", layer_id=layer_id, exclusive_minimum=0.0)
    rotation = _number(raw.get("rotation", 0.0), "rotation", layer_id=layer_id)
    opacity = _number(raw.get("opacity", 1.0), "opacity", layer_id=layer_id, minimum=0.0, maximum=1.0)
    fade_in = _number(raw.get("fade_in", 0.0), "fade_in", layer_id=layer_id, minimum=0.0)
    fade_out = _number(raw.get("fade_out", 0.0), "fade_out", layer_id=layer_id, minimum=0.0)
    feather = _number(raw.get("feather", 0.0), "feather", layer_id=layer_id, minimum=0.0)
    radius = _number(raw.get("radius", DEFAULT_RADIUS), "radius", layer_id=layer_id, exclusive_minimum=0.0)
    softness = _number(raw.get("softness", DEFAULT_SOFTNESS), "softness", layer_id=layer_id, minimum=0.0, maximum=1.0)
    width = _number(raw.get("width", DEFAULT_WIDTH), "width", layer_id=layer_id, exclusive_minimum=0.0)
    height = _number(raw.get("height", DEFAULT_HEIGHT), "height", layer_id=layer_id, exclusive_minimum=0.0)
    strength = _number(raw.get("strength", DEFAULT_STRENGTH), "strength", layer_id=layer_id, minimum=0.0)
    block_raw = raw.get("block", DEFAULT_BLOCK)
    if isinstance(block_raw, bool) or not isinstance(block_raw, (int, float)) or not math.isfinite(float(block_raw)) or float(block_raw) < 1:
        raise OverlayError(f"layer {layer_id!r}: block must be an integer >= 1, got {block_raw!r}")
    block = int(round(float(block_raw)))
    try:
        color = parse_color(raw.get("color", DEFAULT_COLOR))
    except OverlayError as exc:
        raise OverlayError(f"layer {layer_id!r}: {exc}")

    position_raw = raw.get("position")
    if position_raw is None:
        position_raw = {}
    if not isinstance(position_raw, dict):
        raise OverlayError(f"layer {layer_id!r}: position must be an object")
    modes = [key for key in ("track", "keyframes") if key in position_raw]
    if len(modes) > 1:
        raise OverlayError(f"layer {layer_id!r}: position may use only one of 'keyframes' or 'track'")
    if "track" in position_raw:
        track_raw = position_raw["track"]
        if not isinstance(track_raw, dict):
            raise OverlayError(f"layer {layer_id!r}: position.track must be an object")
        anchors_raw = track_raw.get("anchors")
        if not isinstance(anchors_raw, list) or not anchors_raw:
            raise OverlayError(f"layer {layer_id!r}: position.track.anchors must be a non-empty list")
        anchors = []
        for item in anchors_raw:
            if not isinstance(item, dict):
                raise OverlayError(f"layer {layer_id!r}: every tracking anchor must be an object with frame, x, y")
            frame_value = item.get("frame")
            if isinstance(frame_value, bool) or not isinstance(frame_value, (int, float)) or not math.isfinite(float(frame_value)):
                raise OverlayError(f"layer {layer_id!r}: anchor frame must be an integer, got {frame_value!r}")
            frame_int = int(round(float(frame_value)))
            if frame_int < 0:
                raise OverlayError(f"layer {layer_id!r}: anchor frame must be >= 0, got {frame_value!r}")
            ax = _number(item.get("x"), "anchor x", layer_id=layer_id)
            ay = _number(item.get("y"), "anchor y", layer_id=layer_id)
            anchors.append({"frame": frame_int, "x": ax, "y": ay})
        anchors.sort(key=lambda entry: entry["frame"])
        if len({entry["frame"] for entry in anchors}) != len(anchors):
            raise OverlayError(f"layer {layer_id!r}: tracking anchors must use distinct frame numbers")
        offset_raw = track_raw.get("offset") or {}
        if not isinstance(offset_raw, dict):
            raise OverlayError(f"layer {layer_id!r}: position.track.offset must be an object with x, y")
        offset = {
            "x": _number(offset_raw.get("x", 0.0), "offset x", layer_id=layer_id),
            "y": _number(offset_raw.get("y", 0.0), "offset y", layer_id=layer_id),
        }
        backend = str(track_raw.get("backend", "auto")).lower()
        if backend not in overlay_track.BACKENDS:
            raise OverlayError(
                f"layer {layer_id!r}: tracking backend must be one of {', '.join(overlay_track.BACKENDS)}, got {backend!r}"
            )
        track_on_missing = track_raw.get("on_missing")
        if track_on_missing is not None:
            track_on_missing = str(track_on_missing).lower()
            if track_on_missing not in overlay_track.ON_MISSING:
                raise OverlayError(
                    f"layer {layer_id!r}: track.on_missing must be one of {', '.join(overlay_track.ON_MISSING)}, got {track_on_missing!r}"
                )
        patch_px = int(_number(track_raw.get("patch_px", 48), "patch_px", layer_id=layer_id, exclusive_minimum=0.0))
        search_px = int(_number(track_raw.get("search_px", 48), "search_px", layer_id=layer_id, minimum=0.0))
        min_confidence = _number(track_raw.get("min_confidence", 0.5), "min_confidence", layer_id=layer_id)
        snap = track_raw.get("snap_to_anchors", True)
        if not isinstance(snap, bool):
            raise OverlayError(f"layer {layer_id!r}: snap_to_anchors must be true or false")
        update_template = track_raw.get("update_template", False)
        if not isinstance(update_template, bool):
            raise OverlayError(f"layer {layer_id!r}: update_template must be true or false")
        smooth = str(track_raw.get("smooth", "median")).lower()
        if smooth not in ("median", "none"):
            raise OverlayError(f"layer {layer_id!r}: track.smooth must be 'median' or 'none', got {smooth!r}")
        position = {
            "mode": "track",
            "track": {
                "anchors": anchors, "offset": offset, "backend": backend,
                "patch_px": patch_px, "search_px": search_px,
                "min_confidence": min_confidence, "snap_to_anchors": snap,
                "update_template": update_template, "smooth": smooth,
                "on_missing": track_on_missing,
            },
        }
    elif "keyframes" in position_raw:
        keyframes_raw = position_raw["keyframes"]
        if not isinstance(keyframes_raw, list) or not keyframes_raw:
            raise OverlayError(f"layer {layer_id!r}: position.keyframes must be a non-empty list")
        keyframes = []
        for item in keyframes_raw:
            if not isinstance(item, dict):
                raise OverlayError(f"layer {layer_id!r}: every keyframe must be an object")
            has_t = item.get("t") is not None
            has_frame = item.get("frame") is not None
            if not has_t and not has_frame:
                raise OverlayError(f"layer {layer_id!r}: every keyframe needs 't' (seconds) or 'frame'")
            if has_t and has_frame:
                raise OverlayError(f"layer {layer_id!r}: a keyframe may use 't' or 'frame', not both")
            entry = {
                "t": _number(item.get("t"), "keyframe t", layer_id=layer_id) if has_t else None,
                "frame": _number(item.get("frame"), "keyframe frame", layer_id=layer_id) if has_frame else None,
            }
            if entry["t"] is not None and entry["t"] < 0:
                raise OverlayError(f"layer {layer_id!r}: keyframe t must be >= 0")
            if entry["frame"] is not None and entry["frame"] < 0:
                raise OverlayError(f"layer {layer_id!r}: keyframe frame must be >= 0")
            for name, minimum, maximum, exclusive in (
                ("x", None, None, None), ("y", None, None, None),
                ("scale", None, None, 0.0), ("rotation", None, None, None),
                ("opacity", 0.0, 1.0, None),
            ):
                value = item.get(name)
                entry[name] = (None if value is None else
                               _number(value, f"keyframe {name}", layer_id=layer_id,
                                       minimum=minimum, maximum=maximum, exclusive_minimum=exclusive))
            keyframes.append(entry)
        position = {"mode": "keyframes", "keyframes": keyframes}
    else:
        x = position_raw.get("x")
        y = position_raw.get("y")
        position = {
            "mode": "static",
            "x": None if x is None else _number(x, "position x", layer_id=layer_id),
            "y": None if y is None else _number(y, "position y", layer_id=layer_id),
        }

    return {
        "id": layer_id, "kind": kind, "source": source,
        "start": float(start), "end": None if end is None else float(end),
        "position": position, "anchor": anchor, "scale": scale, "rotation": rotation,
        "opacity": opacity, "fade_in": fade_in, "fade_out": fade_out, "feather": feather,
        "blend": blend, "radius": radius, "softness": softness, "color": color,
        "width": width, "height": height, "strength": strength, "block": block,
    }


def _load_spec(layers, base_dir=None) -> dict:
    if isinstance(layers, (str, Path)):
        path = Path(layers)
        if not path.is_file():
            raise OverlayError(f"layers file not found: {path}. Pass an existing JSON file to --layers.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise OverlayError(f"layers file {path} is not valid JSON: {exc}")
        return normalize_spec(data, path.parent)
    if isinstance(layers, dict):
        return normalize_spec(layers, base_dir if base_dir is not None else Path.cwd())
    raise OverlayError("layers must be a JSON file path or a layers document dict")


def _load_rgba_image(path: str, layer_id: str) -> Image.Image:
    try:
        with Image.open(path) as image:
            image.load()
            mode = image.mode
            has_alpha = (mode in ("RGBA", "LA", "PA")
                         or "transparency" in image.info
                         or (mode == "P" and "transparency" in image.info))
            if not has_alpha:
                raise OverlayError(
                    f"layer {layer_id!r}: image {path} has no alpha channel (mode {mode!r}). "
                    "Export it as PNG or WebP with transparency, or use kind 'rect' / 'radial' / 'solid' "
                    "for generated shapes."
                )
            return image.convert("RGBA")
    except OverlayError:
        raise
    except Exception as exc:
        raise OverlayError(f"layer {layer_id!r}: could not open image {path}: {exc}")


class _VideoReader:
    """Sequential/random access reader for an RGBA overlay video."""

    def __init__(self, path: str, width: int, height: int):
        self.path = Path(path)
        self.width = int(width)
        self.height = int(height)
        self._size = self.width * self.height * 4
        self._proc = None
        self._index = -1
        self._eof = False

    def _open(self):
        self.close()
        ffmpeg, _ = ffmpeg_path()
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", str(self.path), "-f", "rawvideo", "-pix_fmt", "rgba", "-",
        ]
        self._proc = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._index = -1
        self._eof = False

    def _read(self):
        if self._proc is None or self._eof:
            return None
        data = self._proc.stdout.read(self._size)
        if data is None or len(data) < self._size:
            self._eof = True
            return None
        self._index += 1
        return data

    def frame(self, index: int):
        if index < 0:
            return None
        if self._proc is None or index < self._index:
            self._open()
        while self._index + 1 < index:
            if self._read() is None:
                return None
        data = self._read()
        if data is None:
            return None
        return np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width, 4)

    def close(self):
        if self._proc is None:
            return
        process = self._proc
        self._proc = None
        try:
            process.stdout.close()
        except Exception:
            pass
        try:
            process.terminate()
        except Exception:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        try:
            if process.stderr:
                process.stderr.close()
        except Exception:
            pass


class _LayerRuntime:
    def __init__(self, engine, spec: dict):
        self.engine = engine
        self.spec = spec
        self.id = spec["id"]
        self.kind = spec["kind"]
        self.start_sec = spec["start"]
        self.end_sec = spec["end"]
        self.start_frame = int(math.ceil(self.start_sec * engine.fps - 1e-9))
        self.end_frame = (None if self.end_sec is None
                          else int(math.ceil(self.end_sec * engine.fps - 1e-9)))
        self.image = None
        self.media = None
        self.video_reader = None
        self.video_fps = None
        self.keyframes = None
        self.track = None
        self.track_path = None
        self.track_summary = None
        self._cache = {}
        self.applied_count = 0
        self.applied_first = None
        self.applied_last = None
        self._prepare()

    def _prepare(self):
        kind = self.kind
        if kind == "image":
            self.image = _load_rgba_image(self.spec["source"], self.id)
            self.media = {"width": self.image.width, "height": self.image.height}
        elif kind == "video":
            info = probe_video(self.spec["source"])
            if not info["has_alpha"]:
                raise OverlayError(
                    f"layer {self.id!r}: video {self.spec['source']} has no alpha channel "
                    f"(pix_fmt={info['pix_fmt']!r}). Export the overlay clip with an alpha-capable codec "
                    "and pixel format (for example QuickTime Animation or PNG in MOV with argb/rgba), "
                    "or use an image layer with transparency."
                )
            self.video_fps = float(info["fps"])
            self.video_reader = _VideoReader(self.spec["source"], info["width"], info["height"])
            self.media = {
                "width": info["width"], "height": info["height"], "fps": info["fps"],
                "total_frames": info.get("total_frames"), "pix_fmt": info.get("pix_fmt"),
            }
        mode = self.spec["position"]["mode"]
        if mode == "keyframes":
            self._prepare_keyframes()
        elif mode == "track":
            self._prepare_track()

    def _prepare_keyframes(self):
        fps = self.engine.fps
        entries = []
        for raw in self.spec["position"]["keyframes"]:
            if raw["t"] is not None:
                key_frame = float(raw["t"]) * fps
            else:
                key_frame = float(raw["frame"])
            entries.append({
                "key_frame": key_frame,
                "x": raw["x"], "y": raw["y"], "scale": raw["scale"],
                "rotation": raw["rotation"], "opacity": raw["opacity"],
            })
        entries.sort(key=lambda item: item["key_frame"])
        self.keyframes = entries

    def _prepare_track(self):
        config = self.spec["position"]["track"]
        engine = self.engine
        anchors = config["anchors"]
        total = engine.total_frames
        for anchor in anchors:
            if total is not None and engine.source_info.get("total_frames_exact") and anchor["frame"] >= total:
                raise OverlayError(
                    f"layer {self.id!r}: anchor frame {anchor['frame']} is beyond the source "
                    f"({total} frames, last index {total - 1})"
                )
            if not (0.0 <= anchor["x"] <= engine.width and 0.0 <= anchor["y"] <= engine.height):
                raise OverlayError(
                    f"layer {self.id!r}: anchor ({anchor['x']}, {anchor['y']}) is outside the "
                    f"{engine.width}x{engine.height} frame; anchors must lie inside the source image bounds"
                )
        end_frame_hint = None
        if len(anchors) == 1:
            candidates = []
            if engine.end_frame is not None:
                candidates.append(int(engine.end_frame))
            if total is not None:
                candidates.append(int(total) - 1)
            if self.end_frame is not None:
                candidates.append(int(self.end_frame) - 1)
            if candidates:
                end_frame_hint = max(candidates)
            if end_frame_hint is not None and end_frame_hint < anchors[0]["frame"]:
                end_frame_hint = anchors[0]["frame"]
        effective_on_missing = config["on_missing"] or engine.on_missing
        report = overlay_track.track(
            str(engine.source), [dict(entry) for entry in anchors],
            end_frame=end_frame_hint, patch_px=config["patch_px"], search_px=config["search_px"],
            backend=config["backend"], min_confidence=config["min_confidence"],
            smooth=config["smooth"], update_template=config["update_template"],
            snap_to_anchors=config["snap_to_anchors"], on_missing=effective_on_missing,
        )
        offset = config["offset"]
        positions = report["positions"]
        frames = [int(point["frame"]) for point in positions]
        xs = [float(point["x"]) for point in positions]
        ys = [float(point["y"]) for point in positions]
        self.track = {
            "frames": frames, "xs": xs, "ys": ys,
            "offset": (float(offset["x"]), float(offset["y"])),
            "anchors": anchors,
            "report": report,
        }
        self.track_path = [
            {
                "frame": int(point["frame"]),
                "x": float(point["x"]) + float(offset["x"]),
                "y": float(point["y"]) + float(offset["y"]),
                "confidence": float(point.get("confidence", 0.0)),
                "interpolated": bool(point.get("interpolated", False)),
            }
            for point in positions
        ]
        clamped = None
        if frames:
            render_start = max(self.start_frame, engine.start_frame)
            render_last = engine.known_last_frame(exact_only=True)
            end_excl = self.end_frame
            if render_last is not None:
                end_excl = (render_last + 1) if end_excl is None else min(end_excl, render_last + 1)
            if end_excl is not None and end_excl > render_start:
                total_span = end_excl - render_start
                covered_lo = max(render_start, frames[0])
                covered_hi = min(end_excl - 1, frames[-1])
                covered = max(0, covered_hi - covered_lo + 1)
                clamped = total_span - covered
        self.track_summary = {
            "requested_backend": config["backend"],
            "on_missing": effective_on_missing,
            "backend": report["backend"],
            "backend_note": report["backend_note"],
            "endpoint_errors_px": report["endpoint_errors_px"],
            "raw_error_px": [entry["raw_error_px"] for entry in report["endpoint_errors_px"]],
            "low_confidence_frames": report["low_confidence_frames"],
            "mean_confidence": report["mean_confidence"],
            "snap_to_anchors": report["snap_to_anchors"],
            "min_confidence": report["min_confidence"],
            "patch_px": report["patch_px"],
            "search_px": report["search_px"],
            "smooth": config["smooth"],
            "update_template": config["update_template"],
            "tracked_frame_range": report["frame_range"],
            "anchors": [dict(entry) for entry in anchors],
            "offset": {"x": float(offset["x"]), "y": float(offset["y"])},
            "clamped_frames": clamped,
        }

    def active(self, frame: int) -> bool:
        if frame < self.start_frame:
            return False
        if self.end_frame is not None and frame >= self.end_frame:
            return False
        return True

    def reset_stats(self):
        self.applied_count = 0
        self.applied_first = None
        self.applied_last = None

    def close(self):
        if self.video_reader is not None:
            self.video_reader.close()

    def _mark_applied(self, frame: int):
        self.applied_count += 1
        if self.applied_first is None or frame < self.applied_first:
            self.applied_first = frame
        if self.applied_last is None or frame > self.applied_last:
            self.applied_last = frame

    def _fade_factor(self, frame: int) -> float:
        spec = self.spec
        t = frame / self.engine.fps
        factor = 1.0
        if spec["fade_in"] > 0:
            factor *= min(1.0, max(0.0, (t - self.start_sec) / spec["fade_in"]))
        if spec["fade_out"] > 0 and self.end_sec is not None:
            factor *= min(1.0, max(0.0, (self.end_sec - t) / spec["fade_out"]))
        return factor

    def _eval_keyframes(self, frame: int, default_x: float, default_y: float):
        entries = self.keyframes
        spec = self.spec
        defaults = {
            "x": default_x, "y": default_y, "scale": spec["scale"],
            "rotation": spec["rotation"], "opacity": spec["opacity"],
        }

        def filled(entry):
            return {name: (defaults[name] if entry[name] is None else float(entry[name]))
                    for name in defaults}

        if frame <= entries[0]["key_frame"]:
            values = filled(entries[0])
        elif frame >= entries[-1]["key_frame"]:
            values = filled(entries[-1])
        else:
            index = bisect.bisect_left([item["key_frame"] for item in entries], frame)
            left = entries[index - 1]
            right = entries[index]
            span = right["key_frame"] - left["key_frame"]
            ratio = (frame - left["key_frame"]) / span if span > 0 else 0.0
            left_values = filled(left)
            right_values = filled(right)
            values = {
                name: left_values[name] + (right_values[name] - left_values[name]) * ratio
                for name in defaults
            }
        return values["x"], values["y"], values["scale"], values["rotation"], values["opacity"]

    def _eval_track(self, frame: int):
        track = self.track
        frames = track["frames"]
        xs = track["xs"]
        ys = track["ys"]
        if not frames:
            raise OverlayError(f"layer {self.id!r}: tracking produced no positions")
        index = bisect.bisect_left(frames, frame)
        if index < len(frames) and frames[index] == frame:
            x, y = xs[index], ys[index]
        elif index <= 0:
            x, y = xs[0], ys[0]
        elif index >= len(frames):
            x, y = xs[-1], ys[-1]
        else:
            f0, f1 = frames[index - 1], frames[index]
            ratio = (frame - f0) / (f1 - f0) if f1 != f0 else 0.0
            x = xs[index - 1] + (xs[index] - xs[index - 1]) * ratio
            y = ys[index - 1] + (ys[index] - ys[index - 1]) * ratio
        offset_x, offset_y = track["offset"]
        return x + offset_x, y + offset_y

    def transform(self, frame: int) -> dict:
        spec = self.spec
        center_x = self.engine.width / 2.0
        center_y = self.engine.height / 2.0
        mode = spec["position"]["mode"]
        x, y = center_x, center_y
        scale = spec["scale"]
        rotation = spec["rotation"]
        base_opacity = spec["opacity"]
        if mode == "static":
            if spec["position"]["x"] is not None:
                x = spec["position"]["x"]
            if spec["position"]["y"] is not None:
                y = spec["position"]["y"]
        elif mode == "keyframes":
            x, y, scale, rotation, base_opacity = self._eval_keyframes(frame, center_x, center_y)
        else:
            x, y = self._eval_track(frame)
        fade = self._fade_factor(frame)
        return {
            "active": self.active(frame),
            "x": float(x), "y": float(y), "scale": float(scale),
            "rotation": float(rotation), "base_opacity": float(base_opacity),
            "fade": float(fade), "opacity": float(base_opacity * fade),
        }

    def _prepare_rgba(self, rgba, scale: float, rotation: float, feather: float):
        image = rgba if isinstance(rgba, Image.Image) else Image.fromarray(rgba)
        if abs(scale - 1.0) > 1e-9:
            new_w = max(1, _round_half_up(image.width * scale))
            new_h = max(1, _round_half_up(image.height * scale))
            image = image.resize((new_w, new_h), _BICUBIC)
        if abs(rotation % 360.0) > 1e-9:
            image = image.rotate(-rotation, resample=_BICUBIC, expand=True)
        array = np.asarray(image, dtype=np.float32)
        rgb = array[..., :3]
        alpha = array[..., 3] / 255.0
        if feather > 0:
            alpha = _blur_mask(alpha, feather)
        return rgb, alpha

    def _place_rgba(self, current, rgb, alpha, x, y, anchor, opacity, blend):
        height, width = alpha.shape
        if height == 0 or width == 0:
            return
        if anchor == "center":
            left = x - width / 2.0
            top = y - height / 2.0
        else:
            left = x
            top = y
        ix = _round_half_up(left)
        iy = _round_half_up(top)
        frame_h, frame_w = current.shape[:2]
        x0 = max(0, ix)
        y0 = max(0, iy)
        x1 = min(frame_w, ix + width)
        y1 = min(frame_h, iy + height)
        if x1 <= x0 or y1 <= y0:
            return
        sx0 = x0 - ix
        sy0 = y0 - iy
        sx1 = sx0 + (x1 - x0)
        sy1 = sy0 + (y1 - y0)
        mask = alpha[sy0:sy1, sx0:sx1] * opacity
        color = rgb[sy0:sy1, sx0:sx1]
        current[y0:y1, x0:x1] = apply_blend(current[y0:y1, x0:x1], color, mask, blend)

    def _place_mask(self, current, alpha, color, left, top, opacity, blend):
        height, width = alpha.shape
        ix = _round_half_up(left)
        iy = _round_half_up(top)
        frame_h, frame_w = current.shape[:2]
        x0 = max(0, ix)
        y0 = max(0, iy)
        x1 = min(frame_w, ix + width)
        y1 = min(frame_h, iy + height)
        if x1 <= x0 or y1 <= y0:
            return
        sx0 = x0 - ix
        sy0 = y0 - iy
        sx1 = sx0 + (x1 - x0)
        sy1 = sy0 + (y1 - y0)
        mask = alpha[sy0:sy1, sx0:sx1] * opacity
        current[y0:y1, x0:x1] = apply_blend(current[y0:y1, x0:x1], color, mask, blend)

    def _rect_alpha(self, width_px: float, height_px: float, rotation: float, feather: float):
        """Return (alpha, pad, (shape_w, shape_h)) for a possibly rotated rectangle."""
        iw = max(1, _round_half_up(width_px))
        ih = max(1, _round_half_up(height_px))
        if abs(rotation % 360.0) <= 1e-9 and feather <= 0:
            return np.ones((ih, iw), dtype=np.float32), 0, (iw, ih)
        mask = Image.new("L", (iw, ih), 0)
        ImageDraw.Draw(mask).rectangle([0, 0, iw - 1, ih - 1], fill=255)
        if abs(rotation % 360.0) > 1e-9:
            mask = mask.rotate(-rotation, resample=_BICUBIC, expand=True)
        shape_w, shape_h = mask.size
        pad = 0
        if feather > 0:
            pad = int(math.ceil(float(feather) * 3.0))
            if pad > 0:
                padded = Image.new("L", (shape_w + 2 * pad, shape_h + 2 * pad), 0)
                padded.paste(mask, (pad, pad))
                mask = padded.filter(ImageFilter.GaussianBlur(radius=float(feather)))
        alpha = np.asarray(mask, dtype=np.float32) / 255.0
        return alpha, pad, (shape_w, shape_h)

    def _rect_placement(self, params, shape_w: float, shape_h: float, pad: int):
        spec = self.spec
        x, y = params["x"], params["y"]
        if spec["anchor"] == "center":
            shape_left = x - shape_w / 2.0
            shape_top = y - shape_h / 2.0
        else:
            shape_left = x
            shape_top = y
        return shape_left - pad, shape_top - pad

    def _apply_raster(self, params, current, rgba, cacheable: bool):
        spec = self.spec
        key = None
        if cacheable:
            key = (round(params["scale"], 6), round(params["rotation"], 6), round(spec["feather"], 6))
            cached = self._cache.get(key)
            if cached is None:
                cached = self._prepare_rgba(rgba, params["scale"], params["rotation"], spec["feather"])
                if len(self._cache) >= 12:
                    self._cache.clear()
                self._cache[key] = cached
            rgb, alpha = cached
        else:
            rgb, alpha = self._prepare_rgba(rgba, params["scale"], params["rotation"], spec["feather"])
        self._place_rgba(current, rgb, alpha, params["x"], params["y"],
                         spec["anchor"], params["opacity"], spec["blend"])

    def _apply_rect_like(self, params, current):
        spec = self.spec
        width_px = spec["width"] * params["scale"]
        height_px = spec["height"] * params["scale"]
        alpha, pad, (shape_w, shape_h) = self._rect_alpha(
            width_px, height_px, params["rotation"], spec["feather"]
        )
        left, top = self._rect_placement(params, shape_w, shape_h, pad)
        self._place_mask(current, alpha, spec["color"], left, top,
                         params["opacity"], spec["blend"])

    def _apply_radial(self, params, current):
        spec = self.spec
        radius = spec["radius"] * params["scale"]
        if radius <= 0:
            return
        feather = spec["feather"]
        pad = int(math.ceil(feather * 3.0)) if feather > 0 else 0
        extent = radius + pad
        frame_h, frame_w = current.shape[:2]
        x, y = params["x"], params["y"]
        x0 = max(0, int(math.floor(x - extent)))
        x1 = min(frame_w, int(math.floor(x + extent)) + 1)
        y0 = max(0, int(math.floor(y - extent)))
        y1 = min(frame_h, int(math.floor(y + extent)) + 1)
        if x1 <= x0 or y1 <= y0:
            return
        xs = np.arange(x0, x1, dtype=np.float32) + 0.5
        ys = np.arange(y0, y1, dtype=np.float32) + 0.5
        dx = xs[None, :] - x
        dy = ys[:, None] - y
        distance = np.sqrt(dx * dx + dy * dy)
        softness = spec["softness"]
        if softness <= 0:
            alpha = (distance <= radius).astype(np.float32)
        else:
            inner = radius * (1.0 - softness)
            span = max(radius - inner, 1e-6)
            ramp = np.clip((radius - distance) / span, 0.0, 1.0)
            alpha = ramp * ramp * (3.0 - 2.0 * ramp)
        if feather > 0:
            alpha = _blur_mask(alpha, feather)
        mask = alpha * params["opacity"]
        current[y0:y1, x0:x1] = apply_blend(
            current[y0:y1, x0:x1], spec["color"], mask, spec["blend"]
        )

    def _apply_mask_kind(self, params, current):
        spec = self.spec
        if self.kind == "blur":
            if spec["strength"] <= 0:
                return
        elif spec["block"] <= 1:
            return
        width_px = spec["width"] * params["scale"]
        height_px = spec["height"] * params["scale"]
        alpha, pad, (shape_w, shape_h) = self._rect_alpha(
            width_px, height_px, params["rotation"], spec["feather"]
        )
        left, top = self._rect_placement(params, shape_w, shape_h, pad)
        height, width = alpha.shape
        ix = _round_half_up(left)
        iy = _round_half_up(top)
        frame_h, frame_w = current.shape[:2]
        x0 = max(0, ix)
        y0 = max(0, iy)
        x1 = min(frame_w, ix + width)
        y1 = min(frame_h, iy + height)
        if x1 <= x0 or y1 <= y0:
            return
        sx0 = x0 - ix
        sy0 = y0 - iy
        sx1 = sx0 + (x1 - x0)
        sy1 = sy0 + (y1 - y0)
        mask = alpha[sy0:sy1, sx0:sx1] * params["opacity"]
        if not np.any(mask > 0):
            return
        frame_u8 = np.clip(np.rint(current), 0, 255).astype(np.uint8)
        if self.kind == "blur":
            processed = blur_frame_rgb(frame_u8, spec["strength"])
        else:
            processed = mosaic_frame_rgb(frame_u8, spec["block"])
        base_roi = current[y0:y1, x0:x1]
        processed_roi = processed[y0:y1, x0:x1].astype(np.float32)
        mask3 = mask[..., None]
        current[y0:y1, x0:x1] = np.clip(
            base_roi * (1.0 - mask3) + processed_roi * mask3, 0.0, 255.0
        )

    def _video_frame(self, frame: int):
        delta = frame - self.start_frame
        if delta < 0:
            return None
        overlay_index = _round_half_up(delta * self.video_fps / self.engine.fps)
        return self.video_reader.frame(overlay_index)

    def apply(self, frame: int, current):
        params = self.transform(frame)
        opacity = params["opacity"]
        kind = self.kind
        if kind == "video":
            rgba = self._video_frame(frame)
            if rgba is None:
                return
            self._mark_applied(frame)
            if opacity <= 0:
                return
            self._apply_raster(params, current, rgba, cacheable=False)
            return
        self._mark_applied(frame)
        if opacity <= 0:
            return
        if kind == "image":
            self._apply_raster(params, current, self.image, cacheable=True)
        elif kind in ("rect", "solid"):
            self._apply_rect_like(params, current)
        elif kind == "radial":
            self._apply_radial(params, current)
        elif kind in ("blur", "mosaic"):
            self._apply_mask_kind(params, current)

    def _report_position(self) -> dict:
        spec = self.spec
        position = spec["position"]
        mode = position["mode"]
        if mode == "static":
            x = position["x"] if position["x"] is not None else self.engine.width / 2.0
            y = position["y"] if position["y"] is not None else self.engine.height / 2.0
            return {"x": float(x), "y": float(y)}
        if mode == "keyframes":
            return {
                "keyframes": [
                    {
                        "frame": float(entry["key_frame"]),
                        "t": round(entry["key_frame"] / self.engine.fps, 6),
                        "x": entry["x"], "y": entry["y"], "scale": entry["scale"],
                        "rotation": entry["rotation"], "opacity": entry["opacity"],
                    }
                    for entry in self.keyframes
                ]
            }
        config = position["track"]
        return {
            "track": {
                "anchors": [dict(entry) for entry in config["anchors"]],
                "offset": dict(config["offset"]),
                "backend": config["backend"],
                "patch_px": config["patch_px"], "search_px": config["search_px"],
                "min_confidence": config["min_confidence"],
                "snap_to_anchors": config["snap_to_anchors"],
                "on_missing": config["on_missing"],
            }
        }

    def report(self) -> dict:
        spec = self.spec
        fps = self.engine.fps
        params = {
            "anchor": spec["anchor"], "scale": round(spec["scale"], 6),
            "rotation": round(spec["rotation"], 6), "opacity": round(spec["opacity"], 6),
            "fade_in": round(spec["fade_in"], 6), "fade_out": round(spec["fade_out"], 6),
            "feather": round(spec["feather"], 6), "blend": spec["blend"],
            "radius": round(spec["radius"], 6), "softness": round(spec["softness"], 6),
            "color": _format_color(spec["color"]),
            "width": round(spec["width"], 6), "height": round(spec["height"], 6),
            "strength": round(spec["strength"], 6), "block": int(spec["block"]),
        }
        active_frames = None
        active_seconds = None
        if self.applied_count and self.applied_first is not None and self.applied_last is not None:
            active_frames = [int(self.applied_first), int(self.applied_last)]
            active_seconds = [
                round(self.applied_first / fps, 6),
                round((self.applied_last + 1) / fps, 6),
            ]
        entry = {
            "id": self.id,
            "kind": self.kind,
            "source": spec["source"],
            "requested_start": round(self.start_sec, 6),
            "requested_end": None if self.end_sec is None else round(self.end_sec, 6),
            "active_frames": active_frames,
            "active_seconds": active_seconds,
            "applied_frame_count": int(self.applied_count),
            "position_mode": spec["position"]["mode"],
            "position": self._report_position(),
            "params": params,
            "track": self.track_summary,
        }
        if self.media is not None:
            entry["media"] = self.media
        return entry


def _draw_label(draw, xy, text, fill, font):
    try:
        draw.text(xy, text, fill=fill, font=font, stroke_width=1, stroke_fill=(0, 0, 0, 255))
    except TypeError:
        draw.text(xy, text, fill=fill, font=font)


def _anchor_check_font():
    try:
        return ImageFont.load_default(size=11)
    except Exception:
        try:
            return ImageFont.load_default()
        except Exception:
            return None


def _draw_anchor_check(engine: OverlayEngine, frame_index: int, source_rgb: np.ndarray, output_path: Path):
    """Draw grid, anchor crosses and tracked paths over the source frame."""
    image = Image.fromarray(np.asarray(source_rgb, dtype=np.uint8)).convert("RGB")
    draw = ImageDraw.Draw(image, "RGBA")
    width, height = image.size
    font = _anchor_check_font()
    for x in range(0, width, 10):
        major = (x % 50 == 0)
        draw.line([(x, 0), (x, height - 1)],
                  fill=(0, 255, 255, 170) if major else (255, 255, 255, 55),
                  width=2 if major else 1)
        if major:
            _draw_label(draw, (x + 2, 2), str(x), (255, 255, 255, 235), font)
    for y in range(0, height, 10):
        major = (y % 50 == 0)
        draw.line([(0, y), (width - 1, y)],
                  fill=(0, 255, 255, 170) if major else (255, 255, 255, 55),
                  width=2 if major else 1)
        if major:
            _draw_label(draw, (2, y + 2), str(y), (255, 255, 255, 235), font)
    palette = [
        (255, 64, 64, 255), (64, 255, 128, 255), (255, 220, 0, 255),
        (80, 180, 255, 255), (255, 120, 255, 255), (255, 160, 60, 255),
    ]
    for index, layer in enumerate(engine.layers):
        if layer.track is None or layer.track_path is None:
            continue
        color = palette[index % len(palette)]
        path = layer.track_path
        if len(path) >= 2:
            points = [(float(point["x"]), float(point["y"])) for point in path]
            draw.line(points, fill=color, width=2)
        for anchor in layer.track["anchors"]:
            ax = float(anchor["x"]) + layer.track["offset"][0]
            ay = float(anchor["y"]) + layer.track["offset"][1]
            draw.line([(ax - 12, ay), (ax + 12, ay)], fill=color, width=2)
            draw.line([(ax, ay - 12), (ax, ay + 12)], fill=color, width=2)
            draw.ellipse([ax - 5, ay - 5, ax + 5, ay + 5], outline=color, width=2)
            _draw_label(draw, (ax + 9, ay + 6), f"{layer.id} f{anchor['frame']}", color, font)
        frames = layer.track["frames"]
        if frames and frames[0] <= frame_index <= frames[-1]:
            tx, ty = layer._eval_track(frame_index)
            try:
                draw.ellipse([tx - 4, ty - 4, tx + 4, ty + 4], fill=color)
            except Exception:
                pass
    image.save(str(output_path), format="PNG")


class OverlayEngine:
    """Composites parameterized layers onto frames; see module docstring."""

    def __init__(self, source, layers, *, base_dir=None, on_missing: str = "ask"):
        if on_missing not in overlay_track.ON_MISSING:
            raise OverlayError(
                f"on_missing must be one of {', '.join(overlay_track.ON_MISSING)}, got {on_missing!r}"
            )
        self.on_missing = on_missing
        self.source = Path(source)
        self.spec = _load_spec(layers, base_dir)
        self.source_info = probe_video(self.source)
        self.width = int(self.source_info["width"])
        self.height = int(self.source_info["height"])
        self.source_fps = float(self.source_info["fps"])
        self.fps = float(self.spec["fps"]) if self.spec["fps"] is not None else self.source_fps
        if self.fps <= 0:
            raise OverlayError(f"fps must be positive, got {self.fps!r}")
        self.total_frames = self.source_info.get("total_frames")
        self.start_frame = int(self.spec["start_frame"])
        self.end_frame = self.spec["end_frame"]
        if self.end_frame is not None and self.end_frame < self.start_frame:
            raise OverlayError(f"end_frame ({self.end_frame}) must be >= start_frame ({self.start_frame})")
        if self.source_info.get("total_frames_exact") and self.total_frames is not None:
            if self.start_frame >= self.total_frames:
                raise OverlayError(
                    f"start_frame {self.start_frame} is beyond the source "
                    f"({self.total_frames} frames, last index {self.total_frames - 1})"
                )
            if self.end_frame is not None and self.end_frame >= self.total_frames:
                raise OverlayError(
                    f"end_frame {self.end_frame} is beyond the source "
                    f"({self.total_frames} frames, last index {self.total_frames - 1})"
                )
        self.layers = []
        self._by_id = {}
        self.track_paths = {}
        try:
            for layer in self.spec["layers"]:
                runtime = _LayerRuntime(self, layer)
                self.layers.append(runtime)
                self._by_id[runtime.id] = runtime
                if runtime.track_path is not None:
                    self.track_paths[runtime.id] = [dict(point) for point in runtime.track_path]
        except Exception:
            self.close()
            raise

    def _layer(self, layer_id: str) -> _LayerRuntime:
        if layer_id not in self._by_id:
            raise OverlayError(
                f"unknown layer {layer_id!r}; available layers: {', '.join(self._by_id) or '(none)'}"
            )
        return self._by_id[layer_id]

    def known_last_frame(self, *, exact_only: bool = False):
        if self.end_frame is not None:
            return int(self.end_frame)
        total = self.total_frames
        if total is None:
            return None
        if exact_only and not self.source_info.get("total_frames_exact"):
            return None
        if total <= self.start_frame:
            return int(self.start_frame)
        return int(total) - 1

    def reset_stats(self):
        for layer in self.layers:
            layer.reset_stats()

    def close(self):
        for layer in self.layers:
            layer.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def layer_transform(self, layer_id: str, frame_index: int) -> dict:
        return self._layer(layer_id).transform(int(frame_index))

    def track_path(self, layer_id: str):
        layer = self._layer(layer_id)
        if layer.track is None or layer.track_path is None:
            raise OverlayError(f"layer {layer_id!r} does not use a tracked position")
        return [dict(point) for point in layer.track_path]

    def anchor_check_frames(self, known_last=None) -> set:
        frames = set()
        for layer in self.layers:
            if layer.track is None:
                continue
            for anchor in layer.track["anchors"]:
                frames.add(int(anchor["frame"]))
            path_frames = layer.track["frames"]
            if path_frames:
                frames.add(int(path_frames[0]))
                frames.add(int(path_frames[-1]))
            frames.add(max(layer.start_frame, self.start_frame))
            end_excl = layer.end_frame
            if end_excl is not None:
                frames.add(int(end_excl - 1))
            elif known_last is not None:
                frames.add(int(known_last))
        if not frames:
            frames.add(int(self.start_frame))
            if known_last is not None:
                frames.add(int((self.start_frame + known_last) // 2))
                frames.add(int(known_last))
        if known_last is not None:
            frames = {frame for frame in frames if self.start_frame <= frame <= known_last}
        else:
            frames = {frame for frame in frames if frame >= self.start_frame}
        return frames

    def composite_frame(self, frame_index: int, source_rgb) -> np.ndarray:
        frame_index = int(frame_index)
        source = np.asarray(source_rgb)
        expected = (self.height, self.width, 3)
        if source.shape != expected:
            raise OverlayError(
                f"source frame shape {source.shape} does not match expected {expected} "
                f"({self.width}x{self.height} RGB)"
            )
        current = source.astype(np.float32)
        for layer in self.layers:
            if not layer.active(frame_index):
                continue
            layer.apply(frame_index, current)
        return np.clip(np.rint(current), 0, 255).astype(np.uint8)


def _decoder_command(ffmpeg: str, engine: OverlayEngine, count):
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if engine.start_frame > 0:
        command += ["-ss", f"{engine.start_frame / engine.source_fps:.6f}"]
    command += ["-i", str(engine.source)]
    if count is not None:
        command += ["-frames:v", str(int(count))]
    command += ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    return command


def _probe_has_audio(path) -> bool:
    """True when the source carries at least one audio stream; unknown counts as False."""
    ffprobe, _ = ffprobe_path()
    if not ffprobe:
        return False
    try:
        process = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
             "-of", "json", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        )
        if process.returncode != 0:
            return False
        data = json.loads(process.stdout or "{}")
    except (OSError, ValueError):
        return False
    return bool(data.get("streams"))


def _trim_output_to(ffmpeg: str, path: Path, seconds: float) -> bool:
    """Stream-copy `path` down to `seconds` so a truncated render keeps A/V length equal."""
    temporary = path.with_name(path.stem + ".trim" + path.suffix)
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(path), "-t", f"{seconds:.6f}", "-c", "copy",
        "-movflags", "+faststart", str(temporary),
    ]
    try:
        process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, errors="replace")
    except OSError:
        return False
    if process.returncode != 0 or not temporary.is_file():
        try:
            temporary.unlink()
        except OSError:
            pass
        return False
    try:
        temporary.replace(path)
    except OSError:
        return False
    return True


def _encoder_command(ffmpeg: str, engine: OverlayEngine, output_path: Path,
                     crf: int, preset: str, pix_fmt: str, *, audio: str = "copy"):
    video_args = [
        "-c:v", "libx264", "-crf", str(int(crf)), "-preset", str(preset),
        "-pix_fmt", str(pix_fmt), "-movflags", "+faststart",
    ]
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{engine.width}x{engine.height}", "-framerate", _fmt_rate(engine.fps),
        "-i", "-",
    ]
    if audio == "copy":
        # Second input: the original audio of the same span, stream-copied so an overlay
        # pass never costs audio quality. The mapping is optional, so a silent source works.
        if engine.start_frame > 0:
            command += ["-ss", f"{engine.start_frame / engine.source_fps:.6f}"]
        command += ["-i", str(engine.source)]
        if engine.end_frame is not None:
            span = (engine.end_frame - engine.start_frame + 1) / engine.source_fps
            command += ["-t", f"{span:.6f}"]
        audio_args = ["-map", "0:v:0", "-map", "1:a:0?", "-c:a", "copy"]
    else:
        audio_args = ["-an"]
    command = command + audio_args + video_args + [str(output_path)]
    return command, audio_args + video_args


def _remove_output(path: Path):
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def render_video(source, layers, output, *, base_dir=None, preview_frames=(),
                 anchor_check_dir=None, on_missing: str = "ask",
                 crf: int = DEFAULT_CRF, preset: str = DEFAULT_PRESET,
                 pix_fmt: str = DEFAULT_PIX_FMT, audio: str = "copy",
                 budget_s=None) -> dict:
    """Composite `layers` onto `source` and encode the result to `output`.

    Returns a JSON-serialisable report. `layers` may be a path to a layers JSON
    file or a layers document dict (resolved against `base_dir`).
    """
    started = time.time()
    mono_started = time.monotonic()
    source_path = Path(source)
    output_path = Path(output)
    preview_frames = parse_preview_frames(preview_frames)
    audio_value = str(audio).strip().lower()
    if audio_value not in ("copy", "none"):
        raise OverlayError("audio must be copy or none, got %r" % (audio,))
    budget_value = None
    if budget_s is not None:
        try:
            budget_value = float(budget_s)
        except (TypeError, ValueError):
            raise OverlayError("budget_s must be a number of seconds, got %r" % (budget_s,))
        if budget_value < 0:
            raise OverlayError("budget_s must not be negative, got %r" % (budget_value,))
    try:
        crf_value = int(crf)
    except (TypeError, ValueError):
        raise OverlayError(f"crf must be an integer between 0 and 51, got {crf!r}")
    if crf_value < 0 or crf_value > 51:
        raise OverlayError(f"crf must be between 0 and 51 for libx264, got {crf_value}")
    preset_value = str(preset).strip()
    if not preset_value:
        raise OverlayError("preset must be a non-empty libx264 preset name such as 'medium'")
    pix_fmt_value = str(pix_fmt).strip()
    if not pix_fmt_value:
        raise OverlayError("pix_fmt must be a non-empty pixel format such as 'yuv420p'")
    if output_path.exists() and source_path.exists():
        try:
            if output_path.resolve() == source_path.resolve():
                raise OverlayError("output path must be different from the source video")
        except OSError:
            pass
    engine = OverlayEngine(source_path, layers, base_dir=base_dir, on_missing=on_missing)
    try:
        return _render_with_engine(
            engine, output_path, preview_frames=preview_frames,
            anchor_check_dir=anchor_check_dir, crf=crf_value,
            preset=preset_value, pix_fmt=pix_fmt_value, started=started,
            audio=audio_value, budget_s=budget_value, mono_started=mono_started,
        )
    finally:
        engine.close()


def _render_with_engine(engine: OverlayEngine, output_path: Path, *, preview_frames,
                        anchor_check_dir, crf: int, preset: str, pix_fmt: str,
                        started: float, audio: str = "copy", budget_s=None,
                        mono_started=None) -> dict:
    engine.reset_stats()
    known_last = engine.known_last_frame(exact_only=True)
    preview_set = set(preview_frames)
    for frame in preview_frames:
        if frame < engine.start_frame:
            raise OverlayError(f"preview frame {frame} is before start_frame {engine.start_frame}")
        if known_last is not None and frame > known_last:
            raise OverlayError(f"preview frame {frame} is beyond the last rendered frame {known_last}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    preview_dir = None
    if preview_set:
        preview_dir = output_path.parent / (output_path.stem + "_previews")
        preview_dir.mkdir(parents=True, exist_ok=True)
    anchor_dir = None
    check_frames = set()
    if anchor_check_dir:
        anchor_dir = Path(anchor_check_dir)
        anchor_dir.mkdir(parents=True, exist_ok=True)
        check_frames = engine.anchor_check_frames(known_last)

    ffmpeg, _ = ffmpeg_path()
    count = None
    if engine.end_frame is not None:
        count = engine.end_frame - engine.start_frame + 1
    decode_cmd = _decoder_command(ffmpeg, engine, count)
    encode_cmd, codec_args = _encoder_command(ffmpeg, engine, output_path, crf, preset, pix_fmt,
                                              audio=audio)
    has_audio = _probe_has_audio(engine.source) if audio == "copy" else False

    frame_bytes = engine.width * engine.height * 3
    previews_saved = []
    anchor_saved = []
    frames_written = 0
    stopped_early = False
    truncated = False
    loop_started = time.monotonic()
    decoder = subprocess.Popen(decode_cmd, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        encoder = subprocess.Popen(encode_cmd, stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except Exception:
        decoder.kill()
        decoder.wait()
        raise
    enc_rc = None
    dec_rc = None
    enc_err = ""
    dec_err = ""
    try:
        try:
            while True:
                if count is not None and frames_written >= count:
                    stopped_early = True
                    break
                data = decoder.stdout.read(frame_bytes)
                if len(data) < frame_bytes:
                    break
                frame_index = engine.start_frame + frames_written
                source_rgb = np.frombuffer(data, dtype=np.uint8).reshape(
                    engine.height, engine.width, 3
                )
                composited = engine.composite_frame(frame_index, source_rgb)
                if preview_dir is not None and frame_index in preview_set:
                    target = preview_dir / f"frame_{frame_index:04d}.png"
                    Image.fromarray(composited).save(str(target), format="PNG")
                    previews_saved.append({"frame": frame_index, "path": str(target)})
                if anchor_dir is not None and frame_index in check_frames:
                    target = anchor_dir / f"anchor_check_f{frame_index:04d}.png"
                    _draw_anchor_check(engine, frame_index, source_rgb, target)
                    anchor_saved.append({"frame": frame_index, "path": str(target)})
                try:
                    encoder.stdin.write(composited.tobytes())
                except (BrokenPipeError, OSError):
                    break
                frames_written += 1
                if budget_s is not None:
                    reference = mono_started if mono_started is not None else loop_started
                    if (time.monotonic() - reference) > budget_s:
                        truncated = True
                        break
        finally:
            try:
                decoder.stdout.close()
            except Exception:
                pass
            try:
                encoder.stdin.close()
            except Exception:
                pass
            try:
                enc_err = encoder.stderr.read().decode("utf-8", "replace").strip()
            except Exception:
                enc_err = ""
            enc_rc = encoder.wait()
            try:
                encoder.stderr.close()
            except Exception:
                pass
            if decoder.poll() is None:
                try:
                    decoder.terminate()
                except Exception:
                    pass
                try:
                    decoder.wait(timeout=10)
                except Exception:
                    decoder.kill()
                    decoder.wait()
            dec_rc = decoder.returncode
            try:
                dec_err = decoder.stderr.read().decode("utf-8", "replace").strip()
            except Exception:
                dec_err = ""
            try:
                decoder.stderr.close()
            except Exception:
                pass
    except Exception:
        _remove_output(output_path)
        raise

    if enc_rc not in (0, None):
        _remove_output(output_path)
        raise OverlayError(f"ffmpeg encode failed (exit {enc_rc}): {enc_err[-600:] or 'no stderr output'}")
    if not stopped_early and not truncated and dec_rc not in (0, None):
        _remove_output(output_path)
        raise OverlayError(f"ffmpeg decode failed (exit {dec_rc}): {dec_err[-600:] or 'no stderr output'}")
    if frames_written == 0:
        _remove_output(output_path)
        raise OverlayError(
            f"no frames were decoded from {engine.source} starting at frame {engine.start_frame}; "
            "check start_frame and the source file"
        )
    if count is not None and frames_written < count and not truncated:
        _remove_output(output_path)
        raise OverlayError(
            f"requested end_frame {engine.end_frame} is beyond the source: only {frames_written} "
            f"frames were decoded from start_frame {engine.start_frame}"
        )
    saved_preview_frames = {item["frame"] for item in previews_saved}
    missing_previews = [frame for frame in preview_frames if frame not in saved_preview_frames]
    if missing_previews and not truncated:
        _remove_output(output_path)
        raise OverlayError(
            f"preview frame(s) {missing_previews} were not reached; the source ended after frame "
            f"{engine.start_frame + frames_written - 1}"
        )

    if truncated and audio == "copy" and has_audio:
        _trim_output_to(ffmpeg, output_path, frames_written / engine.fps)
    last_frame = engine.start_frame + frames_written - 1
    elapsed = round(time.time() - started, 3)
    report = {
        "schema": 1,
        "status": "ok",
        "source": str(engine.source),
        "output": str(output_path),
        "width": int(engine.width),
        "height": int(engine.height),
        "fps": round(engine.fps, 6),
        "source_fps": round(engine.source_fps, 6),
        "frame_range": [int(engine.start_frame), int(last_frame)],
        "frame_count": int(frames_written),
        "duration": round(frames_written / engine.fps, 6),
        "truncated": bool(truncated),
        "next_start_frame": int(engine.start_frame + frames_written) if truncated else None,
        "budget_seconds": budget_s,
        "missing_previews": missing_previews if truncated else [],
        "encoding": {
            "video_codec": "libx264",
            "crf": int(crf),
            "preset": preset,
            "pix_fmt": pix_fmt,
            "movflags": "+faststart",
            "audio": (audio if (audio == "copy" and has_audio) else "none"),
            "audio_requested": audio,
            "input_pix_fmt": "rgb24",
            "args": codec_args,
        },
        "previews": previews_saved,
        "anchor_checks": anchor_saved,
        "layers": [layer.report() for layer in engine.layers],
        "tracking": [layer.track_summary for layer in engine.layers if layer.track_summary],
        "dependency": overlay_track.dependency_report(),
        "ffmpeg": ffmpeg_locator.ffmpeg_info(),
        "elapsed_seconds": elapsed,
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Composite parameterized overlay/mask layers onto a video"
    )
    parser.add_argument("--source", required=True, help="input video")
    parser.add_argument("--layers", required=True, help="layers JSON file")
    parser.add_argument("--output", required=True, help="output video path")
    parser.add_argument("--preview-frames", default="",
                        help="comma-separated frame numbers to export as composite PNGs, e.g. 0,24,48")
    parser.add_argument("--anchor-check", default=None,
                        help="directory for grid/anchor/tracking-path check images")
    parser.add_argument("--on-missing", default="ask", choices=overlay_track.ON_MISSING,
                        help="default when a tracking backend needs a missing package: "
                             "ask (report a question and exit 3), fallback (numpy ncc), error")
    parser.add_argument("--crf", type=int, default=DEFAULT_CRF, help="libx264 CRF (default 16)")
    parser.add_argument("--preset", default=DEFAULT_PRESET, help="libx264 preset (default medium)")
    parser.add_argument("--pix-fmt", default=DEFAULT_PIX_FMT, help="output pixel format (default yuv420p)")
    parser.add_argument("--audio", default="copy", choices=("copy", "none"),
                        help="copy the source audio stream (default) or drop audio")
    parser.add_argument("--budget-s", type=float, default=None,
                        help="stop after this many seconds and report next_start_frame")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = render_video(
            args.source, args.layers, args.output,
            preview_frames=args.preview_frames, anchor_check_dir=args.anchor_check,
            on_missing=args.on_missing, crf=args.crf, preset=args.preset, pix_fmt=args.pix_fmt,
            audio=args.audio, budget_s=args.budget_s,
        )
    except overlay_track.DependencyMissing as missing:
        print(json.dumps(missing.payload, ensure_ascii=False, indent=2))
        return 3
    except (OverlayError, overlay_track.TrackingError, ValueError, OSError) as exc:
        print(f"overlay_engine error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        from call_log_cli import run_logged
    except Exception:
        raise SystemExit(main())
    raise SystemExit(run_logged("overlay_engine.py", main, subcommand=False,
                                question_exit_codes=(3,)))
