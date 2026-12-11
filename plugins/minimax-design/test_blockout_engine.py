# -*- coding: utf-8 -*-
"""Regression tests for the cross-platform high-speed blockout engine & intermediate cleanup."""

import hashlib
import math
from pathlib import Path
import sys

import numpy as np
from PIL import Image
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent / "skills" / "camera-movement" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import blockout_primitives as bp
import blockout_engine as be


def _psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = float(np.mean((a.astype(np.float32) - b.astype(np.float32)) ** 2))
    if mse < 1e-12:
        return 99.9
    return 10.0 * math.log10((255.0 * 255.0) / mse)


def _cpu_add_glow(rgb: np.ndarray, vp: np.ndarray, glow: be.GlowSpec) -> np.ndarray:
    h, w = rgb.shape[:2]
    v = vp @ np.array([glow.point[0], glow.point[1], glow.point[2], 1.0], dtype=np.float32)
    if v[3] <= 1e-6:
        return rgb
    ndc = v[:3] / v[3]
    cx = (float(ndc[0]) * 0.5 + 0.5) * w
    cy = (1.0 - (float(ndc[1]) * 0.5 + 0.5)) * h
    yy, xx = np.mgrid[0:h, 0:w]
    d2 = (xx - cx) ** 2 + (yy - cy) ** 2
    a = glow.strength * (
        glow.w0 * np.exp(-d2 / (2.0 * glow.r0 ** 2)) + glow.w1 * np.exp(-d2 / (2.0 * glow.r1 ** 2))
    )
    col = np.array(glow.color, dtype=np.float32) * 255.0
    out = np.clip(rgb.astype(np.float32) * (1.0 + glow.boost * a[..., None]) + col * (glow.add_gain * a[..., None]), 0, 255)
    return out.astype(np.uint8)


def test_instanced_shading_and_gpu_glow_match_reference():
    ren = be.FastBlockoutRenderer(320, 180)
    try:
        # Build identical geometry via legacy list AND instanced SceneBuilder
        static_sb = bp.SceneBuilder(ren.groups)
        static_sb.box((0.0, 0.0, -0.1), (3.0, 3.0, 0.1), (0.35, 0.32, 0.30))
        ren.set_static(static_sb)

        pose = bp.mkpose(
            hip=(0, 0, 0.9), shoulder=(0.04, 0, 1.35), head=(0.06, 0, 1.6),
            hand_l=(0.25, 0.2, 1.05), hand_r=(0.25, -0.2, 1.05),
            foot_l=(0, 0.14, 0.06), foot_r=(0, -0.14, 0.06),
        )
        pal = {"top": (0.7, 0.25, 0.25), "bottom": (0.2, 0.25, 0.35), "hair": (0.12, 0.10, 0.10), "ears": True}

        sb = bp.SceneBuilder(ren.groups)
        bp.actor(sb, (0.0, 0.0, 0.0), 25.0, pose, pal, head_yaw=-20.0, name="hero")
        sb.boxes_batch(
            np.array([[0.6, 0.4, 1.2], [-0.5, 0.3, 1.4]], dtype=np.float32),
            np.array([[0.06, 0.04, 0.01], [0.05, 0.05, 0.01]], dtype=np.float32),
            np.array([[1.0, 0.8, 0.2], [0.2, 0.8, 1.0]], dtype=np.float32),
            yaws_rad=np.array([0.4, 1.2], dtype=np.float32),
            group="confetti",
            unlit=True,
        )

        legacy = []
        bp.actor(legacy, (0.0, 0.0, 0.0), 25.0, pose, pal, head_yaw=-20.0)
        for p, s, c, yaw in (
            ((0.6, 0.4, 1.2), (0.06, 0.04, 0.01), (1.0, 0.8, 0.2), math.degrees(0.4)),
            ((-0.5, 0.3, 1.4), (0.05, 0.05, 0.01), (0.2, 0.8, 1.0), math.degrees(1.2)),
        ):
            bp.box(legacy, p, s, c, basis=bp.basis_of(yaw), unlit=True, group="confetti")

        eye, tgt, fov = (2.8, -1.2, 1.4), (0.0, 0.0, 1.0), 46.0
        state = {"room": (0.78, 0.72, 0.66), "confetti": 0.9}

        f_inst = ren.render(sb, eye, tgt, fov, light_state=state, copy_output=True)
        f_leg = ren.render(legacy, eye, tgt, fov, light_state=state, copy_output=True)
        assert _psnr(f_inst, f_leg) > 48.0

        # Validate GPU glow pixel accuracy against exact CPU 2-Gaussian reference
        glow = be.GlowSpec((0.35, 0.1, 1.15), strength=0.65)
        f_gpu_glow = ren.render(sb, eye, tgt, fov, light_state=state, glows=(glow,), copy_output=True)
        vp = be.view_projection(eye, tgt, fov, 320, 180)
        f_cpu_glow = _cpu_add_glow(f_inst, vp, glow)
        assert _psnr(f_gpu_glow, f_cpu_glow) > 50.0
    finally:
        ren.release()


def test_landmark_framing_and_gpu_depth_occlusion():
    ren = be.FastBlockoutRenderer(320, 180)
    try:
        sb = bp.SceneBuilder(ren.groups)
        # Put an occluder wall at x=1.5 blocking the hidden target at x=0.0, y=0.0
        sb.box((1.5, 0.0, 0.0), (0.08, 0.6, 2.0), (0.5, 0.5, 0.5))
        sb.ball((0.0, 1.1, 1.0), 0.12, (0.9, 0.2, 0.2))
        sb.mark("visible_ball", (0.0, 1.1, 1.0))
        sb.mark("hidden_behind_wall", (0.0, 0.0, 1.0))
        sb.mark("behind_cam", (5.0, 0.0, 1.0))

        ren.render(sb, (3.2, 0.4, 1.0), (0.0, 0.4, 1.0), 52.0)
        tele = ren.inspect_landmarks(sb.landmarks)
        assert tele["visible_ball"]["in_frame"] is True
        assert tele["visible_ball"]["occluded"] is False
        assert tele["hidden_behind_wall"]["in_frame"] is True
        assert tele["hidden_behind_wall"]["occluded"] is True
        assert tele["behind_cam"]["in_frame"] is False
        assert tele["behind_cam"]["behind_camera"] is True
    finally:
        ren.release()


def test_incremental_shot_cache_concat_and_automatic_cleanup(tmp_path):
    ren = be.FastBlockoutRenderer(320, 180)
    hud = be.CachedHUD(320, 180, bar_width=290)
    mm = be.CachedMinimap(96, 96, scale=10.0)
    mm.rect(-2, -2, 2, 2, fill=(30, 34, 42), outline=(120, 125, 135))
    try:
        static_sb = bp.SceneBuilder(ren.groups)
        static_sb.box((0, 0, -0.1), (3, 3, 0.1), (0.3, 0.3, 0.35))
        ren.set_static(static_sb)

        sb = bp.SceneBuilder(ren.groups)
        shots = [
            (0.0, 1.0, "S1-01 开场"),
            (1.0, 2.0, "S1-02 推进"),
            (2.0, 3.0, "S1-03 定格"),
        ]
        shift = [0.0]

        def render_at(t: float):
            sb.clear()
            x = shift[0] if t < 1.0 else 0.0
            sb.ball((x, 0.0, 0.6 + 0.1 * math.sin(t * 3.0)), 0.25, (0.85, 0.4, 0.3))
            eye = (2.6, -0.8 + 0.2 * t, 1.1)
            tgt = (x, 0.0, 0.6)
            frame = ren.render(sb, eye, tgt, 45.0, light_state={"room": (0.9, 0.88, 0.85)})
            lbl = next((lb for a, b, lb in shots if a <= t < b), shots[-1][2])
            hud.composite(frame, "测试场", t, 3.0, lbl, "Test Subtitle")
            mm.composite(frame, eye, tgt, 45.0, [("A", (x, 0.0), (220, 80, 80))])
            return frame

        def sig_fn(sr: be.ShotRange) -> str:
            h = hashlib.sha256()
            h.update(f"{sr.index}:{shift[0] if sr.index == 0 else 0.0}".encode())
            return h.hexdigest()

        # Drop a few draft intermediates to prove auto_clean_intermediates removes them
        (tmp_path / ".blockout_check.jpg").write_bytes(b"draft")
        legacy_dir = tmp_path / "检查帧"
        legacy_dir.mkdir()
        (legacy_dir / "scene1_00.00s.png").write_bytes(b"png")
        script_file = tmp_path / "previs_demo.py"
        script_file.write_text("# keep me\n", encoding="utf-8")

        out_mp4 = tmp_path / "demo_白模预演.mp4"
        check_jpg = tmp_path / "demo_白模镜头检查.jpg"

        # 1. Cold incremental render
        r1 = be.render_video(
            render_at, out_mp4, width=320, height=180, fps=12, duration=3.0,
            shots=shots, check_times=[0.2, 1.5, 2.5], contact_path=check_jpg,
            shot_signature_fn=sig_fn,
        )
        assert out_mp4.is_file() and check_jpg.is_file()
        assert r1["frames"] == 36
        assert r1["shots_rendered"] == [0, 1, 2]
        assert r1["shots_reused"] == []
        # Draft check sheet & legacy 检查帧/ auto-cleaned, while cache & final sheet kept
        assert not (tmp_path / ".blockout_check.jpg").exists()
        assert not legacy_dir.exists()
        assert (tmp_path / ".blockout_cache").is_dir()

        # 2. Modify ONLY Shot 0 and re-render -> Shots 1 & 2 MUST be stream-copied!
        shift[0] = 0.4
        r2 = be.render_video(
            render_at, out_mp4, width=320, height=180, fps=12, duration=3.0,
            shots=shots, check_times=[0.2, 1.5, 2.5], contact_path=check_jpg,
            shot_signature_fn=sig_fn,
        )
        assert r2["mode"] == "incremental_concat"
        assert r2["shots_rendered"] == [0]
        assert r2["shots_reused"] == [1, 2]
        assert r2["frames"] == 36

        # Verify actual decoded MP4 frame count via PyAV
        import av
        with av.open(str(out_mp4)) as container:
            decoded = sum(1 for _ in container.decode(video=0))
        assert decoded == 36

        # 3. Final cleanup removes .blockout_cache & verification contact sheet, keeps MP4 & script
        cleaned = be.cleanup_blockout_intermediates(tmp_path)
        assert cleaned["removed_count"] >= 2
        assert not (tmp_path / ".blockout_cache").exists()
        assert not check_jpg.exists()
        assert out_mp4.is_file()
        assert script_file.is_file()
    finally:
        ren.release()


def test_pack_images_respects_max_side_cap(tmp_path):
    imgs = []
    for idx, size in enumerate(((1600, 900), (900, 1600), (1200, 1200), (1400, 800))):
        p = tmp_path / f"ref_{idx}.jpg"
        Image.new("RGB", size, (40 + idx * 45, 90, 140)).save(p, format="JPEG", quality=85)
        imgs.append((f"@图片{idx + 1} 参考", p))
    out = tmp_path / "sheet.jpg"
    info = be.pack_images_contact_sheet(imgs, out, cols=2, max_side=1600)
    assert out.is_file()
    assert info["count"] == 4
    assert info["width"] <= 1600 and info["height"] <= 1600
