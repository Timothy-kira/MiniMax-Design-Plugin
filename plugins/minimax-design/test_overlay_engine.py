# -*- coding: utf-8 -*-
"""Self-contained regression tests for the general overlay/mask compositing engine.

All media is generated inside temporary directories with FFmpeg so the suite
never touches user footage. The tracking clip uses a real texture translated by
a known sub-pixel trajectory, which gives ground truth to compare against.
"""

import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent / "skills" / "edit-from-source" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ffmpeg_locator
import overlay_engine as oe
import overlay_track

try:
    _BICUBIC = Image.Resampling.BICUBIC
except AttributeError:  # older Pillow
    _BICUBIC = Image.BICUBIC


def _ffmpeg():
    path, _ = ffmpeg_locator.ffmpeg_path()
    return path


def _write_video(path, frames, fps):
    ff = _ffmpeg()
    height, width = frames[0].shape[:2]
    command = [
        ff, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
        "-framerate", str(fps), "-i", "-",
        "-an", "-c:v", "libx264", "-crf", "10", "-preset", "veryfast",
        "-pix_fmt", "yuv420p", str(path),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for frame in frames:
        process.stdin.write(np.asarray(frame, dtype=np.uint8).tobytes())
    process.stdin.close()
    error = process.stderr.read().decode("utf-8", "replace")
    code = process.wait()
    assert code == 0, error[-500:]
    return path


def _write_rgba_video(path, frames, fps):
    ff = _ffmpeg()
    height, width = frames[0].shape[:2]
    command = [
        ff, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}",
        "-framerate", str(fps), "-i", "-",
        "-an", "-c:v", "qtrle", "-pix_fmt", "argb", str(path),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for frame in frames:
        process.stdin.write(np.asarray(frame, dtype=np.uint8).tobytes())
    process.stdin.close()
    error = process.stderr.read().decode("utf-8", "replace")
    code = process.wait()
    assert code == 0, error[-500:]
    return path


def _read_video_frames(path, width, height):
    ff = _ffmpeg()
    command = [
        ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    data = subprocess.run(command, capture_output=True, check=True).stdout
    size = width * height * 3
    return [
        np.frombuffer(data[offset:offset + size], np.uint8).reshape(height, width, 3).copy()
        for offset in range(0, len(data) - size + 1, size)
    ]


def _constant_frames(color, width, height, count):
    return [np.full((height, width, 3), color, np.uint8) for _ in range(count)]


def _make_texture(width, height, seed=7):
    rng = np.random.default_rng(seed)
    small = rng.integers(30, 210, size=(max(2, height // 6), max(2, width // 6), 3), dtype=np.uint8)
    smooth = np.asarray(Image.fromarray(small).resize((width, height), _BICUBIC)).astype(np.float32)
    yy, xx = np.mgrid[0:height, 0:width]
    smooth += 22.0 * np.sin(xx / 11.0)[..., None]
    smooth += 18.0 * np.cos(yy / 9.0)[..., None]
    rng2 = np.random.default_rng(seed + 1)
    for _ in range(140):
        x = int(rng2.integers(6, width - 6))
        y = int(rng2.integers(6, height - 6))
        half = int(rng2.integers(1, 4))
        color = rng2.integers(20, 235, size=3).astype(np.float32)
        smooth[y - half:y + half + 1, x - half:x + half + 1] = color
    # keep channels below 190 so the opaque magenta tracking marker stays unique
    return np.clip(smooth, 0, 185).astype(np.uint8)


@pytest.fixture(scope="module")
def plain_clip(tmp_path_factory):
    folder = tmp_path_factory.mktemp("plain_clip")
    path = folder / "plain.mp4"
    _write_video(path, _constant_frames((40, 80, 120), 200, 120, 12), 10)
    return path


@pytest.fixture(scope="module")
def tracked_clip(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tracked_clip")
    width, height, count, fps = 320, 180, 15, 12
    texture = _make_texture(width + 90, height + 90, seed=7)
    origin_x, origin_y = 35.0, 30.0
    anchor_x, anchor_y = 176.5, 92.25
    total_dx, total_dy = 9.4, -5.7
    frames = []
    truth = []
    for index in range(count):
        ratio = index / (count - 1)
        dx = total_dx * ratio
        dy = total_dy * ratio
        image = Image.fromarray(texture).transform(
            (width, height), Image.AFFINE,
            (1, 0, origin_x + dx, 0, 1, origin_y + dy), resample=_BICUBIC,
        )
        frames.append(np.asarray(image).copy())
        truth.append((anchor_x - dx, anchor_y - dy))
    path = folder / "tracked.mp4"
    _write_video(path, frames, fps)
    return {"path": path, "width": width, "height": height, "count": count,
            "fps": fps, "truth": truth}


def test_static_layers_land_on_requested_pixels_with_both_anchors(tmp_path, plain_clip):
    badge = tmp_path / "badge.png"
    rgba = np.zeros((10, 20, 4), np.uint8)
    rgba[..., 0] = 255
    rgba[:, 10:, 0] = 0
    rgba[:, 10:, 2] = 255
    rgba[..., 3] = 255
    rgba[0, 0, 3] = 0  # transparent corner proves the alpha channel is honoured
    Image.fromarray(rgba).save(badge)

    spec = {
        "start_frame": 0, "end_frame": 0,
        "layers": [
            {"id": "corner", "kind": "image", "source": str(badge),
             "position": {"x": 30, "y": 40}, "anchor": "topleft"},
            {"id": "middle", "kind": "image", "source": str(badge),
             "position": {"x": 120, "y": 60}, "anchor": "center"},
        ],
    }
    base = np.full((120, 200, 3), (10, 20, 30), np.uint8)
    base_copy = base.copy()
    with oe.OverlayEngine(plain_clip, spec) as engine:
        out = engine.composite_frame(0, base)
    assert np.array_equal(base, base_copy), "composite_frame must not mutate its input"
    background = np.array([10, 20, 30], np.uint8)
    # topleft at (30, 40): 20x10 box spans cols 30..49, rows 40..49
    assert np.array_equal(out[40, 30], background)  # transparent top-left pixel
    assert np.array_equal(out[41, 31], [255, 0, 0])
    assert np.array_equal(out[41, 49], [0, 0, 255])
    for row, col in [(39, 30), (50, 30), (45, 29), (45, 50)]:
        assert np.array_equal(out[row, col], background)
    # center at (120, 60): 20x10 box spans cols 110..129, rows 55..64
    assert np.array_equal(out[55, 110], background)
    assert np.array_equal(out[56, 111], [255, 0, 0])
    assert np.array_equal(out[56, 128], [0, 0, 255])
    for row, col in [(54, 112), (65, 112), (56, 109), (56, 130)]:
        assert np.array_equal(out[row, col], background)


def test_tracked_layer_follows_known_trajectory_and_reports_summary(tracked_clip, tmp_path):
    count = tracked_clip["count"]
    truth = tracked_clip["truth"]
    spec = {
        "layers": [{
            "id": "follow", "kind": "solid", "width": 12, "height": 12,
            "color": "#ff00ff", "anchor": "center",
            "position": {"track": {
                "anchors": [
                    {"frame": 0, "x": truth[0][0], "y": truth[0][1]},
                    {"frame": count - 1, "x": truth[-1][0], "y": truth[-1][1]},
                ],
                "offset": {"x": 0, "y": 0}, "backend": "auto",
                "patch_px": 48, "search_px": 48, "min_confidence": 0.5,
                "snap_to_anchors": True, "on_missing": "fallback",
            }},
        }],
    }
    started = time.perf_counter()
    with oe.OverlayEngine(tracked_clip["path"], spec, on_missing="fallback") as engine:
        init_seconds = time.perf_counter() - started
        path = engine.track_path("follow")
        assert len(path) == count
        errors = [
            math.hypot(point["x"] - truth[point["frame"]][0], point["y"] - truth[point["frame"]][1])
            for point in path
        ]
        mean_error = sum(errors) / len(errors)
        max_error = max(errors)
        summary_backend = engine.layers[0].track_summary["backend"]
        print(f"TRACK_MEASURE backend={summary_backend} frames={count} "
              f"mean_error_px={mean_error:.3f} max_error_px={max_error:.3f} "
              f"engine_init_seconds={init_seconds:.3f}")
        assert mean_error < 2.5, f"mean tracking error {mean_error:.3f}px is too high"
        assert max_error < 4.5, f"max tracking error {max_error:.3f}px is too high"

        source_frames = _read_video_frames(tracked_clip["path"], tracked_clip["width"], tracked_clip["height"])
        for index in (0, count // 2, count - 1):
            out = engine.composite_frame(index, source_frames[index])
            mask = (out[..., 0] > 220) & (out[..., 2] > 220) & (out[..., 1] < 70)
            ys, xs = np.nonzero(mask)
            assert len(xs) > 50, f"marker missing on frame {index}"
            centre_x = float(xs.mean()) + 0.5
            centre_y = float(ys.mean()) + 0.5
            assert math.hypot(centre_x - truth[index][0], centre_y - truth[index][1]) < 1.6

    output = tmp_path / "tracked_out.mp4"
    anchor_dir = tmp_path / "anchors"
    preview_frames = [0, count // 2, count - 1]
    render_started = time.perf_counter()
    report = oe.render_video(
        tracked_clip["path"], spec, output,
        preview_frames=",".join(str(frame) for frame in preview_frames),
        anchor_check_dir=anchor_dir, on_missing="fallback",
    )
    render_seconds = time.perf_counter() - render_started
    print(f"RENDER_MEASURE backend={summary_backend} frames={report['frame_count']} "
          f"seconds={render_seconds:.3f}")
    assert report["status"] == "ok"
    assert report["frame_count"] == count
    layer_report = report["layers"][0]
    assert layer_report["position_mode"] == "track"
    track = layer_report["track"]
    assert track["backend"] in overlay_track.BACKENDS
    assert track["endpoint_errors_px"]
    assert "raw_error_px" in track["endpoint_errors_px"][0]
    assert track["raw_error_px"] == [entry["raw_error_px"] for entry in track["endpoint_errors_px"]]
    assert isinstance(track["low_confidence_frames"], list)
    assert 0.0 <= track["mean_confidence"] <= 1.0
    assert "peak" not in track  # summary stays a plain tracking summary

    previews = {
        item["frame"]: np.asarray(Image.open(item["path"]).convert("RGB"))
        for item in report["previews"]
    }
    assert set(previews) == set(preview_frames)
    for index, array in previews.items():
        mask = (array[..., 0] > 220) & (array[..., 2] > 220) & (array[..., 1] < 70)
        ys, xs = np.nonzero(mask)
        assert len(xs) > 50, f"marker missing in preview {index}"
        centre_x = float(xs.mean()) + 0.5
        centre_y = float(ys.mean()) + 0.5
        assert math.hypot(centre_x - truth[index][0], centre_y - truth[index][1]) < 1.6

    checks = report["anchor_checks"]
    assert checks, "anchor check images were not written"
    check_frames = {item["frame"] for item in checks}
    assert 0 in check_frames and (count - 1) in check_frames
    for item in checks:
        image = Image.open(item["path"]).convert("RGB")
        assert image.size == (tracked_clip["width"], tracked_clip["height"])
        array = np.asarray(image)
        # cyan major grid lines and the layer-coloured tracked path / anchor crosses
        assert ((array[..., 1] > 170) & (array[..., 2] > 170) & (array[..., 0] < 140)).any()
        assert ((array[..., 0] > 200) & (array[..., 1] < 140) & (array[..., 2] < 140)).any()


def test_keyframes_fades_opacity_scale_rotation_and_feather(tmp_path, plain_clip):
    black = np.zeros((120, 200, 3), np.uint8)

    keyframe_spec = {
        "layers": [{
            "id": "kf", "kind": "solid", "color": "#ff0000", "width": 10, "height": 10,
            "position": {"keyframes": [
                {"frame": 0, "x": 20, "y": 30, "scale": 1.0, "rotation": 0.0, "opacity": 1.0},
                {"t": 1.0, "x": 120, "y": 30, "scale": 2.0, "rotation": 90.0, "opacity": 0.5},
            ]},
        }],
    }
    with oe.OverlayEngine(plain_clip, keyframe_spec) as engine:
        t0 = engine.layer_transform("kf", 0)
        t5 = engine.layer_transform("kf", 5)
        t10 = engine.layer_transform("kf", 10)
        t12 = engine.layer_transform("kf", 12)
    assert t0["x"] == pytest.approx(20.0) and t0["y"] == pytest.approx(30.0)
    assert t0["scale"] == pytest.approx(1.0) and t0["rotation"] == pytest.approx(0.0)
    assert t0["opacity"] == pytest.approx(1.0)
    assert t5["x"] == pytest.approx(70.0) and t5["y"] == pytest.approx(30.0)
    assert t5["scale"] == pytest.approx(1.5) and t5["rotation"] == pytest.approx(45.0)
    assert t5["opacity"] == pytest.approx(0.75)
    assert t10["x"] == pytest.approx(120.0) and t10["scale"] == pytest.approx(2.0)
    assert t10["rotation"] == pytest.approx(90.0) and t10["opacity"] == pytest.approx(0.5)
    assert t12["x"] == pytest.approx(120.0) and t12["opacity"] == pytest.approx(0.5)

    partial_spec = {
        "layers": [{
            "id": "part", "kind": "solid", "width": 10, "height": 10,
            "scale": 1.5, "opacity": 0.8,
            "position": {"keyframes": [
                {"t": 0.0, "x": 0, "y": 0},
                {"t": 0.5, "x": 50, "y": 0},
            ]},
        }],
    }
    with oe.OverlayEngine(plain_clip, partial_spec) as engine:
        mid = engine.layer_transform("part", 2)
    assert mid["x"] == pytest.approx(20.0)
    assert mid["scale"] == pytest.approx(1.5)
    assert mid["opacity"] == pytest.approx(0.8)
    assert mid["y"] == pytest.approx(0.0)

    fade_spec = {
        "layers": [{
            "id": "fade", "kind": "solid", "width": 20, "height": 20, "color": "#ff0000",
            "position": {"x": 100, "y": 60}, "anchor": "center",
            "start": 0.0, "end": 1.0, "fade_in": 0.4, "fade_out": 0.4, "opacity": 1.0,
        }],
    }
    with oe.OverlayEngine(plain_clip, fade_spec) as engine:
        pixels = {frame: engine.composite_frame(frame, black)[60, 100].copy()
                  for frame in (0, 2, 5, 8, 9, 10)}

    def expected_red(alpha):
        blended = oe.apply_blend(np.zeros(3, np.float32), np.array([255.0, 0.0, 0.0], np.float32),
                                 np.float32(alpha), "normal")
        return np.clip(np.rint(blended), 0, 255).astype(np.uint8)

    assert np.array_equal(pixels[0], expected_red(0.0))
    assert np.array_equal(pixels[2], expected_red(0.5))
    assert np.array_equal(pixels[5], expected_red(1.0))
    assert np.array_equal(pixels[8], expected_red(0.5))
    assert np.array_equal(pixels[9], expected_red(0.25))
    assert np.array_equal(pixels[10], expected_red(0.0))

    scale_spec = {
        "layers": [{
            "id": "block", "kind": "solid", "width": 20, "height": 10, "scale": 2.0,
            "opacity": 0.5, "color": "#ffffff",
            "position": {"x": 100, "y": 60}, "anchor": "center",
        }],
    }
    with oe.OverlayEngine(plain_clip, scale_spec) as engine:
        scaled = engine.composite_frame(0, black)
    half_white = np.clip(np.rint(oe.apply_blend(np.zeros(3, np.float32),
                                                np.array([255.0, 255.0, 255.0], np.float32),
                                                np.float32(0.5), "normal")), 0, 255).astype(np.uint8)
    assert np.array_equal(scaled[60, 100], half_white)
    for row, col in [(60, 79), (60, 120), (49, 100), (70, 100)]:
        assert np.array_equal(scaled[row, col], [0, 0, 0])

    badge = tmp_path / "rot.png"
    image = np.zeros((20, 20, 4), np.uint8)
    image[:, :10] = [255, 0, 0, 255]
    image[:, 10:] = [0, 0, 255, 255]
    Image.fromarray(image).save(badge)
    rotation_spec = {
        "layers": [{
            "id": "rot", "kind": "image", "source": str(badge),
            "position": {"x": 100, "y": 60}, "anchor": "center", "rotation": 90.0,
        }],
    }
    with oe.OverlayEngine(plain_clip, rotation_spec) as engine:
        rotated = engine.composite_frame(0, black)
    # 90 degrees clockwise: the original left (red) half moves to the top half
    assert rotated[52, 100, 0] > 240 and rotated[52, 100, 2] < 15
    assert rotated[67, 100, 2] > 240 and rotated[67, 100, 0] < 15
    assert np.array_equal(rotated[60, 80], [0, 0, 0])
    assert np.array_equal(rotated[60, 112], [0, 0, 0])

    feather_spec = {
        "layers": [{
            "id": "feather", "kind": "rect", "width": 80, "height": 60, "color": "#ffffff",
            "position": {"x": 100, "y": 60}, "anchor": "center", "feather": 6.0,
        }],
    }
    sharp_spec = {
        "layers": [{
            "id": "sharp", "kind": "rect", "width": 80, "height": 60, "color": "#ffffff",
            "position": {"x": 100, "y": 60}, "anchor": "center",
        }],
    }
    with oe.OverlayEngine(plain_clip, feather_spec) as engine:
        feathered = engine.composite_frame(0, black)
    with oe.OverlayEngine(plain_clip, sharp_spec) as engine:
        sharp = engine.composite_frame(0, black)
    assert int(sharp[60, 100, 0]) == 255
    assert int(sharp[60, 142, 0]) == 0
    assert int(sharp[60, 59, 0]) == 0
    assert int(feathered[60, 100, 0]) == 255
    assert 0 < int(feathered[60, 142, 0]) < 255
    assert int(feathered[60, 142, 0]) > int(feathered[60, 146, 0]) > 0
    assert int(feathered[60, 160, 0]) == 0


def test_blend_modes_match_formulas(plain_clip):
    base = np.array([[100.0, 150.0, 200.0], [10.0, 250.0, 64.0]], np.float32)
    color = np.array([[200.0, 100.0, 50.0], [128.0, 128.0, 128.0]], np.float32)
    alpha = np.array([0.5, 0.25], np.float32)
    a = alpha[:, None]
    screen = 255.0 - (255.0 - base) * (255.0 - color) / 255.0
    expected = {
        "normal": base * (1.0 - a) + color * a,
        "screen": base * (1.0 - a) + screen * a,
        "add": base + color * a,
        "multiply": base * (1.0 - a) + (base * color / 255.0) * a,
    }
    for mode, formula in expected.items():
        got = oe.apply_blend(base, color, alpha, mode)
        assert np.allclose(got, np.clip(formula, 0.0, 255.0), atol=1e-4), mode
    saturated = oe.apply_blend(
        np.array([[250.0, 10.0, 0.0]], np.float32),
        np.array([[100.0, 0.0, 0.0]], np.float32),
        np.array([1.0], np.float32), "add",
    )
    assert saturated[0, 0] == 255.0 and saturated[0, 1] == 10.0
    for mode in oe.BLENDS:
        untouched = oe.apply_blend(base, color, np.zeros(2, np.float32), mode)
        assert np.allclose(untouched, base), mode

    base_frame = np.full((120, 200, 3), 80, np.uint8)
    color_hex = "#8040c0"
    color_rgb = np.array(oe.parse_color(color_hex), np.float32)
    for mode in oe.BLENDS:
        spec = {
            "layers": [{
                "id": "blend", "kind": "solid", "width": 16, "height": 16,
                "color": color_hex, "opacity": 0.5, "blend": mode,
                "position": {"x": 100, "y": 60}, "anchor": "center",
            }],
        }
        with oe.OverlayEngine(plain_clip, spec) as engine:
            out = engine.composite_frame(0, base_frame)
        blended = oe.apply_blend(np.full((1, 1, 3), 80.0, np.float32), color_rgb,
                                 np.float32(0.5), mode)
        expected_pixel = np.clip(np.rint(blended[0, 0]), 0, 255).astype(np.uint8)
        assert np.array_equal(out[60, 100], expected_pixel), mode
        assert np.array_equal(out[60, 120], [80, 80, 80]), mode


def test_region_blur_mosaic_and_solid_only_change_target(tmp_path, plain_clip):
    rng = np.random.default_rng(3)
    base = rng.integers(20, 230, size=(120, 200, 3), dtype=np.uint8)

    blur_spec = {
        "layers": [{
            "id": "soften", "kind": "blur", "width": 60, "height": 40, "strength": 6.0,
            "position": {"x": 100, "y": 60}, "anchor": "center",
        }],
    }
    with oe.OverlayEngine(plain_clip, blur_spec) as engine:
        blurred = engine.composite_frame(0, base)
    blur_mask = np.zeros((120, 200), bool)
    blur_mask[40:80, 70:130] = True
    assert np.array_equal(blurred[~blur_mask], base[~blur_mask])
    assert not np.array_equal(blurred[blur_mask], base[blur_mask])

    def roughness(image, rows, cols):
        crop = image[rows, cols].astype(np.float32)
        return float(np.abs(np.diff(crop, axis=1)).mean() + np.abs(np.diff(crop, axis=0)).mean())

    inner = (slice(46, 74), slice(76, 124))
    assert roughness(blurred, *inner) < roughness(base, *inner) * 0.7

    mosaic_spec = {
        "layers": [{
            "id": "pixels", "kind": "mosaic", "width": 64, "height": 48, "block": 8,
            "position": {"x": 64, "y": 48}, "anchor": "topleft",
        }],
    }
    with oe.OverlayEngine(plain_clip, mosaic_spec) as engine:
        pixelated = engine.composite_frame(0, base)
    mosaic_mask = np.zeros((120, 200), bool)
    mosaic_mask[48:96, 64:128] = True
    assert np.array_equal(pixelated[~mosaic_mask], base[~mosaic_mask])
    assert not np.array_equal(pixelated[mosaic_mask], base[mosaic_mask])
    for row in (48, 56, 88):
        for col in (64, 72, 120):
            cell = pixelated[row:row + 8, col:col + 8]
            assert (cell == cell[0, 0]).all(), (row, col)

    solid_spec = {
        "layers": [{
            "id": "cover", "kind": "solid", "width": 30, "height": 20, "color": "#12ab34",
            "position": {"x": 50, "y": 30}, "anchor": "topleft",
        }],
    }
    with oe.OverlayEngine(plain_clip, solid_spec) as engine:
        covered = engine.composite_frame(0, base)
    solid_mask = np.zeros((120, 200), bool)
    solid_mask[30:50, 50:80] = True
    assert np.array_equal(covered[~solid_mask], base[~solid_mask])
    assert np.all(covered[solid_mask] == np.array([18, 171, 52], np.uint8))


def test_radial_primitive_hard_and_soft_edges(plain_clip):
    black = np.zeros((120, 200, 3), np.uint8)
    hard_spec = {
        "layers": [{
            "id": "disc", "kind": "radial", "radius": 30.0, "softness": 0.0,
            "color": "#ffffff", "position": {"x": 100, "y": 60},
        }],
    }
    with oe.OverlayEngine(plain_clip, hard_spec) as engine:
        hard = engine.composite_frame(0, black)
    assert int(hard[60, 100, 0]) == 255
    assert int(hard[60, 128, 0]) == 255   # 28.5 px from the centre
    assert int(hard[60, 131, 0]) == 0     # 31.5 px from the centre
    assert int(hard[90, 100, 0]) == 0

    soft_spec = {
        "layers": [{
            "id": "glow", "kind": "radial", "radius": 30.0, "softness": 0.6,
            "color": "#ffffff", "position": {"x": 100, "y": 60},
        }],
    }
    with oe.OverlayEngine(plain_clip, soft_spec) as engine:
        soft = engine.composite_frame(0, black)
    assert int(soft[60, 100, 0]) == 255
    mid = int(soft[60, 116, 0])   # 15.5 px from the centre, inside the falloff
    outer = int(soft[60, 124, 0])  # 23.5 px from the centre
    assert 0 < outer < mid < 255
    assert int(soft[60, 132, 0]) == 0


def test_video_layer_with_alpha_plays_from_layer_start(tmp_path, plain_clip):
    clip = tmp_path / "overlay.mov"
    frames = []
    for color in ((255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255)):
        frame = np.zeros((24, 20, 4), np.uint8)
        frame[4:16, 4:16] = color
        frames.append(frame)
    _write_rgba_video(clip, frames, 10)
    info = oe.probe_video(clip)
    assert info["has_alpha"] is True
    spec = {
        "layers": [{
            "id": "flash", "kind": "video", "source": str(clip),
            "position": {"x": 20, "y": 25}, "anchor": "topleft",
            "start": 0.2, "end": 0.5,
        }],
    }
    base = np.zeros((120, 200, 3), np.uint8)
    with oe.OverlayEngine(plain_clip, spec) as engine:
        before = engine.composite_frame(1, base)  # t=0.1s, before the layer starts
        first = engine.composite_frame(2, base)   # t=0.2s, overlay frame 0 (red)
        second = engine.composite_frame(3, base)  # t=0.3s, overlay frame 1 (green)
        after = engine.composite_frame(5, base)   # t=0.5s, layer ended
    assert np.array_equal(before, base)
    assert np.array_equal(first[30, 26], [255, 0, 0])
    assert np.array_equal(first[20, 20], [0, 0, 0])  # transparent overlay pixel
    assert np.array_equal(second[30, 26], [0, 255, 0])
    assert np.array_equal(after, base)


def test_render_video_encodes_reports_and_exports_previews(tmp_path):
    source = tmp_path / "source.mp4"
    width, height, fps, count = 160, 96, 12, 10
    source_frames = []
    for index in range(count):
        frame = np.zeros((height, width, 3), np.uint8)
        frame[..., 0] = 20 + index * 5
        frame[..., 1] = 60
        frame[..., 2] = 120
        frame[40:56, 100:130] = [30, 180, 60]
        source_frames.append(frame)
    _write_video(source, source_frames, fps)

    layers_path = tmp_path / "layers.json"
    layers_doc = {
        "start_frame": 0, "end_frame": None, "fps": None,
        "layers": [{
            "id": "tag", "kind": "solid", "start": 0.0, "end": 0.5,
            "position": {"x": 10, "y": 10}, "anchor": "topleft",
            "width": 24, "height": 14, "color": "#ff8800", "opacity": 1.0,
        }],
    }
    layers_path.write_text(json.dumps(layers_doc), encoding="utf-8")
    output = tmp_path / "out.mp4"
    anchor_dir = tmp_path / "grid"
    report = oe.render_video(
        source, layers_path, output, preview_frames="0,5,7", anchor_check_dir=anchor_dir,
        audio="none",
    )
    assert output.is_file() and output.stat().st_size > 0
    assert report["status"] == "ok"
    assert (report["width"], report["height"]) == (width, height)
    assert report["fps"] == pytest.approx(fps, abs=1e-3)
    assert report["frame_range"] == [0, 9]
    assert report["frame_count"] == 10
    assert report["encoding"]["video_codec"] == "libx264"
    assert report["encoding"]["crf"] == 16
    assert report["encoding"]["preset"] == "medium"
    assert report["encoding"]["pix_fmt"] == "yuv420p"
    assert "-crf" in report["encoding"]["args"]
    assert "-preset" in report["encoding"]["args"]
    assert "-pix_fmt" in report["encoding"]["args"]
    assert "-an" in report["encoding"]["args"]
    assert report["dependency"]["numpy_fallback"] == "ncc"
    layer = report["layers"][0]
    assert layer["id"] == "tag" and layer["kind"] == "solid"
    assert layer["active_frames"] == [0, 5]
    assert layer["applied_frame_count"] == 6
    assert layer["active_seconds"] == [0.0, 0.5]
    assert layer["track"] is None

    info = oe.probe_video(output)
    assert (info["width"], info["height"]) == (width, height)
    assert info["fps"] == pytest.approx(fps, abs=0.05)
    decoded = _read_video_frames(output, width, height)
    assert len(decoded) == 10
    source_decoded = _read_video_frames(source, width, height)
    orange = np.array([255, 136, 0], np.int16)
    assert np.abs(decoded[0][14, 14].astype(np.int16) - orange).max() < 45
    assert np.abs(decoded[5][14, 14].astype(np.int16) - orange).max() < 45
    delta = np.abs(decoded[7][14, 14].astype(np.int16) - source_decoded[7][14, 14].astype(np.int16)).max()
    assert delta < 18

    previews = {item["frame"]: item["path"] for item in report["previews"]}
    assert set(previews) == {0, 5, 7}
    for frame, path in previews.items():
        assert Path(path).is_file()
        array = np.asarray(Image.open(path).convert("RGB"))
        assert array.shape == (height, width, 3)
    preview0 = np.asarray(Image.open(previews[0]).convert("RGB"))
    preview5 = np.asarray(Image.open(previews[5]).convert("RGB"))
    preview7 = np.asarray(Image.open(previews[7]).convert("RGB"))
    assert np.array_equal(preview0[12, 12], np.array([255, 136, 0], np.uint8))
    assert np.array_equal(preview0[5, 5], source_decoded[0][5, 5])
    assert np.array_equal(preview5[12, 12], np.array([255, 136, 0], np.uint8))
    assert np.array_equal(preview5[5, 5], source_decoded[5][5, 5])
    assert np.array_equal(preview7, source_decoded[7])

    assert report["anchor_checks"], "anchor check images should still be written without tracked layers"
    for item in report["anchor_checks"]:
        assert Path(item["path"]).is_file()
        array = np.asarray(Image.open(item["path"]).convert("RGB"))
        assert array.shape == (height, width, 3)
        assert ((array[..., 1] > 170) & (array[..., 2] > 170) & (array[..., 0] < 140)).any()


def test_missing_tracking_dependency_returns_payload_without_installing(tmp_path, monkeypatch, capsys):
    source = tmp_path / "src.mp4"
    _write_video(source, [_make_texture(96, 64, seed=2)] * 5, 10)
    document = {
        "layers": [{
            "id": "follow", "kind": "solid", "width": 8, "height": 8, "color": "#ff0000",
            "position": {"track": {
                "anchors": [{"frame": 0, "x": 40, "y": 30}, {"frame": 4, "x": 44, "y": 32}],
                "backend": "auto", "on_missing": "ask", "patch_px": 24, "search_px": 24,
            }},
        }],
    }
    layers_path = tmp_path / "layers.json"
    layers_path.write_text(json.dumps(document), encoding="utf-8")
    output = tmp_path / "out.mp4"
    monkeypatch.setattr(overlay_track, "_opencv", lambda: None)

    recorded = []
    real_popen = subprocess.Popen
    real_run = subprocess.run

    def recording_popen(args, *rest, **kwargs):
        recorded.append([str(part) for part in (args if isinstance(args, (list, tuple)) else [args])])
        return real_popen(args, *rest, **kwargs)

    def recording_run(args, *rest, **kwargs):
        recorded.append([str(part) for part in (args if isinstance(args, (list, tuple)) else [args])])
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    monkeypatch.setattr(subprocess, "run", recording_run)

    code = oe.main(["--source", str(source), "--layers", str(layers_path), "--output", str(output)])
    captured = capsys.readouterr()
    assert code == 3
    payload = json.loads(captured.out)
    assert payload["status"] == "needs_dependency"
    assert payload["missing"] == overlay_track.OPENCV_PACKAGE
    assert payload["auto_install"] is False
    assert payload["options"] == ["install", "fallback_numpy"]
    assert payload["fallback"] == {"backend": "ncc", "on_missing": "fallback"}
    assert payload["question"] and payload["install_command"] and payload["python"]
    assert not output.exists()
    assert recorded, "FFmpeg/FFprobe probing should still have run before the dependency check"
    for argv in recorded:
        joined = " ".join(argv).lower()
        assert "pip" not in joined and "install" not in joined, argv

    # fallback mode continues with the pure numpy backend and still installs nothing
    document["layers"][0]["position"]["track"]["on_missing"] = "fallback"
    layers_path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    monkeypatch.setattr(subprocess, "run", real_run)
    report = oe.render_video(source, layers_path, output, on_missing="fallback")
    assert report["layers"][0]["track"]["backend"] == "ncc"
    assert output.is_file()


def test_actionable_errors_for_missing_and_opaque_materials(tmp_path, plain_clip):
    spec = {"layers": [{"id": "missing", "kind": "image", "source": str(tmp_path / "nope.png")}]}
    with pytest.raises(oe.OverlayError) as exc:
        oe.OverlayEngine(plain_clip, spec)
    assert "not found" in str(exc.value)

    opaque_png = tmp_path / "opaque.png"
    Image.fromarray(np.full((8, 8, 3), 120, np.uint8)).save(opaque_png)
    spec = {"layers": [{"id": "opaque", "kind": "image", "source": str(opaque_png)}]}
    with pytest.raises(oe.OverlayError) as exc:
        oe.OverlayEngine(plain_clip, spec)
    assert "alpha" in str(exc.value)

    opaque_video = tmp_path / "opaque.mp4"
    _write_video(opaque_video, _constant_frames((10, 20, 30), 64, 48, 3), 10)
    spec = {"layers": [{"id": "clip", "kind": "video", "source": str(opaque_video)}]}
    with pytest.raises(oe.OverlayError) as exc:
        oe.OverlayEngine(plain_clip, spec)
    assert "alpha" in str(exc.value)

    spec = {"layers": [{"id": "oob", "kind": "solid", "width": 8, "height": 8,
                        "position": {"track": {"anchors": [{"frame": 0, "x": 999, "y": 10}],
                                               "backend": "ncc"}}}]}
    with pytest.raises(oe.OverlayError) as exc:
        oe.OverlayEngine(plain_clip, spec)
    assert "outside" in str(exc.value)


def test_engine_source_static_constraints():
    source_text = (SCRIPTS_DIR / "overlay_engine.py").read_text(encoding="utf-8")
    lowered = source_text.lower()
    assert not re.search(r"^\s*(?:import|from)\s+cv2\b", source_text, re.M)
    assert "cv2" not in source_text
    assert "pip install" not in lowered
    assert "python -m pip" not in lowered
    assert "hwaccel" not in lowered
    assert "akira" not in lowered
    assert not re.search(r"/(?:Users|home)/", source_text)
    assert not re.search(r"\b[A-Za-z]:[\\/]", source_text)
    assert "import overlay_track" in source_text
    assert "ffmpeg_path" in source_text and "ffprobe_path" in source_text
    assert "subprocess" in source_text


def _add_sine_audio(path, seconds=1.0):
    """Mux a sine tone into `path` so a source with audio exists for the copy tests."""
    ff = _ffmpeg()
    temporary = path.with_name(path.stem + ".audio.mp4")
    command = [
        ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-shortest",
        str(temporary),
    ]
    process = subprocess.run(command, capture_output=True, text=True)
    assert process.returncode == 0, process.stderr[-400:]
    temporary.replace(path)
    return path


def _audio_stream_count(path):
    ffprobe, _ = ffmpeg_locator.ffprobe_path()
    if not ffprobe:
        pytest.skip("ffprobe is unavailable on this machine")
    process = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    assert process.returncode == 0, process.stderr[-300:]
    return len(json.loads(process.stdout or "{}").get("streams") or [])


def test_source_audio_is_stream_copied(tmp_path):
    width, height, fps, count = 64, 48, 20, 10
    source = _write_video(tmp_path / "src.mp4", _constant_frames((30, 60, 90), width, height, count), fps)
    _add_sine_audio(source, seconds=count / fps)
    assert _audio_stream_count(source) == 1

    layers_path = tmp_path / "layers.json"
    layers_path.write_text(json.dumps({"layers": [{
        "id": "tag", "kind": "solid", "start": 0.0, "end": 0.5,
        "position": {"x": 4, "y": 4}, "anchor": "topleft",
        "width": 10, "height": 8, "color": "#ff8800",
    }]}), encoding="utf-8")

    report = oe.render_video(source, layers_path, tmp_path / "out.mp4")
    assert report["encoding"]["audio"] == "copy"
    assert report["encoding"]["audio_requested"] == "copy"
    assert "-c:a" in report["encoding"]["args"] and "copy" in report["encoding"]["args"]
    assert _audio_stream_count(tmp_path / "out.mp4") == 1


def test_audio_none_drops_the_stream(tmp_path):
    width, height, fps, count = 64, 48, 20, 10
    source = _write_video(tmp_path / "src.mp4", _constant_frames((30, 60, 90), width, height, count), fps)
    _add_sine_audio(source, seconds=count / fps)
    layers_path = tmp_path / "layers.json"
    layers_path.write_text(json.dumps({"layers": [{
        "id": "tag", "kind": "solid", "position": {"x": 4, "y": 4}, "anchor": "topleft",
        "width": 10, "height": 8, "color": "#ff8800",
    }]}), encoding="utf-8")

    report = oe.render_video(source, layers_path, tmp_path / "out.mp4", audio="none")
    assert report["encoding"]["audio"] == "none"
    assert _audio_stream_count(tmp_path / "out.mp4") == 0


def test_budget_stops_the_render_and_reports_where_to_continue(tmp_path):
    width, height, fps, count = 64, 48, 20, 12
    source = _write_video(tmp_path / "src.mp4", _constant_frames((10, 20, 30), width, height, count), fps)
    layers_path = tmp_path / "layers.json"
    layers_path.write_text(json.dumps({"start_frame": 0, "end_frame": 11, "layers": [{
        "id": "tag", "kind": "solid", "position": {"x": 4, "y": 4}, "anchor": "topleft",
        "width": 10, "height": 8, "color": "#ff8800",
    }]}), encoding="utf-8")

    output = tmp_path / "out.mp4"
    report = oe.render_video(source, layers_path, output, budget_s=0.0, preview_frames="0,11")
    assert output.is_file()
    assert report["truncated"] is True
    assert report["frame_count"] >= 1
    assert report["next_start_frame"] == report["frame_range"][1] + 1
    assert report["budget_seconds"] == 0.0
    assert report["missing_previews"] == [11]
    decoded = _read_video_frames(output, width, height)
    assert len(decoded) == report["frame_count"]


def test_budget_rejects_a_negative_value(tmp_path):
    width, height, fps = 32, 24, 20
    source = _write_video(tmp_path / "src.mp4", _constant_frames((5, 5, 5), width, height, 4), fps)
    layers_path = tmp_path / "layers.json"
    layers_path.write_text(json.dumps({"layers": [{
        "id": "tag", "kind": "solid", "position": {"x": 1, "y": 1}, "anchor": "topleft",
        "width": 4, "height": 4, "color": "#ffffff",
    }]}), encoding="utf-8")
    with pytest.raises(oe.OverlayError):
        oe.render_video(source, layers_path, tmp_path / "out.mp4", budget_s=-1)
    with pytest.raises(oe.OverlayError):
        oe.render_video(source, layers_path, tmp_path / "out.mp4", audio="keep")
