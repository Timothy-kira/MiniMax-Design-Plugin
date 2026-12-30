"""Choose local encoder and decoder routes by Pareto quality, efficiency, and speed."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
from time import perf_counter

SCHEMA = 6
SAMPLE_TIMEOUT = 25
PROFILE_TIMEOUT = 75
QUALITY_MODES = ("high", "master", "balanced")
DEFAULT_QUALITY_MODE = "high"
CODECS = ("hevc", "h264", "auto")
DEFAULT_CODEC = "hevc"
CPU_ENCODERS = frozenset({"libx264", "libx265"})

PROXY_SCALE = "scale=w='max(2,trunc(min(iw,960)/2)*2)':h=-2"
PROXY_OPTIONS = {
    "libx264": ["-preset", "veryfast", "-crf", "27"],
    "h264_nvenc": ["-preset", "p4", "-rc", "vbr", "-cq", "26", "-b:v", "0"],
    "h264_qsv": ["-global_quality", "26"],
    "h264_amf": ["-quality", "balanced", "-rc", "vbr_peak", "-b:v", "1400k"],
    "h264_videotoolbox": ["-q:v", "52", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "VBR", "-b:v", "1400k"],
    "libx265": ["-preset", "faster", "-crf", "28"],
    "hevc_nvenc": ["-preset", "p4", "-rc", "vbr", "-cq", "28", "-b:v", "0"],
    "hevc_qsv": ["-global_quality", "28"],
    "hevc_amf": ["-quality", "balanced", "-rc", "vbr_peak", "-b:v", "1200k"],
    "hevc_videotoolbox": ["-q:v", "52", "-allow_sw", "0"],
    "hevc_vaapi": ["-rc_mode", "VBR", "-b:v", "1200k"],
}
SUBTITLE_WORKLOADS = {"subtitle", "subtitle+overlay", "subtitle-export", "subtitle-export+overlay"}
OVERLAY_WORKLOADS = {"overlay", "subtitle+overlay", "subtitle-export+overlay"}

HIGH_QUALITY_OPTIONS = {
    "libx264": ["-preset", "medium", "-crf", "14"],
    "h264_nvenc": [
        "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "14", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
        "-rc-lookahead", "32", "-multipass", "fullres",
    ],
    "h264_qsv": ["-preset", "slower", "-global_quality", "14", "-look_ahead", "1"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "13", "-qp_p", "14"],
    "h264_videotoolbox": ["-q:v", "88", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "14"],
    "libx265": ["-preset", "medium", "-crf", "16"],
    "hevc_nvenc": [
        "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "17", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
        "-rc-lookahead", "32", "-multipass", "fullres", "-b_ref_mode", "middle",
    ],
    "hevc_qsv": ["-preset", "slower", "-global_quality", "17", "-look_ahead", "1"],
    "hevc_amf": ["-quality", "quality", "-rc", "qvbr", "-qvbr_quality_level", "18"],
    "hevc_videotoolbox": ["-q:v", "84", "-allow_sw", "0"],
    "hevc_vaapi": ["-rc_mode", "CQP", "-qp", "17"],
}

SUBTITLE_EXPORT_OPTIONS = {
    "libx264": ["-preset", "medium", "-crf", "13"],
    "h264_nvenc": [
        "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "13", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
        "-rc-lookahead", "32", "-multipass", "fullres",
    ],
    "h264_qsv": ["-preset", "slower", "-global_quality", "13", "-look_ahead", "1"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "12", "-qp_p", "13"],
    "h264_videotoolbox": ["-q:v", "90", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "13"],
    "libx265": ["-preset", "medium", "-crf", "15"],
    "hevc_nvenc": [
        "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "16", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
        "-rc-lookahead", "32", "-multipass", "fullres", "-b_ref_mode", "middle",
    ],
    "hevc_qsv": ["-preset", "slower", "-global_quality", "16", "-look_ahead", "1"],
    "hevc_amf": ["-quality", "quality", "-rc", "qvbr", "-qvbr_quality_level", "17"],
    "hevc_videotoolbox": ["-q:v", "86", "-allow_sw", "0"],
    "hevc_vaapi": ["-rc_mode", "CQP", "-qp", "16"],
}

BALANCED_QUALITY_OPTIONS = {
    "libx264": ["-preset", "fast", "-crf", "18"],
    "h264_nvenc": [
        "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "20", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "24",
    ],
    "h264_qsv": ["-preset", "medium", "-global_quality", "20", "-look_ahead", "1"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "19", "-qp_p", "20"],
    "h264_videotoolbox": ["-q:v", "72", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "19"],
    "libx265": ["-preset", "fast", "-crf", "22"],
    "hevc_nvenc": [
        "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "25", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "24", "-b_ref_mode", "middle",
    ],
    "hevc_qsv": ["-preset", "medium", "-global_quality", "24", "-look_ahead", "1"],
    "hevc_amf": ["-quality", "quality", "-rc", "qvbr", "-qvbr_quality_level", "25"],
    "hevc_videotoolbox": ["-q:v", "68", "-allow_sw", "0"],
    "hevc_vaapi": ["-rc_mode", "CQP", "-qp", "24"],
}

MASTER_LIBX264_OPTIONS = ["-preset", "medium", "-crf", "11"]
MASTER_LIBX265_OPTIONS = ["-preset", "medium", "-crf", "14"]

# Source-bitrate-aware quality targets for `quality_mode="high"` preventing 5x-9x bloat on compressed AI/web video
# while keeping visually lossless quantization across ALL devices (NVIDIA, Apple Silicon, Intel, AMD, VAAPI, CPU).
_SOURCE_TIER_QUALITY = {
    "ultra_compressed": {
        "libx265": ("-crf", "20", "19"),
        "hevc_nvenc": ("-cq", "22", "21"),
        "hevc_qsv": ("-global_quality", "21", "20"),
        "hevc_amf": ("-qvbr_quality_level", "22", "21"),
        "hevc_videotoolbox": ("-q:v", "80", "82"),
        "hevc_vaapi": ("-qp", "21", "20"),
        "libx264": ("-crf", "17", "16"),
        "h264_nvenc": ("-cq", "19", "18"),
        "h264_qsv": ("-global_quality", "19", "18"),
        "h264_amf": ("-qp_p", "18", "17"),
        "h264_videotoolbox": ("-q:v", "82", "84"),
        "h264_vaapi": ("-qp", "19", "18"),
    },
    "compressed": {
        "libx265": ("-crf", "17", "16"),
        "hevc_nvenc": ("-cq", "19", "18"),
        "hevc_qsv": ("-global_quality", "18", "17"),
        "hevc_amf": ("-qvbr_quality_level", "19", "18"),
        "hevc_videotoolbox": ("-q:v", "84", "86"),
        "hevc_vaapi": ("-qp", "18", "17"),
        "libx264": ("-crf", "15", "14"),
        "h264_nvenc": ("-cq", "16", "15"),
        "h264_qsv": ("-global_quality", "16", "15"),
        "h264_amf": ("-qp_p", "15", "14"),
        "h264_videotoolbox": ("-q:v", "86", "88"),
        "h264_vaapi": ("-qp", "16", "15"),
    },
    "standard": {
        "libx265": ("-crf", "16", "15"),
        "hevc_nvenc": ("-cq", "18", "17"),
        "hevc_qsv": ("-global_quality", "17", "16"),
        "hevc_amf": ("-qvbr_quality_level", "18", "17"),
        "hevc_videotoolbox": ("-q:v", "86", "88"),
        "hevc_vaapi": ("-qp", "17", "16"),
        "libx264": ("-crf", "14", "13"),
        "h264_nvenc": ("-cq", "15", "14"),
        "h264_qsv": ("-global_quality", "15", "14"),
        "h264_amf": ("-qp_p", "14", "13"),
        "h264_videotoolbox": ("-q:v", "88", "90"),
        "h264_vaapi": ("-qp", "15", "14"),
    },
}

# Three-way calibration hard gates preventing BOTH quality loss AND bitrate bloat (e.g. 7x-16x AMF CQP/QVBR).
MIN_ABSOLUTE_SSIM = 0.988
MAX_SSIM_DROP_VS_X264 = 0.0020
MIN_ABSOLUTE_PSNR_DB = 43.0
MAX_PSNR_DROP_VS_X264_DB = 1.0
MIN_SIZE_RATIO_VS_X264 = 0.52
MAX_SIZE_RATIO_VS_CPU = 1.45

_SSIM_RE = re.compile(r"All:([0-9]+(?:\.[0-9]+)?)")
_PSNR_RE = re.compile(r"average:([0-9]+(?:\.[0-9]+)?|inf)")


def validate_quality_mode(quality_mode):
    mode = DEFAULT_QUALITY_MODE if quality_mode is None else quality_mode
    if not isinstance(mode, str) or mode not in QUALITY_MODES:
        raise ValueError(f"quality_mode must be one of {QUALITY_MODES}, got {quality_mode!r}")
    return mode


def validate_codec(codec):
    value = DEFAULT_CODEC if codec is None else str(codec).strip().lower()
    if value in {"h265", "x265", "hvc1", "hev1"}:
        value = "hevc"
    elif value in {"avc", "x264", "avc1"}:
        value = "h264"
    if value not in CODECS:
        raise ValueError(f"codec must be one of {CODECS}, got {codec!r}")
    return value


def encoder_family(name):
    text = str(name or "").strip().lower()
    if text == "libx265" or text.startswith("hevc_"):
        return "hevc"
    if text == "libx264" or text.startswith("h264_"):
        return "h264"
    return None


def resolve_codec(
    requested_codec=None,
    *,
    requested_encoder="auto",
    source_codec=None,
    width=None,
    height=None,
):
    """Resolve concrete output codec ('hevc' or 'h264') with explicit-encoder and CTU-size safeguards."""
    enc_fam = encoder_family(requested_encoder)
    if enc_fam is not None:
        resolved = enc_fam
    else:
        norm = validate_codec(requested_codec)
        if norm == "auto":
            src = str(source_codec or "").strip().lower()
            if src in {"h264", "avc", "avc1"}:
                resolved = "h264"
            else:
                resolved = "hevc"
        else:
            resolved = norm
    # HEVC CTU requires minimum 64x64 frame dimensions; transparently fall back for tiny synthetic frames.
    if resolved == "hevc" and width and height and (int(width) < 64 or int(height) < 64):
        return "h264"
    return resolved


def source_bitrate_tier(source_bitrate_bps, width=None, height=None, fps=None):
    """Classify source video compression density via bits-per-pixel."""
    if source_bitrate_bps is None or source_bitrate_bps <= 0:
        return "high_source"
    if source_bitrate_bps >= 20_000_000:
        return "high_source"
    if not width or not height:
        return "compressed" if source_bitrate_bps <= 3_000_000 else "standard" if source_bitrate_bps <= 12_000_000 else "high_source"
    pixels = int(width) * int(height)
    if pixels < 100_000:
        return "high_source"
    rate = float(fps) if (fps and math.isfinite(float(fps)) and float(fps) > 0) else 24.0
    bpp = float(source_bitrate_bps) / (pixels * rate)
    if bpp <= 0.075:
        return "ultra_compressed"
    if bpp <= 0.16:
        return "compressed"
    if bpp <= 0.36:
        return "standard"
    return "high_source"


def _replace_flag_value(opts, flag, new_value):
    updated = list(opts)
    for idx in range(len(updated) - 1):
        if updated[idx] == flag:
            updated[idx + 1] = str(new_value)
            return updated
    return updated


@lru_cache(maxsize=8)
def ass_supports_alpha(ffmpeg_exe):
    """Detect whether the local FFmpeg libass filter supports alpha=1 for untouched-pixel compositing."""
    try:
        out = subprocess.check_output(
            [str(ffmpeg_exe), "-hide_banner", "-h", "filter=ass"],
            stderr=subprocess.STDOUT,
            timeout=5,
        ).decode("utf-8", "replace")
        return bool(re.search(r"^\s+alpha\s+<boolean>", out, flags=re.M))
    except (OSError, subprocess.SubprocessError):
        return False


_CJK_TRAILING_LEFT_INK = {
    "！": 0.46,
    "？": 0.42,
    "。": 0.56,
    "，": 0.54,
    "、": 0.54,
    "；": 0.48,
    "：": 0.48,
}
_CJK_LEADING_RIGHT_INK = {
    "“": 0.46,
    "‘": 0.50,
    "「": 0.46,
    "『": 0.46,
    "（": 0.46,
    "《": 0.44,
    "〈": 0.46,
    "【": 0.44,
}
_ASS_TAG_BLOCK_RE = re.compile(r"\{[^}]*\}")
_ASS_RESET_STYLE_RE = re.compile(r"\\r([^\\}]*)")
_ASS_INLINE_ALIGN_RE = re.compile(r"\\an([1-9])\b")
_ASS_INLINE_LEGACY_A_RE = re.compile(r"\\a(\d+)\b")
_ASS_DRAWING_RE = re.compile(r"\\p[1-9]\d*\b")


def _ass_color_alpha(raw_color: str, default: str = "&H00&") -> str:
    m = re.match(r"^\s*&H([0-9A-Fa-f]{2})[0-9A-Fa-f]{6}&?\s*$", str(raw_color or ""))
    return f"&H{m.group(1).upper()}&" if m else default


def optically_center_ass_text(ass_text: str) -> str:
    """Optically center CJK subtitle lines ending in full-width left-ink punctuation (！/？/。/，).

    libass centers each `\\N`-separated line by total glyph advance box rather than visible ink bounds.
    Because full-width CJK punctuation (`！`, `。`, `，`, `？`) places ink in the left ~40% of a 1em cell
    and leaves ~0.45-0.56em blank on the right, centered Chinese lines shift ~10-15px left relative to
    centered English lines beneath them. Prepending a matching 100%-transparent ideographic spacer (`U+3000`)
    restores sub-pixel optical alignment across Windows, macOS, and Linux without altering visible glyphs.
    """
    if not ass_text or not any(ch in ass_text for ch in _CJK_TRAILING_LEFT_INK):
        return ass_text

    lines = ass_text.splitlines(keepends=True)
    styles: dict[str, dict[str, object]] = {}
    default_style: dict[str, object] = {
        "align": 2,
        "a1": "&H00&",
        "a2": "&H00&",
        "a3": "&H00&",
        "a4": "&H80&",
        "fscx": 100.0,
    }
    in_styles = False
    in_events = False
    style_fields: list[str] = []
    event_fields: list[str] = []

    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            sec = stripped.lower()
            in_styles = sec in {"[v4+ styles]", "[v4 styles]"}
            in_events = sec == "[events]"
            continue
        if in_styles and stripped.lower().startswith("format:"):
            style_fields = [f.strip().lower() for f in stripped.split(":", 1)[1].split(",")]
        elif in_styles and stripped.lower().startswith("style:") and style_fields:
            vals = [v.strip() for v in stripped.split(":", 1)[1].split(",", len(style_fields) - 1)]
            row = dict(zip(style_fields, vals))
            sname = row.get("name", "Default")
            try:
                align_val = int(row.get("alignment", "2"))
            except ValueError:
                align_val = 2
            try:
                fscx_val = float(row.get("scalex", "100") or 100.0)
            except ValueError:
                fscx_val = 100.0
            styles[sname] = {
                "align": align_val,
                "a1": _ass_color_alpha(row.get("primarycolour", ""), "&H00&"),
                "a2": _ass_color_alpha(row.get("secondarycolour", ""), "&H00&"),
                "a3": _ass_color_alpha(row.get("outlinecolour", ""), "&H00&"),
                "a4": _ass_color_alpha(row.get("backcolour", ""), "&H80&"),
                "fscx": fscx_val,
            }

    if "Default" in styles:
        default_style = styles["Default"]
    elif styles:
        default_style = next(iter(styles.values()))

    out_lines: list[str] = []
    in_events = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_events = stripped.lower() == "[events]"
            out_lines.append(ln)
            continue
        if in_events and stripped.lower().startswith("format:"):
            event_fields = [f.strip().lower() for f in stripped.split(":", 1)[1].split(",")]
            out_lines.append(ln)
            continue
        if not (in_events and stripped.lower().startswith("dialogue:")):
            out_lines.append(ln)
            continue

        n_fields = len(event_fields) if event_fields else 10
        prefix, body = ln.split(":", 1)
        parts = body.split(",", n_fields - 1)
        if len(parts) < n_fields:
            out_lines.append(ln)
            continue

        style_idx = event_fields.index("style") if (event_fields and "style" in event_fields) else 3
        base_style_name = parts[style_idx].strip() if style_idx < len(parts) else "Default"
        base_st = styles.get(base_style_name, default_style)

        # Preserve line ending (\r\n or \n)
        raw_text_with_eol = parts[-1]
        eol = ""
        if raw_text_with_eol.endswith("\r\n"):
            eol = "\r\n"
            raw_text = raw_text_with_eol[:-2]
        elif raw_text_with_eol.endswith("\n"):
            eol = "\n"
            raw_text = raw_text_with_eol[:-1]
        else:
            raw_text = raw_text_with_eol

        if "\u3000" in raw_text and "\\1a&HFF&" in raw_text:
            out_lines.append(ln)
            continue
        if _ASS_DRAWING_RE.search(raw_text):
            out_lines.append(ln)
            continue

        # Check event-wide alignment overrides
        ev_align = int(base_st["align"])
        m_an = _ASS_INLINE_ALIGN_RE.search(raw_text)
        if m_an:
            ev_align = int(m_an.group(1))
        elif _ASS_INLINE_LEGACY_A_RE.search(raw_text):
            ev_align = 2 if int(_ASS_INLINE_LEGACY_A_RE.search(raw_text).group(1)) in {2, 6, 10} else 1
        if ev_align not in {2, 5, 8}:
            out_lines.append(ln)
            continue

        # Split on ASS hard/soft line breaks (\N or \n) and optically balance each sub-line independently
        tokens = re.split(r"(\\[Nn])", raw_text)
        cur_st = base_st
        changed = False
        new_tokens: list[str] = []
        for tok in tokens:
            if tok in {r"\N", r"\n"}:
                new_tokens.append(tok)
                continue
            for m_rst in _ASS_RESET_STYLE_RE.finditer(tok):
                rname = m_rst.group(1).strip()
                cur_st = styles.get(rname, base_st) if rname else base_st
            visible = _ASS_TAG_BLOCK_RE.sub("", tok).strip()
            if not visible:
                new_tokens.append(tok)
                continue
            right_blank = _CJK_TRAILING_LEFT_INK.get(visible[-1], 0.0)
            left_blank = _CJK_LEADING_RIGHT_INK.get(visible[0], 0.0)
            net_em = right_blank - left_blank
            if net_em > 0.15 and int(cur_st["align"]) in {2, 5, 8}:
                base_fscx = float(cur_st["fscx"])
                pad_fscx = max(10, min(90, int(round(net_em * base_fscx))))
                rest_fscx = int(round(base_fscx)) if abs(base_fscx - round(base_fscx)) < 1e-3 else round(base_fscx, 1)
                spacer = (
                    f"{{\\1a&HFF&\\2a&HFF&\\3a&HFF&\\4a&HFF&\\fscx{pad_fscx}}}\u3000"
                    f"{{\\1a{cur_st['a1']}\\2a{cur_st['a2']}\\3a{cur_st['a3']}\\4a{cur_st['a4']}\\fscx{rest_fscx}}}"
                )
                # Insert spacer right after any leading `{...}` tag blocks on this sub-line
                lead_match = re.match(r"^(\s*(?:\{[^}]*\}\s*)*)", tok)
                insert_at = lead_match.end(1) if lead_match else 0
                tok = tok[:insert_at] + spacer + tok[insert_at:]
                changed = True
            new_tokens.append(tok)

        if changed:
            parts[-1] = "".join(new_tokens) + eol
            out_lines.append(f"{prefix}:{','.join(parts)}")
        else:
            out_lines.append(ln)
    return "".join(out_lines)


def optically_center_ass_bytes(data: bytes) -> bytes:
    """UTF-8/BOM-preserving byte wrapper around `optically_center_ass_text`."""
    has_bom = data.startswith(b"\xef\xbb\xbf")
    try:
        txt = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data
    aligned = optically_center_ass_text(txt)
    if aligned == txt:
        return data
    encoded = aligned.encode("utf-8")
    return (b"\xef\xbb\xbf" + encoded) if has_bom else encoded


def subtitle_filter(filename):
    """Legacy single-chain fallback filter with explicit accurate rounding and full chroma preservation."""
    return (
        f"scale=2*iw:2*ih:flags=neighbor+accurate_rnd+full_chroma_int,"
        f"ass=filename={filename},"
        "scale=iw/2:ih/2:flags=area+accurate_rnd+full_chroma_int"
    )


def subtitle_overlay_graph(in_label, out_label, filename, *, ffmpeg_exe=None, tag="sub", is_10bit=False):
    """Composite 2x supersampled ASS captions on a transparent RGBA layer over untouched source pixels.

    Pixels outside subtitle alpha boxes stay 100% bit-exact (PSNR=inf, zero full-frame scaling or RGB
    roundtrip) while captions keep crisp 2x supersampled anti-aliased edges and exact input PTS.
    """
    use_alpha = True if ffmpeg_exe is None else ass_supports_alpha(str(ffmpeg_exe))
    if not use_alpha:
        return f"[{in_label}]{subtitle_filter(filename)}[{out_label}]"
    vid = f"{tag}_vid"
    base = f"{tag}_base"
    layer = f"{tag}_layer"
    overlay_fmt = "yuv420p10" if is_10bit else "yuv420"
    return (
        f"[{in_label}]split=2[{vid}][{base}];"
        f"[{base}]format=rgba,lutrgb=r=0:g=0:b=0:a=0,"
        f"scale=2*iw:2*ih:flags=neighbor,ass=filename={filename}:alpha=1,"
        f"scale=iw/2:ih/2:flags=area,unpremultiply=inplace=1[{layer}];"
        f"[{vid}][{layer}]overlay=0:0:format={overlay_fmt}:alpha=straight[{out_label}]"
    )


SAMPLE_ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,60,60,100,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:04.00,Default,,0,0,0,,Sample 123
"""


@dataclass(frozen=True)
class EncoderRoute:
    name: str
    input_args: tuple
    output_args: tuple
    video_filter: str = ""

    @property
    def id(self):
        return " ".join([self.name, *self.input_args])

    @property
    def codec_family(self):
        return encoder_family(self.name) or "h264"


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _windows_present_display_vendors():
    """Read present PCI display adapters from Plug and Play, including headless GPUs."""
    import ctypes
    from ctypes import wintypes

    display_class = "{4d36e968-e325-11ce-bfc1-08002be10318}"
    present_in_class = 0x100 | 0x200  # CM_GETIDLIST_FILTER_PRESENT | _CLASS
    try:
        cfg = ctypes.WinDLL("cfgmgr32")
        size = cfg.CM_Get_Device_ID_List_SizeW
        size.argtypes = (
            ctypes.POINTER(wintypes.ULONG),
            wintypes.LPCWSTR,
            wintypes.ULONG,
        )
        enumerate_ids = cfg.CM_Get_Device_ID_ListW
        enumerate_ids.argtypes = (
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.ULONG,
            wintypes.ULONG,
        )
        length = wintypes.ULONG()
        if (
            size(ctypes.byref(length), display_class, present_in_class)
            or not length.value
        ):
            return []
        ids = ctypes.create_unicode_buffer(length.value)
        if enumerate_ids(display_class, ids, length.value, present_in_class):
            return []
    except (AttributeError, OSError):
        return []
    return sorted(set(re.findall(r"(?:^|\x00)PCI\\VEN_([0-9A-F]{4})&", ids[:].upper())))


def _windows_hardware():
    import winreg

    adapters = []
    cpu = ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        ) as key:
            cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0]
    except OSError:
        pass
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}",
        ) as display:
            for i in range(winreg.QueryInfoKey(display)[0]):
                with winreg.OpenKey(display, winreg.EnumKey(display, i)) as key:
                    fields = []
                    for name in ("DriverDesc", "MatchingDeviceId", "DriverVersion"):
                        try:
                            fields.append(winreg.QueryValueEx(key, name)[0])
                        except OSError:
                            fields.append("")
                    if fields[0]:
                        adapters.append(fields)
    except OSError:
        pass
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\VIDEO"
        ) as video:
            present = []
            for i in range(winreg.QueryInfoKey(video)[1]):
                name, value, _ = winreg.EnumValue(video, i)
                present.append([name, str(value)])
    except OSError:
        present = []
    return cpu, {
        "drivers": sorted(adapters),
        "active_mapping": sorted(present),
        "present_pci_vendors": _windows_present_display_vendors(),
    }


def has_usable_gpu_device(hardware=None):
    """Detect whether the host has a local GPU accelerator; false on CPU-only Linux/cloud containers."""
    if os.environ.get("MINIMAX_FORCE_CPU_ONLY", "").strip().lower() in {"1", "true", "yes"}:
        return False
    if sys.platform == "darwin":
        return True
    if sys.platform.startswith("linux"):
        if any(Path("/dev").glob("nvidia*")) or any(Path("/dev/dri").glob("renderD*")):
            return True
        if Path("/usr/lib/wsl/lib/libcuda.so.1").is_file():
            return True
        if any(os.environ.get(k) for k in ("MFX_HOME", "ONEVPL_SEARCH_PATH", "LIBVA_DRIVER_NAME")):
            return True
        return False
    if sys.platform == "win32":
        vendors = set(((hardware or {}).get("graphics") or {}).get("present_pci_vendors", []))
        if not vendors:
            return True  # Unknown PCI list: let FFmpeg probe safely.
        return bool(vendors & {"10DE", "1002", "8086"})
    return True


def _hardware(threads):
    cpu = platform.machine()
    graphics = []
    if sys.platform == "win32":
        cpu_name, graphics = _windows_hardware()
        cpu = cpu_name.strip() or cpu
    elif sys.platform.startswith("linux"):
        lines = _read("/proc/cpuinfo").splitlines()
        cpu = next(
            (
                line.partition(":")[2].strip()
                for line in lines
                if line.startswith("model name")
            ),
            cpu,
        )
        for node in sorted(Path("/sys/class/drm").glob("renderD*")):
            dev = node / "device"
            graphics.append(
                [
                    node.name,
                    _read(dev / "vendor"),
                    _read(dev / "device"),
                    _read(dev / "revision"),
                    os.path.realpath(dev / "driver"),
                ]
            )
        graphics.append(["nvidia", _read("/proc/driver/nvidia/version")])
        video_drivers = [Path("/usr/lib/dri")]
        video_drivers += sorted(Path("/usr/lib").glob("*-linux-gnu/dri"))
        video_drivers += [Path("/usr/lib64/dri")]
        video_drivers += [
            Path(path)
            for path in os.environ.get("LIBVA_DRIVERS_PATH", "").split(os.pathsep)
            if path
        ]
        fingerprints = []
        for driver_dir in video_drivers:
            for driver in sorted(driver_dir.glob("*_drv_video.so")):
                try:
                    stat = driver.stat()
                except OSError:
                    continue
                fingerprints.append([str(driver), stat.st_size, stat.st_mtime_ns])
        graphics.append(["vaapi-userspace", fingerprints])
        wsl_gpu = Path("/usr/lib/wsl/lib/libcuda.so.1")
        if wsl_gpu.is_file():
            stat = wsl_gpu.stat()
            graphics.append(["wsl-cuda", stat.st_size, stat.st_mtime_ns])
    elif sys.platform == "darwin":
        try:
            output = subprocess.check_output(
                ["ioreg", "-r", "-c", "IOPCIDevice", "-l", "-w", "0"],
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            output = ""
        graphics = [
            line.strip()
            for line in output.splitlines()
            if re.search(r'"(device-id|vendor-id|class-code)"\s*=', line)
        ]
    return {
        "platform": [platform.system(), platform.release(), platform.version()],
        "architecture": platform.machine(),
        "cpu": cpu,
        "threads": threads,
        "graphics": graphics,
        "accelerator_env": {
            name: os.environ[name]
            for name in (
                "CUDA_VISIBLE_DEVICES",
                "NVIDIA_VISIBLE_DEVICES",
                "LIBVA_DRIVER_NAME",
                "LIBVA_DRIVERS_PATH",
                "MFX_HOME",
                "ONEVPL_SEARCH_PATH",
            )
            if name in os.environ
        },
    }


def _quantize_kbps(kbps):
    """Snap VBV ceilings to clean tiers for stable calibration caching."""
    tiers = (2500, 3500, 4500, 6000, 8000, 10000, 14000, 18000, 24000, 32000, 42000, 60000)
    for tier in tiers:
        if kbps <= tier:
            return tier
    return tiers[-1]


def probe_source_bitrate_bps(media, source=None, video_stream=None):
    """Estimate the source video stream bitrate in bits/sec without extra decoding."""
    if not isinstance(media, dict):
        return None
    streams = media.get("streams") or []
    video = video_stream or next(
        (s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")),
        None,
    )
    if video:
        raw = video.get("bit_rate")
        try:
            val = int(float(raw))
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    fmt = media.get("format") or {}
    audio_bps = 0
    has_audio = False
    for stream in streams:
        if stream.get("codec_type") == "audio":
            has_audio = True
            try:
                ab = int(float(stream.get("bit_rate") or 0))
                if ab > 0:
                    audio_bps += ab
            except (TypeError, ValueError):
                pass
    if has_audio and audio_bps == 0:
        audio_bps = 192_000
    total_bps = None
    try:
        raw_total = int(float(fmt.get("bit_rate") or 0))
        if raw_total > 0:
            total_bps = raw_total
    except (TypeError, ValueError):
        pass
    if total_bps is None and source is not None:
        try:
            dur = float((video or {}).get("duration") or fmt.get("duration") or 0)
            size_bytes = Path(source).stat().st_size
            if math.isfinite(dur) and dur > 0 and size_bytes > 0:
                total_bps = int(size_bytes * 8 / dur)
        except (OSError, TypeError, ValueError):
            pass
    if total_bps is None or total_bps <= 0:
        return None
    return max(200_000, total_bps - min(audio_bps, total_bps // 2))


def adapt_codec_options(
    name,
    base_options,
    workload,
    *,
    source_bitrate_bps=None,
    width=None,
    height=None,
    fps=None,
    quality_mode=DEFAULT_QUALITY_MODE,
    threads=None,
    cpu_only=False,
):
    """Select faithful studio H.264/HEVC codec flags with source-bitrate-aware quality control.

    - ``master``: unconstrained archival libx265 CRF 14 / libx264 CRF 11 (zero VBV ceiling).
    - ``high`` (default): source-bitrate-aware visually lossless encoding (VMAF > 99.1 on low-bitrate AI/web
      sources without 5x-9x quantization bloat; full archival fidelity on high-bitrate camera sources).
    - ``balanced``: compact, fast sharing tier.
    """
    mode = validate_quality_mode(quality_mode)
    if workload == "proxy":
        return list(base_options)
    if mode == "master":
        if name == "libx265":
            return list(MASTER_LIBX265_OPTIONS)
        if name == "libx264":
            return list(MASTER_LIBX264_OPTIONS)
        return list(base_options)

    is_sub = workload in SUBTITLE_WORKLOADS
    if mode == "balanced":
        opts = list(BALANCED_QUALITY_OPTIONS.get(name, base_options))
    else:
        opts = list(
            SUBTITLE_EXPORT_OPTIONS.get(name, HIGH_QUALITY_OPTIONS.get(name, base_options))
            if is_sub
            else HIGH_QUALITY_OPTIONS.get(name, base_options)
        )
        tier = source_bitrate_tier(source_bitrate_bps, width=width, height=height, fps=fps)
        tier_map = _SOURCE_TIER_QUALITY.get(tier)
        if tier_map and name in tier_map:
            flag, normal_val, sub_val = tier_map[name]
            chosen_val = sub_val if is_sub else normal_val
            opts = _replace_flag_value(opts, flag, chosen_val)
            if name == "h264_amf":
                opts = _replace_flag_value(opts, "-qp_i", str(max(1, int(chosen_val) - 1)))

    # Constrained CPU-only cloud containers (<= 6 logical CPUs): use libx265 fast preset in high mode
    # for ~30% faster turnaround while preserving VMAF ~98.4-98.8 and <2x size.
    if name == "libx265" and mode == "high" and cpu_only and threads is not None and int(threads) <= 6:
        opts = _replace_flag_value(opts, "-preset", "fast")

    if source_bitrate_bps is None or source_bitrate_bps >= 20_000_000:
        return opts
    pixels = (int(width) * int(height)) if (width and height) else None
    if pixels is not None and pixels < 100_000:
        return opts

    # VideoToolbox -q:v, AMF, and VAAPI conflict with -maxrate/-bufsize on several FFmpeg builds.
    if name in {
        "h264_videotoolbox", "h264_amf", "h264_vaapi",
        "hevc_videotoolbox", "hevc_amf", "hevc_vaapi",
    }:
        return opts

    is_hevc = encoder_family(name) == "hevc"
    if mode == "balanced":
        headroom = (1.9 if is_sub else 1.7) if is_hevc else (2.2 if is_sub else 2.0)
        if pixels is not None and pixels >= 3_800_000:
            floor_kbps = 16000 if is_hevc else 22000
        elif pixels is not None and pixels >= 1_800_000:
            floor_kbps = (4800 if is_sub else 4000) if is_hevc else (6500 if is_sub else 5500)
        elif pixels is not None and pixels >= 800_000:
            floor_kbps = (3200 if is_sub else 2800) if is_hevc else (4000 if is_sub else 3500)
        else:
            floor_kbps = 2000 if is_hevc else 2500
    else:
        headroom = (3.4 if is_sub else 3.0) if is_hevc else (4.0 if is_sub else 3.5)
        if pixels is not None and pixels >= 3_800_000:
            floor_kbps = 32000 if is_hevc else 42000
        elif pixels is not None and pixels >= 1_800_000:
            floor_kbps = (12000 if is_sub else 10000) if is_hevc else (16000 if is_sub else 14000)
        elif pixels is not None and pixels >= 800_000:
            floor_kbps = (6000 if is_sub else 5000) if is_hevc else (8000 if is_sub else 7000)
        else:
            floor_kbps = 3500 if is_hevc else 4500

    raw_kbps = max(floor_kbps, round(source_bitrate_bps * headroom / 1000.0))
    max_k = _quantize_kbps(min(60000, raw_kbps))
    buf_k = max_k * 2
    if name in {"libx264", "h264_nvenc", "h264_qsv", "libx265", "hevc_nvenc", "hevc_qsv"}:
        return [*opts, "-maxrate", f"{max_k}k", "-bufsize", f"{buf_k}k"]
    return opts


def _calibration_route_key(route):
    """Mask dynamic runaway VBV ceilings so one hardware calibration serves compatible bitrate tiers."""
    normalized = []
    skip_next = False
    for token in route.output_args:
        if skip_next:
            normalized.append("<vbv>")
            skip_next = False
            continue
        normalized.append(token)
        if token in {"-maxrate", "-bufsize"}:
            skip_next = True
    return {
        "name": route.name,
        "input_args": list(route.input_args),
        "output_args": normalized,
        "video_filter": route.video_filter,
    }


def _is_10bit_pix_fmt(pix_fmt):
    if not pix_fmt:
        return False
    text = str(pix_fmt).lower()
    return "10" in text or "12" in text or "16" in text or "p010" in text


def build_routes(
    requested,
    workload,
    codec_options,
    threads,
    *,
    codec=None,
    source_codec=None,
    source_bitrate_bps=None,
    width=None,
    height=None,
    fps=None,
    quality_mode=DEFAULT_QUALITY_MODE,
    source_pix_fmt=None,
    cpu_only=None,
):
    mode = validate_quality_mode(quality_mode)
    if codec is None:
        # Preserve backwards compatibility for direct low-level build_routes("auto", ...) callers.
        enc_fam = encoder_family(requested)
        resolved_codec = enc_fam or "h264"
    else:
        resolved_codec = resolve_codec(
            codec,
            requested_encoder=requested,
            source_codec=source_codec,
            width=width,
            height=height,
        )
    if cpu_only is None:
        cpu_only = not has_usable_gpu_device()
    preserve_10bit = mode == "master" and workload != "proxy" and _is_10bit_pix_fmt(source_pix_fmt)
    is_hevc = resolved_codec == "hevc"
    cpu_name = "libx265" if is_hevc else "libx264"

    def make(name, decoder=(), devices=(), video_filter=""):
        name_is_hevc = encoder_family(name) == "hevc"
        base_opts = codec_options.get(name, HIGH_QUALITY_OPTIONS[name])
        if workload == "proxy":
            options = list(PROXY_OPTIONS[name])
        else:
            options = adapt_codec_options(
                name,
                base_opts,
                workload,
                source_bitrate_bps=source_bitrate_bps,
                width=width,
                height=height,
                fps=fps,
                quality_mode=mode,
                threads=threads,
                cpu_only=bool(cpu_only),
            )
        if name in {"libx264", "libx265"} and preserve_10bit:
            pixel_format = "yuv420p10le"
        elif name == "hevc_nvenc" and preserve_10bit:
            pixel_format = "p010le"
        elif name in {"h264_vaapi", "hevc_vaapi"}:
            pixel_format = "vaapi"
        elif name in {"h264_qsv", "hevc_qsv"}:
            pixel_format = "nv12"
        else:
            pixel_format = "yuv420p"

        out = ["-c:v", name, *options]
        if name_is_hevc:
            if preserve_10bit and name in {"libx265", "hevc_nvenc"}:
                out += ["-profile:v", "main10"]
            elif name == "libx265":
                out += ["-profile:v", "main"]
            out += ["-tag:v", "hvc1"]
        elif name == "libx264" and preserve_10bit:
            out += ["-profile:v", "high10"]

        if name == "libx265":
            x265_parts = ["log-level=error"]
            if workload != "proxy":
                x265_parts = [
                    "sao=0",
                    "strong-intra-smoothing=0",
                    "deblock=-1,-1",
                    "aq-mode=3",
                    f"pools={max(1, int(threads))}",
                    "log-level=error",
                ]
            out += ["-x265-params", ":".join(x265_parts)]
        elif name == "libx264" and workload != "proxy":
            out += ["-threads", str(threads)]

        if workload == "proxy":
            out += ["-maxrate", "1800k", "-bufsize", "3600k"]
        return EncoderRoute(
            name, (*devices, *decoder), (*out, "-pix_fmt", pixel_format), video_filter
        )

    cpu = make(cpu_name)
    if requested in CPU_ENCODERS or (mode == "master" and requested == "auto" and workload != "proxy"):
        return [cpu]
    if requested != "auto":
        req_cpu = make("libx265" if encoder_family(requested) == "hevc" else "libx264")
        return [make(requested), req_cpu]
    # Pure CPU cloud container: skip hardware route probes immediately (0ms cold start).
    if cpu_only:
        return [cpu]
    # Hardware HEVC encoders reject ultra-small test frames (<145px width on NVENC).
    if is_hevc and width and height and (int(width) < 160 or int(height) < 96):
        return [cpu]

    prefix = "hevc" if is_hevc else "h264"
    routes = [cpu]
    if sys.platform == "darwin":
        routes += [
            make(f"{prefix}_videotoolbox"),
            make(f"{prefix}_videotoolbox", ("-hwaccel", "videotoolbox")),
        ]
    else:
        routes += [
            make(f"{prefix}_nvenc"),
            make(f"{prefix}_nvenc", ("-hwaccel", "cuda")),
            make(f"{prefix}_qsv"),
            make(f"{prefix}_qsv", ("-hwaccel", "qsv")),
            make(f"{prefix}_amf"),
        ]
        if sys.platform == "win32":
            routes += [
                make(f"{prefix}_qsv", ("-hwaccel", "d3d11va")),
                make(f"{prefix}_amf", ("-hwaccel", "d3d11va")),
            ]
        elif sys.platform.startswith("linux"):
            for node in sorted(Path("/dev/dri").glob("renderD*")):
                devices = ("-vaapi_device", str(node))
                routes.append(
                    make(
                        f"{prefix}_vaapi",
                        devices=devices,
                        video_filter=",format=nv12,hwupload",
                    )
                )
    return routes


def _cache_root():
    configured = os.environ.get("MINIMAX_MEDIA_CACHE")
    if configured:
        return Path(configured)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "minimax-design" / "media-acceleration"


@contextmanager
def _try_lock(root):
    with (root / "calibration.lock").open("a+b") as fd:
        if os.name == "nt":
            import msvcrt

            fd.seek(0)
            try:
                msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                yield False
                return
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def _read_profile(path, ids):
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
        if profile["schema"] == SCHEMA and isinstance(profile["results"], list):
            success = [row for row in profile["results"] if "seconds" in row and not row.get("quality_rejected")]
            if success and all(
                row["id"] in ids
                and isinstance(row["seconds"], (int, float))
                and math.isfinite(row["seconds"])
                and row["seconds"] >= 0
                for row in success
            ):
                return profile
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _write_profile(path, profile):
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        draft = Path(staging) / "profile.json"
        draft.write_text(
            json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        draft.replace(path)


def _advertised(ffmpeg):
    output = subprocess.check_output(
        [ffmpeg, "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL, timeout=4
    ).decode("utf-8", "replace")
    return set(re.findall(r"^\s+V\S+\s+(\S+)", output, flags=re.M))


def measure_visual_fidelity(ffmpeg, distorted, reference, *, timeout=15):
    """Compute frame-aligned SSIM (All) and average PSNR (dB) without FFmpeg 7 color-matrix distortion."""
    align = "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709,format=yuv420p,setpts=N/TB"
    try:
        proc = subprocess.run(
            [
                str(ffmpeg), "-hide_banner", "-loglevel", "info", "-nostdin",
                "-i", str(distorted), "-i", str(reference),
                "-lavfi",
                f"[0:v]{align},split=2[d1][d2];[1:v]{align},split=2[r1][r2];"
                "[d1][r1]ssim;[d2][r2]psnr",
                "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None, None
        stderr = proc.stderr.decode("utf-8", "replace")
        ssim_match = _SSIM_RE.findall(stderr)
        psnr_match = _PSNR_RE.findall(stderr)
        ssim_val = float(ssim_match[-1]) if ssim_match else None
        psnr_val = None
        if psnr_match:
            raw = psnr_match[-1]
            psnr_val = 99.0 if raw == "inf" else float(raw)
        return ssim_val, psnr_val
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None


def _build_sample_graph(video_index, workload, *, ffmpeg_exe, has_overlay, route_video_filter=""):
    # Normalize untagged color tags without pixel conversion so FFmpeg 7 never runs a spurious 601->709 shift.
    # Avoid setpts=PTS-STARTPTS here: FFmpeg 7 resets outlink frame_rate to 0/1 after setpts, causing HEVC/VBV
    # rate control to fall back to 1/time_base (e.g. 12288fps) and starve bitrate by ~500x.
    steps = [f"[0:{video_index}]setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709[s0]"]
    cur = "s0"
    if workload == "proxy":
        steps.append(f"[{cur}]{PROXY_SCALE}[s_px]")
        cur = "s_px"
    if workload in SUBTITLE_WORKLOADS:
        steps.append(subtitle_overlay_graph(cur, "s_sub", "sample.ass", ffmpeg_exe=ffmpeg_exe, tag="cal"))
        cur = "s_sub"
    if has_overlay:
        steps.append(f"[{cur}][1:v]overlay=x=0:y=0[s_ov]")
        cur = "s_ov"
    if route_video_filter:
        steps.append(f"[{cur}]{route_video_filter.lstrip(',')}[encoded]")
    else:
        steps.append(f"[{cur}]null[encoded]")
    return ";".join(steps)


def _measure(
    ffmpeg, source, routes, video_index, workload, start, duration, length, root,
    *, faststart=True, quality_mode=DEFAULT_QUALITY_MODE,
):
    available = _advertised(ffmpeg)
    wanted, max_seconds = {"short": (16, 1.0), "medium": (48, 2.0), "long": (120, 5.0)}[length]
    time_limit = min(duration, max_seconds) if duration and duration > 0 else max_seconds
    if length == "long" and duration:
        start += max(0.0, min(duration * 0.25, duration - time_limit))
    audio = ["-map", "0:a?", "-c:a", "aac", "-b:a", "96k"] if workload == "proxy" else ["-an"]
    report = []
    check_quality = workload != "proxy"
    cpu_baseline_name = routes[0].name if routes else "libx264"

    with tempfile.TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        if workload in SUBTITLE_WORKLOADS:
            (stage / "sample.ass").write_text(SAMPLE_ASS, encoding="utf-8")
        has_overlay = workload in OVERLAY_WORKLOADS
        inputs = (
            ["-f", "lavfi", "-i", "color=white@0.7:s=256x48:r=24:d=0.05,format=rgba"]
            if has_overlay
            else []
        )

        # Render one lossless pre-encode reference sample so every route's SSIM/PSNR is measured honestly.
        ref_path = stage / "reference.mkv"
        if check_quality:
            ref_graph = _build_sample_graph(video_index, workload, ffmpeg_exe=ffmpeg, has_overlay=has_overlay)
            try:
                ref_proc = subprocess.run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-abort_on", "empty_output",
                        "-ss", str(start), "-i", str(source), *inputs,
                        "-filter_complex_threads", "4", "-filter_complex", ref_graph,
                        "-map", "[encoded]", "-an", "-fps_mode", "passthrough",
                        "-frames:v", str(wanted), "-t", str(time_limit),
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "0", "-pix_fmt", "yuv420p",
                        ref_path.name,
                    ],
                    cwd=stage,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=SAMPLE_TIMEOUT,
                )
                if ref_proc.returncode != 0 or not ref_path.is_file() or ref_path.stat().st_size == 0:
                    ref_path = None
            except (OSError, subprocess.SubprocessError):
                ref_path = None
        else:
            ref_path = None

        deadline = perf_counter() + PROFILE_TIMEOUT
        for idx, route in enumerate(routes):
            if route.name not in available:
                report.append({"id": route.id, "status": "not-advertised"})
                continue
            remaining = deadline - perf_counter()
            if remaining <= 0:
                report.append({"id": route.id, "status": "budget"})
                continue
            dst = stage / f"sample-{idx}.mp4"
            dst.unlink(missing_ok=True)
            graph = _build_sample_graph(
                video_index, workload, ffmpeg_exe=ffmpeg, has_overlay=has_overlay,
                route_video_filter=route.video_filter,
            )
            begin = perf_counter()
            try:
                process = subprocess.run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-abort_on", "empty_output",
                        *route.input_args,
                        "-ss", str(start), "-i", str(source), *inputs,
                        "-filter_complex_threads", "4", "-filter_complex", graph,
                        "-map", "[encoded]", *audio,
                        "-fps_mode", "passthrough",
                        "-frames:v", str(wanted), "-t", str(time_limit),
                        *route.output_args,
                        *(["-movflags", "+faststart"] if faststart else ()),
                        dst.name,
                    ],
                    cwd=stage,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=min(remaining, SAMPLE_TIMEOUT),
                )
            except subprocess.TimeoutExpired:
                report.append({"id": route.id, "status": "timeout"})
                continue
            if process.returncode or not dst.is_file() or dst.stat().st_size == 0:
                stderr = process.stderr.decode("utf-8", "replace").replace(str(source), "<source>")
                report.append({"id": route.id, "status": "failed", "detail": stderr.strip()[-500:]})
                continue
            elapsed = round(perf_counter() - begin, 5)
            out_bytes = dst.stat().st_size
            entry = {"id": route.id, "name": route.name, "seconds": elapsed, "bytes": out_bytes}
            if ref_path is not None:
                ssim_val, psnr_val = measure_visual_fidelity(ffmpeg, dst, ref_path, timeout=min(12, max(4, remaining)))
                if ssim_val is not None:
                    entry["ssim"] = round(ssim_val, 5)
                if psnr_val is not None:
                    entry["psnr"] = round(psnr_val, 2)
            report.append(entry)

        # Apply three-way visual fidelity + anti-bloat gate relative to the CPU baseline route.
        if check_quality:
            cpu_row = next(
                (r for r in report if r.get("name") == cpu_baseline_name and "seconds" in r),
                next((r for r in report if r.get("name") in CPU_ENCODERS and "seconds" in r), None),
            )
            base_ssim = cpu_row.get("ssim") if cpu_row else None
            base_psnr = cpu_row.get("psnr") if cpu_row else None
            base_bytes = cpu_row.get("bytes") if cpu_row else None
            ssim_floor = (
                min(base_ssim - MAX_SSIM_DROP_VS_X264, MIN_ABSOLUTE_SSIM)
                if base_ssim is not None else 0.980
            )
            psnr_floor = (
                min(base_psnr - MAX_PSNR_DROP_VS_X264_DB, MIN_ABSOLUTE_PSNR_DB)
                if base_psnr is not None else 40.0
            )
            max_size_ratio = 1.60 if quality_mode == "balanced" else MAX_SIZE_RATIO_VS_CPU
            if quality_mode == "balanced":
                ssim_floor = max(0.965, ssim_floor - 0.012)
                psnr_floor = max(37.0, psnr_floor - 3.0)
            for row in report:
                if base_bytes and row.get("bytes"):
                    row["size_ratio_vs_cpu"] = round(row["bytes"] / base_bytes, 3)
                if row.get("name") in CPU_ENCODERS or "seconds" not in row:
                    continue
                reasons = []
                if row.get("ssim") is not None and row["ssim"] < ssim_floor:
                    reasons.append(f"ssim {row['ssim']:.5f} < floor {ssim_floor:.5f}")
                if row.get("psnr") is not None and row["psnr"] < psnr_floor:
                    reasons.append(f"psnr {row['psnr']:.2f}dB < floor {psnr_floor:.2f}dB")
                if base_bytes and row.get("bytes") and row["bytes"] < base_bytes * MIN_SIZE_RATIO_VS_X264:
                    reasons.append(f"size_collapse {row['bytes']} < {int(base_bytes * MIN_SIZE_RATIO_VS_X264)}")
                if base_bytes and row.get("bytes") and row["bytes"] > base_bytes * max_size_ratio:
                    reasons.append(
                        f"size_bloat {row['bytes']} > {int(base_bytes * max_size_ratio)} ({row['bytes'] / base_bytes:.2f}x cpu)"
                    )
                if reasons:
                    row["quality_rejected"] = True
                    row["status"] = "quality_rejected"
                    row["rejection_reasons"] = reasons
    return report


def _pareto_rank_rows(rows, *, quality_mode=DEFAULT_QUALITY_MODE):
    """Rank passing routes across all devices.

    - In `high` (default) / `master` mode: Visual Fidelity First (55% PSNR + SSIM drop penalty) +
      Damped Speed (30%) + One-Sided Anti-Bloat (15%, penalizing ONLY bloat above CPU baseline size,
      never rewarding bitrate-starved encoders that strip grain/detail).
    - In `balanced` mode: 45% compact size efficiency + 35% speed + 20% quality.
    """
    passing = [row for row in rows if "seconds" in row and not row.get("quality_rejected")]
    if not passing:
        return []
    best_sec = min(max(0.01, float(row["seconds"])) for row in passing)
    sized = [int(row["bytes"]) for row in passing if row.get("bytes") and int(row["bytes"]) > 0]
    best_bytes = min(sized) if sized else None
    cpu_row = next((r for r in rows if r.get("name") in CPU_ENCODERS and r.get("bytes")), None)
    cpu_bytes = int(cpu_row["bytes"]) if cpu_row and cpu_row.get("bytes") else best_bytes
    psnrs = [float(row["psnr"]) for row in passing if row.get("psnr") is not None]
    best_psnr = max(psnrs) if psnrs else None
    ssims = [float(row["ssim"]) for row in passing if row.get("ssim") is not None]
    best_ssim = max(ssims) if ssims else None

    scored = []
    for row in passing:
        speed_term = math.sqrt(max(1.0, float(row["seconds"]) / best_sec))
        psnr_drop = (
            max(0.0, (best_psnr - float(row["psnr"])) / 1.5)
            if (best_psnr is not None and row.get("psnr") is not None)
            else 0.0
        )
        ssim_drop = (
            max(0.0, (best_ssim - float(row["ssim"])) / 0.0015)
            if (best_ssim is not None and row.get("ssim") is not None)
            else 0.0
        )
        quality_term = 1.0 + 0.65 * psnr_drop + 0.35 * ssim_drop
        if quality_mode == "balanced":
            size_term = (int(row["bytes"]) / best_bytes) if (best_bytes and row.get("bytes")) else 1.0
            score = round(0.45 * size_term + 0.35 * speed_term + 0.20 * quality_term, 4)
        else:
            # Never reward shrinking below CPU baseline in high/master quality modes!
            bloat_term = max(1.0, int(row["bytes"]) / cpu_bytes) if (cpu_bytes and row.get("bytes")) else 1.0
            score = round(0.55 * quality_term + 0.30 * speed_term + 0.15 * bloat_term, 4)
        row["pareto_score"] = score
        scored.append((score, float(row["seconds"]), row))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored]


def _selected(routes, profile):
    ranks = _pareto_rank_rows(profile["results"], quality_mode=profile.get("quality_mode", DEFAULT_QUALITY_MODE))
    by_id = {route.id: route for route in routes}
    ordered = [by_id[row["id"]] for row in ranks if row["id"] in by_id]
    if routes[0] not in ordered:
        ordered.append(routes[0])
    return ordered


def calibrated_routes(
    ffmpeg,
    source,
    routes,
    stream,
    workload,
    threads,
    start,
    duration,
    *,
    faststart=True,
    quality_mode=DEFAULT_QUALITY_MODE,
):
    """Calibrate at first relevant use with Pareto speed + SSIM/PSNR + anti-bloat gates, then reuse cached routes."""
    mode = validate_quality_mode(quality_mode)
    if len(routes) <= 1:
        env_label = "cpu_only" if not has_usable_gpu_device() else "single_route"
        return routes, {"status": "single_route", "environment": env_label, "quality_mode": mode}
    try:
        target = Path(ffmpeg).resolve(strict=True)
        stat = target.stat()
        video_index = stream["index"]
        pixels = (stream.get("width") or 0) * (stream.get("height") or 0)
        size = "small" if pixels <= 921600 else "hd" if pixels <= 2228224 else "large"
        if duration is None or duration > 10:
            length = "long"
        else:
            length = "short" if duration <= 3 else "medium"
        hardware = _hardware(threads)
        if not has_usable_gpu_device(hardware):
            return routes[:1], {
                "status": "cpu_only_skip",
                "environment": "cpu_only",
                "quality_mode": mode,
                "hardware": hardware,
            }
        excluded = []
        if sys.platform == "win32":
            vendors = set(hardware.get("graphics", {}).get("present_pci_vendors", []))
            custom_qsv = {"MFX_HOME", "ONEVPL_SEARCH_PATH"} & hardware.get("accelerator_env", {}).keys()
            if vendors and vendors <= {"1002", "10DE"} and not custom_qsv:
                excluded = [
                    {"id": route.id, "reason": "no present Intel display adapter"}
                    for route in routes
                    if route.name in {"h264_qsv", "hevc_qsv"}
                ]
                routes = [route for route in routes if route.name not in {"h264_qsv", "hevc_qsv"}]
        key = [
            SCHEMA,
            str(target),
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ino,
            hardware,
            workload,
            mode,
            stream.get("codec_name"),
            stream.get("pix_fmt"),
            size,
            length,
            [_calibration_route_key(route) for route in routes],
        ]
        if workload in SUBTITLE_WORKLOADS:
            key.append(subtitle_overlay_graph("s0", "s_sub", "sample.ass", ffmpeg_exe=target, tag="cal"))
        if not faststart:
            key.append("mdat-first")
        profile_id = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        root = _cache_root()
        root.mkdir(parents=True, exist_ok=True)
        path = root / (profile_id + ".json")
        ids = {route.id for route in routes}
        profile = _read_profile(path, ids)
        if profile:
            return _selected(routes, profile), {**profile, "status": "cached", "profile_id": profile_id}
        with _try_lock(root) as locked:
            if not locked:
                return routes[:1], {"status": "another process is calibrating"}
            profile = _read_profile(path, ids)
            if profile:
                return _selected(routes, profile), {**profile, "status": "cached", "profile_id": profile_id}
            begin = perf_counter()
            results = _measure(
                str(target),
                source,
                routes,
                video_index,
                workload,
                start,
                duration,
                length,
                root,
                faststart=faststart,
                quality_mode=mode,
            )
            _pareto_rank_rows(results, quality_mode=mode)
            profile = {
                "schema": SCHEMA,
                "environment": "gpu_accelerated",
                "workload": workload,
                "quality_mode": mode,
                "hardware": hardware,
                "results": results,
                "excluded_routes": excluded,
                "calibration_seconds": round(perf_counter() - begin, 3),
                "sample_class": length,
            }
            status = "measured"
            if any("seconds" in row and not row.get("quality_rejected") for row in results):
                try:
                    _write_profile(path, profile)
                except OSError:
                    status = "measured without persistent cache"
            else:
                status = "no usable sample"
        return _selected(routes, profile), {**profile, "status": status, "profile_id": profile_id}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        return routes[:1], {"status": "calibration unavailable", "detail": str(exc)}


def mark_route_failed(route, record, error):
    """Invalidate a cached route only on a positive device/driver rejection."""
    if not record or route.name in CPU_ENCODERS:
        return
    if not re.search(
        r"no (capable devices|supported devices|va display|device available)|"
        r"cannot load (libcuda|nvcuda)|driver does not support|unsupported device|"
        r"device (lost|removed)|cuda_error_no_device|"
        r"error initializing an mfx session|mfx.*(failed|error|unavailable)|"
        r"qsv.*(failed|error|unavailable)|amf.*(failed|error|unavailable)|"
        r"cannot create compression session|videotoolbox.*(failed|error|unavailable)|"
        r"invalid argument|could not open encoder",
        str(error),
        flags=re.I,
    ):
        return
    profile_id = record.get("profile_id", "")
    if not re.fullmatch("[0-9a-f]{64}", profile_id):
        return
    root = _cache_root()
    path = root / (profile_id + ".json")
    try:
        with _try_lock(root) as locked:
            if not locked or not path.is_file():
                return
            profile = json.loads(path.read_text(encoding="utf-8"))
            for row in profile["results"]:
                if row["id"] == route.id and "seconds" in row:
                    del row["seconds"]
                    row["status"] = "device rejected during render"
                    _write_profile(path, profile)
                    break
    except (OSError, TypeError, ValueError, KeyError):
        pass
