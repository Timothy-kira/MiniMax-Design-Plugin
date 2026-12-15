# -*- coding: utf-8 -*-
"""Cross-platform high-speed GPU blockout (白模预演) rendering, contact-sheet & caching engine.

Works across Windows (Intel / AMD / NVIDIA), macOS (Apple Silicon & Intel), and Linux
(GLX / headless EGL) with zero loss of visual fidelity:

- Pass 1 (OpenGL 3.3 Core): Static environment VBO uploaded ONCE + GPU-instanced unit
  primitives (BOX / CYL / TAPER / BALL) + vectorized dynamic custom meshes + uniform-driven
  lighting groups (no per-frame CPU mesh/normal recomputation).
- Pass 2 (GPU Post-Pass): Free GPU Y-flip + analytical multi-source screen-space glow
  (matches 2-Gaussian CPU glow pixel-for-pixel in ~0.1 ms instead of ~166 ms) + optional
  depth-buffer Depth-of-Field.
- Cached HUD, cached subtitles, and cached static minimap base composited directly into a
  pre-allocated numpy frame buffer.
- Direct in-memory contact sheets capped to ``<= 1920 px`` (avoids host resize/re-encode
  overhead and eliminates intermediate PNGs / separate montage scripts) + 3D->2D camera
  framing & GPU depth-buffer occlusion telemetry.
- Async pipelined H.264 encoder with automatic cross-platform encoder benchmarking +
  automatic per-shot incremental segment cache with verified ``ffmpeg -f concat -c copy``
  lossless splicing + on-the-fly check-sheet capture (zero post-render video decoding).
- Built-in multi-threaded ``pack-images`` CLI for inspecting multiple local reference images
  in a single read.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterable, Mapping, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# Allow direct CLI execution as well as import from caller scripts
_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from blockout_primitives import (  # noqa: E402
    GroupTable,
    INSTANCE_FLOATS,
    MAX_GROUPS,
    SceneBuilder,
    UNIT_FLAT_BUFFERS,
    pack_legacy_items,
    vec,
)

# ---------------------------------------------------------------- Cross-platform helpers
def find_cjk_font() -> str | None:
    """Locate a readable CJK-capable TrueType/OpenType font across Windows, macOS, Linux."""
    env_font = os.environ.get("MINIMAX_BLOCKOUT_FONT")
    if env_font and Path(env_font).is_file():
        return env_font
    candidates: list[str] = []
    if sys.platform == "win32":
        windir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        candidates = [
            str(windir / "msyh.ttc"),
            str(windir / "msyhbd.ttc"),
            str(windir / "simhei.ttf"),
            str(windir / "meiryo.ttc"),
            str(windir / "arial.ttf"),
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/Supplemental/Songti.ttc",
            "/Library/Fonts/Arial Unicode.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
        ]
    else:
        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_path = find_cjk_font()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def find_ffmpeg() -> str | None:
    exe = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _cache_root() -> Path:
    override = os.environ.get("MINIMAX_DESIGN_CACHE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".minimax-design"


def _encoder_cache_path() -> Path:
    return _cache_root() / "blockout-encoder-cache.json"


# ---------------------------------------------------------------- Camera math
def look_at_matrix(eye: Sequence[float], target: Sequence[float], up: Sequence[float] = (0.0, 0.0, 1.0)) -> np.ndarray:
    e = np.asarray(eye, dtype=np.float32)
    t = np.asarray(target, dtype=np.float32)
    u = np.asarray(up, dtype=np.float32)
    forward = t - e
    fl = float(np.linalg.norm(forward))
    if fl < 1e-7:
        forward = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    else:
        forward /= fl
    side = np.cross(forward, u)
    sl = float(np.linalg.norm(side))
    if sl < 1e-5:
        alt_up = np.array([0.0, 1.0, 0.0], dtype=np.float32) if abs(forward[2]) > 0.9 else np.array([0.0, 0.0, 1.0], dtype=np.float32)
        side = np.cross(forward, alt_up)
        sl = max(float(np.linalg.norm(side)), 1e-7)
    side /= sl
    cam_up = np.cross(side, forward)
    m = np.eye(4, dtype=np.float32)
    m[0, :3] = side
    m[1, :3] = cam_up
    m[2, :3] = -forward
    m[:3, 3] = -m[:3, :3] @ e
    return m


def perspective_matrix(fov_deg: float, aspect: float, near: float = 0.03, far: float = 1000.0) -> np.ndarray:
    f = 1.0 / math.tan(math.radians(float(fov_deg)) * 0.5)
    m = np.zeros((4, 4), dtype=np.float32)
    m[0, 0] = f / float(aspect)
    m[1, 1] = f
    m[2, 2] = (far + near) / (near - far)
    m[2, 3] = (2.0 * far * near) / (near - far)
    m[3, 2] = -1.0
    return m


def view_projection(
    eye: Sequence[float],
    target: Sequence[float],
    fov_deg: float,
    width: int,
    height: int,
    up: Sequence[float] = (0.0, 0.0, 1.0),
    near: float = 0.03,
    far: float = 1000.0,
) -> np.ndarray:
    return (perspective_matrix(fov_deg, width / float(height), near, far) @ look_at_matrix(eye, target, up)).astype(np.float32)


# ---------------------------------------------------------------- Glow & light specs
@dataclass(frozen=True)
class GlowSpec:
    """Screen-space analytical 2-Gaussian glow matching CPU ``add_glow`` pixel-for-pixel."""

    point: tuple[float, float, float]
    strength: float
    color: tuple[float, float, float] = (1.0, 176.0 / 255.0, 92.0 / 255.0)
    r0: float = 150.0
    w0: float = 0.75
    r1: float = 420.0
    w1: float = 0.45
    boost: float = 0.55
    add_gain: float = 0.42


# ---------------------------------------------------------------- OpenGL 3.30 Core Shaders
_MESH_VERT = """
#version 330 core
uniform mat4 u_vp;
uniform vec3 u_light_dir;
uniform float u_ambient;
uniform float u_diffuse;
uniform vec3 u_group_tint[16];
in vec3 in_pos;
in vec3 in_normal;
in vec3 in_color;
in float in_group;
in float in_unlit;
out vec3 v_color;
void main() {
    int gid = clamp(int(in_group + 0.5), 0, 15);
    vec3 tint = u_group_tint[gid];
    float n_len = length(in_normal);
    vec3 n = n_len > 1e-7 ? (in_normal / n_len) : vec3(0.0, 0.0, 1.0);
    float lit = u_ambient + u_diffuse * max(0.0, dot(n, u_light_dir));
    float shade = mix(lit, 1.0, in_unlit);
    v_color = in_color * tint * shade;
    gl_Position = u_vp * vec4(in_pos, 1.0);
}
"""

_INST_VERT = """
#version 330 core
uniform mat4 u_vp;
uniform vec3 u_light_dir;
uniform float u_ambient;
uniform float u_diffuse;
uniform vec3 u_group_tint[16];
in vec3 in_pos;
in vec3 in_normal;
in vec3 in_m0;
in vec3 in_m1;
in vec3 in_m2;
in vec3 in_t;
in vec3 in_color;
in float in_group;
in float in_unlit;
out vec3 v_color;
void main() {
    vec3 world_pos = in_m0 * in_pos.x + in_m1 * in_pos.y + in_m2 * in_pos.z + in_t;
    vec3 c0 = cross(in_m1, in_m2);
    vec3 c1 = cross(in_m2, in_m0);
    vec3 c2 = cross(in_m0, in_m1);
    float det_sign = dot(in_m0, c0) < 0.0 ? -1.0 : 1.0;
    vec3 n_raw = (c0 * in_normal.x + c1 * in_normal.y + c2 * in_normal.z) * det_sign;
    float n_len = length(n_raw);
    vec3 n_world = n_len > 1e-7 ? (n_raw / n_len) : vec3(0.0, 0.0, 1.0);
    int gid = clamp(int(in_group + 0.5), 0, 15);
    vec3 tint = u_group_tint[gid];
    float lit = u_ambient + u_diffuse * max(0.0, dot(n_world, u_light_dir));
    float shade = mix(lit, 1.0, in_unlit);
    v_color = in_color * tint * shade;
    gl_Position = u_vp * vec4(world_pos, 1.0);
}
"""

_SOLID_FRAG = """
#version 330 core
in vec3 v_color;
out vec4 f_color;
void main() {
    f_color = vec4(clamp(v_color, 0.0, 1.0), 1.0);
}
"""

_POST_VERT = """
#version 330 core
in vec2 in_pos;
out vec2 v_uv;
void main() {
    v_uv = in_pos * 0.5 + 0.5;
    gl_Position = vec4(in_pos, 0.0, 1.0);
}
"""

_POST_FRAG = """
#version 330 core
uniform sampler2D u_color_tex;
uniform sampler2D u_depth_tex;
uniform vec2 u_size;
uniform int u_glow_count;
uniform vec4 u_glow_xy_str_boost[8];   // (cx, cy, strength, boost)
uniform vec4 u_glow_col_add[8];        // (r, g, b, add_gain)
uniform vec4 u_glow_radii[8];          // (inv_2r0sq, w0, inv_2r1sq, w1)
uniform float u_focus_dist;
uniform float u_dof_strength;
uniform float u_dof_range;
uniform float u_near;
uniform float u_far;
in vec2 v_uv;
out vec4 f_color;

float linear_depth(float z_ndc) {
    float z = z_ndc * 2.0 - 1.0;
    return (2.0 * u_near * u_far) / (u_far + u_near - z * (u_far - u_near));
}

void main() {
    // Flip Y on GPU so readback is already top-down (row 0 = top of frame)
    vec2 suv = vec2(v_uv.x, 1.0 - v_uv.y);
    vec3 rgb = texture(u_color_tex, suv).rgb;

    if (u_focus_dist > 0.0 && u_dof_strength > 0.001) {
        float d = linear_depth(texture(u_depth_tex, suv).r);
        float coc = clamp(abs(d - u_focus_dist) / max(u_dof_range, 0.1), 0.0, 1.0) * u_dof_strength;
        if (coc > 0.01) {
            vec2 px = (coc * 6.0) / u_size;
            vec3 acc = rgb * 2.0;
            float wsum = 2.0;
            // 12-tap Poisson disc for clean, artifact-free bokeh
            vec2 taps[12] = vec2[12](
                vec2(-0.326, -0.406), vec2(-0.840, -0.074), vec2(-0.696,  0.457),
                vec2(-0.203,  0.621), vec2( 0.962, -0.195), vec2( 0.473, -0.480),
                vec2( 0.519,  0.767), vec2( 0.185, -0.893), vec2( 0.507,  0.064),
                vec2( 0.896,  0.412), vec2(-0.322, -0.933), vec2(-0.792, -0.598)
            );
            for (int i = 0; i < 12; ++i) {
                acc += texture(u_color_tex, clamp(suv + taps[i] * px, vec2(0.0), vec2(1.0))).rgb;
                wsum += 1.0;
            }
            rgb = acc / wsum;
        }
    }

    if (u_glow_count > 0) {
        // gl_FragCoord.xy - 0.5 is exact top-down pixel coordinate (xx, yy) matching CPU mgrid
        vec2 fp = gl_FragCoord.xy - vec2(0.5);
        for (int i = 0; i < u_glow_count; ++i) {
            vec4 p = u_glow_xy_str_boost[i];
            vec4 c = u_glow_col_add[i];
            vec4 r = u_glow_radii[i];
            vec2 dd = fp - p.xy;
            float d2 = dot(dd, dd);
            float a = p.z * (r.y * exp(-d2 * r.x) + r.w * exp(-d2 * r.z));
            rgb = clamp(rgb * (1.0 + p.w * a) + c.rgb * (c.a * a), 0.0, 1.0);
        }
    }
    f_color = vec4(clamp(rgb, 0.0, 1.0), 1.0);
}
"""


def create_gl_context():
    """Create a cross-platform standalone OpenGL 3.3 Core context (Windows / macOS / Linux)."""
    try:
        import moderngl
    except ImportError as exc:
        raise RuntimeError(
            "White-model GPU rendering requires 'moderngl'. Install with: pip install moderngl numpy pillow"
        ) from exc

    errors: list[str] = []
    # Default backend works on Windows (WGL), macOS (CGL/Metal OpenGL 3.3 Core), Linux (GLX)
    try:
        return moderngl.create_standalone_context(require=330)
    except Exception as exc:
        errors.append(f"default: {exc}")
    # Headless Linux fallback: EGL
    if sys.platform.startswith("linux"):
        for backend in ("egl", "osmesa"):
            try:
                return moderngl.create_standalone_context(backend=backend, require=330)
            except Exception as exc:
                errors.append(f"{backend}: {exc}")
    raise RuntimeError(f"Unable to create OpenGL 3.3 Core standalone context ({'; '.join(errors)})")


# ---------------------------------------------------------------- FastBlockoutRenderer
class FastBlockoutRenderer:
    """High-speed OpenGL 3.3 Core renderer with static VBO caching, GPU instancing & GPU glow."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        light_dir: Sequence[float] = (0.25, -0.35, 0.90),
        ambient: float = 0.50,
        diffuse: float = 0.50,
        groups: GroupTable | None = None,
        near: float = 0.03,
        far: float = 1000.0,
    ):
        import moderngl

        self.width = int(width)
        self.height = int(height)
        self.near = float(near)
        self.far = float(far)
        self.ambient = float(ambient)
        self.diffuse = float(diffuse)
        self.groups = groups if groups is not None else GroupTable()
        ld = np.asarray(light_dir, dtype=np.float32)
        ld = ld / max(float(np.linalg.norm(ld)), 1e-7)
        self.light_dir = ld

        self.ctx = create_gl_context()
        self.ctx.enable(moderngl.DEPTH_TEST)

        # Pass 1 FBO (standard OpenGL bottom-up scene render + depth texture for DoF & occlusion)
        self._scene_color = self.ctx.texture((self.width, self.height), 3)
        self._scene_color.filter = (moderngl.LINEAR, moderngl.LINEAR)
        self._scene_color.repeat_x = False
        self._scene_color.repeat_y = False
        self._scene_depth = self.ctx.depth_texture((self.width, self.height))
        self._scene_depth.filter = (moderngl.NEAREST, moderngl.NEAREST)
        self._scene_fbo = self.ctx.framebuffer(color_attachments=[self._scene_color], depth_attachment=self._scene_depth)

        # Pass 2 FBO (top-down RGB output after GPU Y-flip + glow + optional DoF)
        self._out_rb = self.ctx.renderbuffer((self.width, self.height), 3)
        self._out_fbo = self.ctx.framebuffer(color_attachments=[self._out_rb])

        # Programs
        self._mesh_prog = self.ctx.program(vertex_shader=_MESH_VERT, fragment_shader=_SOLID_FRAG)
        self._inst_prog = self.ctx.program(vertex_shader=_INST_VERT, fragment_shader=_SOLID_FRAG)
        self._post_prog = self.ctx.program(vertex_shader=_POST_VERT, fragment_shader=_POST_FRAG)
        self._post_prog["u_color_tex"].value = 0
        self._post_prog["u_depth_tex"].value = 1

        # Static VBO (uploaded ONCE)
        self._static_vbo = self.ctx.buffer(reserve=4096)
        self._static_vao = self.ctx.vertex_array(
            self._mesh_prog,
            [(self._static_vbo, "3f 3f 3f 1f 1f", "in_pos", "in_normal", "in_color", "in_group", "in_unlit")],
        )
        self._static_verts = 0
        self.static_digest = "empty"

        # Dynamic custom-mesh VBO
        self._dyn_cap = 64 * 1024
        self._dyn_vbo = self.ctx.buffer(reserve=self._dyn_cap)
        self._dyn_vao = self.ctx.vertex_array(
            self._mesh_prog,
            [(self._dyn_vbo, "3f 3f 3f 1f 1f", "in_pos", "in_normal", "in_color", "in_group", "in_unlit")],
        )

        # Unit primitive VBOs + instanced VAOs (BOX, CYL, TAPER, BALL)
        self._unit_vbos = []
        self._unit_vert_counts = []
        self._inst_vbos = []
        self._inst_caps = []
        self._inst_vaos = []
        for buf_data in UNIT_FLAT_BUFFERS:
            uvbo = self.ctx.buffer(buf_data.tobytes())
            cap = 256 * INSTANCE_FLOATS * 4
            ivbo = self.ctx.buffer(reserve=cap)
            vao = self.ctx.vertex_array(
                self._inst_prog,
                [
                    (uvbo, "3f 3f", "in_pos", "in_normal"),
                    (ivbo, "3f 3f 3f 3f 3f 1f 1f/i", "in_m0", "in_m1", "in_m2", "in_t", "in_color", "in_group", "in_unlit"),
                ],
            )
            self._unit_vbos.append(uvbo)
            self._unit_vert_counts.append(len(buf_data))
            self._inst_vbos.append(ivbo)
            self._inst_caps.append(cap)
            self._inst_vaos.append(vao)

        # Fullscreen quad for Pass 2
        quad = np.array([-1, -1, 1, -1, 1, 1, -1, -1, 1, 1, -1, 1], dtype=np.float32)
        self._quad_vbo = self.ctx.buffer(quad.tobytes())
        self._quad_vao = self.ctx.vertex_array(self._post_prog, [(self._quad_vbo, "2f", "in_pos")])

        # Reusable top-down RGB output frame buffer (zero per-frame 2.7 MB allocation)
        self._frame_buf = np.empty((self.height, self.width, 3), dtype=np.uint8)
        self._last_vp = np.eye(4, dtype=np.float32)

    @property
    def gl_info(self) -> dict[str, str]:
        return {
            "vendor": str(self.ctx.info.get("GL_VENDOR", "")),
            "renderer": str(self.ctx.info.get("GL_RENDERER", "")),
            "version": str(self.ctx.info.get("GL_VERSION", "")),
        }

    def set_static(self, source: SceneBuilder | Sequence[Mapping[str, object]]) -> str:
        """Upload static environment geometry ONCE to GPU VRAM. Returns its SHA-256 digest."""
        if isinstance(source, SceneBuilder):
            verts = source.bake_static_vertices()
        else:
            verts = pack_legacy_items(source, self.groups)
        self._static_verts = len(verts)
        if self._static_verts > 0:
            raw = memoryview(verts)
            self._static_vbo.orphan(verts.nbytes)
            self._static_vbo.write(raw)
            self.static_digest = hashlib.sha256(raw).hexdigest()
        else:
            self.static_digest = "empty"
        return self.static_digest

    def _upload_lighting(self, vp: np.ndarray, light_state: Mapping[str, object] | None) -> None:
        vp_bytes = np.ascontiguousarray(vp.T, dtype=np.float32).tobytes()
        tints = self.groups.resolve_tints(light_state)
        tints_bytes = np.ascontiguousarray(tints, dtype=np.float32).tobytes()
        ld = tuple(float(x) for x in self.light_dir)
        for prog in (self._mesh_prog, self._inst_prog):
            prog["u_vp"].write(vp_bytes)
            prog["u_light_dir"].value = ld
            prog["u_ambient"].value = self.ambient
            prog["u_diffuse"].value = self.diffuse
            prog["u_group_tint"].write(tints_bytes)

    def render(
        self,
        dynamic: SceneBuilder | Sequence[Mapping[str, object]] | None,
        eye: Sequence[float],
        target: Sequence[float],
        fov: float,
        *,
        light_state: Mapping[str, object] | None = None,
        bg: tuple[float, float, float] = (0.03, 0.04, 0.06),
        glows: Sequence[GlowSpec] = (),
        focus_distance: float = 0.0,
        dof_strength: float = 0.0,
        dof_range: float = 2.0,
        up: Sequence[float] = (0.0, 0.0, 1.0),
        copy_output: bool = False,
    ) -> np.ndarray:
        """Render one top-down ``(H, W, 3) uint8`` RGB frame on the GPU."""
        import moderngl

        vp = view_projection(eye, target, fov, self.width, self.height, up=up, near=self.near, far=self.far)
        self._last_vp = vp

        # --- Pass 1: 3D Scene ---
        self._scene_fbo.use()
        self.ctx.viewport = (0, 0, self.width, self.height)
        self.ctx.enable(moderngl.DEPTH_TEST)
        self.ctx.clear(bg[0], bg[1], bg[2], 1.0, depth=1.0)
        self._upload_lighting(vp, light_state)

        if self._static_verts > 0:
            self._static_vao.render(mode=moderngl.TRIANGLES, vertices=self._static_verts)

        if isinstance(dynamic, SceneBuilder):
            inst_arrays = dynamic.finalize_instances()
            for sid, arr in enumerate(inst_arrays):
                count = len(arr)
                if count == 0:
                    continue
                nbytes = arr.nbytes
                if nbytes > self._inst_caps[sid]:
                    self._inst_caps[sid] = max(nbytes, self._inst_caps[sid] * 2)
                    self._inst_vbos[sid].orphan(self._inst_caps[sid])
                self._inst_vbos[sid].write(memoryview(arr))
                self._inst_vaos[sid].render(
                    mode=moderngl.TRIANGLES,
                    vertices=self._unit_vert_counts[sid],
                    instances=count,
                )
            custom = dynamic.finalize_custom_vertices()
            if len(custom) > 0:
                self._draw_custom(custom)
        elif dynamic:
            packed = pack_legacy_items(dynamic, self.groups)
            if len(packed) > 0:
                self._draw_custom(packed)

        # --- Pass 2: GPU Y-flip + multi-glow + optional DoF ---
        self._out_fbo.use()
        self.ctx.disable(moderngl.DEPTH_TEST)
        self._scene_color.use(location=0)
        self._scene_depth.use(location=1)

        self._post_prog["u_size"].value = (float(self.width), float(self.height))
        self._post_prog["u_focus_dist"].value = float(focus_distance)
        self._post_prog["u_dof_strength"].value = float(dof_strength)
        self._post_prog["u_dof_range"].value = float(dof_range)
        self._post_prog["u_near"].value = self.near
        self._post_prog["u_far"].value = self.far

        g_xy = np.zeros((8, 4), dtype=np.float32)
        g_col = np.zeros((8, 4), dtype=np.float32)
        g_rad = np.zeros((8, 4), dtype=np.float32)
        g_count = 0
        for g in glows:
            if g_count >= 8 or g.strength <= 1e-4:
                continue
            pt = g.point
            v = vp @ np.array([pt[0], pt[1], pt[2], 1.0], dtype=np.float32)
            if v[3] <= 1e-6:
                continue
            ndc = v[:3] / v[3]
            cx = (float(ndc[0]) * 0.5 + 0.5) * self.width
            cy = (1.0 - (float(ndc[1]) * 0.5 + 0.5)) * self.height
            g_xy[g_count] = (cx, cy, float(g.strength), float(g.boost))
            g_col[g_count] = (float(g.color[0]), float(g.color[1]), float(g.color[2]), float(g.add_gain))
            g_rad[g_count] = (
                1.0 / max(2.0 * g.r0 * g.r0, 1e-6),
                float(g.w0),
                1.0 / max(2.0 * g.r1 * g.r1, 1e-6),
                float(g.w1),
            )
            g_count += 1

        self._post_prog["u_glow_count"].value = g_count
        if g_count > 0:
            self._post_prog["u_glow_xy_str_boost"].write(g_xy.tobytes())
            self._post_prog["u_glow_col_add"].write(g_col.tobytes())
            self._post_prog["u_glow_radii"].write(g_rad.tobytes())

        self._quad_vao.render(mode=moderngl.TRIANGLES, vertices=6)

        # Zero-allocation top-down readback directly into reusable buffer
        self._out_fbo.read_into(self._frame_buf, components=3, alignment=1)
        return self._frame_buf.copy() if copy_output else self._frame_buf

    def _draw_custom(self, data: np.ndarray) -> None:
        import moderngl

        if data.nbytes > self._dyn_cap:
            self._dyn_cap = max(data.nbytes, self._dyn_cap * 2)
            self._dyn_vbo.orphan(self._dyn_cap)
        self._dyn_vbo.write(memoryview(data))
        self._dyn_vao.render(mode=moderngl.TRIANGLES, vertices=len(data))

    def inspect_landmarks(
        self,
        landmarks: Mapping[str, Sequence[float]],
        vp: np.ndarray | None = None,
        depth_bias: float = 0.16,
    ) -> dict[str, dict[str, object]]:
        """Project named 3D landmarks into screen space and probe the GPU depth buffer for occlusion.

        Helps the director/agent catch off-frame, edge-clipped, or foreground-occluded subjects
        on the very first check-sheet pass without blind multi-round guesswork.
        """
        if not landmarks:
            return {}
        mat = self._last_vp if vp is None else vp
        report: dict[str, dict[str, object]] = {}
        for name, pt in landmarks.items():
            v = mat @ np.array([float(pt[0]), float(pt[1]), float(pt[2]), 1.0], dtype=np.float32)
            if v[3] <= 1e-6:
                report[name] = {"in_frame": False, "behind_camera": True}
                continue
            ndc = v[:3] / v[3]
            u = float(ndc[0]) * 0.5 + 0.5
            v_top = 1.0 - (float(ndc[1]) * 0.5 + 0.5)
            z_ndc = float(ndc[2]) * 0.5 + 0.5
            in_frame = (0.0 <= u <= 1.0) and (0.0 <= v_top <= 1.0) and (0.0 <= z_ndc <= 1.0)
            margin = min(u, 1.0 - u, v_top, 1.0 - v_top)
            entry: dict[str, object] = {
                "in_frame": in_frame,
                "u": round(u, 3),
                "v": round(v_top, 3),
                "margin_pct": round(margin * 100.0, 1),
            }
            if in_frame:
                # Probe 3x3 pixel window around projected point in Pass 1 depth texture (bottom-up coords)
                px = max(1, min(self.width - 2, int(round(u * (self.width - 1)))))
                py_gl = max(1, min(self.height - 2, int(round((1.0 - v_top) * (self.height - 1)))))
                raw_d = self._scene_fbo.read(viewport=(px - 1, py_gl - 1, 3, 3), components=1, attachment=-1, dtype="f4")
                d_patch = np.frombuffer(raw_d, dtype=np.float32)
                # Convert both expected depth and rendered depth to linear meters for clean tolerance
                lin_expected = (2.0 * self.near * self.far) / (self.far + self.near - (z_ndc * 2.0 - 1.0) * (self.far - self.near))
                lin_rendered = (2.0 * self.near * self.far) / (self.far + self.near - (d_patch * 2.0 - 1.0) * (self.far - self.near))
                max_rendered = float(np.max(lin_rendered))
                entry["dist_m"] = round(lin_expected, 2)
                entry["occluded"] = bool(max_rendered < lin_expected - depth_bias)
                if entry["occluded"]:
                    entry["occluder_dist_m"] = round(max_rendered, 2)
            report[name] = entry
        return report

    def __enter__(self) -> "FastBlockoutRenderer":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass

    def release(self) -> None:
        if getattr(self, "_released", False):
            return
        self._released = True
        for obj in (
            self._static_vao,
            self._static_vbo,
            self._dyn_vao,
            self._dyn_vbo,
            self._quad_vao,
            self._quad_vbo,
            *self._inst_vaos,
            *self._inst_vbos,
            *self._unit_vbos,
            self._scene_fbo,
            self._scene_color,
            self._scene_depth,
            self._out_fbo,
            self._out_rb,
            self._mesh_prog,
            self._inst_prog,
            self._post_prog,
        ):
            try:
                obj.release()
            except Exception:
                pass
        try:
            self.ctx.release()
        except Exception:
            pass
        gc.collect()


# ---------------------------------------------------------------- Cached HUD & Minimap
class CachedHUD:
    """Zero-waste HUD & subtitle compositor.

    Pre-renders static shot headers and subtitle banners once per unique text, and updates
    only the 5-character timestamp digits via a pre-rasterized glyph atlas (~0.05 ms/frame).
    """

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        hud_font_size: int = 20,
        sub_font_size: int = 26,
        bar_width: int = 700,
        bar_height: int = 32,
        hud_bg: tuple[int, int, int] = (12, 18, 26),
        hud_fg: tuple[int, int, int] = (228, 240, 250),
        sub_bg: tuple[int, int, int] = (10, 14, 20),
        sub_fg: tuple[int, int, int] = (255, 244, 205),
    ):
        self.width = width
        self.height = height
        self.bar_width = min(bar_width, width - 24)
        self.bar_height = bar_height
        self.hud_bg = hud_bg
        self.hud_fg = hud_fg
        self.sub_bg = sub_bg
        self.sub_fg = sub_fg
        self.font_hud = load_font(hud_font_size)
        self.font_sub = load_font(sub_font_size)

        # Pre-render fixed-width digit sprites for fast timestamp blitting
        self._digit_sprites: dict[str, np.ndarray] = {}
        probe = Image.new("RGB", (64, self.bar_height), hud_bg)
        pd = ImageDraw.Draw(probe)
        max_w = 1
        for ch in "0123456789.":
            bb = pd.textbbox((0, 0), ch, font=self.font_hud)
            max_w = max(max_w, bb[2] - bb[0] + 1)
        self._digit_w = max_w
        for ch in "0123456789.":
            tile = Image.new("RGB", (self._digit_w, self.bar_height), hud_bg)
            td = ImageDraw.Draw(tile)
            td.text((0, 3), ch, fill=hud_fg, font=self.font_hud)
            self._digit_sprites[ch] = np.asarray(tile, dtype=np.uint8)

        self._bar_cache: dict[tuple[str, str, str], tuple[np.ndarray, int]] = {}
        self._sub_cache: dict[str, tuple[int, int, np.ndarray]] = {}

    def _get_bar(self, prefix: str, dur_str: str, label: str) -> tuple[np.ndarray, int]:
        key = (prefix, dur_str, label)
        cached = self._bar_cache.get(key)
        if cached is not None:
            return cached
        bar = Image.new("RGB", (self.bar_width, self.bar_height), self.hud_bg)
        d = ImageDraw.Draw(bar)
        left_txt = f"{prefix}  " if prefix else ""
        d.text((8, 3), left_txt, fill=self.hud_fg, font=self.font_hud)
        bb = d.textbbox((8, 3), left_txt, font=self.font_hud) if left_txt else (8, 3, 8, 3)
        time_x = int(bb[2])
        tail_x = time_x + self._digit_w * len(dur_str) + 2
        d.text((tail_x, 3), f"s / {dur_str}s  |  {label}", fill=self.hud_fg, font=self.font_hud)
        arr = np.asarray(bar, dtype=np.uint8)
        self._bar_cache[key] = (arr, time_x)
        return arr, time_x

    def _get_sub(self, subtitle: str) -> tuple[int, int, np.ndarray]:
        cached = self._sub_cache.get(subtitle)
        if cached is not None:
            return cached
        probe = Image.new("RGB", (self.width, 64), self.sub_bg)
        pd = ImageDraw.Draw(probe)
        bb = pd.textbbox((0, 0), subtitle, font=self.font_sub)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        pw = min(self.width - 16, tw + 32)
        ph = min(80, th + 20)
        box_img = Image.new("RGB", (pw, ph), self.sub_bg)
        bd = ImageDraw.Draw(box_img)
        bd.text((16 - bb[0], 8 - bb[1]), subtitle, fill=self.sub_fg, font=self.font_sub)
        x0 = max(0, (self.width - pw) // 2)
        y0 = max(0, self.height - 74 - 8)
        patch = np.asarray(box_img, dtype=np.uint8)
        self._sub_cache[subtitle] = (x0, y0, patch)
        return x0, y0, patch

    def composite(
        self,
        frame_rgb: np.ndarray,
        prefix: str,
        t: float,
        duration: float,
        shot_label: str,
        subtitle: str | None = None,
    ) -> None:
        """Composite top-left HUD bar and optional bottom subtitle directly onto ``frame_rgb``."""
        dur_str = f"{duration:05.2f}"
        base_bar, time_x = self._get_bar(prefix, dur_str, shot_label)
        x0, y0 = 12, 10
        h, w = base_bar.shape[:2]
        frame_rgb[y0 : y0 + h, x0 : x0 + w] = base_bar
        t_str = f"{t:0{len(dur_str)}.2f}"
        cx = x0 + time_x
        for ch in t_str:
            sp = self._digit_sprites.get(ch)
            if sp is not None and cx + self._digit_w <= x0 + w:
                frame_rgb[y0 : y0 + h, cx : cx + self._digit_w] = sp
                cx += self._digit_w

        if subtitle:
            sx, sy, patch = self._get_sub(subtitle)
            ph, pw = patch.shape[:2]
            if sy + ph <= self.height and sx + pw <= self.width:
                frame_rgb[sy : sy + ph, sx : sx + pw] = patch


class CachedMinimap:
    """Static-base floorplan minimap; redraws only dynamic camera frustum & actors per frame."""

    def __init__(
        self,
        width: int = 224,
        height: int = 252,
        scale: float = 22.0,
        origin_offset: tuple[float, float] = (0.0, 0.0),
        bg: tuple[int, int, int] = (12, 16, 22),
        font_size: int = 13,
    ):
        self.width = width
        self.height = height
        self.scale = float(scale)
        self.ox = width * 0.5 + origin_offset[0] * scale
        self.oy = height * 0.5 + origin_offset[1] * scale
        self.bg = bg
        self.font = load_font(font_size)
        self.base = Image.new("RGB", (width, height), bg)
        self._draw = ImageDraw.Draw(self.base)

    def pt(self, x: float, y: float) -> tuple[float, float]:
        return (self.ox + x * self.scale, self.oy - y * self.scale)

    def rect(self, xa: float, ya: float, xb: float, yb: float, fill=None, outline=None) -> None:
        p0, p1 = self.pt(xa, yb), self.pt(xb, ya)
        self._draw.rectangle((p0[0], p0[1], p1[0], p1[1]), fill=fill, outline=outline)

    def line(self, p0: tuple[float, float], p1: tuple[float, float], fill=(180, 180, 180), width: int = 2) -> None:
        self._draw.line((self.pt(*p0), self.pt(*p1)), fill=fill, width=width)

    def label(self, x: float, y: float, text: str, fill=(165, 175, 190)) -> None:
        self._draw.text(self.pt(x, y), text, fill=fill, font=self.font)

    def digest(self) -> str:
        return hashlib.sha256(self.base.tobytes()).hexdigest()

    def composite(
        self,
        frame_rgb: np.ndarray,
        eye: Sequence[float],
        target: Sequence[float],
        fov: float,
        people: Sequence[tuple[str, Sequence[float], tuple[int, int, int]]] = (),
        extra_draw: Callable[[ImageDraw.ImageDraw, Callable[[float, float], tuple[float, float]]], None] | None = None,
        margin: int = 12,
    ) -> None:
        panel = self.base.copy()
        d = ImageDraw.Draw(panel)
        if extra_draw is not None:
            extra_draw(d, self.pt)

        # Camera frustum cone
        ex, ey = float(eye[0]), float(eye[1])
        tx, ty = float(target[0]), float(target[1])
        ang = math.atan2(ty - ey, tx - ex)
        half_f = math.radians(fov * 0.55)
        cone_r = 2.0
        p_eye = self.pt(ex, ey)
        p_l = self.pt(ex + cone_r * math.cos(ang + half_f), ey + cone_r * math.sin(ang + half_f))
        p_r = self.pt(ex + cone_r * math.cos(ang - half_f), ey + cone_r * math.sin(ang - half_f))
        d.polygon((p_eye, p_l, p_r), fill=(36, 56, 76), outline=(110, 190, 245))
        d.line((p_eye, self.pt(tx, ty)), fill=(255, 210, 95), width=2)
        d.ellipse((p_eye[0] - 5, p_eye[1] - 5, p_eye[0] + 5, p_eye[1] + 5), fill=(95, 220, 255))

        for name, pos, col in people:
            px, py = self.pt(float(pos[0]), float(pos[1]))
            d.ellipse((px - 5, py - 5, px + 5, py + 5), fill=col, outline=(255, 255, 255))
            d.text((px + 7, py - 8), str(name), fill=(235, 235, 235), font=self.font)

        fh, fw = frame_rgb.shape[:2]
        x0 = fw - self.width - margin
        y0 = margin
        if x0 >= 0 and y0 + self.height <= fh:
            frame_rgb[y0 : y0 + self.height, x0 : x0 + self.width] = np.asarray(panel, dtype=np.uint8)


# ---------------------------------------------------------------- Contact sheets (direct & parallel)
def build_contact_sheet_from_tiles(
    tiles: Sequence[tuple[str, Image.Image | np.ndarray]],
    out_path: str | Path,
    *,
    cols: int = 4,
    max_side: int = 1800,
    quality: int = 88,
    bg: tuple[int, int, int] = (16, 22, 30),
) -> dict[str, object]:
    """Assemble labeled tiles into ONE crisp JPEG contact sheet strictly <= ``max_side`` px.

    Keeping both width and height <= 1920 px prevents agent hosts from triggering slow
    server-side resizing & JPEG->PNG re-encoding when reading the contact sheet.
    """
    if not tiles:
        raise ValueError("build_contact_sheet_from_tiles received an empty tile list")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = len(tiles)
    cols = max(1, min(int(cols), n))
    rows = math.ceil(n / cols)

    # Determine native aspect ratio from first tile
    first_img = tiles[0][1]
    if isinstance(first_img, np.ndarray):
        src_h, src_w = first_img.shape[:2]
    else:
        src_w, src_h = first_img.size
    aspect = src_w / max(float(src_h), 1.0)

    pad = 8
    label_h = 26
    # Fit both width and height strictly within max_side
    max_tile_w = (max_side - pad * (cols + 1)) // cols
    max_tile_h = (max_side - pad * (rows + 1) - label_h * rows) // rows
    tile_w = max(120, min(max_tile_w, int(round(max_tile_h * aspect))))
    tile_h = max(68, int(round(tile_w / aspect)))

    sheet_w = pad + cols * (tile_w + pad)
    sheet_h = pad + rows * (tile_h + label_h + pad)
    sheet = Image.new("RGB", (sheet_w, sheet_h), bg)
    draw = ImageDraw.Draw(sheet)
    font = load_font(max(13, min(18, tile_w // 26)))

    for idx, (label, raw) in enumerate(tiles):
        r, c = divmod(idx, cols)
        x = pad + c * (tile_w + pad)
        y = pad + r * (tile_h + label_h + pad)
        img = Image.fromarray(raw, mode="RGB") if isinstance(raw, np.ndarray) else raw.convert("RGB")
        if img.size != (tile_w, tile_h):
            img = img.resize((tile_w, tile_h), Image.Resampling.BILINEAR)
        sheet.paste(img, (x, y))
        draw.rectangle((x, y + tile_h, x + tile_w, y + tile_h + label_h), fill=(22, 28, 38))
        draw.text((x + 6, y + tile_h + 4), str(label)[:64], fill=(235, 240, 248), font=font)

    tmp = out_path.with_suffix(".tmp.jpg")
    sheet.save(tmp, format="JPEG", quality=quality, subsampling=1, optimize=False)
    os.replace(tmp, out_path)
    return {"path": str(out_path), "width": sheet_w, "height": sheet_h, "count": n, "cols": cols, "rows": rows}


def pack_images_contact_sheet(
    items: Sequence[tuple[str, str | Path]],
    out_path: str | Path,
    *,
    cols: int = 3,
    max_side: int = 1800,
    quality: int = 88,
    max_workers: int = 6,
) -> dict[str, object]:
    """Multi-threaded contact sheet builder for fast inspection of local reference images.

    Uses PIL JPEG ``draft()`` decoding to avoid full-resolution decode of multi-megapixel
    character/scene/voiceprint images before downscaling into contact sheet tiles.
    """
    t0 = time.perf_counter()
    if not items:
        raise ValueError("pack_images_contact_sheet requires at least one image")
    n = len(items)
    cols = max(1, min(int(cols), n))
    rows = math.ceil(n / cols)
    pad, label_h = 8, 28
    cell_w = max(160, (max_side - pad * (cols + 1)) // cols)
    cell_h = max(120, (max_side - pad * (rows + 1) - label_h * rows) // rows)

    def _load_one(entry: tuple[str, str | Path]) -> tuple[str, Image.Image]:
        lbl, p = entry
        p = Path(p)
        with Image.open(p) as im:
            try:
                im.draft("RGB", (cell_w, cell_h))
            except Exception:
                pass
            rgb = im.convert("RGB")
            rgb.thumbnail((cell_w, cell_h), Image.Resampling.BILINEAR)
            # Letterbox cleanly onto consistent cell canvas (zero aspect distortion)
            canvas = Image.new("RGB", (cell_w, cell_h), (24, 28, 34))
            ox = (cell_w - rgb.width) // 2
            oy = (cell_h - rgb.height) // 2
            canvas.paste(rgb, (ox, oy))
            return lbl, canvas

    workers = max(1, min(int(max_workers), n))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        loaded = list(pool.map(_load_one, items))

    info = build_contact_sheet_from_tiles(loaded, out_path, cols=cols, max_side=max_side, quality=quality)
    info["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return info


# ---------------------------------------------------------------- Encoder selection & async writer
ENCODER_PRESETS: dict[str, list[str]] = {
    "libx264": ["-c:v", "libx264", "-preset", "superfast", "-crf", "18", "-pix_fmt", "yuv420p"],
    "libx264_veryfast": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"],
    "h264_videotoolbox": ["-c:v", "h264_videotoolbox", "-q:v", "68", "-allow_sw", "0", "-pix_fmt", "yuv420p"],
    "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "18", "-b:v", "0", "-pix_fmt", "yuv420p"],
    "h264_qsv": ["-c:v", "h264_qsv", "-global_quality", "18", "-pix_fmt", "yuv420p"],
    "h264_amf": ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20", "-pix_fmt", "yuv420p"],
}


def _available_encoders(ff_exe: str) -> set[str]:
    try:
        out = subprocess.check_output(
            [ff_exe, "-hide_banner", "-encoders"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception:
        return {"libx264"}
    found = set()
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("V"):
            parts = s.split()
            if len(parts) >= 2:
                found.add(parts[1])
    return found


def select_encoder(requested: str = "auto", ff_exe: str | None = None) -> tuple[str, list[str]]:
    """Select the fastest verified H.264 encoder for raw RGB blockout pipes and cache the choice.

    Empirically compares available platform hardware encoders (VideoToolbox / NVENC / QSV / AMF)
    against ``libx264 -preset superfast -crf 18`` on a real 72-frame synthetic rawvideo pipe so
    we NEVER pick a hardware encoder whose init overhead is slower than libx264.
    """
    ff_exe = ff_exe or find_ffmpeg()
    if requested != "auto":
        if requested not in ENCODER_PRESETS:
            raise ValueError(f"Unsupported encoder '{requested}'. Choices: auto, {', '.join(ENCODER_PRESETS)}")
        return requested, list(ENCODER_PRESETS[requested])
    if not ff_exe:
        return "pyav_libx264", []

    ff_path = Path(ff_exe)
    try:
        st = ff_path.stat()
        env_key = f"{platform.system()}|{platform.machine()}|{ff_path.resolve()}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        env_key = f"{platform.system()}|{platform.machine()}|{ff_exe}"

    cache_file = _encoder_cache_path()
    try:
        if cache_file.is_file():
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            cached = data.get(env_key)
            if isinstance(cached, str) and cached in ENCODER_PRESETS:
                return cached, list(ENCODER_PRESETS[cached])
    except Exception:
        pass

    avail = _available_encoders(ff_exe)
    candidates = ["libx264"]
    if sys.platform == "darwin":
        if "h264_videotoolbox" in avail:
            candidates.append("h264_videotoolbox")
    else:
        for hw in ("h264_nvenc", "h264_qsv", "h264_amf"):
            if hw in avail:
                candidates.append(hw)

    # Micro-benchmark 72 frames of 1280x720 flat-shaded content (~0.3s per candidate)
    best_name = "libx264"
    best_time = float("inf")
    sample = np.full((720, 1280, 3), (32, 40, 56), dtype=np.uint8)
    sample[200:500, 300:900] = (180, 145, 115)
    mv = memoryview(sample)

    with tempfile.TemporaryDirectory() as td:
        for name in candidates:
            out_file = Path(td) / f"probe_{name}.mp4"
            cmd = [
                ff_exe, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1280x720", "-r", "24",
                "-i", "pipe:0",
                *ENCODER_PRESETS[name],
                "-video_track_timescale", "24000",
                str(out_file),
            ]
            t0 = time.perf_counter()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                assert proc.stdin is not None
                for _ in range(72):
                    proc.stdin.write(mv)
                proc.stdin.close()
                rc = proc.wait(timeout=12)
                dt = time.perf_counter() - t0
                if rc == 0 and out_file.is_file() and out_file.stat().st_size > 1024 and dt < best_time:
                    best_time = dt
                    best_name = name
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        existing = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.is_file() else {}
        if not isinstance(existing, dict):
            existing = {}
        existing[env_key] = best_name
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        os.replace(tmp, cache_file)
    except Exception:
        pass
    return best_name, list(ENCODER_PRESETS[best_name])


class AsyncVideoWriter:
    """Background-threaded raw RGB -> H.264 MP4 writer (overlaps GPU render with encoding)."""

    def __init__(
        self,
        out_path: str | Path,
        width: int,
        height: int,
        fps: int,
        *,
        encoder: str = "auto",
        faststart: bool = True,
        queue_size: int = 8,
    ):
        self.out_path = Path(out_path)
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_path = self.out_path.with_name(f".{self.out_path.stem}.rendering{self.out_path.suffix}")
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.ff_exe = find_ffmpeg()
        self.encoder_name, self.encoder_args = select_encoder(encoder, self.ff_exe)
        self.faststart = bool(faststart)
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=max(2, queue_size))
        self._err: BaseException | None = None
        self._frames = 0
        self._closed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        if self.ff_exe and self.encoder_name != "pyav_libx264":
            self._run_ffmpeg()
        else:
            self._run_pyav()

    def _run_ffmpeg(self) -> None:
        cmd = [
            self.ff_exe, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{self.width}x{self.height}", "-r", str(self.fps),
            "-i", "pipe:0",
            *self.encoder_args,
            "-video_track_timescale", str(self.fps * 1000),
            *(("-movflags", "+faststart") if self.faststart else ()),
            str(self.tmp_path),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert proc.stdin is not None
        try:
            while True:
                item = self._q.get()
                if item is None:
                    break
                proc.stdin.write(item)
            proc.stdin.close()
            stderr_text = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"FFmpeg encoder ({self.encoder_name}) failed rc={rc}: {stderr_text.strip()[-800:]}")
        except BaseException as exc:
            self._err = exc
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
            # Drain queue so producer never deadlocks
            while True:
                try:
                    if self._q.get_nowait() is None:
                        break
                except queue.Empty:
                    break

    def _run_pyav(self) -> None:
        try:
            import av
        except ImportError as exc:
            self._err = RuntimeError("Video export requires ffmpeg/imageio-ffmpeg or PyAV (pip install av)")
            return
        try:
            options = {"movflags": "faststart"} if self.faststart else {}
            with av.open(str(self.tmp_path), mode="w", options=options) as container:
                stream = container.add_stream("libx264", rate=self.fps)
                stream.width = self.width
                stream.height = self.height
                stream.pix_fmt = "yuv420p"
                stream.options = {"preset": "superfast", "crf": "18"}
                while True:
                    item = self._q.get()
                    if item is None:
                        break
                    arr = np.frombuffer(item, dtype=np.uint8).reshape((self.height, self.width, 3))
                    vframe = av.VideoFrame.from_ndarray(arr, format="rgb24")
                    for pkt in stream.encode(vframe):
                        container.mux(pkt)
                for pkt in stream.encode():
                    container.mux(pkt)
        except BaseException as exc:
            self._err = exc

    def write(self, frame_rgb: np.ndarray) -> None:
        if self._err is not None:
            raise self._err
        # Copy contiguous bytes before handing off so caller can reuse frame buffer immediately
        self._q.put(frame_rgb.tobytes())
        self._frames += 1

    def close(self) -> dict[str, object]:
        if self._closed:
            return {}
        self._closed = True
        self._q.put(None)
        self._thread.join()
        if self._err is not None:
            try:
                if self.tmp_path.exists():
                    self.tmp_path.unlink()
            except OSError:
                pass
            raise self._err
        os.replace(self.tmp_path, self.out_path)
        return {
            "path": str(self.out_path),
            "frames": self._frames,
            "fps": self.fps,
            "duration_s": round(self._frames / float(self.fps), 3),
            "width": self.width,
            "height": self.height,
            "encoder": self.encoder_name,
            "bytes": self.out_path.stat().st_size,
        }


# ---------------------------------------------------------------- Shot-level incremental render & concat
@dataclass(frozen=True)
class ShotRange:
    index: int
    start_s: float
    end_s: float
    label: str
    f_start: int
    f_end: int


def normalize_shots(shots: Sequence[tuple[float, float, str]], duration: float, fps: int) -> list[ShotRange]:
    """Convert ``[(start_s, end_s, label), ...]`` into contiguous exact integer frame ranges."""
    total_frames = max(1, int(round(duration * fps)))
    if not shots:
        return [ShotRange(0, 0.0, duration, "Shot 1", 0, total_frames)]
    out: list[ShotRange] = []
    prev_end = 0
    for idx, (a, b, label) in enumerate(shots):
        f0 = prev_end if idx > 0 else max(0, int(round(a * fps)))
        f1 = total_frames if idx == len(shots) - 1 else max(f0 + 1, min(total_frames, int(round(b * fps))))
        out.append(ShotRange(idx, float(a), float(b), str(label), f0, f1))
        prev_end = f1
    return out


def _concat_mp4_segments(segment_paths: Sequence[Path], out_mp4: Path, faststart: bool = True) -> bool:
    """Losslessly concatenate identical-stream MP4 segments via FFmpeg ``-f concat -c copy``."""
    ff_exe = find_ffmpeg()
    if not ff_exe:
        return False
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_mp4.with_name(f".{out_mp4.stem}.concat{out_mp4.suffix}")
    lst_path = out_mp4.with_name(f".{out_mp4.stem}.concat.txt")
    try:
        lines = []
        for p in segment_paths:
            escaped = p.resolve().as_posix().replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        lst_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cmd = [
            ff_exe, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(lst_path),
            "-c", "copy",
            *(("-movflags", "+faststart") if faststart else ()),
            str(tmp_out),
        ]
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            return False
        os.replace(tmp_out, out_mp4)
        return True
    finally:
        for p in (lst_path, tmp_out):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass


def render_contact_sheet(
    render_frame_fn: Callable[[float], np.ndarray | tuple[np.ndarray, dict[str, object]]],
    times: Sequence[float],
    out_path: str | Path,
    *,
    cols: int = 4,
    max_side: int = 1800,
    quality: int = 88,
    label_prefix: str = "",
) -> dict[str, object]:
    """Render check timestamps directly in memory into ONE JPEG contact sheet (zero PNG clutter).

    If ``render_frame_fn(t)`` returns ``(frame_rgb, telemetry_dict)``, the telemetry dict is
    collected under ``framing`` in the returned JSON summary.
    """
    t0 = time.perf_counter()
    tiles: list[tuple[str, np.ndarray]] = []
    framing: dict[str, object] = {}
    for t in times:
        res = render_frame_fn(float(t))
        if isinstance(res, tuple):
            frame, tele = res
            framing[f"{float(t):05.2f}s"] = tele
        else:
            frame = res
        lbl = f"{label_prefix}{float(t):05.2f}s"
        tiles.append((lbl, frame.copy()))
    info = build_contact_sheet_from_tiles(tiles, out_path, cols=cols, max_side=max_side, quality=quality)
    info["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    if framing:
        info["framing"] = framing
    return info


def render_video(
    render_frame_fn: Callable[[float], np.ndarray],
    out_mp4: str | Path,
    *,
    width: int,
    height: int,
    fps: int = 24,
    duration: float = 30.0,
    shots: Sequence[tuple[float, float, str]] = (),
    check_times: Sequence[float] = (),
    contact_path: str | Path | None = None,
    contact_cols: int = 5,
    contact_max_side: int = 1800,
    encoder: str = "auto",
    cache_dir: str | Path | None = None,
    shot_signature_fn: Callable[[ShotRange], str] | None = None,
    force_shots: Iterable[int] = (),
    use_cache: bool = True,
    auto_clean_intermediates: bool = True,
    finalize: bool = False,
    progress_callback: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    """Render a full white-model MP4 with async encoding, on-the-fly check sheet, and
    automatic per-shot incremental caching + lossless ``-f concat -c copy`` splicing.

    When ``shots`` and ``shot_signature_fn`` are provided and ``use_cache=True``, unchanged
    shots reuse their cached GOP-aligned MP4 segments + check thumbnails in ~80 ms while
    only modified shots re-render.
    """
    t0 = time.perf_counter()
    out_mp4 = Path(out_mp4)
    total_frames = max(1, int(round(duration * fps)))
    ff_exe = find_ffmpeg()
    enc_name, _ = select_encoder(encoder, ff_exe)

    # Map each check time to its nearest integer frame index (captured ON THE FLY, zero decode!)
    check_list = [float(t) for t in check_times]
    check_frame_map: dict[int, list[tuple[int, float]]] = {}
    for ci, ct in enumerate(check_list):
        f_idx = max(0, min(total_frames - 1, int(round(ct * fps))))
        check_frame_map.setdefault(f_idx, []).append((ci, ct))
    captured_tiles: dict[int, tuple[str, Image.Image]] = {}

    can_incremental = bool(use_cache and shots and shot_signature_fn is not None and ff_exe and enc_name != "pyav_libx264")
    if can_incremental:
        shot_ranges = normalize_shots(shots, duration, fps)
        cdir = Path(cache_dir) if cache_dir is not None else (out_mp4.parent / ".blockout_cache" / out_mp4.stem)
        cdir.mkdir(parents=True, exist_ok=True)
        forced = set(int(x) for x in force_shots)
        seg_paths: list[Path] = []
        shots_rendered: list[int] = []
        shots_reused: list[int] = []
        frames_done = 0

        for sr in shot_ranges:
            sig_raw = f"v1|{width}x{height}@{fps}|{enc_name}|{sr.f_start}:{sr.f_end}|{sr.label}|{shot_signature_fn(sr)}"
            sig = hashlib.sha256(sig_raw.encode("utf-8")).hexdigest()[:16]
            seg_mp4 = cdir / f"shot_{sr.index:02d}_{sig}.mp4"
            seg_meta = cdir / f"shot_{sr.index:02d}_{sig}.json"

            # Check if valid cached segment + all needed check thumbnails exist
            shot_checks = [
                (ci, ct, f_idx)
                for f_idx, pairs in check_frame_map.items()
                if sr.f_start <= f_idx < sr.f_end
                for ci, ct in pairs
            ]
            cache_ok = False
            if sr.index not in forced and seg_mp4.is_file() and seg_meta.is_file():
                try:
                    meta = json.loads(seg_meta.read_text(encoding="utf-8"))
                    if (
                        meta.get("width") == width
                        and meta.get("height") == height
                        and meta.get("fps") == fps
                        and meta.get("frames") == (sr.f_end - sr.f_start)
                        and meta.get("encoder") == enc_name
                    ):
                        thumbs = meta.get("thumbs", {})
                        all_thumbs_ready = True
                        for ci, ct, _ in shot_checks:
                            tp = cdir / str(thumbs.get(f"{ct:.4f}", ""))
                            if not tp.is_file():
                                all_thumbs_ready = False
                                break
                        if all_thumbs_ready:
                            for ci, ct, _ in shot_checks:
                                tp = cdir / str(thumbs[f"{ct:.4f}"])
                                with Image.open(tp) as im:
                                    captured_tiles[ci] = (f"{ct:05.2f}s", im.convert("RGB"))
                            cache_ok = True
                except Exception:
                    cache_ok = False

            if cache_ok:
                shots_reused.append(sr.index)
                seg_paths.append(seg_mp4)
                frames_done += sr.f_end - sr.f_start
                if progress_callback:
                    progress_callback(frames_done, total_frames)
                continue

            # Prune stale cache segments for this shot index before rendering fresh one
            for stale in cdir.glob(f"shot_{sr.index:02d}_*"):
                try:
                    stale.unlink()
                except OSError:
                    pass

            writer = AsyncVideoWriter(seg_mp4, width, height, fps, encoder=enc_name, faststart=False)
            saved_thumbs: dict[str, str] = {}
            for f_idx in range(sr.f_start, sr.f_end):
                frame = render_frame_fn(f_idx / float(fps))
                writer.write(frame)
                if f_idx in check_frame_map:
                    pil_thumb = Image.fromarray(frame, mode="RGB")
                    pil_thumb.thumbnail((480, 270), Image.Resampling.BILINEAR)
                    for ci, ct in check_frame_map[f_idx]:
                        captured_tiles[ci] = (f"{ct:05.2f}s", pil_thumb.copy())
                        tname = f"shot_{sr.index:02d}_{sig}_t{ci:02d}.jpg"
                        pil_thumb.save(cdir / tname, format="JPEG", quality=88)
                        saved_thumbs[f"{ct:.4f}"] = tname
                frames_done += 1
                if progress_callback and (frames_done % 120 == 0 or frames_done == total_frames):
                    progress_callback(frames_done, total_frames)
            seg_info = writer.close()
            seg_meta.write_text(
                json.dumps(
                    {
                        "width": width,
                        "height": height,
                        "fps": fps,
                        "frames": seg_info["frames"],
                        "encoder": enc_name,
                        "thumbs": saved_thumbs,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            shots_rendered.append(sr.index)
            seg_paths.append(seg_mp4)

        if _concat_mp4_segments(seg_paths, out_mp4, faststart=True):
            result: dict[str, object] = {
                "path": str(out_mp4),
                "frames": total_frames,
                "fps": fps,
                "duration_s": round(total_frames / float(fps), 3),
                "width": width,
                "height": height,
                "encoder": enc_name,
                "bytes": out_mp4.stat().st_size,
                "mode": "incremental_concat",
                "shots_rendered": shots_rendered,
                "shots_reused": shots_reused,
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }
            if contact_path and captured_tiles:
                ordered = [captured_tiles[i] for i in sorted(captured_tiles)]
                result["contact_sheet"] = build_contact_sheet_from_tiles(
                    ordered, contact_path, cols=contact_cols, max_side=contact_max_side
                )
            if auto_clean_intermediates or finalize:
                keep_paths = {Path(contact_path).resolve()} if (contact_path and not finalize) else set()
                result["cleanup"] = cleanup_blockout_intermediates(
                    out_mp4.parent,
                    keep_cache=not finalize,
                    keep_final_sheets=not finalize,
                    keep_paths=keep_paths,
                )
            return result
        # Safe fallback if concat fails (per camera-movement skill rule)
        captured_tiles.clear()

    # Single-pass pipelined full render (with on-the-fly check sheet capture)
    writer = AsyncVideoWriter(out_mp4, width, height, fps, encoder=encoder, faststart=True)
    for f_idx in range(total_frames):
        frame = render_frame_fn(f_idx / float(fps))
        writer.write(frame)
        if f_idx in check_frame_map:
            pil_thumb = Image.fromarray(frame, mode="RGB")
            pil_thumb.thumbnail((480, 270), Image.Resampling.BILINEAR)
            for ci, ct in check_frame_map[f_idx]:
                captured_tiles[ci] = (f"{ct:05.2f}s", pil_thumb.copy())
        if progress_callback and ((f_idx + 1) % 120 == 0 or f_idx + 1 == total_frames):
            progress_callback(f_idx + 1, total_frames)
    info = writer.close()
    info["mode"] = "full_single_pass"
    info["elapsed_s"] = round(time.perf_counter() - t0, 3)
    if contact_path and captured_tiles:
        ordered = [captured_tiles[i] for i in sorted(captured_tiles)]
        info["contact_sheet"] = build_contact_sheet_from_tiles(
            ordered, contact_path, cols=contact_cols, max_side=contact_max_side
        )
    if auto_clean_intermediates or finalize:
        keep_paths = {Path(contact_path).resolve()} if (contact_path and not finalize) else set()
        info["cleanup"] = cleanup_blockout_intermediates(
            out_mp4.parent,
            keep_cache=not finalize,
            keep_final_sheets=not finalize,
            keep_paths=keep_paths,
        )
    return info


# ---------------------------------------------------------------- Automatic intermediate cleanup
def cleanup_blockout_intermediates(
    directory: str | Path,
    *,
    keep_cache: bool = False,
    keep_final_sheets: bool = False,
    keep_paths: Iterable[Path] = (),
    dry_run: bool = False,
) -> dict[str, object]:
    """Safely remove white-model intermediate artifacts while keeping delivered MP4s, scripts & manifests.

    Removes only known generated intermediates (never follows symlinks, never touches delivered
    ``*.mp4`` videos, ``*.py`` scripts, ``*.md`` prompts, or ``*.assets.json`` manifests):
    - ``.blockout_cache/`` incremental shot segment cache (unless ``keep_cache=True``)
    - ``检查帧/`` legacy PNG frame dumps
    - Draft & verification contact sheets (``检查帧_联络表*.jpg``, ``.blockout_check*.jpg``,
      ``.asset_check_*.jpg``, and ``*_白模镜头检查.jpg`` unless ``keep_final_sheets=True``)
    - Incomplete temp files (``*.rendering.mp4``, ``.*.rendering.mp4``, ``.*.concat.*``,
      ``*.tmp.jpg``, ``*.tmp.mp4``)
    """
    root = Path(directory)
    if not root.is_dir():
        return {"directory": str(root), "removed": [], "removed_bytes": 0, "dry_run": dry_run}
    keep_resolved = {os.path.normcase(str(Path(p).resolve())) for p in keep_paths}

    removed: list[str] = []
    removed_bytes = 0

    def _is_kept(p: Path) -> bool:
        try:
            return os.path.normcase(str(p.resolve())) in keep_resolved
        except OSError:
            return False

    def _remove_file(p: Path) -> None:
        nonlocal removed_bytes
        if p.is_symlink() or not p.is_file() or _is_kept(p):
            return
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        if not dry_run:
            try:
                p.unlink()
            except OSError:
                return
        removed.append(str(p))
        removed_bytes += sz

    def _remove_dir_tree(d: Path) -> None:
        nonlocal removed_bytes
        if d.is_symlink() or not d.is_dir() or _is_kept(d):
            return
        files = []
        dirs = []
        for cur_root, dirnames, filenames in os.walk(d, topdown=False, followlinks=False):
            cur = Path(cur_root)
            for fn in filenames:
                fp = cur / fn
                if not fp.is_symlink():
                    files.append(fp)
            for dn in dirnames:
                dp = cur / dn
                if not dp.is_symlink():
                    dirs.append(dp)
        for fp in files:
            _remove_file(fp)
        if not dry_run:
            for dp in dirs:
                try:
                    dp.rmdir()
                except OSError:
                    pass
            try:
                d.rmdir()
            except OSError:
                pass
        else:
            removed.append(str(d) + "/")

    # 1. Intermediate directories
    _remove_dir_tree(root / "检查帧")
    if not keep_cache:
        _remove_dir_tree(root / ".blockout_cache")

    # 2. Intermediate generated image & temp files directly under root
    patterns = [
        "检查帧_联络表*.jpg",
        "检查帧_联络表*.png",
        ".blockout_check*.jpg",
        ".blockout_check*.png",
        ".asset_check_*.jpg",
        ".asset_check_*.png",
        "*.rendering.mp4",
        ".*.rendering.mp4",
        ".*.concat.txt",
        ".*.concat.mp4",
        "*.tmp.jpg",
        "*.tmp.mp4",
    ]
    if not keep_final_sheets:
        patterns.extend(["*_白模镜头检查.jpg", "*_白模镜头检查.png"])

    seen: set[str] = set()
    for pat in patterns:
        for match in sorted(root.glob(pat)):
            key = os.path.normcase(str(match))
            if key in seen:
                continue
            seen.add(key)
            _remove_file(match)

    # 3. Also sweep immediate '白模' subfolder if caller passed the parent episode directory
    sub = root / "白模"
    if sub.is_dir() and not sub.is_symlink() and root.name != "白模":
        sub_res = cleanup_blockout_intermediates(
            sub,
            keep_cache=keep_cache,
            keep_final_sheets=keep_final_sheets,
            keep_paths=keep_paths,
            dry_run=dry_run,
        )
        removed.extend(sub_res["removed"])
        removed_bytes += int(sub_res["removed_bytes"])

    return {
        "directory": str(root),
        "removed": removed,
        "removed_count": len(removed),
        "removed_bytes": removed_bytes,
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------- CLI entry point
def _cli_probe_env() -> dict[str, object]:
    info: dict[str, object] = {
        "platform": platform.system(),
        "machine": platform.machine(),
        "python": sys.executable,
        "cjk_font": find_cjk_font(),
        "ffmpeg": find_ffmpeg(),
    }
    try:
        ctx = create_gl_context()
        info["gl"] = {
            "vendor": str(ctx.info.get("GL_VENDOR", "")),
            "renderer": str(ctx.info.get("GL_RENDERER", "")),
            "version": str(ctx.info.get("GL_VERSION", "")),
        }
        ctx.release()
    except Exception as exc:
        info["gl_error"] = str(exc)
    enc_name, _ = select_encoder("auto", info["ffmpeg"])
    info["selected_encoder"] = enc_name
    try:
        import av  # noqa: F401

        info["pyav"] = True
    except ImportError:
        info["pyav"] = False
    return info


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="High-speed cross-platform white-model (blockout) utility CLI.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe-env", help="Inspect OpenGL 3.3 Core, CJK font, FFmpeg & fastest encoder.")

    p_pack = sub.add_parser("pack-images", help="Pack local reference images into one <=1920px labeled JPEG contact sheet.")
    p_pack.add_argument("--out", required=True, help="Output JPEG contact sheet path.")
    p_pack.add_argument("--cols", type=int, default=3, help="Grid columns (default: 3).")
    p_pack.add_argument("--max-side", type=int, default=1800, help="Max width/height in pixels (default: 1800).")
    p_pack.add_argument("--quality", type=int, default=88, help="JPEG quality (default: 88).")
    p_pack.add_argument("images", nargs="+", help="Image paths or 'Label|path' entries.")

    p_clean = sub.add_parser("clean", help="Safely remove white-model intermediate caches, frame dumps & check sheets.")
    p_clean.add_argument("directory", help="Directory containing white-model outputs and intermediates.")
    p_clean.add_argument("--keep-cache", action="store_true", help="Keep .blockout_cache/ for further shot edits.")
    p_clean.add_argument("--keep-final-sheets", action="store_true", help="Keep *_白模镜头检查.jpg verification sheets.")
    p_clean.add_argument("--dry-run", action="store_true", help="Report what would be removed without deleting.")

    args = parser.parse_args(argv)
    if args.cmd == "probe-env":
        print(json.dumps(_cli_probe_env(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "clean":
        res = cleanup_blockout_intermediates(
            args.directory,
            keep_cache=args.keep_cache,
            keep_final_sheets=args.keep_final_sheets,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "pack-images":
        parsed: list[tuple[str, str]] = []
        for raw in args.images:
            if "|" in raw:
                lbl, path = raw.split("|", 1)
            else:
                path = raw
                lbl = Path(raw).stem
            parsed.append((lbl.strip(), path.strip()))
        res = pack_images_contact_sheet(parsed, args.out, cols=args.cols, max_side=args.max_side, quality=args.quality)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
