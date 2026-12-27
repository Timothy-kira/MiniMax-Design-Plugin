# -*- coding: utf-8 -*-
"""Deterministically composite a 1:1 character portrait and a 3-view turnaround into one master sheet.

Pure Python + Pillow (zero AI image generation). Matches the studio master character-sheet layout:
left = 1:1 head-and-upper-chest portrait anchored to the bottom edge, right = full-body 3-view
turnaround (front / side / back), with background alignment and optional soft seam feathering.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
from typing import Sequence

from PIL import Image, ImageChops, ImageFilter, ImageOps


def _sample_border_rgb(img: Image.Image) -> tuple[int, int, int]:
    """Estimate studio background RGB from corner strips and top/side borders."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    step_x = max(1, w // 48)
    step_y = max(1, h // 48)
    samples: list[tuple[int, int, int]] = []
    # Top strip + top-left/top-right corners (safest studio backdrop areas on portraits & turnarounds).
    margin_y = max(2, min(16, h // 30))
    margin_x = max(2, min(16, w // 30))
    for y in range(0, margin_y, max(1, margin_y // 4)):
        for x in range(0, w, step_x):
            samples.append(rgb.getpixel((x, y)))
    for y in range(0, h, step_y):
        for x in (0, min(margin_x - 1, w - 1), max(0, w - margin_x), w - 1):
            samples.append(rgb.getpixel((x, y)))
    # Prefer the brightest 50% of border pixels so dark shoulders touching bottom corners don't skew bg.
    samples.sort(key=lambda c: c[0] + c[1] + c[2], reverse=True)
    top_half = samples[: max(1, len(samples) // 2)]
    return (
        int(round(statistics.median(c[0] for c in top_half))),
        int(round(statistics.median(c[1] for c in top_half))),
        int(round(statistics.median(c[2] for c in top_half))),
    )


def _foreground_bbox(img: Image.Image, bg: tuple[int, int, int], *, threshold: int = 16) -> tuple[int, int, int, int]:
    """Locate bounding box of non-background pixels without numpy."""
    rgb = img.convert("RGB")
    bg_img = Image.new("RGB", rgb.size, bg)
    diff = ImageChops.difference(rgb, bg_img).convert("L")
    mask = diff.point(lambda v: 255 if v > threshold else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return (0, 0, rgb.width, rgb.height)
    return bbox


def _trim_background(
    img: Image.Image,
    bg: tuple[int, int, int],
    *,
    pad_x_ratio: float = 0.03,
    pad_y_ratio: float = 0.03,
    trim_vertical: bool = True,
    threshold: int = 16,
) -> Image.Image:
    """Trim excess uniform studio margins while keeping balanced breathing room and never clipping subject."""
    w, h = img.size
    x0, y0, x1, y1 = _foreground_bbox(img, bg, threshold=threshold)
    fw = max(1, x1 - x0)
    fh = max(1, y1 - y0)
    pad_x = int(round(fw * pad_x_ratio))
    pad_y = int(round(fh * pad_y_ratio))
    nx0 = max(0, x0 - pad_x)
    nx1 = min(w, x1 + pad_x)
    if trim_vertical:
        ny0 = max(0, y0 - pad_y)
        ny1 = min(h, y1 + pad_y)
    else:
        ny0, ny1 = 0, h
    return img.crop((nx0, ny0, nx1, ny1))


def _is_neutral_light(rgb: tuple[int, int, int]) -> bool:
    return min(rgb) >= 195 and (max(rgb) - min(rgb)) <= 22


def _normalize_studio_bg(
    img: Image.Image,
    src_bg: tuple[int, int, int],
    dst_bg: tuple[int, int, int],
    *,
    tolerance: int = 18,
) -> Image.Image:
    """Gently align near-matching studio background pixels to ``dst_bg`` without touching subject pixels."""
    if src_bg == dst_bg:
        return img
    if not (_is_neutral_light(src_bg) and _is_neutral_light(dst_bg)):
        return img
    if max(abs(a - b) for a, b in zip(src_bg, dst_bg)) > 48:
        return img
    rgb = img.convert("RGB")
    bg_ref = Image.new("RGB", rgb.size, src_bg)
    diff = ImageChops.difference(rgb, bg_ref).convert("L")
    # Soft background mask: 255 where pixel is studio backdrop, 0 on subject, smooth ramp in between.
    ramp_hi = tolerance + 14
    lut = [
        255 if v <= tolerance else (0 if v >= ramp_hi else int(round(255 * (ramp_hi - v) / (ramp_hi - tolerance))))
        for v in range(256)
    ]
    bg_mask = diff.point(lut).filter(ImageFilter.GaussianBlur(radius=1.2))
    target_fill = Image.new("RGB", rgb.size, dst_bg)
    return Image.composite(target_fill, rgb, bg_mask)


def _apply_right_feather(img: Image.Image, feather_px: int) -> Image.Image:
    """Return RGBA image with a smooth alpha fade on the rightmost ``feather_px`` columns."""
    rgba = img.convert("RGBA")
    w, h = rgba.size
    fp = max(0, min(int(feather_px), w // 5))
    if fp <= 1:
        return rgba
    alpha = Image.new("L", (w, h), 255)
    # Build 1-row horizontal gradient strip and stretch vertically for O(W) speed.
    row = Image.new("L", (w, 1), 255)
    for i in range(fp):
        x = w - fp + i
        # Smooth cosine ease-out so shoulder edge melts organically into studio background.
        t = (i + 1) / fp
        val = int(round(255 * (1.0 - t) ** 1.4))
        row.putpixel((x, 0), max(0, min(255, val)))
    alpha = row.resize((w, h), Image.Resampling.NEAREST)
    orig_a = rgba.getchannel("A")
    rgba.putalpha(ImageChops.darker(orig_a, alpha))
    return rgba


def _resize_preserve(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    target_w = max(1, int(round(target_w)))
    target_h = max(1, int(round(target_h)))
    if img.size == (target_w, target_h):
        return img
    return img.resize((target_w, target_h), Image.Resampling.LANCZOS)


def _even(n: int) -> int:
    n = max(2, int(round(n)))
    return n if n % 2 == 0 else n + 1


SUPPORTED_FORMATS = {".webp", ".png", ".jpg", ".jpeg"}


def _save_image(
    img: Image.Image,
    output_path: Path,
    *,
    quality: int | None = None,
    icc_profile: bytes | None = None,
) -> tuple[str, bool]:
    """Save image based on suffix (.webp lossless/q, .jpg 4:4:4, fast .png). Returns (format_label, is_lossless)."""
    suffix = output_path.suffix.lower()
    if suffix not in SUPPORTED_FORMATS:
        raise ValueError(
            f"Unsupported output image format {suffix!r}; choose .webp, .jpg/.jpeg, or .png"
        )
    if quality is not None and not (1 <= int(quality) <= 100):
        raise ValueError(f"quality must be between 1 and 100, got {quality!r}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    save_kwargs: dict[str, object] = {}
    if icc_profile:
        save_kwargs["icc_profile"] = icc_profile

    if suffix == ".webp":
        if quality is None:
            img.save(output_path, format="WEBP", lossless=True, method=4, **save_kwargs)
            return ("webp-lossless", True)
        img.save(output_path, format="WEBP", quality=int(quality), method=4, **save_kwargs)
        return (f"webp-q{int(quality)}", False)

    if suffix in {".jpg", ".jpeg"}:
        q = 95 if quality is None else int(quality)
        rgb = img.convert("RGB") if img.mode != "RGB" else img
        rgb.save(output_path, format="JPEG", quality=q, subsampling=0, optimize=True, **save_kwargs)
        return (f"jpeg-q{q}-444", False)

    # PNG: compress_level=6 is ~6x faster than optimize=True at nearly identical size.
    img.save(output_path, format="PNG", compress_level=6, **save_kwargs)
    return ("png-lossless", True)


def compose_character_sheet(
    portrait_path: Path,
    turnaround_path: Path,
    output_path: Path,
    *,
    aspect: str = "16:9",
    height: int | None = None,
    seam: str = "feather",
    bg_mode: str = "auto",
    gap_ratio: float = 0.015,
    trim_turnaround: bool = True,
    trim_portrait_sides: bool = True,
    quality: int | None = None,
    overwrite: bool = False,
) -> dict[str, object]:
    """Composite a portrait (left) and 3-view turnaround (right) into one sheet (.webp/.jpg/.png)."""
    if output_path.suffix.lower() not in SUPPORTED_FORMATS:
        raise ValueError(
            "Choose a .webp, .jpg/.jpeg, or .png output path for character-sheet compositing"
        )
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists (pass --overwrite to replace): {output_path}")
    if aspect not in {"16:9", "auto"}:
        raise ValueError(f"aspect must be '16:9' or 'auto', got {aspect!r}")
    if seam not in {"feather", "clean", "exact"}:
        raise ValueError(f"seam must be 'feather', 'clean', or 'exact', got {seam!r}")
    if bg_mode not in {"auto", "white", "portrait", "turnaround"}:
        raise ValueError(f"bg_mode must be 'auto', 'white', 'portrait', or 'turnaround', got {bg_mode!r}")

    with Image.open(portrait_path) as src_p:
        portrait_raw = ImageOps.exif_transpose(src_p).convert("RGB")
        icc_profile = src_p.info.get("icc_profile")
    with Image.open(turnaround_path) as src_t:
        turnaround_raw = ImageOps.exif_transpose(src_t).convert("RGB")
        if icc_profile is None:
            icc_profile = src_t.info.get("icc_profile")

    bg_p = _sample_border_rgb(portrait_raw)
    bg_t = _sample_border_rgb(turnaround_raw)

    if bg_mode == "white":
        canvas_bg = (255, 255, 255)
    elif bg_mode == "portrait":
        canvas_bg = bg_p
    elif bg_mode == "turnaround":
        canvas_bg = bg_t
    else:
        # Auto: if both are near-white neutral studio backdrops, pick the cleaner brighter average; else turnaround bg.
        if _is_neutral_light(bg_p) and _is_neutral_light(bg_t):
            canvas_bg = tuple(max(a, b) for a, b in zip(bg_p, bg_t))
        else:
            canvas_bg = bg_t

    portrait = portrait_raw
    turnaround = turnaround_raw
    if seam != "exact":
        portrait = _normalize_studio_bg(portrait, bg_p, canvas_bg)
        turnaround = _normalize_studio_bg(turnaround, bg_t, canvas_bg)

    if trim_turnaround:
        turnaround = _trim_background(turnaround, canvas_bg, pad_x_ratio=0.04, pad_y_ratio=0.035, trim_vertical=True)
    if trim_portrait_sides:
        # Trim ONLY pure empty side margins on portrait, keeping full top-to-bottom framing intact.
        portrait = _trim_background(portrait, canvas_bg, pad_x_ratio=0.02, pad_y_ratio=0.0, trim_vertical=False)

    # Determine output height: preserve turnaround's sharp native resolution (clamped to sane even bounds).
    if height is not None:
        canvas_h = _even(height)
    else:
        natural_h = turnaround.height if turnaround.height >= 900 else max(portrait.height, turnaround.height)
        canvas_h = _even(min(max(natural_h, 720), 2160))

    p_ar = portrait.width / max(1, portrait.height)
    t_ar = turnaround.width / max(1, turnaround.height)

    if aspect == "auto":
        p_h = canvas_h
        p_w = max(1, int(round(p_h * p_ar)))
        t_h = canvas_h
        t_w = max(1, int(round(t_h * t_ar)))
        gap_px = max(0, int(round((p_w + t_w) * gap_ratio)))
        canvas_w = _even(p_w + gap_px + t_w)
        p_box = (0, 0, p_w, p_h)
        t_x = p_w + gap_px
        t_box = (t_x, 0, t_x + t_w, t_h)
        split_x = p_w + gap_px // 2
    else:
        # 16:9 studio master sheet layout (matches 2560x1440 / 2048x1152 / 2730x1536):
        # Zero stretching and zero subject clipping — scale panels proportionally to coexist inside 16:9.
        canvas_w = _even(int(round(canvas_h * 16 / 9)))
        gap_px = max(0, int(round(canvas_w * gap_ratio)))
        usable_w = max(2, canvas_w - gap_px)

        # Ideal heights = full canvas_h. If combined natural widths exceed usable_w, allocate cleanly:
        # Give left portrait 38%-46% share (preferring full portrait without cropping) and right turnaround the rest.
        full_p_w = canvas_h * p_ar
        full_t_w = canvas_h * t_ar
        if full_p_w + full_t_w <= usable_w:
            # Plenty of width: keep both at full height and distribute extra breathing space neatly on the right.
            p_h = canvas_h
            p_w = int(round(full_p_w))
            t_h = canvas_h
            t_w = int(round(full_t_w))
            extra = usable_w - (p_w + t_w)
            t_x = p_w + gap_px + extra // 2
            p_y = 0
            t_y = 0
        else:
            # Constrain inside 16:9 while keeping the left portrait full-height whenever safe
            # (matching studio master sheets where left_ar is ~0.68-0.85 and head/ears stay unclipped).
            desired_p_share = min(0.46, max(0.39, full_p_w / (full_p_w + full_t_w)))
            target_p_w = int(round(usable_w * desired_p_share))

            # Measure the safe head/ears/hair horizontal span in the top 72% of the portrait.
            upper_h = max(1, int(round(portrait.height * 0.72)))
            hx0, _, hx1, _ = _foreground_bbox(portrait.crop((0, 0, portrait.width, upper_h)), canvas_bg)
            head_center_x = (hx0 + hx1) / 2.0
            safe_margin_x = max(4, int(round((hx1 - hx0) * 0.06)))
            min_safe_src_w = min(portrait.width, (hx1 - hx0) + 2 * safe_margin_x)

            # Required source width to render full canvas_h at target_p_w without stretching.
            needed_src_w = int(round(portrait.height * (target_p_w / max(1, canvas_h))))
            if needed_src_w >= min_safe_src_w and needed_src_w < portrait.width:
                crop_w = needed_src_w
                cx0 = int(round(head_center_x - crop_w / 2.0))
                cx0 = max(0, min(portrait.width - crop_w, cx0))
                # Guarantee head/ears box stays strictly inside [cx0, cx0 + crop_w].
                if cx0 > hx0 - safe_margin_x:
                    cx0 = max(0, hx0 - safe_margin_x)
                if cx0 + crop_w < hx1 + safe_margin_x:
                    cx0 = min(portrait.width - crop_w, max(0, hx1 + safe_margin_x - crop_w))
                portrait = portrait.crop((cx0, 0, cx0 + crop_w, portrait.height))
                p_w = target_p_w
                p_h = canvas_h
                p_y = 0
            else:
                # Portrait head/headdress is nearly full-width: never clip it; scale intact & bottom-align.
                p_scale = min(target_p_w / max(1, portrait.width), canvas_h / max(1, portrait.height))
                p_w = max(1, int(round(portrait.width * p_scale)))
                p_h = max(1, int(round(portrait.height * p_scale)))
                p_y = canvas_h - p_h

            # Fit turnaround inside remaining right zone (usable_w - p_w, canvas_h), centered vertically & horizontally.
            rem_w = max(1, usable_w - p_w)
            t_scale = min(rem_w / max(1, turnaround.width), canvas_h / max(1, turnaround.height))
            t_w = max(1, int(round(turnaround.width * t_scale)))
            t_h = max(1, int(round(turnaround.height * t_scale)))
            t_x = p_w + gap_px + max(0, (rem_w - t_w) // 2)
            t_y = max(0, (canvas_h - t_h) // 2)

        p_box = (0, p_y, p_w, p_y + p_h)
        t_box = (t_x, t_y, t_x + t_w, t_y + t_h)
        split_x = p_w + max(0, (t_x - p_w) // 2)

    p_resized = _resize_preserve(portrait, p_box[2] - p_box[0], p_box[3] - p_box[1])
    t_resized = _resize_preserve(turnaround, t_box[2] - t_box[0], t_box[3] - t_box[1])

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (*canvas_bg, 255))
    canvas.paste(t_resized.convert("RGBA"), (t_box[0], t_box[1]))

    if seam == "feather":
        feather_px = max(8, int(round(p_resized.width * 0.045)))
        p_layer = _apply_right_feather(p_resized, feather_px)
        canvas.alpha_composite(p_layer, (p_box[0], p_box[1]))
    else:
        canvas.paste(p_resized.convert("RGBA"), (p_box[0], p_box[1]))

    final_rgb = canvas.convert("RGB")
    format_label, is_lossless = _save_image(final_rgb, output_path, quality=quality, icc_profile=icc_profile)

    return {
        "output": str(output_path.resolve()),
        "width": canvas_w,
        "height": canvas_h,
        "aspect_ratio": round(canvas_w / canvas_h, 4),
        "split_x": split_x,
        "portrait_box": list(p_box),
        "turnaround_box": list(t_box),
        "seam": seam,
        "format": format_label,
        "lossless": is_lossless,
        "background_rgb": list(canvas_bg),
        "source_portrait": str(portrait_path.resolve()),
        "source_turnaround": str(turnaround_path.resolve()),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("portrait", type=Path, help="Left portrait image (.webp/.jpg/.png)")
    parser.add_argument("turnaround", type=Path, help="3-view full-body turnaround image (front / side / back)")
    parser.add_argument("output", type=Path, help="Output combined character sheet (.webp recommended, or .jpg/.png)")
    parser.add_argument("--aspect", choices=("16:9", "auto"), default="16:9", help="Output canvas aspect mode")
    parser.add_argument("--height", type=int, default=None, help="Explicit output height in pixels")
    parser.add_argument("--seam", choices=("feather", "clean", "exact"), default="feather", help="Seam blending style")
    parser.add_argument("--bg", choices=("auto", "white", "portrait", "turnaround"), default="auto", help="Canvas background strategy")
    parser.add_argument("--gap", type=float, default=0.015, help="Horizontal gap ratio between left portrait and right turnaround")
    parser.add_argument(
        "--quality",
        type=int,
        default=None,
        help="Optional quality (1-100): omit for lossless .webp / q95 4:4:4 .jpg; pass e.g. 95 for compact visually-lossless .webp",
    )
    parser.add_argument("--no-trim-turnaround", action="store_true", help="Do not trim outer background margins of turnaround")
    parser.add_argument("--no-trim-portrait-sides", action="store_true", help="Do not trim empty left/right margins of portrait")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting an existing output image")
    args = parser.parse_args(argv)

    result = compose_character_sheet(
        args.portrait,
        args.turnaround,
        args.output,
        aspect=args.aspect,
        height=args.height,
        seam=args.seam,
        bg_mode=args.bg,
        gap_ratio=args.gap,
        trim_turnaround=not args.no_trim_turnaround,
        trim_portrait_sides=not args.no_trim_portrait_sides,
        quality=args.quality,
        overwrite=args.overwrite,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
