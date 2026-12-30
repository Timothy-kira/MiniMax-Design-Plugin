"""Crop a turnaround's editable panel or join it to the original portrait (.webp/.jpg/.png)."""

import argparse
from pathlib import Path

from PIL import Image, ImageOps

SUPPORTED_SUFFIXES = {".webp", ".png", ".jpg", ".jpeg"}


def _save_output(img: Image.Image, output_path: Path, *, quality: int | None = None, icc_profile: bytes | None = None) -> bool:
    """Save output image and return whether the encoding is bit-exact lossless."""
    suffix = output_path.suffix.lower()
    kwargs = {"icc_profile": icc_profile} if icc_profile else {}
    with output_path.open("xb") as output:
        if suffix == ".webp":
            if quality is None:
                img.save(output, format="WEBP", lossless=True, method=4, **kwargs)
                return True
            img.save(output, format="WEBP", quality=int(quality), method=4, **kwargs)
            return False
        if suffix in {".jpg", ".jpeg"}:
            q = 95 if quality is None else int(quality)
            rgb = img.convert("RGB") if img.mode != "RGB" else img
            rgb.save(output, format="JPEG", quality=q, subsampling=0, optimize=True, **kwargs)
            return False
        img.save(output, format="PNG", compress_level=6, **kwargs)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("crop", "join"):
        command = commands.add_parser(action)
        command.add_argument("original", type=Path)
        command.add_argument("split_x", type=int)
        if action == "join":
            command.add_argument("edited_right", type=Path)
        command.add_argument("output", type=Path)
        command.add_argument(
            "--quality",
            type=int,
            default=None,
            help="Optional quality (1-100): omit for lossless .webp / q95 4:4:4 .jpg; pass e.g. 95 for compact .webp",
        )
    args = parser.parse_args()
    if args.output.suffix.lower() not in SUPPORTED_SUFFIXES:
        parser.error("Choose a new .webp, .jpg/.jpeg, or .png output.")
    if args.quality is not None and not (1 <= args.quality <= 100):
        parser.error("--quality must be between 1 and 100")

    with Image.open(args.original) as source:
        icc_profile = source.info.get("icc_profile")
        original = ImageOps.exif_transpose(source)
    if original.mode not in ("RGB", "RGBA"):
        parser.error("The original must be an RGB or RGBA image.")
    if not 0 < args.split_x < original.width:
        parser.error("split_x must be inside the original image.")

    right_box = (args.split_x, 0, original.width, original.height)
    if args.action == "crop":
        result = original.crop(right_box)
    else:
        with Image.open(args.edited_right) as edited:
            panel = ImageOps.exif_transpose(edited)
            if panel.size != (original.width - args.split_x, original.height):
                parser.error("Align the edited panel to the original right panel size first.")
            left_box = (0, 0, args.split_x, original.height)
            expected_left = original.crop(left_box).tobytes()
            if panel.mode != original.mode:
                panel = panel.convert(original.mode)
            result = original
            result.paste(panel, right_box)
            if result.crop(left_box).tobytes() != expected_left:
                raise RuntimeError("In-memory portrait failed pixel verification.")

    is_lossless = _save_output(result, args.output, quality=args.quality, icc_profile=icc_profile)
    if args.action == "join":
        with Image.open(args.output) as saved:
            if saved.size != original.size:
                raise RuntimeError("Saved image dimensions differ from original.")
            if is_lossless and (saved.mode != original.mode or saved.crop(left_box).tobytes() != expected_left):
                raise RuntimeError("Saved portrait failed pixel verification.")
        mode_note = "bit-exact lossless" if is_lossless else "visually lossless"
        print(f"Verified unchanged portrait ({mode_note}): {args.split_x} x {original.height} pixels.")


if __name__ == "__main__":
    main()
