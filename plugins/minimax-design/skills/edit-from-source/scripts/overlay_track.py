"""Track a point through a frame range so overlays and masks can follow it.

Backends:

`lk`            OpenCV Lucas-Kanade point tracking with forward-backward validation
`csrt` / `kcf`  OpenCV box trackers, used only when the installed `cv2` exposes them
`ncc`           zero-mean normalised cross-correlation inside a bounded search
                window, implemented with numpy only

`backend="auto"` picks the first OpenCV backend this machine really exposes.

Dependencies are never installed here. When the requested backend needs a package
that is missing, `on_missing` decides what happens: `"ask"` (default) raises
`DependencyMissing` carrying a ready-to-show question, `"fallback"` continues with
the pure numpy backend, `"error"` raises a plain error. Every report carries a
`dependency` block so callers can see what was available.

The tracker never guesses silently: every frame carries a confidence measured
against the anchor template, frames below `min_confidence` are bridged by
interpolation and marked, and when the caller supplies more than one anchor the
error at each later anchor is reported so the result can be checked against a
known position.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

from ffmpeg_locator import ffmpeg_path

BACKENDS = ("auto", "lk", "csrt", "kcf", "ncc")
ON_MISSING = ("ask", "fallback", "error")

OPENCV_PACKAGE = "opencv-python"
CONTRIB_PACKAGE = "opencv-contrib-python"


class TrackingError(ValueError):
    """Raised when tracking cannot run or the anchors are unusable."""


class DependencyMissing(TrackingError):
    """Raised when a backend needs a package this machine does not have.

    Nothing is ever installed by this module. `payload` carries a question the
    caller can put in front of the user: install the package, or continue with the
    pure numpy backend.
    """

    def __init__(self, payload: dict):
        super().__init__(payload.get("question", "a dependency is missing"))
        self.payload = payload


def _gray(frame: np.ndarray) -> np.ndarray:
    return frame.astype(np.float32).mean(axis=2)


def _ncc_map(window: np.ndarray, template: np.ndarray) -> np.ndarray:
    """Zero-mean NCC of `template` over every offset of `window`."""
    th, tw = template.shape
    views = np.lib.stride_tricks.sliding_window_view(window, (th, tw))
    mean = views.mean(axis=(-2, -1))
    centred = views - mean[..., None, None]
    tpl = template - template.mean()
    numerator = np.tensordot(centred, tpl, axes=((-2, -1), (0, 1)))
    variance = np.sqrt((centred ** 2).sum(axis=(-2, -1)) * (tpl ** 2).sum())
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(variance > 1e-6, numerator / variance, 0.0)


def _subpixel(values: np.ndarray, index: int) -> float:
    """Parabolic refinement around the discrete peak."""
    if index <= 0 or index >= values.shape[0] - 1:
        return float(index)
    left, centre, right = (float(values[index - 1]), float(values[index]), float(values[index + 1]))
    denominator = left - 2 * centre + right
    if abs(denominator) < 1e-9:
        return float(index)
    return float(index + 0.5 * (left - right) / denominator)


def _opencv():
    try:
        import cv2
    except Exception:
        return None
    return cv2


def _available_backends() -> list[str]:
    cv2 = _opencv()
    if cv2 is None:
        return []
    found = []
    if hasattr(cv2, "calcOpticalFlowPyrLK"):
        found.append("lk")
    for name in ("csrt", "kcf"):
        factory = getattr(cv2, f"Tracker{name.upper()}_create", None)
        if factory is None:
            factory = getattr(getattr(cv2, "legacy", None), f"Tracker{name.upper()}_create", None)
        if factory is not None:
            found.append(name)
    return found


def dependency_report() -> dict:
    """Describe what this machine offers; never installs anything."""
    cv2 = _opencv()
    return {
        "opencv_installed": cv2 is not None,
        "opencv_version": getattr(cv2, "__version__", None) if cv2 is not None else None,
        "available_backends": _available_backends(),
        "numpy_fallback": "ncc",
        "python": sys.executable,
    }


def _missing_payload(requested: str, available: list[str]) -> dict:
    """Build the question shown when the requested backend is unavailable."""
    report = dependency_report()
    if not report["opencv_installed"]:
        missing = OPENCV_PACKAGE
        enables = ["lk", "csrt", "kcf"]
        reason = "OpenCV is not installed in the interpreter this plugin uses"
        warning = None
    else:
        missing = CONTRIB_PACKAGE
        enables = [name for name in ("csrt", "kcf") if name not in available]
        reason = ("this OpenCV build exposes no usable tracker" if requested == "auto"
                  else f"this OpenCV build does not expose the {requested!r} tracker")
        warning = (f"{CONTRIB_PACKAGE} provides the same cv2 module as {OPENCV_PACKAGE}; "
                   f"uninstall {OPENCV_PACKAGE} first to avoid a broken install")
    payload = {
        "status": "needs_dependency",
        "missing": missing,
        "reason": reason,
        "requested_backend": requested,
        "enables": enables,
        "install_command": f"{report['python']} -m pip install {missing}",
        "python": report["python"],
        "opencv_installed": report["opencv_installed"],
        "opencv_version": report["opencv_version"],
        "available_backends": available,
        "question": (f"是否安装 {missing}？安装后可用 {', '.join(enables)} 追踪后端；"
                     "不安装则改用纯 numpy 的 ncc 追踪（可用但更慢）。"
                     "插件不会自动安装任何依赖。"),
        "options": ["install", "fallback_numpy"],
        "fallback": {"backend": "ncc", "on_missing": "fallback"},
        "auto_install": False,
    }
    if warning:
        payload["warning"] = warning
    return payload


def resolve_backend(requested: str = "auto", *, on_missing: str = "ask") -> tuple[str, str]:
    """Return `(backend, note)`; `requested` may be any of `BACKENDS`.

    `on_missing` decides what happens when the requested backend needs a package
    this machine lacks: `"ask"` raises `DependencyMissing` with a question for the
    user, `"fallback"` continues with the numpy backend, `"error"` raises
    `TrackingError`. Nothing is ever installed here.
    """
    requested = (requested or "auto").lower()
    if requested not in BACKENDS:
        raise TrackingError(f"backend must be one of {', '.join(BACKENDS)}")
    if on_missing not in ON_MISSING:
        raise TrackingError(f"on_missing must be one of {', '.join(ON_MISSING)}")
    available = _available_backends()
    if requested == "ncc":
        return "ncc", "numpy ncc"
    if requested in available:
        return requested, f"opencv {requested}"
    if requested == "auto" and available:
        return available[0], f"opencv {available[0]}"
    if on_missing == "ask":
        raise DependencyMissing(_missing_payload(requested, available))
    if on_missing == "fallback":
        if _opencv() is None:
            return "ncc", "numpy ncc (opencv not installed)"
        return "ncc", "numpy ncc (opencv exposes no usable tracker)"
    raise TrackingError(
        f"backend {requested!r} is not available on this machine; available: "
        f"{', '.join(available) or 'ncc'}"
    )


def _probe(source: Path) -> dict:
    """Return width, height and fps, preferring PyAV and falling back to FFmpeg."""
    try:
        import av
    except Exception:
        av = None
    if av is not None:
        try:
            with av.open(str(source)) as container:
                stream = container.streams.video[0]
                width = int(stream.codec_context.width)
                height = int(stream.codec_context.height)
                rate = stream.average_rate or stream.guessed_rate
                fps = float(rate) if rate else None
            if width and height and fps:
                return {"width": width, "height": height, "fps": fps}
        except Exception:
            pass
    ffmpeg, _ = ffmpeg_path()
    process = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(source)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
    )
    text = process.stderr or ""
    match = re.search(r"(\d{2,5})x(\d{2,5})", text)
    rate = re.search(r"(\d+(?:\.\d+)?)\s*fps", text)
    if not match or not rate:
        raise TrackingError(f"could not read video geometry from {source}")
    return {"width": int(match.group(1)), "height": int(match.group(2)), "fps": float(rate.group(1))}


def _frame_reader(source: Path, start_frame: int, count: int, geometry: dict):
    """Yield RGB frames `start_frame .. start_frame + count - 1` at source resolution."""
    ffmpeg, _ = ffmpeg_path()
    width, height = geometry["width"], geometry["height"]
    start_s = start_frame / geometry["fps"]
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", f"{start_s:.6f}", "-i", str(source),
        "-frames:v", str(count),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
    size = width * height * 3
    try:
        for _ in range(count):
            buffer = process.stdout.read(size)
            if len(buffer) < size:
                break
            yield np.frombuffer(buffer, dtype=np.uint8).reshape(height, width, 3)
    finally:
        try:
            process.stdout.close()
        except Exception:
            pass
        stderr = process.stderr.read().decode("utf-8", "replace") if process.stderr else ""
        process.wait()
        if process.returncode not in (0, None):
            raise TrackingError(f"ffmpeg frame decode failed: {stderr.strip()[-400:]}")


def _read_single(source: Path, frame: int, geometry: dict) -> np.ndarray:
    for image in _frame_reader(source, frame, 1, geometry):
        return image
    raise TrackingError(f"could not decode frame {frame} from {source}")


def _track_ncc(source, geometry, start_frame, end_frame, anchor_xy, *, patch_px, search_px,
               update_template=False):
    half = max(4, patch_px // 2)
    first = _read_single(source, start_frame, geometry)
    height, width = geometry["height"], geometry["width"]
    ax, ay = anchor_xy
    x0 = int(min(max(0, round(ax) - half), max(0, width - 2 * half)))
    y0 = int(min(max(0, round(ay) - half), max(0, height - 2 * half)))
    template = _gray(first[y0:y0 + 2 * half, x0:x0 + 2 * half])
    if template.shape[0] < 2 or template.shape[1] < 2:
        raise TrackingError("anchor is too close to the frame edge for the requested patch size")
    results = [{"frame": start_frame, "x": float(ax), "y": float(ay), "confidence": 1.0}]
    current = (ax, ay)
    for offset, frame in enumerate(_frame_reader(source, start_frame + 1,
                                                 max(0, end_frame - start_frame), geometry), 1):
        number = start_frame + offset
        gray = _gray(frame)
        sx = int(min(max(0, round(current[0]) - half - search_px), max(0, width - template.shape[1])))
        sy = int(min(max(0, round(current[1]) - half - search_px), max(0, height - template.shape[0])))
        ex = int(min(width, round(current[0]) + half + search_px))
        ey = int(min(height, round(current[1]) + half + search_px))
        window = gray[sy:ey, sx:ex]
        if window.shape[0] < template.shape[0] or window.shape[1] < template.shape[1]:
            results.append({"frame": number, "x": current[0], "y": current[1], "confidence": 0.0})
            continue
        scores = _ncc_map(window, template)
        flat = int(np.argmax(scores))
        py, px = divmod(flat, scores.shape[1])
        confidence = float(scores[py, px])
        refined_x = _subpixel(scores[py], px)
        refined_y = _subpixel(scores[:, px], py)
        found = (sx + refined_x + half, sy + refined_y + half)
        if confidence > 0:
            current = found
        results.append({"frame": number, "x": float(found[0]), "y": float(found[1]),
                        "confidence": confidence})
        if update_template and confidence >= 0.9:
            nx = int(min(max(0, round(found[0]) - half), max(0, width - template.shape[1])))
            ny = int(min(max(0, round(found[1]) - half), max(0, height - template.shape[0])))
            template = _gray(frame[ny:ny + template.shape[0], nx:nx + template.shape[1]])
    return results


def _track_opencv(source, geometry, start_frame, end_frame, anchor_xy, *, patch_px, backend):
    import cv2

    factory = getattr(cv2, f"Tracker{backend.upper()}_create", None)
    if factory is None:
        factory = getattr(getattr(cv2, "legacy", None), f"Tracker{backend.upper()}_create", None)
    if factory is None:
        raise TrackingError(f"opencv backend {backend!r} is unavailable")
    half = max(4, patch_px // 2)
    first = _read_single(source, start_frame, geometry)
    height, width = geometry["height"], geometry["width"]
    ax, ay = anchor_xy
    box = (int(max(0, round(ax) - half)), int(max(0, round(ay) - half)), int(2 * half), int(2 * half))
    tracker = factory()
    tracker.init(cv2.cvtColor(first, cv2.COLOR_RGB2BGR), box)
    template = _gray(first[box[1]:box[1] + box[3], box[0]:box[0] + box[2]])
    results = [{"frame": start_frame, "x": float(ax), "y": float(ay), "confidence": 1.0}]
    for offset, frame in enumerate(_frame_reader(source, start_frame + 1,
                                                 max(0, end_frame - start_frame), geometry), 1):
        number = start_frame + offset
        ok, new_box = tracker.update(cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
        if not ok:
            results.append({"frame": number, "x": results[-1]["x"], "y": results[-1]["y"],
                            "confidence": 0.0})
            continue
        x, y, w, h = (int(value) for value in new_box)
        centre = (x + w / 2.0, y + h / 2.0)
        patch = _gray(frame[max(0, y):max(0, y) + template.shape[0],
                            max(0, x):max(0, x) + template.shape[1]])
        confidence = 0.0
        if patch.shape == template.shape:
            scores = _ncc_map(patch, template)
            confidence = float(scores.max()) if scores.size else 0.0
        results.append({"frame": number, "x": float(centre[0]), "y": float(centre[1]),
                        "confidence": confidence})
    return results


def _ncc_score(a: np.ndarray, b: np.ndarray) -> float:
    """Zero-mean normalised correlation of two equally shaped patches."""
    if a.shape != b.shape or a.size == 0:
        return 0.0
    a = a - a.mean()
    b = b - b.mean()
    denominator = math.sqrt(float((a * a).sum()) * float((b * b).sum()))
    if denominator < 1e-6:
        return 0.0
    return float((a * b).sum() / denominator)


def _track_lk(source, geometry, start_frame, end_frame, anchor_xy, *, patch_px,
              update_template=False):
    """Lucas-Kanade point tracking with forward-backward validation and median motion.

    Confidence is the correlation between the anchor template and the patch at the
    tracked position, so deformation and occlusion show up as low values instead of
    being hidden behind a healthy-looking inlier ratio.
    """
    import cv2

    half = max(4, patch_px // 2)
    height, width = geometry["height"], geometry["width"]
    first = _read_single(source, start_frame, geometry)
    previous = cv2.cvtColor(first, cv2.COLOR_RGB2GRAY)
    anchor = np.array([float(anchor_xy[0]), float(anchor_xy[1])], dtype=np.float32)
    tx = int(min(max(0, round(anchor[0]) - half), max(0, width - 2 * half)))
    ty = int(min(max(0, round(anchor[1]) - half), max(0, height - 2 * half)))
    template = previous[ty:ty + 2 * half, tx:tx + 2 * half].astype(np.float32)
    step = max(2, (2 * half) // 5)
    offsets = np.arange(-half, half + 1, step, dtype=np.float32)
    grid = np.stack(np.meshgrid(offsets, offsets), axis=-1).reshape(-1, 2)
    params = dict(winSize=(21, 21), maxLevel=3,
                  criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
    results = [{"frame": start_frame, "x": float(anchor[0]), "y": float(anchor[1]),
                "confidence": 1.0}]
    current = anchor.copy()
    for offset, frame in enumerate(_frame_reader(source, start_frame + 1,
                                                 max(0, end_frame - start_frame), geometry), 1):
        number = start_frame + offset
        gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        points = current + grid
        points[:, 0] = np.clip(points[:, 0], 0, width - 1)
        points[:, 1] = np.clip(points[:, 1], 0, height - 1)
        forward, status_a, _ = cv2.calcOpticalFlowPyrLK(previous, gray, points, None, **params)
        backward, status_b, _ = cv2.calcOpticalFlowPyrLK(gray, previous, forward, None, **params)
        drift = np.linalg.norm((points - backward).reshape(-1, 2), axis=1)
        good = (status_a.ravel() == 1) & (status_b.ravel() == 1) & (drift < 1.5)
        tracked = int(good.sum()) >= 3
        if tracked:
            current = current + np.median((forward - points)[good], axis=0)
        current[0] = float(np.clip(current[0], 0, width - 1))
        current[1] = float(np.clip(current[1], 0, height - 1))
        px = int(min(max(0, round(current[0]) - half), max(0, width - template.shape[1])))
        py = int(min(max(0, round(current[1]) - half), max(0, height - template.shape[0])))
        patch = gray[py:py + template.shape[0], px:px + template.shape[1]].astype(np.float32)
        similarity = _ncc_score(patch, template)
        confidence = min(1.0, max(0.0, similarity)) if tracked else 0.0
        results.append({"frame": number, "x": float(current[0]), "y": float(current[1]),
                        "confidence": confidence})
        if update_template and tracked and similarity >= 0.9:
            template = patch
        previous = gray
    return results


def _median_smooth(values, window=5):
    if window <= 1 or len(values) < window:
        return list(values)
    half = window // 2
    smoothed = []
    for index in range(len(values)):
        chunk = values[max(0, index - half): index + half + 1]
        smoothed.append(float(np.median(chunk)))
    return smoothed


def _bridge_gaps(points, min_confidence):
    """Interpolate low-confidence frames and mark them."""
    good = [p for p in points if p["confidence"] >= min_confidence]
    if not good:
        return points, [p["frame"] for p in points]
    bridged = []
    low = []
    for point in points:
        if point["confidence"] >= min_confidence:
            bridged.append({**point, "interpolated": False})
            continue
        low.append(point["frame"])
        before = [p for p in good if p["frame"] < point["frame"]]
        after = [p for p in good if p["frame"] > point["frame"]]
        if before and after:
            a, b = before[-1], after[0]
            span = b["frame"] - a["frame"]
            ratio = (point["frame"] - a["frame"]) / span if span else 0.0
            x = a["x"] + (b["x"] - a["x"]) * ratio
            y = a["y"] + (b["y"] - a["y"]) * ratio
        else:
            reference = before[-1] if before else after[0]
            x, y = reference["x"], reference["y"]
        bridged.append({"frame": point["frame"], "x": float(x), "y": float(y),
                        "confidence": point["confidence"], "interpolated": True})
    return bridged, low


def track(source, anchors, *, end_frame=None, patch_px=48, search_px=48, backend="auto",
          min_confidence=0.5, smooth="median", update_template=False,
          snap_to_anchors=True, on_missing="ask") -> dict:
    """Track `anchors[0]` forward and report positions plus per-anchor error.

    `anchors` is a list of `{"frame": int, "x": float, "y": float}` in ascending frame
    order.  Tracking runs between consecutive anchors, so a later anchor doubles as a
    ground-truth check: `endpoint_errors_px` reports how far the tracker ended up.
    """
    source = Path(source)
    if not source.is_file():
        raise TrackingError(f"source not found: {source}")
    if not anchors:
        raise TrackingError("at least one anchor is required")
    anchors = sorted(anchors, key=lambda item: item["frame"])
    geometry = _probe(source)
    resolved, note = resolve_backend(backend, on_missing=on_missing)
    segments = []
    if len(anchors) == 1:
        last = anchors[0]["frame"] if end_frame is None else int(end_frame)
        segments.append((anchors[0], {"frame": last, "x": None, "y": None}))
    else:
        segments = [(anchors[i], anchors[i + 1]) for i in range(len(anchors) - 1)]

    points = []
    errors = []
    for start, goal in segments:
        if goal["frame"] < start["frame"]:
            raise TrackingError("anchors must be in ascending frame order")
        anchor_xy = (float(start["x"]), float(start["y"]))
        if resolved == "ncc":
            segment = _track_ncc(source, geometry, start["frame"], goal["frame"], anchor_xy,
                                 patch_px=patch_px, search_px=search_px,
                                 update_template=update_template)
        elif resolved == "lk":
            segment = _track_lk(source, geometry, start["frame"], goal["frame"], anchor_xy,
                                patch_px=patch_px, update_template=update_template)
        else:
            segment = _track_opencv(source, geometry, start["frame"], goal["frame"], anchor_xy,
                                    patch_px=patch_px, backend=resolved)
        if points:
            segment = segment[1:]
        raw_error = None
        if goal["x"] is not None and segment:
            last = segment[-1]
            raw_error = math.hypot(last["x"] - float(goal["x"]), last["y"] - float(goal["y"]))
            span = goal["frame"] - start["frame"]
            if snap_to_anchors and span > 0:
                # Distribute the endpoint error linearly so the path passes exactly
                # through every anchor the caller supplied.
                dx = float(goal["x"]) - last["x"]
                dy = float(goal["y"]) - last["y"]
                for point in segment:
                    ratio = (point["frame"] - start["frame"]) / span
                    point["x"] = point["x"] + dx * ratio
                    point["y"] = point["y"] + dy * ratio
            errors.append({
                "from_frame": start["frame"],
                "to_frame": goal["frame"],
                "raw_error_px": round(raw_error, 3),
                "snapped": bool(snap_to_anchors),
            })
        points.extend(segment)

    points, low = _bridge_gaps(points, min_confidence)
    if smooth == "median" and len(points) > 2:
        xs = _median_smooth([p["x"] for p in points])
        ys = _median_smooth([p["y"] for p in points])
        for point, x, y in zip(points, xs, ys):
            point["x_raw"], point["y_raw"] = point["x"], point["y"]
            point["x"], point["y"] = round(x, 3), round(y, 3)
    for point in points:
        point["x"] = round(point["x"], 3)
        point["y"] = round(point["y"], 3)
        point["confidence"] = round(float(point["confidence"]), 4)

    confidences = [p["confidence"] for p in points]
    return {
        "schema": 1,
        "source": str(source),
        "backend": resolved,
        "backend_note": note,
        "dependency": dependency_report(),
        "width": geometry["width"],
        "height": geometry["height"],
        "fps": geometry["fps"],
        "frame_range": [points[0]["frame"], points[-1]["frame"]] if points else None,
        "positions": points,
        "endpoint_errors_px": errors,
        "snap_to_anchors": bool(snap_to_anchors),
        "mean_confidence": round(sum(confidences) / len(confidences), 4) if confidences else 0.0,
        "low_confidence_frames": low,
        "patch_px": patch_px,
        "search_px": search_px,
        "min_confidence": min_confidence,
    }


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Track a point through a frame range")
    parser.add_argument("source")
    parser.add_argument("--anchor", action="append", required=True,
                        help="frame:x:y, repeatable and ascending")
    parser.add_argument("--end-frame", type=int)
    parser.add_argument("--patch-px", type=int, default=48)
    parser.add_argument("--search-px", type=int, default=48)
    parser.add_argument("--backend", default="auto", choices=BACKENDS)
    parser.add_argument("--on-missing", default="ask", choices=ON_MISSING,
                        help="ask (default) reports a question instead of installing, "
                             "fallback continues with numpy, error fails")
    parser.add_argument("--no-snap", action="store_true",
                        help="keep the raw tracked path instead of snapping it to the anchors")
    parser.add_argument("--min-confidence", type=float, default=0.5)
    parser.add_argument("--smooth", default="median", choices=("median", "none"))
    parser.add_argument("--update-template", action="store_true")
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    anchors = []
    for item in args.anchor:
        frame, x, y = item.split(":")
        anchors.append({"frame": int(frame), "x": float(x), "y": float(y)})
    try:
        report = track(args.source, anchors, end_frame=args.end_frame, patch_px=args.patch_px,
                       search_px=args.search_px, backend=args.backend,
                       min_confidence=args.min_confidence,
                       smooth=args.smooth, update_template=args.update_template,
                       snap_to_anchors=not args.no_snap, on_missing=args.on_missing)
    except DependencyMissing as missing:
        print(json.dumps(missing.payload, ensure_ascii=False, indent=2))
        return 3
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
