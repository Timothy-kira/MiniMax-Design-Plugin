"""Exercise the native screenshot MCP path with synthetic video and decoded pixels."""

from array import array
from fractions import Fraction
import os
from pathlib import Path
import shutil
import struct
import subprocess
from zlib import crc32

import pytest

import server


@pytest.fixture
def screenshot_media(tmp_path, monkeypatch):
    pytest.importorskip("av")
    executable = os.environ.get("FFMPEG_BINARY") or shutil.which("ffmpeg")
    if not executable:
        executable = pytest.importorskip("imageio_ffmpeg").get_ffmpeg_exe()
    monkeypatch.setenv("MINIMAX_SOURCE_CACHE", str(tmp_path / "source-cache"))

    def run(*args, cwd=None):
        process = subprocess.run(
            [executable, "-hide_banner", "-loglevel", "error", "-nostdin", *map(str, args)],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
        return process.stdout

    def encode(name, source, pixel_format, *options):
        path = tmp_path / name
        run("-f", "lavfi", "-i", source, *options, "-an", "-c:v", "libx264",
            "-preset", "ultrafast", "-crf", 0, "-threads", 1, "-pix_fmt", pixel_format, path)
        return path

    return run, encode


def _screenshot(source, directory, **arguments):
    return server.dispatch({
        "method": "tools/call",
        "params": {
            "name": "export_video_screenshots",
            "arguments": {"source": str(source), "directory": str(directory), **arguments},
        },
    })


def _result(response):
    assert not response.get("isError"), response
    return response["structuredContent"]


def _png_layout(path):
    data = path.read_bytes()
    assert data[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    return struct.unpack(">IIB", data[16:25])


def _png_cicp(path):
    data = path.read_bytes()
    offset = 8
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + length
        if kind == b"cICP":
            chunk = data[offset + 4:end]
            assert crc32(chunk) == struct.unpack_from(">I", data, end)[0]
            return chunk[4:]
        offset = end + 4
    pytest.fail("Screenshot did not contain a PNG cICP chunk")


def test_original_10bit_screenshot_matches_native_decoded_pixels(screenshot_media, tmp_path):
    ffmpeg, encode = screenshot_media
    source = encode(
        "gradient.mp4",
        "nullsrc=s=864x480:r=8:d=0.5,format=yuv420p10le,"
        "geq=lum='64+mod(X+23*N,877)':cb='420+mod(Y+7*N,88)':cr='500+mod(X+13*N,55)'",
        "yuv420p10le", "-x264-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
    )
    destination = tmp_path / "\u539f\u753b\u622a\u56fe"
    result = _result(_screenshot(source, destination, frames=[2], auto_dlog=False, bit_depth=16))
    assert result["frame_indices"] == [2]
    assert (result["width"], result["height"], result["bit_depth"]) == (864, 480, 16)
    assert result["color_action"] == "disabled"
    png, = map(Path, result["files"])
    assert png.parent == destination
    assert _png_layout(png) == (864, 480, 16)
    assert _png_cicp(png) == bytes((9, 16, 0, 1))

    # The test gradient contains more than 256 distinct red levels in a single row.
    reference = ffmpeg("-i", source, "-vf", "select='eq(n,2)'", "-frames:v", 1,
                       "-pix_fmt", "rgb48le", "-f", "rawvideo", "-")
    pixels = ffmpeg("-i", png, "-frames:v", 1, "-pix_fmt", "rgb48le", "-f", "rawvideo", "-")
    assert len(set(array("H", reference[:864 * 6])[::3])) > 256
    assert pixels == reference


def test_original_screenshots_use_vfr_presentation_time_and_protect_existing_files(
    screenshot_media, tmp_path,
):
    import av

    ffmpeg, encode = screenshot_media
    source = encode(
        "vfr.mp4", "testsrc2=s=864x480:r=10:d=1.2", "yuv420p",
        "-vf", "select='eq(n,0)+eq(n,2)+eq(n,7)+eq(n,10)'",
        "-fps_mode", "vfr", "-bf", 0, "-output_ts_offset", 2,
    )
    with av.open(str(source)) as container:
        timestamps = [frame.pts * frame.time_base for frame in container.decode(video=0)]
    assert timestamps[0] > 0
    relative = [time - timestamps[0] for time in timestamps]
    assert relative == [Fraction(0), Fraction(1, 5), Fraction(7, 10), Fraction(1)]
    destination = tmp_path / "\u65f6\u95f4\u8f74\u622a\u56fe"
    preview = _result(_screenshot(source, destination, times=[0.65, 0.7]))
    assert preview["mode"] == "candidates"
    assert preview["frame_indices"] == [1, 2]
    assert [p["frame_seconds"] for p in preview["screenshots"]] == [0.2, 0.7]
    assert preview["time_selections"][0]["frames"] == [1, 2]
    assert not list(destination.glob("*.png"))
    result = _result(_screenshot(source, destination, frames=[1, 2]))
    assert result["mode"] == "final"
    assert result["frame_indices"] == [1, 2]
    assert (result["width"], result["height"], result["bit_depth"]) == (864, 480, 8)
    for index, file in zip(result["frame_indices"], result["files"]):
        path = Path(file)
        assert _png_layout(path) == (864, 480, 8)
        reference = ffmpeg("-i", source, "-vf", f"select='eq(n,{index})'", "-frames:v", 1,
                           "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        actual = ffmpeg("-i", path, "-frames:v", 1, "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        assert actual == reference

    files_before = {path.name: path.read_bytes() for path in destination.glob("*.png")}
    # Frame 0 is fresh, but frame 1 is already present. The failed request must publish neither.
    assert _screenshot(source, destination, frames=[0, 1]).get("isError")
    assert {path.name: path.read_bytes() for path in destination.glob("*.png")} == files_before

    for directory, selection in (
        ("past-video", {"times": [0.65, 10]}),
        ("past-frame", {"frames": [0, 99]}),
        ("two-selectors", {"times": [0.65], "frames": [0]}),
        ("no-selection", {}),
    ):
        invalid = tmp_path / directory
        assert _screenshot(source, invalid, **selection).get("isError")
        assert not any(invalid.glob("*.png"))


def test_original_screenshot_applies_explicit_lut_in_16bit_at_native_size(screenshot_media, tmp_path):
    ffmpeg, encode = screenshot_media
    source = encode("source.mp4", "testsrc2=s=864x480:r=8:d=0.5", "yuv420p")
    lut = tmp_path / "\u8fd8\u539f.cube"
    lut.write_text("LUT_3D_SIZE 2\n" + "0 0 1\n" * 8, encoding="ascii")
    result = _result(_screenshot(source, tmp_path / "graded", frames=[0], dlog_lut=str(lut), bit_depth=16))
    png, = map(Path, result["files"])
    assert result["color_action"] == "explicit"
    assert (result["width"], result["height"], result["bit_depth"]) == (864, 480, 16)
    assert _png_layout(png) == (864, 480, 16)
    assert _png_cicp(png) == bytes((1, 1, 0, 1))
    pixels = ffmpeg("-i", png, "-frames:v", 1, "-pix_fmt", "rgb48le", "-f", "rawvideo", "-")
    (tmp_path / "reference.cube").write_bytes(lut.read_bytes())
    reference = ffmpeg("-i", source, "-frames:v", 1, "-vf",
                       "scale=out_range=full,format=gbrp16le,lut3d=file=reference.cube",
                       "-pix_fmt", "rgb48le", "-f", "rawvideo", "-", cwd=tmp_path)
    assert len(pixels) == 864 * 480 * 6
    assert pixels == reference
    assert pixels[:6] == b"\x00\x00\x00\x00\xff\xff"

def test_candidates_and_final_share_lut_and_eight_bit_pixels(screenshot_media, tmp_path):
    ffmpeg, encode = screenshot_media
    source = encode("source-sdr.mp4", "testsrc2=s=864x480:r=10:d=1", "yuv420p")
    lut = tmp_path / "restore.cube"
    lut.write_text("LUT_3D_SIZE 2\n" + "0 0 1\n" * 8, encoding="ascii")
    review = tmp_path / "review"
    preview = _result(_screenshot(source, review, times=[0.5], dlog_lut=str(lut)))
    assert preview["mode"] == "candidates"
    assert preview["frame_indices"] == [3, 4, 5, 6, 7]
    assert [p["frame_seconds"] for p in preview["screenshots"]] == [0.3, 0.4, 0.5, 0.6, 0.7]
    assert preview["color_action"] == "explicit"
    assert not list(review.glob("*.png"))
    candidate = next(p for p in preview["screenshots"] if p["frame"] == 6)
    out = tmp_path / "delivery"
    final = _result(_screenshot(source, out, frames=[6], dlog_lut=str(lut)))
    assert final["mode"] == "final" and final["frame_indices"] == [6]
    assert (final["width"], final["height"], final["bit_depth"]) == (864, 480, 8)
    png, = map(Path, final["files"])
    assert list(out.glob("*.png")) == [png]
    assert _png_cicp(png) == bytes((1, 1, 0, 1))
    candidate_pixels = ffmpeg("-i", candidate["path"], "-frames:v", 1,
                              "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
    final_pixels = ffmpeg("-i", png, "-frames:v", 1,
                         "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
    assert candidate_pixels == final_pixels


def test_candidate_near_edges_and_precise_frame(screenshot_media, tmp_path):
    _, encode = screenshot_media
    source = encode("edge.mp4", "testsrc2=s=640x480:r=10:d=1", "yuv420p")
    preview = _result(_screenshot(source, tmp_path / "review", times=[0, 0.99]))
    assert preview["time_selections"][0]["frames"] == [0, 1, 2]
    assert preview["time_selections"][1]["frames"] == [8, 9]
    assert all(p["bit_depth"] == 8 for p in preview["screenshots"])
    result = _result(_screenshot(source, tmp_path / "output", frames=[1]))
    assert result["frame_indices"] == [1] and len(result["files"]) == 1

def test_dlog_candidate_uses_separate_quick_and_accurate_cache(screenshot_media, tmp_path):
    _, encode = screenshot_media
    source = encode("colored.mp4", "testsrc2=s=480x270:r=12:d=1", "yuv420p10le")
    lut = tmp_path / "nonlinear.cube"
    rows = [f"{r * g} {g * b} {b * r}" for b in range(2) for g in range(2) for r in range(2)]
    lut.write_text("LUT_3D_SIZE 2\n" + "\n".join(rows) + "\n", encoding="ascii")
    args = {"times": [0.5], "dlog_lut": str(lut), "preview_width": 144, "bit_depth": 16}
    review = tmp_path / "review"
    quick = _result(_screenshot(source, review, **args))
    accurate = _result(_screenshot(source, review, **args, accurate_preview=True))
    warmed = _result(_screenshot(source, review, **args))
    assert quick["preview_color_order"] == "resize-then-lut"
    assert accurate["preview_color_order"] == "lut-then-resize"
    assert quick["frame_indices"] == accurate["frame_indices"] == warmed["frame_indices"]
    assert quick["dlog_lut"] == accurate["dlog_lut"]
    assert quick["cached_frames"] == accurate["cached_frames"] == 0
    assert warmed["cached_frames"] == len(quick["frame_indices"])
    assert all(_png_layout(Path(path)) == (144, 81, 16) for path in quick["files"])
    assert all(_png_cicp(Path(path)) == bytes((1, 1, 0, 1)) for path in warmed["files"])
    quick_png = [Path(path).read_bytes() for path in quick["files"]]
    assert quick_png == [Path(path).read_bytes() for path in warmed["files"]]
    assert quick_png != [Path(path).read_bytes() for path in accurate["files"]]
    final = _result(_screenshot(source, tmp_path / "final", frames=[quick["frame_indices"][0]],
                               dlog_lut=str(lut), bit_depth=16))
    assert _png_layout(Path(final["files"][0])) == (480, 270, 16)
    assert final["dlog_lut"] == accurate["dlog_lut"]
