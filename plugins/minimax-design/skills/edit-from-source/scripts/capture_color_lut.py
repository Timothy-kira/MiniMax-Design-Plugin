"""Use the verified capture profile to select and stage a local LUT."""

import os
from pathlib import Path
import shutil

from dji_capture_color import detect_capture_color
from media_index import digest


LUT_NAME = "source-to-rec709.cube"
LUT_FILTER = f"scale=out_range=full,format=gbrp16le,lut3d=file={LUT_NAME}"
SEGMENT_LUT_FILTER = f"{LUT_FILTER},scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
REC709_FRAME_FILTER = "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
REC709_TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709",
               "-color_trc", "bt709", "-color_range", "tv"]
_POCKET4_NAME = "DJI OSMO Pocket 4 D-Log to Rec.709 V1.0.cube"
_POCKET4_SHA256 = "ca8bc7d3bf382512ed9501137c8b88d1829ae9b22a84965d7d2e1339f615de72"


def snapshot(source):
    info = source.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verified_lut(value, expected=None, *, stage=None):
    lut = Path(value).expanduser()
    if not lut.is_absolute() or not lut.is_file() or lut.suffix.lower() != ".cube":
        raise ValueError("The D-Log LUT must be an existing absolute .cube file")
    lut = lut.resolve(strict=True)
    frozen = snapshot(lut)
    checked = lut
    if stage is not None:
        checked = stage / LUT_NAME
        shutil.copyfile(lut, checked)
    sha = digest(checked)
    if snapshot(lut) != frozen or (expected is not None and sha != expected):
        raise ValueError("D-Log LUT changed since frame review; review the current LUT first")
    return {"path": str(lut), "sha256": sha}


def stage_lut(value, directory, expected=None):
    return _verified_lut(value, expected, stage=directory)


def resolve_lut(capture, explicit=None, enabled=True, *, stage=None):
    """Verify the selected LUT, optionally staging it for FFmpeg in the same pass."""
    if explicit is not None:
        return _verified_lut(explicit, stage=stage), "explicit"
    if not enabled:
        return None, "disabled"
    if capture["profile"] != "d-log":
        return None, "unchanged"
    if (capture["model"], capture["firmware"]) != ("Osmo Pocket 4", "01.03.10.05"):
        return None, "unsupported_official_lut"
    default = Path.home() / ".minimax-design" / "luts"
    official = Path(os.environ.get("MINIMAX_DESIGN_LUT_DIR") or default).expanduser().resolve() / _POCKET4_NAME
    if not official.is_file():
        return None, "official_lut_missing"
    selected = _verified_lut(official, stage=stage)
    if selected["sha256"] != _POCKET4_SHA256:
        return None, "official_lut_hash_mismatch"
    return selected, "automatic"


def prepare_lut(source, stage, explicit=None, enabled=True, *, capture=None):
    if capture is None:
        try:
            capture = detect_capture_color(source)
        except ModuleNotFoundError as error:
            if error.name != "av":
                raise
            capture = {"source": str(source), "profile": "unknown", "model": None, "firmware": None,
                       "evidence": {"reason": "pyav_unavailable"}}
    lut, action = resolve_lut(capture, explicit=explicit, enabled=enabled, stage=stage)
    return capture, lut, action
