"""Verify frame and sound boundaries against decoded local media."""

from array import array
from pathlib import Path
import shutil
import sys

import pytest

SCRIPTS = Path(__file__).parent / "skills" / "edit-from-source" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from fast_media import call, ffmpeg  # noqa: E402
from h3_edit_trim import probe_video, trim_segment  # noqa: E402
from media_index import digest  # noqa: E402


@pytest.fixture
def transcoder():
    try:
        binary = ffmpeg()
    except ValueError:
        pytest.skip("FFmpeg unavailable")
    if not shutil.which("ffprobe"):
        pytest.importorskip("av")
    return binary


def render(transcoder, target, *args):
    call([
        transcoder, "-loglevel", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=duration=2:size=160x96:rate=24",
        *args, "-c:v", "libx264", str(target),
    ])


def test_trim_rebuilds_from_original_and_preserves_delayed_audio(tmp_path, transcoder):
    source = tmp_path / "source.mp4"
    render(transcoder, source, "-itsoffset", "0.35", "-f", "lavfi", "-i",
           "sine=frequency=1000:sample_rate=32000:duration=1.2", "-c:a", "aac")
    original = digest(source)
    target = tmp_path / "trimmed.mp4"
    segment = {"source": str(source), "frames": 48, "edit_frames": 24}

    result = trim_segment(segment, target)
    assert result["frames"] == 24 and result["trimmed_frames"] == 24
    assert result["sha256"] == digest(target)
    assert result["audio_duration"] == 1.0
    assert 0.30 < result["audio_silence_prefix_seconds"] < 0.35
    signal = array("h")
    signal.frombytes(call([transcoder, "-loglevel", "error", "-i", str(target), "-vn", "-f", "s16le", "pipe:1"]))
    if sys.byteorder == "big":
        signal.byteswap()
    assert max(map(abs, signal[6400:9600])) < 20
    assert max(map(abs, signal[12800:16000])) > 1000

    with pytest.raises(ValueError, match="new MP4"):
        trim_segment(segment, target)
    with pytest.raises(ValueError, match="new MP4"):
        trim_segment(segment, source)

    second = trim_segment({**segment, "edit_frames": 27}, tmp_path / "retrimmed.mp4")
    assert second["frames"] == 27
    assert digest(source) == original


def test_trim_handles_video_only_and_rejects_unexpected_frame_count(tmp_path, transcoder):
    source = tmp_path / "silent.mp4"
    target = tmp_path / "cut.mp4"
    render(transcoder, source)
    with pytest.raises(ValueError, match="expected 47"):
        trim_segment({"source": str(source), "frames": 47, "edit_frames": 24}, target)
    assert not target.exists()
    result = trim_segment({"source": str(source), "frames": 48, "edit_frames": 24}, target)
    assert (result["frames"], result["has_audio"], result["audio_start"]) == (24, False, None)


def test_probe_rejects_a_gap_in_the_24_fps_clock(tmp_path, transcoder):
    source = tmp_path / "gap.mp4"
    render(transcoder, source, "-vf", "select='not(eq(n,12))'", "-fps_mode", "vfr")
    with pytest.raises(ValueError, match="continuous 24 fps"):
        probe_video(source)


def test_probe_accepts_a_movie_with_an_exact_24_tick_timescale(tmp_path, transcoder):
    source = tmp_path / "24-clock.mp4"
    render(transcoder, source, "-video_track_timescale", "24")
    assert probe_video(source)["frames"] == 48
