"""Fingerprints and compact presentation timestamps for the editing cache."""

from array import array
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import zlib

SAMPLE_BYTES = 64 * 1024


def change_time(stream, stat):
    if os.name != "nt":
        return stat.st_ctime_ns if os.name == "posix" else None
    # Python's Windows st_ctime can be the creation time. Query ChangeTime on
    # this exact open file, including when an editor restores LastWriteTime.
    import ctypes
    import msvcrt

    class BasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation", ctypes.c_longlong),
            ("access", ctypes.c_longlong),
            ("write", ctypes.c_longlong),
            ("change", ctypes.c_longlong),
            ("attributes", ctypes.c_uint32),
        ]

    info = BasicInfo()
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
    ok = ctypes.windll.kernel32.GetFileInformationByHandleEx(
        handle, 0, ctypes.byref(info), ctypes.sizeof(info)
    )
    return info.change if ok and info.change > 0 else None


def digest(path, cache=None, policy="strict"):
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        if (
            policy != "trusted-local"
            or not cache
            or stat.st_size < 8 * 1024**2
            or not stat.st_ino
        ):
            return hashlib.file_digest(stream, "sha256").hexdigest()
        changed = change_time(stream, stat)
        if not changed:
            return hashlib.file_digest(stream, "sha256").hexdigest()
        sample = hashlib.sha256()
        for offset in (0, stat.st_size // 2, stat.st_size - SAMPLE_BYTES):
            stream.seek(offset)
            sample.update(stream.read(SAMPLE_BYTES))
        signature = [
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            changed,
            sample.hexdigest(),
        ]
        cache.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
        record = cache / ("source-" + key + ".json")
        try:
            previous = json.loads(record.read_bytes())
            if previous["signature"] == signature and len(previous["sha256"]) == 64:
                return previous["sha256"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
        stream.seek(0)
        full = hashlib.file_digest(stream, "sha256").hexdigest()
        end = os.fstat(stream.fileno())
        if (end.st_size, end.st_mtime_ns, change_time(stream, end)) != (
            stat.st_size,
            stat.st_mtime_ns,
            changed,
        ):
            raise ValueError("Source changed while its content was being hashed")
        atomic_write(
            record, json.dumps({"signature": signature, "sha256": full}).encode()
        )
        return full


def atomic_write(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        tmp = Path(work) / "entry"
        tmp.write_bytes(data)
        tmp.replace(path)


def packet_index(source):
    """Fast ordinal proof for conforming progressive AVC samples on a simple MP4 timeline."""
    try:
        import av
    except ImportError:
        return None
    with av.open(str(source)) as container:
        if "mov" not in container.format.name.split(",") or not container.streams.video:
            return None
        stream = container.streams.video[0]
        codec = stream.codec_context
        if (
            codec.name != "h264"
            or codec.codec_tag != "avc1"
            or codec.has_b_frames
            or getattr(codec, "field_order", None) != 1
            or stream.start_time != 0
            or not stream.frames
            or not stream.time_base
        ):
            return None
        # An AVC MP4 sample is one access unit. Require progressive pictures, a single
        # description and an unshifted contiguous DTS=PTS timeline all the way to EOF.
        # Reject edit-list preroll/discards and midstream parameter changes.
        count = 0
        step = None
        for packet in container.demux(stream):
            if not packet.size:
                continue
            if step is None:
                if (
                    not packet.is_keyframe
                    or not packet.duration
                    or packet.duration <= 0
                ):
                    return None
                step = packet.duration
            if (
                packet.dts != count * step
                or packet.pts != packet.dts
                or packet.duration != step
                or packet.is_discard
                or packet.is_corrupt
                or not hasattr(packet, "has_sidedata")
                or packet.has_sidedata("new_extradata")
            ):
                return None
            count += 1
        if not step or count != stream.frames or stream.duration != count * step:
            return None
        return stream.time_base, range(0, count * step, step)


def write_index(path, route, scale, pts):
    differences = array("q")
    previous = 0
    for value in pts:
        differences.append(value - previous)
        previous = value
    if sys.byteorder == "big":
        differences.byteswap()
    header = f"{route} {scale}\n".encode("ascii")
    atomic_write(path, zlib.compress(header + differences.tobytes(), level=1))


def read_index(path):
    header, data = zlib.decompress(path.read_bytes()).split(b"\n", 1)
    route, scale = header.decode("ascii").split()
    if route not in {"packet-index", "decoded-index"}:
        raise ValueError("Invalid timestamp index")
    pts = array("q")
    pts.frombytes(data)
    if sys.byteorder == "big":
        pts.byteswap()
    for i in range(1, len(pts)):
        if pts[i] <= 0:
            raise ValueError("Timestamp index is not strictly increasing")
        pts[i] += pts[i - 1]
    return route, Fraction(scale), pts
