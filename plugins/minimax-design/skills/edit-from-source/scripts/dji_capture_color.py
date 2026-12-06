"""Read a conservative Pocket 4 recording profile from original camera metadata."""

import argparse
import hashlib
import json
from pathlib import Path
import re


_PROTOCOL = b"dvtm_osmo_pocket_4.proto"
_MODEL = b"DJI OsmoPocket4"
_FIRMWARE = "01.03.10.05"
_DEBUG_PROTOCOL = b"dbginfo_eagle4_hg2x4.proto"
_HANDLER_NAMES = ("CAM meta", "CAM dbgi")
_MAX_PACKETS = 8
_MAX_PACKET_BYTES = 512 * 1024
_RECORD_NAME = b"yuvpp1_gamma_v1"
_RECORD_HEADER = _RECORD_NAME.ljust(32, b"\0")
_RECORD_BYTES = 1024
_METHOD = "dji-pocket4-dbgi-gamma-v1"
# Observed on labeled recordings from this exact model and firmware. Unknown
# signatures remain unknown, even when HEVC color tags say BT.709.
_CAPTURE_CONFIGS = {b"": "normal", b"\x08\x02": "d-log"}
_SIGNATURES = {
    "a3cf4e7902ec46e8eba13df113ac32c88c0eb81948ed764525939a016201e4dd": "d-log",
    "645b24a8127d1b14a32ec1e3320028465aa661fb9a2eaaf18fc5ea8a5fd8f46f": "normal",
}


def _varint(blob, cursor):
    value = 0
    for shift in range(0, 70, 7):
        if cursor >= len(blob):
            break
        byte = blob[cursor]
        cursor += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, cursor
    raise ValueError("Invalid metadata varint")


def _unique_bytes(blob, field):
    cursor = 0
    result = None
    while cursor < len(blob):
        tag, cursor = _varint(blob, cursor)
        key, wire = divmod(tag, 8)
        if not 0 < key < 1 << 29:
            raise ValueError("Invalid metadata tag")
        if wire == 0:
            _, end = _varint(blob, cursor)
        elif wire == 1:
            end = cursor + 8
        elif wire == 2:
            length, cursor = _varint(blob, cursor)
            end = cursor + length
        elif wire == 5:
            end = cursor + 4
        else:
            raise ValueError("Unsupported metadata wire type")
        if end > len(blob):
            raise ValueError("Truncated capture metadata")
        if key == field:
            if result is not None or wire != 2:
                raise ValueError("Ambiguous capture metadata")
            result = blob[cursor:end]
        cursor = end
    if result is None:
        raise ValueError("Missing capture metadata field")
    return result


def _at(blob, *path):
    value = memoryview(blob)
    for field in path:
        value = _unique_bytes(value, field)
    return bytes(value)


_PACKET_READ_FAILED = object()


def _read_packets(source):
    import av

    options = {"probesize": "1048576", "analyzeduration": "100000"}
    try:
        with av.open(str(source), options=options) as container:
            if "mp4" not in container.format.name.split(","):
                return None
            streams = [
                stream for stream in container.streams.data
                if stream.metadata.get("handler_name") in _HANDLER_NAMES
            ]
            if sorted(stream.metadata["handler_name"] for stream in streams) != sorted(_HANDLER_NAMES):
                return None
            packets = {}
            for count, packet in enumerate(container.demux(*streams), start=1):
                if packet.size > _MAX_PACKET_BYTES:
                    return None
                if packet.size:
                    packets.setdefault(packet.stream.metadata["handler_name"], bytes(packet))
                    if len(packets) == len(_HANDLER_NAMES):
                        return tuple(packets[name] for name in _HANDLER_NAMES)
                if count >= _MAX_PACKETS:
                    break
    except (OSError, av.error.FFmpegError):
        return _PACKET_READ_FAILED
    return None


def _classify(source, packets):
    evidence = {"method": _METHOD, "signature": None, "capture_config": None, "reason": "missing_camera_tracks"}
    report = {"source": str(source), "profile": "unknown", "model": None, "firmware": None, "evidence": evidence}
    if packets is _PACKET_READ_FAILED:
        evidence["reason"] = "packet_read_failed"
        return report
    if packets is None:
        return report
    meta, debug = packets
    try:
        identity = _at(meta, 1, 1)
        if _at(identity, 1) != _PROTOCOL or _at(identity, 10) != _MODEL:
            evidence["reason"] = "unsupported_camera_model"
            return report
        report["model"] = "Osmo Pocket 4"
        version = _at(identity, 6).decode("ascii")
        if not re.fullmatch(r"\d{2}(?:\.\d{2}){3}", version):
            raise ValueError("Invalid firmware version")
        report["firmware"] = version
        if version != _FIRMWARE:
            evidence["reason"] = "unsupported_recording_firmware"
            return report
        if _at(debug, 1, 1, 2, 1) != _DEBUG_PROTOCOL:
            evidence["reason"] = "unsupported_debug_protocol"
            return report
        capture = _CAPTURE_CONFIGS.get(_at(meta, 2, 2, 3))
        evidence["capture_config"] = capture
        block = _at(debug, 2, 1, 15, 1)
        if block.count(_RECORD_NAME) != 1:
            raise ValueError("Missing or ambiguous gamma record name")
        start = block.index(_RECORD_NAME)
        payload = start + len(_RECORD_HEADER)
        if block[start:payload] != _RECORD_HEADER or len(block) - payload < _RECORD_BYTES:
            raise ValueError("Truncated or unrecognized gamma record")
        signature = hashlib.sha256(block[payload:payload + _RECORD_BYTES]).hexdigest()
    except ValueError:
        evidence["reason"] = "invalid_capture_metadata"
        return report
    profile = _SIGNATURES.get(signature)
    evidence["signature"] = signature
    if profile is None:
        evidence["reason"] = "unrecognized_gamma_record"
    elif capture is None:
        evidence["reason"] = "unsupported_capture_configuration"
    elif capture != profile:
        evidence["reason"] = "capture_signals_disagree"
    else:
        evidence["reason"] = "matched_record"
        report["profile"] = profile
    return report


def detect_capture_color(source):
    """Identify a recognized original recording profile without reading all video frames."""
    path = Path(source).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Provide an absolute path to a local recording file")
    path = path.resolve(strict=True)
    return _classify(path, _read_packets(path))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--source-cache", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.source_cache:
            from media_index import cached_capture, source_cache
            report = cached_capture(args.source, source_cache(args.source))
        else:
            report = detect_capture_color(args.source)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
