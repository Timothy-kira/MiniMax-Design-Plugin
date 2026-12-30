"""Exercise the real H3 join renderer through FFmpeg with controlled seams."""

from hashlib import sha256
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT_ROOT = Path(__file__).parent / "skills" / "edit-from-source" / "scripts"
sys.path.insert(0, str(SCRIPT_ROOT))
try:
    from fast_media import ffmpeg
    from h3_edit_concat import concat_segments
finally:
    sys.path.remove(str(SCRIPT_ROOT))


WIDTH = HEIGHT = 32
BLUE = bytes([0, 0, 255])
RED = bytes([255, 0, 0])
GREEN = bytes([0, 255, 0])


def source(tmp_path, name, frames, kept, volume=None, take=1):
    try:
        executable = ffmpeg()
    except ValueError:
        pytest.skip("FFmpeg unavailable")
    path = tmp_path / f"{name}.mp4"
    command = [
        executable, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "rgb24",
        "-video_size", f"{WIDTH}x{HEIGHT}", "-framerate", "24", "-i", "pipe:0", "-filter_threads", "1",
    ]
    if volume is not None:
        command += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={len(frames) / 24}",
                    "-af", f"volume={volume}", "-c:a", "aac"]
    command += ["-c:v", "libx264", "-threads", "1", "-crf", "0", "-pix_fmt", "yuv420p", str(path)]
    raw = b"".join(color * WIDTH * HEIGHT for color in frames)
    subprocess.run(command, input=raw, capture_output=True, check=True, timeout=15)
    return {"id": name, "segment_id": name, "take": take, "source": str(path),
            "source_sha256": sha256(path.read_bytes()).hexdigest(), "source_size_bytes": path.stat().st_size,
            "frames": len(frames), "edit_frames": kept}


def test_join_uses_frozen_frame_windows_and_drops_one_exact_moving_duplicate(tmp_path):
    a = source(tmp_path, "A", [BLUE, BLUE, BLUE, BLUE, BLUE, RED, GREEN, GREEN], 6, 0.5)
    b = source(tmp_path, "B", [RED, GREEN, GREEN, GREEN, GREEN, BLUE, BLUE, BLUE], 6, 0.5)
    result = concat_segments([a, b], tmp_path / "output.mp4", crossfade_ms=50)

    assert result["frames"] == 11
    seam = result["seams"][0]
    assert seam["exact_rgb_match"] is True
    assert seam["removed_incoming_frames"] == 1
    assert seam["at_frame"] == 6
    assert seam["audio_measurement"]["at_sample"] == 12000
    assert seam["audio_crossfade"]["reason"] == "handles_above_quiet_threshold"
    assert result["segments"][1]["source_in_frame"] == 1
    for row in (a, b):
        assert sha256(Path(row["source"]).read_bytes()).hexdigest() == row["source_sha256"]


def test_join_keeps_exact_30_seconds_when_the_seam_frame_matches(tmp_path):
    a = source(tmp_path, "A", [BLUE] * 359 + [RED, GREEN, GREEN], 360)
    b = source(tmp_path, "B", [RED] + [GREEN] * 361, 360)
    result = concat_segments([a, b], tmp_path / "exact.mp4", preserve_duration=True)

    assert result["frames"] == 720
    assert result["fps"] == 24
    assert result["seams"][0]["exact_rgb_match"] is True
    assert result["seams"][0]["removed_incoming_frames"] == 0
    assert result["seams"][0]["at_frame"] == 360
    assert [row["frames_used"] for row in result["segments"]] == [360, 360]


def test_join_keeps_distinct_images_and_fades_only_verified_quiet_padding(tmp_path):
    a = source(tmp_path, "A", [BLUE] * 8, 6, 0.001)
    b = source(tmp_path, "B", [GREEN] * 8, 6, 0.001)
    result = concat_segments([a, b], tmp_path / "output.mp4", crossfade_ms=50)

    assert result["frames"] == 12
    assert result["audio_duration"] == pytest.approx(0.5, abs=0.002)
    seam = result["seams"][0]
    assert seam["exact_rgb_match"] is False
    assert seam["mean_rgb_difference"] > 0
    assert seam["removed_incoming_frames"] == 0
    assert seam["audio_crossfade"]["status"] == "applied"
    assert seam["audio_crossfade"]["applied_ms"] == 50


def test_join_keeps_an_exact_static_hold_without_adding_an_audio_track(tmp_path):
    a = source(tmp_path, "A", [BLUE] * 6, 5)
    b = source(tmp_path, "B", [BLUE] * 6, 5)
    result = concat_segments([a, b], tmp_path / "output.mp4")

    assert result["frames"] == 10
    assert result["has_audio"] is False
    assert result["seams"][0]["exact_rgb_match"] is True
    assert result["seams"][0]["removed_incoming_frames"] == 0


def test_join_rejects_different_takes_before_reading_or_writing(tmp_path):
    output = tmp_path / "output.mp4"
    with pytest.raises(ValueError, match="same take"):
        concat_segments([{"take": 1}, {"take": 2}], output)
    assert not output.exists()


def test_join_trims_av_overlap_and_crossfades_loud_anchored_audio_across_three_segments(tmp_path):
    # 3 chained segments with 22-frame AV overlap on seg2 and seg3, loud 0.5 audio throughout!
    a = source(tmp_path, "A", [BLUE] * 38 + [RED] * 22 + [GREEN, GREEN], 60, volume=0.5)
    b = source(tmp_path, "B", [RED] * 22 + [GREEN] * 38 + [BLUE, BLUE], 60, volume=0.5)
    b["overlap_frames"] = 22
    c = source(tmp_path, "C", [GREEN] * 22 + [BLUE] * 38 + [RED, RED], 60, volume=0.5)
    c["overlap_frames"] = 22

    result = concat_segments([a, b, c], tmp_path / "chained.mp4")

    # Exact net delivered frames: 60 + (60 - 22) + (60 - 22) = 136 frames!
    assert result["frames"] == 136
    assert result["audio_duration"] == pytest.approx(136 / 24, abs=0.005)
    assert [row["source_in_frame"] for row in result["segments"]] == [0, 22, 22]
    assert [row["frames_used"] for row in result["segments"]] == [60, 38, 38]
    for seam in result["seams"]:
        assert seam["mode"] == "av_overlap"
        assert seam["overlap_frames"] == 22
        assert seam["removed_incoming_frames"] == 22
        assert seam["audio_crossfade"]["status"] == "applied"
        assert seam["audio_crossfade"]["mode"] == "anchored_overlap"
        assert seam["audio_crossfade"]["applied_ms"] == 25


def test_join_av_overlap_handles_silent_videos_and_explicit_zero_crossfade(tmp_path):
    a = source(tmp_path, "A", [BLUE] * 28 + [RED] * 22, 50)
    b = source(tmp_path, "B", [RED] * 22 + [GREEN] * 28, 50)
    b["overlap_frames"] = 22
    silent = concat_segments([a, b], tmp_path / "silent.mp4")
    assert silent["frames"] == 78
    assert silent["has_audio"] is False
    assert silent["seams"][0]["removed_incoming_frames"] == 22

    # Explicit crossfade_ms=0 disables overlap audio crossfade when caller asks for raw cut
    a_aud = source(tmp_path, "A2", [BLUE] * 28 + [RED] * 22, 50, volume=0.5)
    b_aud = source(tmp_path, "B2", [RED] * 22 + [GREEN] * 28, 50, volume=0.5)
    b_aud["overlap_frames"] = 22
    raw = concat_segments([a_aud, b_aud], tmp_path / "raw.mp4", crossfade_ms=0)
    assert raw["frames"] == 78
    assert raw["seams"][0]["audio_crossfade"]["status"] == "off"

