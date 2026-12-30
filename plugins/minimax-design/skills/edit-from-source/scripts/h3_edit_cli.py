"""Run H3 post-production in the Python environment with local media dependencies."""

import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("trim", "concat"))
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("crossfade_ms", type=int)
    parser.add_argument("--preserve-duration", action="store_true")
    parser.add_argument("--codec", default="hevc")
    parser.add_argument("--encoder", default="auto")
    parser.add_argument("--quality-mode", default="high")
    args = parser.parse_args()
    try:
        segments = json.loads(args.request.read_text(encoding="utf-8"))
        if args.operation == "trim":
            from h3_edit_trim import trim_segment

            result = trim_segment(segments[0], args.output, codec=args.codec, encoder=args.encoder, quality_mode=args.quality_mode)
        else:
            from h3_edit_concat import concat_segments

            result = concat_segments(segments, args.output, crossfade_ms=args.crossfade_ms,
                                     preserve_duration=args.preserve_duration,
                                     codec=args.codec, encoder=args.encoder, quality_mode=args.quality_mode)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, str(error) + "\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
