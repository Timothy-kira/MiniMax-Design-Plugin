"""Pixelate two manually identified heads on a character sheet (.webp/.jpg/.png). Requires Pillow."""

import argparse
from pathlib import Path

from PIL import Image, ImageOps

SUPPORTED_SUFFIXES = {".webp", ".png", ".jpg", ".jpeg"}


def _save_output(sheet: Image.Image, output_path: Path, *, quality: int | None = None, icc_profile: bytes | None = None):
    suffix = output_path.suffix.lower()
    kwargs = {"icc_profile": icc_profile} if icc_profile else {}
    with output_path.open("xb") as output:
        if suffix == ".webp":
            if quality is None:
                sheet.save(output, format="WEBP", lossless=True, method=4, **kwargs)
            else:
                sheet.save(output, format="WEBP", quality=int(quality), method=4, **kwargs)
        elif suffix in {".jpg", ".jpeg"}:
            q = 95 if quality is None else int(quality)
            rgb = sheet.convert("RGB") if sheet.mode != "RGB" else sheet
            rgb.save(output, format="JPEG", quality=q, subsampling=0, optimize=True, **kwargs)
        else:
            sheet.save(output, format="PNG", compress_level=6, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    for name in ("front", "side"):
        parser.add_argument(f"--{name}", type=int, nargs=4, required=True,
                            metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    parser.add_argument(
        "--quality",
        type=int,
        default=None,
        help="Optional quality (1-100): omit for lossless .webp / q95 4:4:4 .jpg; pass e.g. 95 for compact .webp",
    )
    args = parser.parse_args()
    if args.output.suffix.lower() not in SUPPORTED_SUFFIXES:
        parser.error("choose a new .webp, .jpg/.jpeg, or .png output file")
    if args.quality is not None and not (1 <= args.quality <= 100):
        parser.error("--quality must be between 1 and 100")
    with Image.open(args.source) as source:
        icc_profile = source.info.get("icc_profile")
        sheet = ImageOps.exif_transpose(source)
        if sheet.mode not in ("RGB", "RGBA"):
            has_alpha = "A" in sheet.getbands() or "transparency" in sheet.info
            sheet = sheet.convert("RGBA" if has_alpha else "RGB")
    for left, top, right, bottom in (args.front, args.side):
        if not (0 <= left < right <= sheet.width and 0 <= top < bottom <= sheet.height):
            parser.error("head box is empty or outside the image")
        region = sheet.crop((left, top, right, bottom))
        block = max(1, round(region.width / 6))
        small = region.resize((max(1, round(region.width / block)),
                               max(1, round(region.height / block))), Image.Resampling.BOX)
        sheet.paste(small.resize(region.size, Image.Resampling.NEAREST), (left, top))
    _save_output(sheet, args.output, quality=args.quality, icc_profile=icc_profile)


if __name__ == "__main__":
    main()
