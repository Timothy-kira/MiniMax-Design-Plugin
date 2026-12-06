from hashlib import sha256
from pathlib import Path
import sys

import pytest


sys.path.insert(0, str(Path(__file__).parent / "skills/edit-from-source/scripts"))
import dji_capture_color  # noqa: E402


def _varint(value):
    output = bytearray()
    while value >= 128:
        output.append((value & 127) | 128)
        value >>= 7
    output.append(value)
    return bytes(output)


def _message(*fields):
    return b"".join(
        _varint(field * 8 + 2) + _varint(len(payload)) + payload
        for field, payload in fields
    )


def _packets(gamma, *, firmware=b"01.03.10.05", model=b"DJI OsmoPocket4",
             debug_protocol=b"dbginfo_eagle4_hg2x4.proto", capture_config=b"\x08\x02"):
    device = _message((1, b"dvtm_osmo_pocket_4.proto"), (6, firmware), (10, model))
    info = _message((1, _message((2, _message((1, debug_protocol))))))
    records = _message((1, _message((15, _message((1, gamma))))))
    capture = _message((2, _message((3, capture_config))))
    return _message((1, _message((1, device))), (2, capture)), _message((1, info), (2, records))


def _gamma(payload):
    return b"neighboring record" + b"yuvpp1_gamma_v1".ljust(32, b"\0") + payload


@pytest.mark.parametrize(("tone", "profile"), [(b"D", "d-log"), (b"N", "normal")])
def test_read_declared_profile_from_exact_padded_gamma_record(monkeypatch, tmp_path, tone, profile):
    # These wire-format fixtures use synthetic gamma bytes rather than camera footage.
    left = b"D" * 1024
    right = b"N" * 1024
    monkeypatch.setattr(dji_capture_color, "_SIGNATURES", {
        sha256(left).hexdigest(): "d-log",
        sha256(right).hexdigest(): "normal",
    })
    source = tmp_path / "anything.MP4"
    source.touch()
    capture = b"\x08\x02" if profile == "d-log" else b""
    monkeypatch.setattr(dji_capture_color, "_read_packets",
                        lambda selected: _packets(_gamma(tone * 1024), capture_config=capture))
    report = dji_capture_color.detect_capture_color(str(source))
    assert report["source"] == str(source)
    assert report["profile"] == profile
    assert report["firmware"] == "01.03.10.05"
    assert report["model"] == "Osmo Pocket 4"
    assert report["evidence"]["signature"] == sha256(tone * 1024).hexdigest()
    assert report["evidence"]["capture_config"] == profile


@pytest.mark.parametrize("condition", [
    "camera", "firmware", "protocol", "truncated", "ambiguous", "malformed", "unrecognized",
])
def test_unverified_capture_metadata_returns_unknown(monkeypatch, tmp_path, condition):
    payload = b"D" * 1024
    verified_hash = sha256(payload).hexdigest()
    monkeypatch.setattr(dji_capture_color, "_SIGNATURES", {verified_hash: "d-log"})
    gamma = _gamma(payload)
    kwargs = {}
    if condition == "camera":
        kwargs["model"] = b"DJI OsmoPocket4P"
    elif condition == "firmware":
        kwargs["firmware"] = b"01.04.12.08"
    elif condition == "protocol":
        kwargs["debug_protocol"] = b"unknown.proto"
    elif condition == "truncated":
        gamma = gamma[:-1]
    elif condition == "ambiguous":
        gamma += gamma
    elif condition == "unrecognized":
        gamma = _gamma(b"N" * 1024)
    meta, debug = _packets(gamma, **kwargs)
    if condition == "malformed":
        meta += b"\x82"
    report = dji_capture_color._classify(tmp_path / "source.MP4", (meta, debug))
    assert report["profile"] == "unknown"
    assert report["evidence"]["signature"] != verified_hash



@pytest.mark.parametrize(("tag", "reason"), [
    (b"", "capture_signals_disagree"),
    (b"\x08\x03", "unsupported_capture_configuration"),
])
def test_known_gamma_with_conflicting_camera_configuration_stays_unknown(monkeypatch, tmp_path, tag, reason):
    payload = b"D" * 1024
    signature = sha256(payload).hexdigest()
    monkeypatch.setattr(dji_capture_color, "_SIGNATURES", {signature: "d-log"})
    report = dji_capture_color._classify(tmp_path / "source.MP4", _packets(_gamma(payload), capture_config=tag))
    assert report["profile"] == "unknown"
    assert report["evidence"]["signature"] == signature
    assert report["evidence"]["reason"] == reason
