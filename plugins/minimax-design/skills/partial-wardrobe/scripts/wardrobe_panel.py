"""Crop a turnaround's editable panel or join it to the original portrait."""

import argparse
from pathlib import Path

from PIL import Image, ImageOps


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
    args = parser.parse_args()
    if args.output.suffix.lower() != ".png":
        parser.error("Choose a new PNG output.")

    with Image.open(args.original) as source:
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

    with args.output.open("xb") as output:
        result.save(output, format="PNG", icc_profile=original.info.get("icc_profile"))
    if args.action == "join":
        with Image.open(args.output) as saved:
            if (saved.size != original.size or saved.mode != original.mode
                    or saved.crop(left_box).tobytes() != expected_left):
                raise RuntimeError("Saved portrait failed pixel verification.")
        print(f"Verified unchanged portrait: {args.split_x} x {original.height} pixels.")


if __name__ == "__main__":
    main()
