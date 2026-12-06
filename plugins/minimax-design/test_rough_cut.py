from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import subprocess

import pytest

import media_tools
import server


def _tool(name, **arguments):
    return server.dispatch({"method": "tools/call", "params": {"name": name, "arguments": arguments}})


def _write_vfr_clip(tmp_path, *, pixel_format="yuv420p"):
    try:
        python = media_tools.python_for("rough_cut.py")
    except ValueError as error:
        pytest.skip(str(error))
    assert python
    original = tmp_path / "originals" / "camera.mp4"
    original.parent.mkdir()
    package_scripts = str(media_tools.SCRIPTS)
    subprocess.run([python, "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); from fast_media import transcode; "
                    "transcode(['-f','lavfi','-i','testsrc2=size=160x96:rate=30:duration=2',"
                    "'-itsoffset','0.615','-f','lavfi','-i','sine=frequency=660:duration=2',"
                    "'-vf',\"select='not(eq(mod(n,5),2))'\",'-fps_mode','vfr',"
                    "'-c:v','libx264','-pix_fmt',sys.argv[3],'-c:a','aac',sys.argv[2]])",
                    package_scripts, str(original), pixel_format], check=True)
    return original


def test_vfr_rough_cut_windows_and_original_binding(tmp_path):
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    pytest.importorskip("PIL")
    original = _write_vfr_clip(tmp_path)

    def signal_start(path):
        with av.open(str(path)) as container:
            for frame in container.decode(audio=0):
                loud = np.flatnonzero(np.abs(frame.to_ndarray()[0]) > 0.03)
                if loud.size:
                    return frame.pts * frame.time_base + Fraction(int(loud[0]), frame.sample_rate)
        raise AssertionError("No source audio content was audible")

    source_audio_start = signal_start(original)
    with av.open(str(original)) as container:
        timestamps = [frame.pts * frame.time_base for frame in container.decode(video=0)]
    assert len(set(b - a for a, b in zip(timestamps, timestamps[1:]))) > 1
    start, end = Fraction("0.55"), Fraction("1.35")
    reply = _tool("preview_rough_cut", source=str(original), edit_directory=str(tmp_path / "edits"),
                  start=float(start), end=float(end))
    assert not reply.get("isError"), reply
    preview = reply["structuredContent"]
    for edge, point in (("start", start), ("end", end)):
        expected = [i for i, t in enumerate(timestamps) if abs(t - timestamps[0] - point) <= Fraction(1, 5)]
        assert [item["frame"] for item in preview["windows"][edge]] == expected
        assert all(Path(item["image"]).read_bytes().startswith(b"\x89PNG") for item in preview["windows"][edge])
        assert Path(preview["contact_sheets"][edge][0]).is_file()

    first = preview["windows"]["start"][1]["frame"]
    last = next(
        entry["frame"] for entry in reversed(preview["windows"]["end"])
        if timestamps[entry["frame"] + 1] - timestamps[entry["frame"]] > Fraction(1, 30)
    )
    images = {Path(item["image"]) for window in preview["windows"].values() for item in window}
    sheets = {Path(path) for pages in preview["contact_sheets"].values() for path in pages}
    unrelated = Path(preview["receipt"]).parent / "notes.txt"
    unrelated.write_text("keep", encoding="utf-8")
    wrong = _tool("confirm_rough_cut", receipt=preview["receipt"], start_frame=0,
                  end_frame=last, user_request="From frame 0")
    assert wrong.get("isError")
    assert all(path.is_file() for path in images | sheets)

    reply = _tool("confirm_rough_cut", receipt=preview["receipt"], start_frame=first,
                  end_frame=last, user_request=f"Keep frames {first} through {last}")
    assert not reply.get("isError"), reply
    cut = reply["structuredContent"]
    assert cut["cleanup"] == {"removed": len(images | sheets), "errors": []}
    assert all(not path.exists() for path in images | sheets)
    assert unrelated.is_file() and Path(preview["receipt"]).is_file()
    project_path = Path(cut["project"])
    project = json.loads(project_path.read_bytes())
    saved_source = project["sources"]["camera"]
    assert (project_path.parent / saved_source["path"]).resolve() == original
    assert saved_source["sha256"] == sha256(original.read_bytes()).hexdigest()
    assert project["timeline"]["video"][0]["out_frame_exclusive"] == last + 1
    assert Fraction(project["rough_cut"]["source_pts_out_exclusive"]) == timestamps[last + 1]
    with av.open(cut["output"]) as rendered:
        assert len(rendered.streams.audio) == 1
        audio_stream = rendered.streams.audio[0]
        audio_start = audio_stream.start_time * audio_stream.time_base
        audio_end = audio_start + audio_stream.duration * audio_stream.time_base
        aac_packet = Fraction(1024, audio_stream.rate)
        stream = rendered.streams.video[0]
        tick = stream.time_base
        observed = [frame.pts * frame.time_base for frame in rendered.decode(stream)]
    assert len(observed) == last - first + 1
    assert observed[0] == 0
    assert all(abs(t - (expected - timestamps[first])) <= tick
               for t, expected in zip(observed, timestamps[first:last + 1]))
    assert abs(signal_start(cut["output"]) - (source_audio_start - timestamps[first])) < Fraction(2, 1000)
    assert abs(audio_end - (timestamps[last + 1] - timestamps[first])) <= aac_packet

    with original.open("ab") as source:
        source.write(b"modified after review")
    rejected = _tool("confirm_rough_cut", receipt=preview["receipt"], start_frame=first,
                     end_frame=last, user_request="Use the earlier approved frames")
    assert rejected.get("isError")
    assert "Original changed" in str(rejected["content"])


def test_dlog_lut_changes_preview_and_binds_ten_bit_rec709_export(tmp_path):
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    image = pytest.importorskip("PIL.Image")
    original = _write_vfr_clip(tmp_path, pixel_format="yuv420p10le")
    lut = tmp_path / "测试 look's (blue).cube"
    payload = b"# proof\nLUT_3D_SIZE 2\n" + b"0 0 1\n" * 8
    lut.write_bytes(payload)
    windows = {"source": str(original), "edit_directory": str(tmp_path / "edits"), "start": 0.55, "end": 1.35}
    plain = media_tools.preview_rough_cut(**windows)
    graded = media_tools.preview_rough_cut(**windows, dlog_lut=str(lut))
    assert "dlog_lut" not in plain
    expected = {"path": str(lut), "sha256": sha256(payload).hexdigest()}
    assert graded["dlog_lut"] == expected
    assert json.loads(Path(graded["receipt"]).read_bytes())["dlog_lut"] == expected
    for edge in ("start", "end"):
        assert [item["frame"] for item in plain["windows"][edge]] == [
            item["frame"] for item in graded["windows"][edge]
        ]
    first = graded["windows"]["start"][1]
    last = graded["windows"]["end"][-2]
    try_image = Path(first["image"])
    with image.open(plain["windows"]["start"][1]["image"]) as picture:
        original_rgb = np.asarray(picture.convert("RGB"))
    with image.open(try_image) as picture:
        changed_rgb = np.asarray(picture.convert("RGB"))
    assert np.abs(original_rgb.astype(float) - changed_rgb).mean() > 30
    assert changed_rgb[:, :, 2].mean() > 245 and changed_rgb[:, :, :2].mean() < 8

    select = {"receipt": graded["receipt"], "start_frame": first["frame"],
              "end_frame": last["frame"], "user_request": "Keep the reviewed blue frames"}
    lut.write_bytes(payload.replace(b"proof", b"alter"))
    with pytest.raises(ValueError, match="D-Log LUT changed"):
        media_tools.confirm_rough_cut(**select)
    assert try_image.is_file() and not (try_image.parent.parent / "confirmed").exists()
    lut.write_bytes(payload)

    cut = media_tools.confirm_rough_cut(**select)
    assert cut["dlog_lut"] == expected
    assert json.loads(Path(cut["project"]).read_bytes())["rough_cut"]["dlog_lut"] == expected
    with av.open(cut["output"]) as container:
        codec = container.streams.video[0].codec_context
        assert codec.format.name == "yuv420p10le"
        assert (codec.colorspace, codec.color_trc, codec.color_primaries, codec.color_range) == (1, 1, 1, 1)
        assert len(container.streams.audio) == 1
        pixels = next(container.decode(video=0)).to_ndarray(format="rgb24")
    assert pixels[:, :, 2].mean() > 245 and pixels[:, :, :2].mean() < 8
    assert not try_image.exists() and lut.read_bytes() == payload
