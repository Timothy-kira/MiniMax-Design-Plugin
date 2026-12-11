# -*- coding: utf-8 -*-
"""Fast, zero-boilerplate 3D blockout primitives, animation splines, and instanced SceneBuilder.

Designed for director previs / camera-blocking scripts across Windows, macOS (Apple Silicon
and Intel), and Linux. Works natively with ``blockout_engine.FastBlockoutRenderer`` via GPU
instancing (zero per-frame CPU mesh multiplication or normal computation) while remaining
backwards-compatible with legacy ``list[dict]`` item lists.
"""

from __future__ import annotations

import hashlib
import math
from typing import Iterable, Mapping, Sequence

import numpy as np

PI = math.pi
_UP_Z = np.array([0.0, 0.0, 1.0], dtype=np.float32)
_UP_Y = np.array([0.0, 1.0, 0.0], dtype=np.float32)


def vec(p) -> np.ndarray:
    """Convert any sequence/array to a contiguous float32 ndarray."""
    return np.asarray(p, dtype=np.float32)


def blend(a, b, u: float) -> np.ndarray:
    """Linearly interpolate between two vectors."""
    a = np.asarray(a, dtype=np.float32)
    b = np.asarray(b, dtype=np.float32)
    return a * (1.0 - u) + b * u


def phase(t: float, start: float, end: float) -> float:
    """Normalized clamped progress in [0, 1]."""
    span = end - start
    if span <= 1e-9:
        return 1.0 if t >= end else 0.0
    return max(0.0, min(1.0, (t - start) / span))


def ease(u: float) -> float:
    """Cubic smoothstep easing."""
    return u * u * (3.0 - 2.0 * u)


def ramp(t: float, a: float, b: float) -> float:
    """Smoothstep transition from 0 at ``a`` to 1 at ``b``."""
    return ease(phase(t, a, b))


def track(t: float, keys: Sequence[tuple[float, Sequence[float]]]) -> np.ndarray:
    """Smoothstep keyframe interpolation for 3D vectors."""
    if t <= keys[0][0]:
        return vec(keys[0][1])
    for (ta, va), (tb, vb) in zip(keys, keys[1:]):
        if t <= tb:
            return blend(va, vb, ramp(t, ta, tb))
    return vec(keys[-1][1])


def scalar_track(t: float, keys: Sequence[tuple[float, float]]) -> float:
    """Smoothstep keyframe interpolation for scalars."""
    if t <= keys[0][0]:
        return float(keys[0][1])
    for (ta, va), (tb, vb) in zip(keys, keys[1:]):
        if t <= tb:
            return float(va) + (float(vb) - float(va)) * ramp(t, ta, tb)
    return float(keys[-1][1])


def hermite(t: float, keys: Sequence[tuple[float, Sequence[float]]]) -> np.ndarray:
    """Smooth Catmull-Rom / cubic Hermite spline through 3D keyframes (zero end tangents)."""
    times = [float(k[0]) for k in keys]
    pts = [vec(k[1]) for k in keys]
    if t <= times[0]:
        return pts[0]
    if t >= times[-1]:
        return pts[-1]
    i = 0
    for j in range(len(times) - 1):
        if times[j] <= t:
            i = j
    t0, t1 = times[i], times[i + 1]
    p0, p1 = pts[i], pts[i + 1]

    def _tangent(idx: int) -> np.ndarray:
        if idx == 0 or idx == len(times) - 1:
            return np.zeros(3, dtype=np.float32)
        dt = times[idx + 1] - times[idx - 1]
        if abs(dt) <= 1e-9:
            return np.zeros(3, dtype=np.float32)
        return (pts[idx + 1] - pts[idx - 1]) / dt

    m0, m1 = _tangent(i), _tangent(i + 1)
    h = t1 - t0
    s = (t - t0) / max(h, 1e-9)
    s2 = s * s
    s3 = s2 * s
    h00 = 2.0 * s3 - 3.0 * s2 + 1.0
    h10 = s3 - 2.0 * s2 + s
    h01 = -2.0 * s3 + 3.0 * s2
    h11 = s3 - s2
    return h00 * p0 + h10 * h * m0 + h01 * p1 + h11 * h * m1


def look_yaw(src: Sequence[float], dst: Sequence[float]) -> float:
    """Heading angle in degrees from ``src`` toward ``dst`` in XY plane (+X = 0 deg)."""
    dx = float(dst[0]) - float(src[0])
    dy = float(dst[1]) - float(src[1])
    return math.degrees(math.atan2(dy, dx))


def basis_of(heading_deg: float) -> np.ndarray:
    """3x3 Z-rotation matrix for ``heading_deg`` (+X forward at 0 deg)."""
    a = math.radians(heading_deg)
    c, s = math.cos(a), math.sin(a)
    return np.array(((c, -s, 0.0), (s, c, 0.0), (0.0, 0.0, 1.0)), dtype=np.float32)


def rot_xyz(rx_deg: float = 0.0, ry_deg: float = 0.0, rz_deg: float = 0.0) -> np.ndarray:
    """3x3 intrinsic Z-Y-X rotation matrix (degrees)."""
    cx, sx = math.cos(math.radians(rx_deg)), math.sin(math.radians(rx_deg))
    cy, sy = math.cos(math.radians(ry_deg)), math.sin(math.radians(ry_deg))
    cz, sz = math.cos(math.radians(rz_deg)), math.sin(math.radians(rz_deg))
    rx = np.array(((1.0, 0.0, 0.0), (0.0, cx, -sx), (0.0, sx, cx)), dtype=np.float32)
    ry = np.array(((cy, 0.0, sy), (0.0, 1.0, 0.0), (-sy, 0.0, cy)), dtype=np.float32)
    rz = np.array(((cz, -sz, 0.0), (sz, cz, 0.0), (0.0, 0.0, 1.0)), dtype=np.float32)
    return (rz @ ry @ rx).astype(np.float32)


def mkpose(**kw) -> dict[str, np.ndarray]:
    """Create a pose dictionary mapping joint names to float32 3D local positions."""
    return {k: vec(v) for k, v in kw.items()}


def mixpose(a: Mapping[str, np.ndarray], b: Mapping[str, np.ndarray], u: float) -> dict[str, np.ndarray]:
    """Blend two joint pose dicts smoothly."""
    u = max(0.0, min(1.0, float(u)))
    out: dict[str, np.ndarray] = {}
    for k in set(a) | set(b):
        if k in a and k in b:
            out[k] = blend(a[k], b[k], u)
        else:
            out[k] = a[k] if k in a else b[k]
    return out


def posetrack(t: float, keys: Sequence[tuple[float, Mapping[str, np.ndarray]]]) -> dict[str, np.ndarray]:
    """Smoothstep interpolation across pose keyframes."""
    if t <= keys[0][0]:
        return dict(keys[0][1])
    for (ta, pa), (tb, pb) in zip(keys, keys[1:]):
        if t <= tb:
            return mixpose(pa, pb, ramp(t, ta, tb))
    return dict(keys[-1][1])


# ---------------------------------------------------------------- Unit primitives
def ring_mesh(n: int = 10, spec: Sequence[tuple[float, float]] = ((0.0, 1.0), (1.0, 1.0))):
    """Build a closed rotational solid mesh with vertices and triangle face indices."""
    vertices = [
        (r * math.cos(2.0 * PI * i / n), r * math.sin(2.0 * PI * i / n), z)
        for z, r in spec
        for i in range(n)
    ]
    faces = []
    for j in range(len(spec) - 1):
        for i in range(n):
            a = j * n + i
            b = j * n + (i + 1) % n
            faces.extend(((a, b, b + n), (a, b + n, a + n)))
    k = (len(spec) - 1) * n
    for i in range(1, n - 1):
        faces.extend(((0, i + 1, i), (k, k + i, k + i + 1)))
    return vec(vertices), np.asarray(faces, dtype=np.int32)


def expand_flat_mesh(vertices: np.ndarray, faces: np.ndarray) -> np.ndarray:
    """Expand indexed triangles into flat-shaded interleaved (pos3, normal3) float32 array."""
    if len(faces) == 0:
        return np.zeros((0, 6), dtype=np.float32)
    tris = np.asarray(vertices, dtype=np.float32)[np.asarray(faces, dtype=np.int32)]
    normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    norms = np.linalg.norm(normals, axis=1, keepdims=True)
    normals /= np.maximum(norms, 1e-7)
    out = np.empty((len(tris) * 3, 6), dtype=np.float32)
    out[:, :3] = tris.reshape(-1, 3)
    out[:, 3:6] = np.repeat(normals, 3, axis=0)
    return out


BOX = ring_mesh(4)
BOX = (
    (BOX[0] @ np.array([[1.0, 1.0, 0.0], [-1.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)).astype(np.float32),
    BOX[1],
)
CYL = ring_mesh()
TAPER = ring_mesh(7, ((0.0, 1.0), (1.0, 0.18)))
BALL = ring_mesh(
    12,
    [(math.sin(a), max(0.001, math.cos(a))) for a in np.linspace(-PI / 2.0, PI / 2.0, 8)],
)

UNIT_SHAPES = (BOX, CYL, TAPER, BALL)
UNIT_FLAT_BUFFERS = tuple(expand_flat_mesh(v, f) for v, f in UNIT_SHAPES)
_SHAPE_ID_BY_OBJ = {id(shape): idx for idx, shape in enumerate(UNIT_SHAPES)}
SHAPE_BOX, SHAPE_CYL, SHAPE_TAPER, SHAPE_BALL = 0, 1, 2, 3

# Instance layout: 17 float32s per instance
# [m0x, m0y, m0z, m1x, m1y, m1z, m2x, m2y, m2z, tx, ty, tz, r, g, b, group_id, unlit]
INSTANCE_FLOATS = 17
MAX_GROUPS = 16


class GroupTable:
    """Deterministic mapping between named material/lighting groups and shader slot IDs (0..15)."""

    def __init__(self, initial: Sequence[str] = ("room", "emissive", "tv", "lamp", "window", "flame", "confetti", "cream")):
        self._name_to_id: dict[str, int] = {}
        for name in initial:
            self.index(name)

    def index(self, name: str | int | None) -> int:
        if name is None:
            return 0
        if isinstance(name, int):
            return max(0, min(MAX_GROUPS - 1, name))
        idx = self._name_to_id.get(name)
        if idx is not None:
            return idx
        if len(self._name_to_id) >= MAX_GROUPS:
            return 0
        idx = len(self._name_to_id)
        self._name_to_id[name] = idx
        return idx

    def resolve_tints(self, state: Mapping[str, object] | None) -> np.ndarray:
        """Convert a light-state dict into a (16, 3) float32 uniform array."""
        tints = np.ones((MAX_GROUPS, 3), dtype=np.float32)
        if not state:
            return tints
        room_val = state.get("room", (1.0, 1.0, 1.0))
        room_rgb = _to_rgb3(room_val)
        tints[0] = room_rgb
        for name, idx in self._name_to_id.items():
            if idx == 0:
                continue
            if name in state:
                tints[idx] = _to_rgb3(state[name])
            elif name == "emissive":
                tints[idx] = _to_rgb3(state.get("emissive", 1.0))
            else:
                tints[idx] = room_rgb
        return tints

    @property
    def names(self) -> dict[str, int]:
        return dict(self._name_to_id)


def _to_rgb3(val) -> np.ndarray:
    arr = np.asarray(val, dtype=np.float32).reshape(-1)
    if arr.size == 1:
        return np.array([arr[0], arr[0], arr[0]], dtype=np.float32)
    return arr[:3].astype(np.float32, copy=False)


class SceneBuilder:
    """High-speed instanced scene accumulator for ``FastBlockoutRenderer``.

    Primitive calls (``box``, ``ball``, ``link``, ``mesh``, ``boxes_batch``) record only
    68-byte affine instance rows (no CPU vertex transformation, no CPU cross products).
    Custom polygons (``poly``, ``hoop``) are packed into a compact custom mesh list.
    Named 3D landmarks can be registered for automatic 2D framing and occlusion checks.
    """

    def __init__(self, groups: GroupTable | None = None):
        self.groups = groups if groups is not None else GroupTable()
        self._inst_rows: list[list[tuple]] = [[] for _ in range(len(UNIT_SHAPES))]
        self._inst_batches: list[list[np.ndarray]] = [[] for _ in range(len(UNIT_SHAPES))]
        self._custom_meshes: list[tuple[np.ndarray, np.ndarray, tuple[float, float, float], int, float]] = []
        self.landmarks: dict[str, np.ndarray] = {}

    def clear(self) -> None:
        for lst in self._inst_rows:
            lst.clear()
        for lst in self._inst_batches:
            lst.clear()
        self._custom_meshes.clear()
        self.landmarks.clear()

    def mark(self, name: str, point: Sequence[float]) -> None:
        """Register a named 3D landmark (e.g. 'spencer_head', 'cake_flame') for framing telemetry."""
        self.landmarks[name] = vec(point)

    def add_instance(
        self,
        shape_id: int,
        p: Sequence[float],
        scale: Sequence[float],
        color: Sequence[float],
        basis: np.ndarray | None = None,
        unlit: bool = False,
        group: str | int | None = None,
    ) -> None:
        sx, sy, sz = float(scale[0]), float(scale[1]), float(scale[2])
        px, py, pz = float(p[0]), float(p[1]), float(p[2])
        cr, cg, cb = float(color[0]), float(color[1]), float(color[2])
        gid = float(self.groups.index(group if group is not None else ("emissive" if unlit else "room")))
        uf = 1.0 if unlit else 0.0
        if basis is None:
            self._inst_rows[shape_id].append(
                (sx, 0.0, 0.0, 0.0, sy, 0.0, 0.0, 0.0, sz, px, py, pz, cr, cg, cb, gid, uf)
            )
        else:
            b00, b01, b02 = float(basis[0, 0]), float(basis[0, 1]), float(basis[0, 2])
            b10, b11, b12 = float(basis[1, 0]), float(basis[1, 1]), float(basis[1, 2])
            b20, b21, b22 = float(basis[2, 0]), float(basis[2, 1]), float(basis[2, 2])
            self._inst_rows[shape_id].append(
                (
                    b00 * sx, b10 * sx, b20 * sx,
                    b01 * sy, b11 * sy, b21 * sy,
                    b02 * sz, b12 * sz, b22 * sz,
                    px, py, pz,
                    cr, cg, cb,
                    gid, uf,
                )
            )

    def boxes_batch(
        self,
        centers: np.ndarray,
        scales: np.ndarray,
        colors: np.ndarray,
        yaws_rad: np.ndarray | None = None,
        group: str | int = "confetti",
        unlit: bool = True,
    ) -> None:
        """Vectorized batch emitter for N boxes (e.g. confetti, sparks, tiles) in ~0.05 ms."""
        centers = np.asarray(centers, dtype=np.float32)
        n = len(centers)
        if n == 0:
            return
        scales = np.broadcast_to(np.asarray(scales, dtype=np.float32), (n, 3))
        colors = np.broadcast_to(np.asarray(colors, dtype=np.float32)[..., :3], (n, 3))
        arr = np.zeros((n, INSTANCE_FLOATS), dtype=np.float32)
        if yaws_rad is None:
            arr[:, 0] = scales[:, 0]
            arr[:, 4] = scales[:, 1]
            arr[:, 8] = scales[:, 2]
        else:
            yaws_rad = np.asarray(yaws_rad, dtype=np.float32)
            c = np.cos(yaws_rad)
            s = np.sin(yaws_rad)
            arr[:, 0] = c * scales[:, 0]
            arr[:, 1] = s * scales[:, 0]
            arr[:, 3] = -s * scales[:, 1]
            arr[:, 4] = c * scales[:, 1]
            arr[:, 8] = scales[:, 2]
        arr[:, 9:12] = centers
        arr[:, 12:15] = colors
        arr[:, 15] = float(self.groups.index(group))
        arr[:, 16] = 1.0 if unlit else 0.0
        self._inst_batches[SHAPE_BOX].append(arr)

    def add_poly(
        self,
        vertices: Sequence[Sequence[float]],
        faces: Sequence[Sequence[int]],
        color: Sequence[float],
        unlit: bool = False,
        group: str | int | None = None,
    ) -> None:
        v = np.asarray(vertices, dtype=np.float32)
        f = np.asarray(faces, dtype=np.int32)
        if len(f) == 0:
            return
        gid = self.groups.index(group if group is not None else ("emissive" if unlit else "room"))
        self._custom_meshes.append((v, f, (float(color[0]), float(color[1]), float(color[2])), gid, 1.0 if unlit else 0.0))

    # Convenience methods mirroring free functions
    def box(self, p, half, color, basis=None, unlit: bool = False, group: str | int | None = None) -> None:
        self.add_instance(SHAPE_BOX, p, half, color, basis=basis, unlit=unlit, group=group)

    def unlit_box(self, p, half, color, group: str | int = "emissive", basis=None) -> None:
        self.add_instance(SHAPE_BOX, p, half, color, basis=basis, unlit=True, group=group)

    def ball(self, p, radii, color, basis=None, unlit: bool = False, group: str | int | None = None) -> None:
        if isinstance(radii, (int, float)):
            radii = (radii, radii, radii)
        self.add_instance(SHAPE_BALL, p, radii, color, basis=basis, unlit=unlit, group=group)

    def cyl(self, p, radius, height, color, basis=None, unlit: bool = False, group: str | int | None = None) -> None:
        self.add_instance(SHAPE_CYL, p, (radius, radius, height), color, basis=basis, unlit=unlit, group=group)

    def taper(self, p, radius, height, color, basis=None, unlit: bool = False, group: str | int | None = None) -> None:
        self.add_instance(SHAPE_TAPER, p, (radius, radius, height), color, basis=basis, unlit=unlit, group=group)

    def link(self, a, b, radius, color, shape=CYL, wide: float = 1.0, unlit: bool = False, group: str | int | None = None) -> None:
        link(self, a, b, radius, color, shape=shape, wide=wide, unlit=unlit, group=group)

    def poly(self, vertices, faces, color, unlit: bool = False, group: str | int | None = None) -> None:
        self.add_poly(vertices, faces, color, unlit=unlit, group=group)

    def hoop(self, center, radius, tube, color, plane: str = "xy", unlit: bool = False, twist: float = 0.0, group: str | int | None = None) -> None:
        hoop(self, center, radius, tube, color, plane=plane, unlit=unlit, twist=twist, group=group)

    def actor(self, p, heading, pose, palette, head_yaw: float = 0.0, bounce: float = 0.0, name: str | None = None, group: str | int = "room") -> dict[str, np.ndarray]:
        return actor(self, p, heading, pose, palette, head_yaw=head_yaw, bounce=bounce, name=name, group=group)

    def finalize_instances(self) -> list[np.ndarray]:
        """Return 4 contiguous (N_i, 17) float32 arrays for BOX, CYL, TAPER, BALL."""
        result: list[np.ndarray] = []
        for idx in range(len(UNIT_SHAPES)):
            parts = list(self._inst_batches[idx])
            rows = self._inst_rows[idx]
            if rows:
                parts.append(np.asarray(rows, dtype=np.float32))
            if not parts:
                result.append(np.zeros((0, INSTANCE_FLOATS), dtype=np.float32))
            elif len(parts) == 1:
                result.append(np.ascontiguousarray(parts[0], dtype=np.float32))
            else:
                result.append(np.ascontiguousarray(np.concatenate(parts, axis=0), dtype=np.float32))
        return result

    def finalize_custom_vertices(self) -> np.ndarray:
        """Pack all custom polygons into one (N_verts, 11) float32 array:
        [px, py, pz, nx, ny, nz, r, g, b, group_id, unlit]."""
        if not self._custom_meshes:
            return np.zeros((0, 11), dtype=np.float32)
        return pack_mesh_tuples(self._custom_meshes)

    def bake_static_vertices(self) -> np.ndarray:
        """Bake all instances + custom polygons into ONE static (N_verts, 11) float32 VBO."""
        chunks: list[np.ndarray] = []
        insts = self.finalize_instances()
        for shape_id, arr in enumerate(insts):
            if len(arr) == 0:
                continue
            unit = UNIT_FLAT_BUFFERS[shape_id]  # (V, 6)
            v_pos = unit[:, :3]
            v_nrm = unit[:, 3:6]
            v_count = len(unit)
            n_inst = len(arr)
            # Vectorized transform of all instances of this unit shape at once
            m0 = arr[:, 0:3]  # (N, 3)
            m1 = arr[:, 3:6]
            m2 = arr[:, 6:9]
            t = arr[:, 9:12]
            # (N, V, 3)
            pos = (
                m0[:, None, :] * v_pos[None, :, 0:1]
                + m1[:, None, :] * v_pos[None, :, 1:2]
                + m2[:, None, :] * v_pos[None, :, 2:3]
                + t[:, None, :]
            )
            # Exact cofactor matrix normal transform
            c0 = np.cross(m1, m2)
            c1 = np.cross(m2, m0)
            c2 = np.cross(m0, m1)
            det_sign = np.where(np.einsum("ij,ij->i", m0, c0) < 0.0, -1.0, 1.0).astype(np.float32)
            nrm = (
                c0[:, None, :] * v_nrm[None, :, 0:1]
                + c1[:, None, :] * v_nrm[None, :, 1:2]
                + c2[:, None, :] * v_nrm[None, :, 2:3]
            ) * det_sign[:, None, None]
            nrm /= np.maximum(np.linalg.norm(nrm, axis=2, keepdims=True), 1e-7)

            out = np.empty((n_inst, v_count, 11), dtype=np.float32)
            out[:, :, 0:3] = pos
            out[:, :, 3:6] = nrm
            out[:, :, 6:9] = arr[:, None, 12:15]
            out[:, :, 9] = arr[:, None, 15]
            out[:, :, 10] = arr[:, None, 16]
            chunks.append(out.reshape(-1, 11))

        custom = self.finalize_custom_vertices()
        if len(custom):
            chunks.append(custom)
        if not chunks:
            return np.zeros((0, 11), dtype=np.float32)
        return np.ascontiguousarray(np.concatenate(chunks, axis=0), dtype=np.float32)

    def digest(self) -> str:
        """Fast SHA-256 of current scene contents for shot-level incremental caching."""
        h = hashlib.sha256()
        for arr in self.finalize_instances():
            h.update(arr.shape[0].to_bytes(4, "little"))
            if len(arr):
                h.update(arr.tobytes())
        for v, f, col, gid, uf in self._custom_meshes:
            h.update(v.tobytes())
            h.update(f.tobytes())
            h.update(np.asarray((*col, gid, uf), dtype=np.float32).tobytes())
        return h.hexdigest()


def pack_mesh_tuples(
    meshes: Sequence[tuple[np.ndarray, np.ndarray, tuple[float, float, float], int, float]],
) -> np.ndarray:
    """Vectorized single-pass packer for arbitrary polygon meshes -> (N_verts, 11) float32."""
    total_tris = sum(len(m[1]) for m in meshes)
    if total_tris == 0:
        return np.zeros((0, 11), dtype=np.float32)
    tris = np.empty((total_tris, 3, 3), dtype=np.float32)
    meta = np.empty((total_tris, 5), dtype=np.float32)  # r, g, b, gid, unlit
    offset = 0
    for verts, faces, col, gid, uf in meshes:
        n = len(faces)
        if n == 0:
            continue
        tris[offset : offset + n] = verts[faces]
        meta[offset : offset + n, 0] = col[0]
        meta[offset : offset + n, 1] = col[1]
        meta[offset : offset + n, 2] = col[2]
        meta[offset : offset + n, 3] = float(gid)
        meta[offset : offset + n, 4] = float(uf)
        offset += n
    # ONE vectorized cross product + norm across ALL dynamic triangles at once!
    normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-7)
    out = np.empty((total_tris, 3, 11), dtype=np.float32)
    out[:, :, 0:3] = tris
    out[:, :, 3:6] = normals[:, None, :]
    out[:, :, 6:11] = meta[:, None, :]
    return np.ascontiguousarray(out.reshape(-1, 11), dtype=np.float32)


def pack_legacy_items(items: Sequence[Mapping[str, object]], groups: GroupTable) -> np.ndarray:
    """Vectorized single-pass packer for legacy ``[{"vertices","faces","color","unlit","group"}]`` dicts."""
    tuples = []
    for item in items:
        faces = item["faces"]
        if len(faces) == 0:
            continue
        verts = np.asarray(item["vertices"], dtype=np.float32)
        f_arr = np.asarray(faces, dtype=np.int32)
        col = item["color"]
        unlit = bool(item.get("unlit", False))
        grp = item.get("group", "emissive" if unlit else "room")
        gid = groups.index(grp)
        tuples.append((verts, f_arr, (float(col[0]), float(col[1]), float(col[2])), gid, 1.0 if unlit else 0.0))
    return pack_mesh_tuples(tuples)


# ---------------------------------------------------------------- Unified free-function API
# Works identically whether ``out`` is a fast ``SceneBuilder`` or a legacy ``list``.
def mesh(out, shape, p, scale, color, basis=None, unlit: bool = False, group: str | int | None = None):
    if isinstance(out, SceneBuilder):
        sid = _SHAPE_ID_BY_OBJ.get(id(shape))
        if sid is not None:
            out.add_instance(sid, p, scale, color, basis=basis, unlit=unlit, group=group)
            return
        v, f = shape
        v = v * vec(scale)
        if basis is not None:
            v = v @ basis.T
        out.add_poly(v + vec(p), f, color, unlit=unlit, group=group)
        return
    v, f = shape
    v = v * vec(scale)
    if basis is not None:
        v = v @ basis.T
    entry = {"vertices": v + vec(p), "faces": f, "color": color, "unlit": unlit}
    if group is not None:
        entry["group"] = group
    out.append(entry)


def box(out, p, half, color, basis=None, unlit: bool = False, group: str | int | None = None):
    mesh(out, BOX, p, half, color, basis=basis, unlit=unlit, group=group)


def unlit_box(out, p, half, color, group: str | int = "emissive", basis=None):
    mesh(out, BOX, p, half, color, basis=basis, unlit=True, group=group)


def ball(out, p, radii, color, basis=None, unlit: bool = False, group: str | int | None = None):
    if isinstance(radii, (int, float)):
        radii = (radii, radii, radii)
    mesh(out, BALL, p, radii, color, basis=basis, unlit=unlit, group=group)


def link(out, a, b, radius, color, shape=CYL, wide: float = 1.0, unlit: bool = False, group: str | int | None = None):
    ax, ay, az = float(a[0]), float(a[1]), float(a[2])
    dx = float(b[0]) - ax
    dy = float(b[1]) - ay
    dz = float(b[2]) - az
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    if length < 1e-5:
        return
    inv_l = 1.0 / length
    zx, zy, zz = dx * inv_l, dy * inv_l, dz * inv_l
    if abs(zz) < 0.94:
        # up = (0, 0, 1) -> x = up x z = (-zy, zx, 0)
        xx, xy, xz = -zy, zx, 0.0
    else:
        # up = (0, 1, 0) -> x = up x z = (zz, 0, -zx)
        xx, xy, xz = zz, 0.0, -zx
    xl = math.sqrt(xx * xx + xy * xy + xz * xz)
    if xl < 1e-7:
        return
    inv_x = 1.0 / xl
    xx, xy, xz = xx * inv_x, xy * inv_x, xz * inv_x
    # y = z x x
    yx = zy * xz - zz * xy
    yy = zz * xx - zx * xz
    yz = zx * xy - zy * xx

    if isinstance(out, SceneBuilder):
        sid = _SHAPE_ID_BY_OBJ.get(id(shape))
        if sid is not None:
            r = float(radius)
            rw = r * float(wide)
            cr, cg, cb = float(color[0]), float(color[1]), float(color[2])
            gid = float(out.groups.index(group if group is not None else ("emissive" if unlit else "room")))
            uf = 1.0 if unlit else 0.0
            out._inst_rows[sid].append(
                (
                    xx * r, xy * r, xz * r,
                    yx * rw, yy * rw, yz * rw,
                    zx * length, zy * length, zz * length,
                    ax, ay, az,
                    cr, cg, cb,
                    gid, uf,
                )
            )
            return
    basis = np.array(((xx, yx, zx), (xy, yy, zy), (xz, yz, zz)), dtype=np.float32)
    mesh(out, shape, (ax, ay, az), (radius, radius * wide, length), color, basis=basis, unlit=unlit, group=group)


def poly(out, vertices, faces, color, unlit: bool = False, group: str | int | None = None):
    if isinstance(out, SceneBuilder):
        out.add_poly(vertices, faces, color, unlit=unlit, group=group)
        return
    entry = {"vertices": vec(vertices), "faces": np.asarray(faces, dtype=np.int32), "color": color, "unlit": unlit}
    if group is not None:
        entry["group"] = group
    out.append(entry)


def hoop(out, center, radius, tube, color, plane: str = "xy", unlit: bool = False, twist: float = 0.0, group: str | int | None = None):
    sides, segments = 5, 32
    cx, cy, cz = float(center[0]), float(center[1]), float(center[2])
    a_vals = np.arange(segments, dtype=np.float32) * (2.0 * PI / segments) + float(twist)
    b_vals = np.arange(sides, dtype=np.float32) * (2.0 * PI / sides)
    ca, sa = np.cos(a_vals)[:, None], np.sin(a_vals)[:, None]
    cb, sb = np.cos(b_vals)[None, :], np.sin(b_vals)[None, :]
    r_ring = radius + tube * cb
    px = r_ring * ca
    py = r_ring * sa
    pz = np.broadcast_to(tube * sb, px.shape)
    if plane == "xy":
        verts = np.stack((px + cx, py + cy, pz + cz), axis=-1).reshape(-1, 3)
    else:
        verts = np.stack((px + cx, pz + cy, py + cz), axis=-1).reshape(-1, 3)
    i = np.arange(segments, dtype=np.int32)[:, None]
    j = np.arange(sides, dtype=np.int32)[None, :]
    inext = (i + 1) % segments
    jnext = (j + 1) % sides
    a_idx = i * sides + j
    b_idx = i * sides + jnext
    c_idx = inext * sides + j
    d_idx = inext * sides + jnext
    f1 = np.stack((a_idx, b_idx, c_idx), axis=-1).reshape(-1, 3)
    f2 = np.stack((b_idx, d_idx, c_idx), axis=-1).reshape(-1, 3)
    faces = np.concatenate((f1, f2), axis=0)
    poly(out, verts, faces, color, unlit=unlit, group=group)


def actor(
    out,
    p: Sequence[float],
    heading: float,
    pose: Mapping[str, Sequence[float]],
    palette: Mapping[str, object],
    head_yaw: float = 0.0,
    bounce: float = 0.0,
    name: str | None = None,
    group: str | int = "room",
) -> dict[str, np.ndarray]:
    """Emit an articulated blockout character with clear orientation cues and joint landmarks.

    ``palette`` keys (all optional with clean defaults):
    ``top``, ``bottom``, ``shoe``, ``hair``, ``skin``, ``accent``, ``ears`` (bool).
    """
    px, py = float(p[0]), float(p[1])
    pz = (float(p[2]) if len(p) >= 3 else 0.0) + float(bounce)
    base = np.array([px, py, pz], dtype=np.float32)

    a = math.radians(heading)
    c, s = math.cos(a), math.sin(a)
    basis = np.array(((c, -s, 0.0), (s, c, 0.0), (0.0, 0.0, 1.0)), dtype=np.float32)

    def wp(local) -> np.ndarray:
        lx, ly, lz = float(local[0]), float(local[1]), float(local[2])
        return np.array([px + c * lx - s * ly, py + s * lx + c * ly, pz + lz], dtype=np.float32)

    hip = wp(pose["hip"])
    sh = wp(pose["shoulder"])
    head = wp(pose["head"])
    ls = sh + np.array([-s * 0.19, c * 0.19, -0.02], dtype=np.float32)
    rs = sh + np.array([s * 0.19, -c * 0.19, -0.02], dtype=np.float32)
    lh = hip + np.array([-s * 0.10, c * 0.10, -0.02], dtype=np.float32)
    rh = hip + np.array([s * 0.10, -c * 0.10, -0.02], dtype=np.float32)

    def _joint(primary: str, alt: str | None = None) -> np.ndarray | None:
        if primary in pose:
            return wp(pose[primary])
        if alt and alt in pose:
            return wp(pose[alt])
        return None

    lha = _joint("hand_l", "ha_l")
    rha = _joint("hand_r", "ha_r")
    lf = _joint("foot_l", "ft_l")
    rf = _joint("foot_r", "ft_r")
    assert lha is not None and rha is not None and lf is not None and rf is not None

    # Automatic natural elbow & knee midpoints when caller only specifies hands & feet
    fwd_body = np.array([c, s, 0.0], dtype=np.float32)
    right_body = np.array([s, -c, 0.0], dtype=np.float32)
    le = _joint("elbow_l", "el_l")
    if le is None:
        le = (ls + lha) * 0.5 - fwd_body * 0.06 - right_body * 0.05 - np.array([0.0, 0.0, 0.06], dtype=np.float32)
    re = _joint("elbow_r", "el_r")
    if re is None:
        re = (rs + rha) * 0.5 - fwd_body * 0.06 + right_body * 0.05 - np.array([0.0, 0.0, 0.06], dtype=np.float32)
    lk = _joint("knee_l", "kn_l")
    if lk is None:
        lk = (lh + lf) * 0.5 + fwd_body * 0.08
    rk = _joint("knee_r", "kn_r")
    if rk is None:
        rk = (rh + rf) * 0.5 + fwd_body * 0.08

    top = palette.get("top", (0.55, 0.58, 0.65))
    bot = palette.get("bottom", (0.25, 0.28, 0.34))
    shoe = palette.get("shoe", (0.18, 0.18, 0.20))
    hair = palette.get("hair", (0.14, 0.12, 0.12))
    skin = palette.get("skin", (0.86, 0.72, 0.62))
    accent = palette.get("accent", top)

    # Torso & pelvis
    link(out, hip, sh, 0.145, top, CYL, wide=1.22, group=group)
    ball(out, hip, (0.135, 0.165, 0.10), bot, basis, group=group)
    ball(out, sh, (0.13, 0.20, 0.095), accent, basis, group=group)

    # Legs & shoes
    for h_pt, k_pt, f_pt in ((lh, lk, lf), (rh, rk, rf)):
        link(out, h_pt, k_pt, 0.072, bot, group=group)
        link(out, k_pt, f_pt, 0.058, bot, group=group)
        ball(out, k_pt, (0.062, 0.062, 0.062), bot, group=group)
        ball(out, f_pt + np.array([c * 0.04, s * 0.04, 0.04], dtype=np.float32), (0.105, 0.055, 0.045), shoe, basis, group=group)

    # Arms & hands
    for s_pt, e_pt, ha_pt in ((ls, le, lha), (rs, re, rha)):
        link(out, s_pt, e_pt, 0.052, top, group=group)
        link(out, e_pt, ha_pt, 0.044, top, group=group)
        ball(out, e_pt, (0.048, 0.048, 0.048), top, group=group)
        ball(out, ha_pt, (0.042, 0.042, 0.042), skin, group=group)

    # Neck & head (rotated by head_yaw)
    link(out, sh + np.array([0.0, 0.0, 0.04], dtype=np.float32), head - np.array([0.0, 0.0, 0.07], dtype=np.float32), 0.048, skin, group=group)
    hb = basis_of(heading + head_yaw)
    fwd = hb[:, 0]
    right = -hb[:, 1]
    ball(out, head, (0.128, 0.120, 0.142), hair, hb, group=group)
    ball(out, head + fwd * 0.05 - np.array([0.0, 0.0, 0.02], dtype=np.float32), (0.112, 0.105, 0.122), skin, hb, group=group)
    # Eyes & nose orientation cues
    eye_col = (0.12, 0.12, 0.14)
    for side in (-1.0, 1.0):
        ball(out, head + fwd * 0.148 + right * (side * 0.040) - np.array([0.0, 0.0, 0.012], dtype=np.float32), (0.014, 0.014, 0.014), eye_col, group=group)
    ball(out, head + fwd * 0.162 - np.array([0.0, 0.0, 0.036], dtype=np.float32), (0.016, 0.012, 0.012), skin, group=group)

    if palette.get("ears"):
        for side in (-1.0, 1.0):
            ear_base = head + right * (side * 0.072) + np.array([0.0, 0.0, 0.115], dtype=np.float32)
            ear_tip = ear_base + right * (side * 0.035) + np.array([0.0, 0.0, 0.115], dtype=np.float32)
            link(out, ear_base, ear_tip, 0.038, hair, TAPER, group=group)

    joints = {
        "head": head,
        "shoulder": sh,
        "hip": hip,
        "hand_l": lha,
        "hand_r": rha,
        "foot_l": lf,
        "foot_r": rf,
        "forward": fwd,
        "right": right,
        "base": base,
    }
    if name and isinstance(out, SceneBuilder):
        out.mark(f"{name}_head", head)
        out.mark(f"{name}_torso", (hip + sh) * 0.5)
        out.mark(f"{name}_hand_l", lha)
        out.mark(f"{name}_hand_r", rha)
        out.mark(f"{name}_feet", (lf + rf) * 0.5)
    return joints
