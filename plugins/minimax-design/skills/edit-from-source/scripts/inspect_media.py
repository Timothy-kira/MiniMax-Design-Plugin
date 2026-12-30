"""VLM-native media inspection for Agent video editing (`inspect_edit_media`).

Design constraints matched to real multimodal LLM mechanics:
1. No giant vertical sheets that trigger VLM downscaling: every contact sheet page is
   bounded to <= 1536 x 1152 px (4x3 landscape tiles or 5x2 portrait tiles) and saved
   as universal 4:4:4 JPEG (quality=88) in ~/.minimax-design/cache/inspect/ with ZERO
   loose PNG clutter in user project folders.
2. Bold >= 22 px TrueType high-contrast badges (`f0185  7.71s`) so frame numbers never
   blur into illegible 4px smudges.
3. No multi-hundred-element per-frame float arrays in JSON: returns compact tables of
   shot boundaries, active/quiet audio spans, motion settle runs, or seam integrity checks.
"""

from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from media_input import edit_cache_subdir, polite_threads, prune_edit_cache, resolve_media_input

VIEWS = ("shots", "range", "seams")
MAX_CANVAS_W = 1536
MAX_CANVAS_H = 1152


def _load_bold_font(size: int = 22):
    from PIL import ImageFont

    candidates = [
        # Windows
        r"C:\Windows\Fonts\consolab.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\msyhbd.ttc",
        # macOS
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        # Linux
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _normalize_crop_box(crop: list[float] | tuple[float, ...] | None, width: int, height: int) -> tuple[int, int, int, int] | None:
    if crop is None:
        return None
    if not isinstance(crop, (list, tuple)) or len(crop) != 4:
        raise ValueError("crop must be a 4-number list [x0, y0, x1, y1] (normalized 0..1 or pixel coordinates)")
    vals = [float(v) for v in crop]
    if any(not math.isfinite(v) for v in vals):
        raise ValueError("crop values must be finite numbers")
    x0, y0, x1, y1 = vals
    if max(abs(v) for v in vals) <= 1.0001 and max(vals) <= 1.0001 and min(vals) >= -0.0001:
        px0 = int(round(max(0.0, min(1.0, x0)) * width))
        py0 = int(round(max(0.0, min(1.0, y0)) * height))
        px1 = int(round(max(0.0, min(1.0, x1)) * width))
        py1 = int(round(max(0.0, min(1.0, y1)) * height))
    else:
        px0 = int(round(max(0.0, min(float(width), x0))))
        py0 = int(round(max(0.0, min(float(height), y0))))
        px1 = int(round(max(0.0, min(float(width), x1))))
        py1 = int(round(max(0.0, min(float(height), y1))))
    if px1 - px0 < 16 or py1 - py0 < 16:
        raise ValueError(f"crop box ({px0}, {py0}, {px1}, {py1}) is too small (minimum 16x16 pixels)")
    return (px0, py0, px1, py1)


def _extract_luma_grid(frame, crop_box: tuple[int, int, int, int] | None = None, step: int = 4):
    """Fast luma plane extraction directly from decoded YUV frame without RGB conversion."""
    import numpy as np

    w = frame.width
    h = frame.height
    fmt_name = frame.format.name if frame.format else ""
    first_bits = frame.format.components[0].bits if (frame.format and frame.format.components) else 8
    if first_bits == 8 and (fmt_name.startswith("yuv") or fmt_name in {"nv12", "nv21", "gray"}):
        plane = frame.planes[0]
        stride = plane.line_size
        if stride > 0:
            raw = np.frombuffer(plane, dtype=np.uint8)
            usable = h * stride
            if raw.size >= usable:
                y2d = raw[:usable].reshape(h, stride)[:, :w]
            else:
                y2d = frame.to_ndarray(format="gray")
        else:
            y2d = frame.to_ndarray(format="gray")
    else:
        y2d = frame.to_ndarray(format="gray")

    if crop_box is not None:
        x0, y0, x1, y1 = crop_box
        roi = y2d[y0:y1, x0:x1]
        sub = max(1, min(step, min(roi.shape[0], roi.shape[1]) // 24 or 1))
        return roi[::sub, ::sub].astype(np.float32)
    return y2d[::step, ::step].astype(np.float32)


def _decode_audio_envelope(
    src_path: Path,
    *,
    fps: float,
    win_s: float = 0.02,
    check_seam_frames: list[int] | None = None,
) -> dict[str, Any]:
    """Decode first audio stream once into compact 20ms RMS dB windows + breath-preserving active/quiet spans."""
    import av
    import numpy as np

    with av.open(str(src_path)) as container:
        if not container.streams.audio:
            return {
                "has_audio": False,
                "codec": None,
                "sample_rate": None,
                "channels": None,
                "duration_s": 0.0,
                "win_s": win_s,
                "win_db": [],
                "spans": [],
                "seam_jumps": [],
            }
        astream = container.streams.audio[0]
        sr = int(astream.codec_context.sample_rate or 48000)
        ch = int(astream.codec_context.channels or 2)
        codec = astream.codec_context.name
        resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=sr)
        chunks = []
        for afr in container.decode(astream):
            for out_fr in resampler.resample(afr):
                chunks.append(out_fr.to_ndarray()[0])
        for out_fr in resampler.resample(None):
            chunks.append(out_fr.to_ndarray()[0])

    if not chunks:
        return {
            "has_audio": True,
            "codec": codec,
            "sample_rate": sr,
            "channels": ch,
            "duration_s": 0.0,
            "win_s": win_s,
            "win_db": [],
            "spans": [],
            "seam_jumps": [],
        }

    mono = np.concatenate(chunks).astype(np.float32)
    total_samples = int(mono.shape[0])
    dur_s = total_samples / float(sr)
    step = max(1, int(round(sr * win_s)))
    n_wins = max(1, math.ceil(total_samples / step))
    pad_len = n_wins * step - total_samples
    padded = np.pad(mono, (0, pad_len)) if pad_len > 0 else mono
    blocks = padded.reshape(n_wins, step)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12)
    win_db = (20.0 * np.log10(np.maximum(rms, 1e-6))).astype(np.float32)

    # Adaptive active/quiet threshold: max(-45 dB, p85 - 18 dB), clamped to [-48, -28] dB
    non_silent = win_db[win_db > -65.0]
    if non_silent.size > 0:
        p85 = float(np.percentile(non_silent, 85))
        thresh_db = max(-45.0, min(-28.0, p85 - 18.0))
    else:
        thresh_db = -45.0

    active_mask = (win_db >= thresh_db).tolist()
    # Bridge only sub-40ms micro-dips (<= 2 * 20ms) so >=60ms breath/clause cut points (气口) remain visible!
    i = 0
    while i < len(active_mask):
        if not active_mask[i]:
            j = i
            while j < len(active_mask) and not active_mask[j]:
                j += 1
            if i > 0 and j < len(active_mask) and (j - i) <= 2:
                for k in range(i, j):
                    active_mask[k] = True
            i = j
        else:
            i += 1

    spans: list[dict[str, Any]] = []
    i = 0
    while i < len(active_mask):
        kind = "active" if active_mask[i] else "quiet"
        j = i + 1
        while j < len(active_mask) and ("active" if active_mask[j] else "quiet") == kind:
            j += 1
        t0 = round(i * win_s, 3)
        t1 = round(min(dur_s, j * win_s), 3)
        if t1 > t0:
            seg_db = win_db[i:j]
            spans.append({
                "kind": kind,
                "start_s": t0,
                "end_s": t1,
                "start_frame": int(round(t0 * fps)),
                "end_frame": int(round(t1 * fps)),
                "mean_db": round(float(np.mean(seg_db)), 1),
                "peak_db": round(float(np.max(seg_db)), 1),
            })
        i = j

    seam_jumps: list[dict[str, Any]] = []
    if check_seam_frames and fps > 0:
        radius = max(8, int(round(0.004 * sr)))
        for cf in check_seam_frames:
            center = int(round((cf / fps) * sr))
            lo = max(1, center - radius)
            hi = min(total_samples, center + radius)
            if hi > lo + 1:
                step_jump = float(np.max(np.abs(np.diff(mono[lo - 1 : hi]))))
                if step_jump >= 0.55:
                    seam_jumps.append({
                        "cut_frame": cf,
                        "time_s": round(cf / fps, 3),
                        "max_sample_jump": round(step_jump, 3),
                    })

    return {
        "has_audio": True,
        "codec": codec,
        "sample_rate": sr,
        "channels": ch,
        "duration_s": round(dur_s, 4),
        "threshold_db": round(thresh_db, 1),
        "win_s": win_s,
        "win_db": win_db.tolist(),
        "spans": spans[:40],
        "total_spans": len(spans),
        "seam_jumps": seam_jumps,
    }


def _detect_shot_cuts(diffs: list[float], *, min_gap: int = 6) -> list[int]:
    """Return sorted start frames of detected hard cuts (excluding frame 0)."""
    import numpy as np

    if len(diffs) < 3:
        return []
    arr = np.asarray(diffs, dtype=np.float32)
    n = arr.shape[0]
    candidates: list[tuple[float, int]] = []
    half_w = 10
    for idx in range(n):
        val = float(arr[idx])
        if val < 11.5:
            continue
        lo = max(0, idx - half_w)
        hi = min(n, idx + half_w + 1)
        neighbors = np.delete(arr[lo:hi], idx - lo)
        med = float(np.median(neighbors)) if neighbors.size > 0 else 0.0
        # Local maximum & strong spike relative to local motion
        is_local_peak = (idx == 0 or val >= float(arr[idx - 1])) and (idx == n - 1 or val >= float(arr[idx + 1]))
        if is_local_peak and val >= max(12.5, med * 3.4 + 4.0):
            candidates.append((val, idx + 1))

    candidates.sort(reverse=True)
    chosen: list[int] = []
    for _, cut_frame in candidates:
        if all(abs(cut_frame - existing) >= min_gap for existing in chosen):
            chosen.append(cut_frame)
    return sorted(chosen)


def _render_vlm_sheets(
    tiles: list[dict[str, Any]],
    out_dir: Path,
    *,
    prefix: str = "sheet",
    cols_override: int | None = None,
    rows_override: int | None = None,
) -> list[str]:
    """Render bounded <= 1536x1152 JPEG sheets with >=22px bold high-contrast frame badges."""
    from PIL import Image, ImageDraw, ImageOps

    if not tiles:
        return []
    sample_im = tiles[0]["image"]
    aspect = sample_im.width / float(max(1, sample_im.height))
    if cols_override and rows_override:
        cols, rows = cols_override, rows_override
    elif aspect < 1.1:
        cols, rows = 5, 2  # 10 tall/portrait tiles per page
    else:
        cols, rows = 4, 3  # 12 landscape tiles per page

    per_page = cols * rows
    cell_w = MAX_CANVAS_W // cols
    header_h = 34
    pic_w = cell_w - 8
    pic_h = min((MAX_CANVAS_H // rows) - header_h - 6, max(120, int(round(pic_w / max(0.55, min(2.4, aspect))))))
    cell_h = pic_h + header_h + 6

    font_main = _load_bold_font(22)
    font_tag = _load_bold_font(18)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    total_pages = math.ceil(len(tiles) / per_page)
    for page_idx in range(total_pages):
        batch = tiles[page_idx * per_page : (page_idx + 1) * per_page]
        used_rows = max(1, math.ceil(len(batch) / cols))
        used_cols = min(cols, len(batch)) if used_rows == 1 else cols
        sheet = Image.new("RGB", (used_cols * cell_w, used_rows * cell_h), (18, 18, 20))
        draw = ImageDraw.Draw(sheet)

        for k, item in enumerate(batch):
            col, row = k % used_cols, k // used_cols
            x0, y0 = col * cell_w, row * cell_h
            # Solid dark header banner + subtle tile border
            is_cut = bool(item.get("highlight_cut"))
            border_color = (255, 107, 107) if is_cut else (52, 54, 60)
            draw.rectangle([x0 + 2, y0 + 2, x0 + cell_w - 3, y0 + cell_h - 3], outline=border_color, width=2 if is_cut else 1)
            draw.rectangle([x0 + 3, y0 + 3, x0 + cell_w - 4, y0 + header_h], fill=(10, 10, 12))

            thumb = ImageOps.contain(item["image"].convert("RGB"), (pic_w, pic_h), Image.Resampling.LANCZOS)
            px = x0 + (cell_w - thumb.width) // 2
            py = y0 + header_h + 2 + (pic_h - thumb.height) // 2
            sheet.paste(thumb, (px, py))

            label = f"f{item['frame']:04d}  {item['time_s']:.2f}s"
            draw.text((x0 + 8, y0 + 5), label, fill=(255, 226, 82), font=font_main)
            tag = item.get("tag")
            if tag:
                try:
                    bbox = draw.textbbox((0, 0), tag, font=font_tag)
                    tw = bbox[2] - bbox[0]
                except Exception:
                    tw = len(tag) * 11
                tag_color = (255, 120, 120) if is_cut else (110, 228, 255)
                draw.text((x0 + cell_w - tw - 8, y0 + 7), tag, fill=tag_color, font=font_tag)

        out_path = out_dir / f"{prefix}_{page_idx + 1:02d}.jpg"
        sheet.save(out_path, format="JPEG", quality=88, subsampling=0)
        written.append(str(out_path))
    return written


def _media_content_fingerprint(src_path: Path) -> str:
    """Fast (<0.5ms) content-addressed fingerprint (size + head/mid/tail 256KB SHA-256) so moved/copied/cached videos share cut points."""
    st = src_path.stat()
    size = int(st.st_size)
    chunk = 262144
    h = hashlib.sha256()
    h.update(f"v1|{size}|".encode("utf-8"))
    with src_path.open("rb") as fh:
        if size <= chunk * 3:
            h.update(fh.read())
        else:
            h.update(fh.read(chunk))
            fh.seek(max(0, (size // 2) - (chunk // 2)))
            h.update(fh.read(chunk))
            fh.seek(max(0, size - chunk))
            h.update(fh.read(chunk))
    return h.hexdigest()[:28]


def _shot_index_cache_file(src_path: Path) -> Path:
    return edit_cache_subdir("shot_index") / f"{_media_content_fingerprint(src_path)}.json"


def _build_shots_list(
    boundaries: list[int],
    rel_pts: list[float],
    fps: float,
    win_db: list[float] | None = None,
    win_s: float = 0.02,
) -> list[dict[str, Any]]:
    shots: list[dict[str, Any]] = []
    for s_idx in range(len(boundaries) - 1):
        sf0, sf1 = int(boundaries[s_idx]), int(boundaries[s_idx + 1])
        if sf1 <= sf0:
            continue
        t0 = round(rel_pts[sf0], 3) if sf0 < len(rel_pts) else round(sf0 / fps, 3)
        t1 = (
            round(rel_pts[sf1 - 1] + (1.0 / fps), 3)
            if (sf1 - 1) < len(rel_pts)
            else round(sf1 / fps, 3)
        )
        mean_db = None
        peak_db = None
        if win_db:
            w0 = max(0, min(len(win_db) - 1, int(t0 / win_s)))
            w1 = max(w0 + 1, min(len(win_db), int(math.ceil(t1 / win_s))))
            seg_db = win_db[w0:w1]
            if seg_db:
                mean_db = round(sum(seg_db) / len(seg_db), 1)
                peak_db = round(max(seg_db), 1)
        shots.append({
            "shot": len(shots),
            "start_frame": sf0,
            "end_frame": sf1,
            "frames": sf1 - sf0,
            "start_s": t0,
            "end_s": t1,
            "duration_s": round(t1 - t0, 3),
            **({"mean_db": mean_db, "peak_db": peak_db} if mean_db is not None else {}),
        })
    return shots


def load_cached_shot_index(src_path: Path | str) -> dict[str, Any] | None:
    """Read persisted shot cut-point index in <0.5ms without decoding video frames (None if not yet indexed)."""
    p = Path(src_path).expanduser().resolve()
    if not p.is_file():
        return None
    cfile = _shot_index_cache_file(p)
    if not cfile.is_file():
        return None
    try:
        doc = json.loads(cfile.read_text(encoding="utf-8"))
        if doc.get("schema") != 1 or not doc.get("pts_s"):
            return None
        total_frames = int(doc["total_frames"])
        fps = float(doc["fps"])
        pts_s = [float(x) for x in doc["pts_s"]]
        first_pts_s = pts_s[0]
        rel_pts = [max(0.0, t - first_pts_s) for t in pts_s]
        saved = doc.get("saved_cuts")
        auto_cuts = [int(c) for c in (doc.get("auto_cuts") or []) if 0 < int(c) < total_frames]
        if isinstance(saved, list):
            eff_cuts = sorted({int(c) for c in saved if 0 < int(c) < total_frames})
            cut_source = "saved"
        else:
            eff_cuts = auto_cuts
            cut_source = "auto"
        shots = _build_shots_list([0, *eff_cuts, total_frames], rel_pts, fps)
        return {
            **doc,
            "cache_file": str(cfile),
            "effective_cuts": eff_cuts,
            "cut_source": cut_source,
            "shots": shots,
        }
    except Exception:
        return None


def get_or_build_shot_index(
    src_path: Path | str,
    *,
    override_cuts: list[int] | None = None,
    save_cuts: bool = False,
    reset_cuts: bool = False,
    refresh: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Return (shot_index_doc, cache_hit), persisting auto & user/agent-refined cut points across sessions."""
    import av

    p = resolve_media_input(str(src_path), label="source") if isinstance(src_path, str) else src_path.resolve()
    cfile = _shot_index_cache_file(p)
    doc = None if refresh else load_cached_shot_index(p)
    cache_hit = doc is not None

    if doc is None:
        with av.open(str(p)) as container:
            if not container.streams.video:
                raise ValueError(f"No video stream found in {p}")
            vstream = container.streams.video[0]
            width = int(vstream.codec_context.width)
            height = int(vstream.codec_context.height)
            v_codec = vstream.codec_context.name
            rate = vstream.average_rate or vstream.base_rate or Fraction(24, 1)
            fps = float(rate)
            if not math.isfinite(fps) or fps <= 0 or fps > 240:
                fps = 24.0
            vstream.codec_context.thread_type = "AUTO"
            vstream.codec_context.thread_count = polite_threads()
            tb = float(vstream.time_base) if vstream.time_base else (1.0 / fps)
            stream_start_s = float(vstream.start_time) * tb if vstream.start_time is not None else 0.0

            pts_s: list[float] = []
            diffs: list[float] = []
            mean_lumas: list[float] = []
            prev_luma = None
            for idx, frame in enumerate(container.decode(vstream)):
                t_s = float(frame.pts * tb) if frame.pts is not None else (idx / fps)
                pts_s.append(round(t_s, 6))
                cur_luma = _extract_luma_grid(frame)
                mean_lumas.append(round(float(cur_luma.mean()), 3))
                if prev_luma is not None:
                    diffs.append(round(float(abs(cur_luma - prev_luma).mean()), 4))
                prev_luma = cur_luma

        total_frames = len(pts_s)
        if total_frames == 0:
            raise ValueError(f"Decoded 0 video frames from {p}")
        auto_cuts = _detect_shot_cuts(diffs)
        # Preserve previously saved custom cuts across refresh unless reset_cuts=True
        prev_saved = None
        if not reset_cuts and cfile.is_file():
            try:
                old_doc = json.loads(cfile.read_text(encoding="utf-8"))
                if isinstance(old_doc.get("saved_cuts"), list):
                    prev_saved = [int(c) for c in old_doc["saved_cuts"] if 0 < int(c) < total_frames]
            except Exception:
                prev_saved = None
        doc = {
            "schema": 1,
            "width": width,
            "height": height,
            "video_codec": v_codec,
            "fps": fps,
            "total_frames": total_frames,
            "stream_start_s": stream_start_s,
            "pts_s": pts_s,
            "diffs": diffs,
            "mean_lumas": mean_lumas,
            "auto_cuts": auto_cuts,
            "saved_cuts": prev_saved,
            "updated_at": round(time.time(), 3),
        }

    total_frames = int(doc["total_frames"])
    mutated = not cache_hit
    if reset_cuts and doc.get("saved_cuts") is not None:
        doc["saved_cuts"] = None
        mutated = True
    if save_cuts and override_cuts is not None:
        cleaned = sorted({int(c) for c in override_cuts if 0 < int(c) < total_frames})
        doc["saved_cuts"] = cleaned
        mutated = True

    if mutated:
        doc["updated_at"] = round(time.time(), 3)
        to_save = {
            k: doc[k]
            for k in (
                "schema", "width", "height", "video_codec", "fps", "total_frames",
                "stream_start_s", "pts_s", "diffs", "mean_lumas", "auto_cuts", "saved_cuts", "updated_at",
            )
        }
        tmp_f = cfile.with_name(f".{cfile.name}.{os.getpid()}.tmp")
        try:
            tmp_f.write_text(json.dumps(to_save, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_f, cfile)
        except OSError:
            if tmp_f.exists():
                tmp_f.unlink(missing_ok=True)

    pts_s = [float(x) for x in doc["pts_s"]]
    rel_pts = [max(0.0, t - pts_s[0]) for t in pts_s]
    fps = float(doc["fps"])
    if override_cuts is not None and not reset_cuts:
        eff_cuts = sorted({int(c) for c in override_cuts if 0 < int(c) < total_frames})
        cut_source = "saved" if save_cuts else "explicit"
    elif isinstance(doc.get("saved_cuts"), list):
        eff_cuts = sorted({int(c) for c in doc["saved_cuts"] if 0 < int(c) < total_frames})
        cut_source = "saved"
    else:
        eff_cuts = [int(c) for c in (doc.get("auto_cuts") or []) if 0 < int(c) < total_frames]
        cut_source = "auto"

    doc["cache_file"] = str(cfile)
    doc["effective_cuts"] = eff_cuts
    doc["cut_source"] = cut_source
    doc["shots"] = _build_shots_list([0, *eff_cuts, total_frames], rel_pts, fps)
    return doc, cache_hit


def _inspect_out_dir(src_path: Path, view: str, key_obj: Any, explicit_dir: str | None) -> Path:
    if explicit_dir:
        p = Path(explicit_dir).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    st = src_path.stat()
    raw_key = repr((str(src_path), st.st_size, st.st_mtime_ns, view, key_obj))
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:14]
    safe_stem = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in src_path.stem)[:28] or "media"
    target = edit_cache_subdir("inspect") / f"{safe_stem}-{view}-{digest}"
    target.mkdir(parents=True, exist_ok=True)
    return target


def inspect_edit_media(
    source: str,
    view: str = "shots",
    *,
    start_frame: int | None = None,
    end_frame: int | None = None,
    start_s: float | None = None,
    end_s: float | None = None,
    step: int | None = None,
    frames: list[int] | None = None,
    crop: list[float] | None = None,
    cut_frames: list[int] | None = None,
    save_cuts: bool = False,
    reset_cuts: bool = False,
    refresh_cuts: bool = False,
    expected_frames: int | None = None,
    max_pages: int = 2,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """Inspect a video/media file with VLM-bounded contact sheets and compact span summaries."""
    import av
    import numpy as np

    if view not in VIEWS:
        raise ValueError(f"view must be one of {VIEWS}, got {view!r}")
    if type(max_pages) is not int or not 1 <= max_pages <= 8:
        raise ValueError("max_pages must be an integer between 1 and 8")

    src_path = resolve_media_input(source, label="source")

    with av.open(str(src_path)) as probe_c:
        if not probe_c.streams.video:
            raise ValueError(f"No video stream found in {src_path}")
        vs = probe_c.streams.video[0]
        width = int(vs.codec_context.width)
        height = int(vs.codec_context.height)
        v_codec = vs.codec_context.name
        rate = vs.average_rate or vs.base_rate or Fraction(24, 1)
        fps = float(rate)
        if not math.isfinite(fps) or fps <= 0 or fps > 240:
            fps = 24.0
        est_frames = int(vs.frames or 0)

    crop_box = _normalize_crop_box(crop, width, height)
    sample_aspect = ((crop_box[2] - crop_box[0]) / float(crop_box[3] - crop_box[1])) if crop_box else (width / float(max(1, height)))
    tiles_per_page = 10 if sample_aspect < 1.1 else 12
    tile_budget = max_pages * tiles_per_page

    # ---------------- VIEW 2: RANGE / EXPLICIT FRAMES (targeted window decode) ----------------
    if view == "range":
        if frames is not None:
            if not isinstance(frames, list) or not frames or any(type(x) is not int or x < 0 for x in frames):
                raise ValueError("frames must be a non-empty list of non-negative integers")
            wanted_set = sorted(set(frames))
            f0, f1 = wanted_set[0], wanted_set[-1] + 1
        else:
            if start_frame is not None:
                f0 = max(0, int(start_frame))
            elif start_s is not None:
                f0 = max(0, int(math.floor(float(start_s) * fps + 1e-6)))
            else:
                f0 = 0
            if end_frame is not None:
                f1 = int(end_frame)
            elif end_s is not None:
                f1 = int(math.ceil(float(end_s) * fps - 1e-6))
            else:
                f1 = f0 + min(tile_budget * 2, max(24, int(round(fps * 4.0))))
            if f1 <= f0:
                raise ValueError(f"Range requires start_frame < end_frame (got {f0}..{f1})")
            span = f1 - f0
            eff_step = int(step) if (step is not None and int(step) >= 1) else max(1, math.ceil(span / float(tile_budget)))
            wanted_set = list(range(f0, f1, eff_step))
            if (f1 - 1) not in wanted_set and len(wanted_set) < tile_budget:
                wanted_set.append(f1 - 1)

        truncated = False
        if len(wanted_set) > tile_budget:
            truncated = True
            idxs = [int(round(i * (len(wanted_set) - 1) / float(tile_budget - 1))) for i in range(tile_budget)]
            wanted_set = sorted({wanted_set[i] for i in idxs})

        wanted_lookup = set(wanted_set)
        audio_info = _decode_audio_envelope(src_path, fps=fps)
        win_db = audio_info["win_db"]
        win_s = audio_info["win_s"]

        prev_luma = None
        window_diffs: dict[int, float] = {}
        captured_tiles: list[dict[str, Any]] = []
        decoded_total = 0

        with av.open(str(src_path)) as container:
            vstream = container.streams.video[0]
            vstream.codec_context.thread_type = "AUTO"
            vstream.codec_context.thread_count = polite_threads()
            tb = float(vstream.time_base) if vstream.time_base else (1.0 / fps)
            first_pts = None

            # Fast keyframe seek if f0 is far into a long video (> 4 seconds in)
            start_idx = 0
            if f0 > int(fps * 4) and vstream.time_base:
                # Decode sequentially up to f1 for 100% frame-index exactness on B-frame/edit-list MP4s
                pass

            for idx, frame in enumerate(container.decode(vstream)):
                decoded_total = idx + 1
                t_s = float(frame.pts * tb) if frame.pts is not None else (idx / fps)
                if first_pts is None:
                    first_pts = t_s
                rel_s = max(0.0, t_s - first_pts)

                if idx >= max(0, f0 - 1) and idx < f1:
                    cur_luma = _extract_luma_grid(frame, crop_box=crop_box)
                    if prev_luma is not None and idx >= f0:
                        window_diffs[idx] = float(np.mean(np.abs(cur_luma - prev_luma)))
                    prev_luma = cur_luma

                    if idx in wanted_lookup:
                        pil_im = frame.to_image()
                        if crop_box is not None:
                            pil_im = pil_im.crop(crop_box)
                        w_idx = min(len(win_db) - 1, int(rel_s / win_s)) if win_db else -1
                        db_val = round(float(win_db[w_idx]), 1) if w_idx >= 0 else None
                        mdiff = round(window_diffs.get(idx, 0.0), 2)
                        captured_tiles.append({
                            "frame": idx,
                            "time_s": round(rel_s, 3),
                            "motion_diff": mdiff,
                            "audio_db": db_val,
                            "tag": f"M:{mdiff:.1f}",
                            "image": pil_im,
                        })
                if idx >= f1 - 1:
                    break

        if not captured_tiles:
            raise ValueError(f"Requested frame range {f0}..{f1} is outside the video (decoded {decoded_total} frames)")

        # Compute motion peak & settled runs inside [f0, actual_end)
        actual_end = captured_tiles[-1]["frame"] + 1
        ordered_diffs = [(k, v) for k, v in sorted(window_diffs.items()) if f0 <= k < actual_end]
        if ordered_diffs:
            peak_f, peak_v = max(ordered_diffs, key=lambda kv: kv[1])
            vals = np.asarray([v for _, v in ordered_diffs], dtype=np.float32)
            quiet_thresh = float(max(0.55, min(1.8, float(np.percentile(vals, 35)) * 1.25 + 0.25)))
            quiet_runs: list[dict[str, Any]] = []
            run_start = None
            prev_f = None
            for fk, fv in ordered_diffs:
                if fv <= quiet_thresh:
                    if run_start is None:
                        run_start = fk
                    prev_f = fk
                else:
                    if run_start is not None and prev_f is not None and (prev_f - run_start + 1) >= 3:
                        quiet_runs.append({
                            "start_frame": run_start,
                            "end_frame": prev_f + 1,
                            "start_s": round(run_start / fps, 3),
                            "end_s": round((prev_f + 1) / fps, 3),
                        })
                    run_start = None
                    prev_f = None
            if run_start is not None and prev_f is not None and (prev_f - run_start + 1) >= 3:
                quiet_runs.append({
                    "start_frame": run_start,
                    "end_frame": prev_f + 1,
                    "start_s": round(run_start / fps, 3),
                    "end_s": round((prev_f + 1) / fps, 3),
                })
            motion_summary = {
                "scope": "crop_roi" if crop_box else "full_frame",
                "peak_frame": peak_f,
                "peak_s": round(peak_f / fps, 3),
                "peak_diff": round(peak_v, 2),
                "settle_threshold": round(quiet_thresh, 2),
                "settled_spans": quiet_runs[:10],
            }
        else:
            motion_summary = {"scope": "crop_roi" if crop_box else "full_frame", "settled_spans": []}

        out_dir = _inspect_out_dir(src_path, "range", (wanted_set, crop_box), output_dir)
        sheets = _render_vlm_sheets(captured_tiles, out_dir, prefix="range_page")
        try:
            prune_edit_cache()
        except OSError:
            pass

        range_audio: dict[str, Any] = {}
        try:
            import inspect_audio

            aud_rep = inspect_audio.inspect_edit_audio(
                str(src_path),
                start_frame=captured_tiles[0]["frame"],
                end_frame=actual_end,
            )
            if aud_rep.get("has_audio"):
                range_audio = {
                    "speech_spans": aud_rep.get("speech_spans", [])[:20],
                    "non_speech_events": aud_rep.get("non_speech_events", [])[:20],
                    "silence_valleys": aud_rep.get("silence_valleys", [])[:20],
                }
        except Exception:
            range_audio = {}

        return {
            "view": "range",
            "source": str(src_path),
            "width": width,
            "height": height,
            "fps": round(fps, 4),
            "crop_pixels": list(crop_box) if crop_box else None,
            "range_frames": [captured_tiles[0]["frame"], actual_end],
            "truncated_to_max_pages": truncated,
            "sheets": sheets,
            "motion_summary": motion_summary,
            **({"audio_summary": range_audio} if range_audio else {}),
            "tiles": [
                {k: v for k, v in t.items() if k != "image"}
                for t in captured_tiles
            ],
        }

    # ---------------- PERSISTENT CONTENT-ADDRESSED SHOT INDEX FOR "shots" AND "seams" ----------------
    idx_doc, shot_cache_hit = get_or_build_shot_index(
        src_path,
        override_cuts=cut_frames,
        save_cuts=bool(save_cuts),
        reset_cuts=bool(reset_cuts),
        refresh=bool(refresh_cuts),
    )
    pts_s = [float(x) for x in idx_doc["pts_s"]]
    diffs = [float(x) for x in idx_doc["diffs"]]
    mean_lumas = [float(x) for x in idx_doc["mean_lumas"]]
    stream_start_s = float(idx_doc.get("stream_start_s") or 0.0)
    total_frames = int(idx_doc["total_frames"])
    first_pts_s = pts_s[0]
    rel_pts = [max(0.0, t - first_pts_s) for t in pts_s]
    video_dur_s = rel_pts[-1] + (1.0 / fps)
    auto_cuts = [int(c) for c in (idx_doc.get("auto_cuts") or [])]
    effective_cuts = [int(c) for c in (idx_doc.get("effective_cuts") or [])]
    cut_source = str(idx_doc.get("cut_source") or "auto")

    # ---------------- VIEW 3: SEAMS (post-render quality & seam verification) ----------------
    if view == "seams":
        seams = effective_cuts
        audio_info = _decode_audio_envelope(src_path, fps=fps, check_seam_frames=seams)
        issues: list[str] = []

        if expected_frames is not None and total_frames != int(expected_frames):
            issues.append(f"frame_count_mismatch: expected {expected_frames}, decoded {total_frames}")
        net_first_pts = first_pts_s - stream_start_s
        if abs(net_first_pts) > 0.12 or abs(first_pts_s) > 0.25:
            issues.append(f"nonzero_first_pts: video starts at {first_pts_s:.4f}s (stream_start={stream_start_s:.4f}s)")

        expected_dt = 1.0 / fps
        non_monotonic = []
        irregular_dt = []
        for i in range(1, total_frames):
            dt = pts_s[i] - pts_s[i - 1]
            if dt <= 1e-6:
                non_monotonic.append({"frame": i, "dt_ms": round(dt * 1000.0, 2)})
            elif abs(dt - expected_dt) > max(0.028, expected_dt * 0.65):
                irregular_dt.append({"frame": i, "dt_ms": round(dt * 1000.0, 2)})
        if non_monotonic:
            issues.append(f"non_monotonic_pts_at_frames: {[x['frame'] for x in non_monotonic[:8]]}")
        if irregular_dt:
            issues.append(f"irregular_frame_step_at_frames: {[x['frame'] for x in irregular_dt[:8]]}")

        black_frames = [i for i, lm in enumerate(mean_lumas) if lm < 4.0]
        if black_frames and len(black_frames) < total_frames:
            issues.append(f"black_frames_detected: {black_frames[:12]}")

        # Only flag isolated 1-frame freeze glitches inside active motion (never penalize genuinely still/settled shots!)
        auto_cut_set = set(auto_cuts)
        seam_dup_frames = []
        for cf in seams:
            for neighbor in (cf - 1, cf, cf + 1):
                if 2 <= neighbor < total_frames - 1 and diffs[neighbor - 1] < 0.04:
                    prev_active = (neighbor - 1 not in auto_cut_set) and diffs[neighbor - 2] > 0.45
                    next_active = (neighbor + 1 not in auto_cut_set) and diffs[neighbor] > 0.45
                    if prev_active and next_active:
                        seam_dup_frames.append(neighbor)
        seam_dup_frames = sorted(set(seam_dup_frames))
        if seam_dup_frames:
            issues.append(f"duplicate_frames_near_seams: {seam_dup_frames[:12]}")

        av_drift_s = None
        if audio_info["has_audio"]:
            av_drift_s = round(audio_info["duration_s"] - video_dur_s, 4)
            if abs(av_drift_s) > max(0.065, 1.5 / fps):
                issues.append(f"av_duration_drift: audio={audio_info['duration_s']:.3f}s vs video={video_dur_s:.3f}s (delta={av_drift_s:+.3f}s)")
            if audio_info["seam_jumps"]:
                issues.append(f"seam_audio_click_risk_at_frames: {[j['cut_frame'] for j in audio_info['seam_jumps']]}")

        # Build [cut-2, cut-1, cut, cut+1] 4-column rows (3 seams per 4x3 page!)
        max_seams = max_pages * 3
        shown_seams = seams[:max_seams]
        tile_plan: list[tuple[int, str, bool]] = []
        if shown_seams:
            for s_idx, cf in enumerate(shown_seams, 1):
                for off, suffix in ((-2, f"S{s_idx}-2"), (-1, f"S{s_idx}-1"), (0, f"CUT{s_idx}"), (1, f"S{s_idx}+1")):
                    fi = max(0, min(total_frames - 1, cf + off))
                    tile_plan.append((fi, suffix, off == 0))
        else:
            # Single-shot clip: inspect head [0, 1] and tail [N-2, N-1]
            for fi, tag in ((0, "HEAD0"), (min(1, total_frames - 1), "HEAD1"),
                            (max(0, total_frames - 2), "TAIL-1"), (total_frames - 1, "TAIL")):
                tile_plan.append((fi, tag, False))

        wanted_indices = {fi for fi, _, _ in tile_plan}
        frame_images: dict[int, Any] = {}
        with av.open(str(src_path)) as container:
            vstream = container.streams.video[0]
            vstream.codec_context.thread_type = "AUTO"
            vstream.codec_context.thread_count = polite_threads()
            for idx, frame in enumerate(container.decode(vstream)):
                if idx in wanted_indices:
                    frame_images[idx] = frame.to_image()
                if idx >= max(wanted_indices):
                    break

        seam_tiles = [
            {
                "frame": fi,
                "time_s": round(rel_pts[fi], 3),
                "tag": tag,
                "highlight_cut": is_cut,
                "image": frame_images[fi],
            }
            for fi, tag, is_cut in tile_plan
            if fi in frame_images
        ]
        out_dir = _inspect_out_dir(src_path, "seams", shown_seams, output_dir)
        sheets = _render_vlm_sheets(seam_tiles, out_dir, prefix="seams_page", cols_override=4, rows_override=3)
        try:
            prune_edit_cache()
        except OSError:
            pass

        return {
            "view": "seams",
            "passed": len(issues) == 0,
            "issues": issues,
            "source": str(src_path),
            "width": width,
            "height": height,
            "video_codec": v_codec,
            "fps": round(fps, 4),
            "total_frames": total_frames,
            "first_pts_s": round(first_pts_s, 5),
            "video_duration_s": round(video_dur_s, 4),
            "audio_duration_s": audio_info["duration_s"] if audio_info["has_audio"] else None,
            "av_drift_s": av_drift_s,
            "checked_seams": shown_seams,
            "cut_frames": seams,
            "cut_source": cut_source,
            "shot_cache_hit": shot_cache_hit,
            "total_detected_cuts": len(seams),
            "sheets": sheets,
        }

    # ---------------- VIEW 1: SHOTS (default overview: shot table + audio spans + storyboard) ----------------
    audio_info = _decode_audio_envelope(src_path, fps=fps)
    win_db = audio_info["win_db"]
    win_s = audio_info["win_s"]

    boundaries = [0, *effective_cuts, total_frames]
    shots = _build_shots_list(boundaries, rel_pts, fps, win_db=win_db, win_s=win_s)

    # Choose representative frames per shot to fit cleanly within max_pages * 12 tiles
    tile_plan_shots: list[tuple[int, str, bool]] = []
    if len(shots) == 1:
        # Single continuous clip: sample up to min(12, total_frames) evenly including first & last
        n_samp = min(12, total_frames)
        sampled = sorted({int(round(i * (total_frames - 1) / float(max(1, n_samp - 1)))) for i in range(n_samp)})
        for fi in sampled:
            tile_plan_shots.append((fi, "S0", False))
    elif len(shots) * 3 <= tile_budget:
        for sh in shots:
            sf0, sf1 = sh["start_frame"], sh["end_frame"]
            mid = (sf0 + sf1 - 1) // 2
            pts_tri = [(sf0, f"S{sh['shot']}首", sh["shot"] > 0)]
            if mid != sf0 and mid != sf1 - 1:
                pts_tri.append((mid, f"S{sh['shot']}中", False))
            if sf1 - 1 != sf0:
                pts_tri.append((sf1 - 1, f"S{sh['shot']}末", False))
            tile_plan_shots.extend(pts_tri)
    elif len(shots) * 2 <= tile_budget:
        for sh in shots:
            sf0, sf1 = sh["start_frame"], sh["end_frame"]
            tile_plan_shots.append((sf0, f"S{sh['shot']}首", sh["shot"] > 0))
            if sf1 - 1 != sf0:
                tile_plan_shots.append((sf1 - 1, f"S{sh['shot']}末", False))
    else:
        for sh in shots[:tile_budget]:
            mid = (sh["start_frame"] + sh["end_frame"] - 1) // 2
            tile_plan_shots.append((mid, f"S{sh['shot']}", sh["shot"] > 0))

    out_dir = _inspect_out_dir(src_path, "shots", (tuple(effective_cuts), max_pages, crop_box), output_dir)
    expected_pages = max(1, math.ceil(len(tile_plan_shots) / float(tiles_per_page))) if tile_plan_shots else 0
    cached_sheets = [out_dir / f"shots_page_{i + 1:02d}.jpg" for i in range(expected_pages)]
    if shot_cache_hit and cached_sheets and all(p.is_file() and p.stat().st_size > 0 for p in cached_sheets):
        sheets = [str(p) for p in cached_sheets]
    else:
        wanted_shot_frames = {fi for fi, _, _ in tile_plan_shots}
        shot_images: dict[int, Any] = {}
        with av.open(str(src_path)) as container:
            vstream = container.streams.video[0]
            vstream.codec_context.thread_type = "AUTO"
            vstream.codec_context.thread_count = polite_threads()
            for idx, frame in enumerate(container.decode(vstream)):
                if idx in wanted_shot_frames:
                    im = frame.to_image()
                    if crop_box is not None:
                        im = im.crop(crop_box)
                    shot_images[idx] = im
                if idx >= max(wanted_shot_frames):
                    break

        shot_tiles = [
            {
                "frame": fi,
                "time_s": round(rel_pts[fi], 3),
                "tag": tag,
                "highlight_cut": is_cut,
                "image": shot_images[fi],
            }
            for fi, tag, is_cut in tile_plan_shots
            if fi in shot_images
        ]
        sheets = _render_vlm_sheets(shot_tiles, out_dir, prefix="shots_page")
        try:
            prune_edit_cache()
        except OSError:
            pass

    return {
        "view": "shots",
        "source": str(src_path),
        "media": {
            "width": width,
            "height": height,
            "fps": round(fps, 4),
            "total_frames": total_frames,
            "duration_s": round(video_dur_s, 3),
            "video_codec": v_codec,
            "has_audio": audio_info["has_audio"],
            "audio_codec": audio_info["codec"],
            "sample_rate": audio_info["sample_rate"],
            "channels": audio_info["channels"],
        },
        "cut_frames": effective_cuts,
        "cut_source": cut_source,
        "shot_cache_hit": shot_cache_hit,
        "shot_count": len(shots),
        "shots": shots,
        "audio_spans": audio_info["spans"],
        "sheets": sheets,
    }
