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
PROJECT_INDEX = ".mm-index"
GRADED_FRAME_PATTERN = r"g-[a-f0-9]{24}\.pngc"
FINGERPRINTS = ("strict", "trusted-local")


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


def _local_volume(path):
    """Admit only filesystems with reliable local file identity and ChangeTime."""
    if os.name == "nt":
        import ctypes

        drive = path.drive
        if len(drive) != 2 or drive[1] != ":":
            return None
        kernel = ctypes.windll.kernel32
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        volume = ctypes.create_unicode_buffer(32768)
        if not kernel.GetVolumePathNameW(ctypes.c_wchar_p(str(probe)), volume, len(volume)):
            return None
        root = volume.value
        if kernel.GetDriveTypeW(ctypes.c_wchar_p(root)) != 3:  # DRIVE_FIXED
            return None
        filesystem = ctypes.create_unicode_buffer(32)
        ok = kernel.GetVolumeInformationW(
            ctypes.c_wchar_p(root), None, 0, None, None, None, filesystem, len(filesystem)
        )
        return root if ok and filesystem.value in {"NTFS", "ReFS"} else None
    if sys.platform == "linux":
        # Resolve the most specific mount, including remote mounts beneath a local directory.
        matches = []
        try:
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
                for line in mounts:
                    entry, filesystem = line.rstrip().split(" - ", 1)
                    fields = entry.split()
                    mount = Path(fields[4].replace(r"\040", " ").replace(r"\011", "\t")
                                 .replace(r"\012", "\n").replace(r"\134", "\\"))
                    if path.is_relative_to(mount):
                        matches.append((len(mount.parts), fields[0], filesystem.split()[0]))
        except (OSError, ValueError, IndexError):
            return None
        if matches:
            _, mount, kind = max(matches)
            if kind in {"ext4", "ext3", "xfs", "btrfs", "zfs", "f2fs", "tmpfs", "overlay"}:
                return mount
    if sys.platform == "darwin":
        import ctypes

        class _StatFS64(ctypes.Structure):
            _fields_ = [
                ("f_bsize", ctypes.c_uint32),
                ("f_iosize", ctypes.c_int32),
                ("f_blocks", ctypes.c_uint64),
                ("f_bfree", ctypes.c_uint64),
                ("f_bavail", ctypes.c_uint64),
                ("f_files", ctypes.c_uint64),
                ("f_ffree", ctypes.c_uint64),
                ("f_fsid", ctypes.c_int32 * 2),
                ("f_owner", ctypes.c_uint32),
                ("f_type", ctypes.c_uint32),
                ("f_flags", ctypes.c_uint32),
                ("f_fssubtype", ctypes.c_uint32),
                ("f_fstypename", ctypes.c_char * 16),
                ("f_mntonname", ctypes.c_char * 1024),
                ("f_mntfromname", ctypes.c_char * 1024),
                ("f_flags_ext", ctypes.c_uint32),
                ("f_reserved", ctypes.c_uint32 * 7),
            ]

        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            libc = ctypes.CDLL("libSystem.B.dylib")
            fn = getattr(libc, "statfs64", None) or getattr(libc, "statfs", None)
            if fn is not None:
                buf = _StatFS64()
                if fn(os.fsencode(str(probe)), ctypes.byref(buf)) == 0:
                    mnt_local = 0x00001000
                    fstype = buf.f_fstypename.split(b"\x00", 1)[0].decode("ascii", "ignore").lower()
                    if (buf.f_flags & mnt_local) and fstype in {"apfs", "hfs"}:
                        mount = os.fsdecode(buf.f_mntonname.split(b"\x00", 1)[0])
                        return mount or None
        except OSError:
            return None
    return None


def source_cache(source):
    """One local source store shared by import, rough cuts, and segment rendering."""
    default = Path.home() / ".minimax-design" / "source-cache"
    folder = Path(os.environ.get("MINIMAX_SOURCE_CACHE") or default).expanduser()
    try:
        source = Path(source).resolve(strict=True)
        info = source.stat()
        if getattr(info, "st_file_attributes", 0) & (0x1000 | 0x40000 | 0x400000):
            return None  # Offline or recall-on-access cloud files.
        for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            synced = os.environ.get(key)
            if synced and source.is_relative_to(Path(synced).resolve()):
                return None
        volume = _local_volume(source)
        root = folder.resolve()
        if volume is not None and volume == _local_volume(root):
            return root
    except OSError:
        pass
    return None


def _identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _file_stamp(stream, stat):
    return (*_identity(stat), change_time(stream, stat))


def source_stamp(path):
    with Path(path).open("rb") as stream:
        return _file_stamp(stream, os.fstat(stream.fileno()))


def _signature(stream, stamp):
    sample = hashlib.sha256()
    size = stamp[2]
    for offset in (0, size // 2, max(0, size - SAMPLE_BYTES)):
        stream.seek(offset)
        sample.update(stream.read(SAMPLE_BYTES))
    return [*stamp, sample.hexdigest()]


def _key(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def _read_record(path):
    try:
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


_WRITE_COUNTER = 0
_PRUNE_INTERVAL = 32
_SOURCE_CACHE_MAX_BYTES = 128 * 1024 * 1024
_SOURCE_CACHE_MAX_FILES = 1024


def _maybe_prune_cache(folder):
    global _WRITE_COUNTER
    _WRITE_COUNTER += 1
    if _WRITE_COUNTER % _PRUNE_INTERVAL != 0:
        return
    try:
        entries = []
        total = 0
        with os.scandir(folder) as scan:
            for item in scan:
                try:
                    if not item.is_file(follow_symlinks=False):
                        continue
                    st = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append((st.st_mtime_ns, st.st_size, item.path))
                total += st.st_size
        if len(entries) <= _SOURCE_CACHE_MAX_FILES and total <= _SOURCE_CACHE_MAX_BYTES:
            return
        entries.sort()
        count = len(entries)
        for _, size, file_path in entries:
            if count <= _SOURCE_CACHE_MAX_FILES and total <= _SOURCE_CACHE_MAX_BYTES:
                break
            try:
                os.unlink(file_path)
                total -= size
                count -= 1
            except OSError:
                continue
    except OSError:
        pass


def _write_record(path, record):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(record).encode())
        _maybe_prune_cache(path.parent)
    except OSError:
        # The cache is optional. A full digest or the computed color result stays valid.
        pass


def _is_digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def digest(path, cache=None, policy="strict"):
    if policy not in FINGERPRINTS:
        raise ValueError("fingerprint must be strict or trusted-local")
    path = Path(path).resolve(strict=True)
    trusted = policy == "trusted-local"
    common = source_cache(path) if cache is not None or trusted else None
    with path.open("rb") as stream:
        stamp = _file_stamp(stream, os.fstat(stream.fileno()))
        if common is None or stamp[2] < 8 * 1024**2 or not stamp[1] or not stamp[-1]:
            full = hashlib.file_digest(stream, "sha256").hexdigest()
            if source_stamp(path) != stamp:
                raise ValueError("Source changed while its content was being hashed")
            return full
        key = _key(path)
        record = common / ("d-" + key[:24] + ".json")
        signature = _signature(stream, stamp)
        if trusted:
            # Keep reading the original project memo names so existing edits stay warm.
            candidates = [record]
            if cache:
                candidates.append(Path(cache) / ("source-" + key + ".json"))
            for candidate in candidates:
                old = _read_record(candidate)
                if old.get("signature") == signature and _is_digest(old.get("sha256")):
                    if source_stamp(path) != stamp:
                        raise ValueError("Source changed while its fingerprint was checked")
                    if candidate != record:
                        _write_record(record, {"signature": signature, "sha256": old["sha256"]})
                    return old["sha256"]
        stream.seek(0)
        full = hashlib.file_digest(stream, "sha256").hexdigest()
        if source_stamp(path) != stamp:
            raise ValueError("Source changed while its content was being hashed")
        _write_record(record, {"signature": signature, "sha256": full})
        return full


def prime_digest(path, sha256, *, expected_stat):
    """Store a complete digest already proven by the importer for this published file."""
    path = Path(path).resolve(strict=True)
    cache = source_cache(path)
    if cache is None or not _is_digest(sha256):
        return
    with path.open("rb") as stream:
        stamp = _file_stamp(stream, os.fstat(stream.fileno()))
        if stamp[:4] != _identity(expected_stat) or not stamp[1] or not stamp[-1]:
            return
        signature = _signature(stream, stamp)
        if source_stamp(path) == stamp:
            _write_record(cache / ("d-" + _key(path)[:24] + ".json"),
                          {"signature": signature, "sha256": sha256})


def cached_capture(source, cache=None, source_digest=None):
    from dji_capture_color import detect_capture_color

    source = Path(source).expanduser()
    if not source.is_absolute() or not source.is_file():
        raise ValueError("Provide an absolute path to a local recording file")
    source = source.resolve(strict=True)
    def probe():
        try:
            return detect_capture_color(source)
        except ImportError:
            return {"source": str(source), "profile": "unknown", "model": None, "firmware": None,
                    "evidence": {"reason": "pyav_unavailable"}}

    if cache is None:
        return probe()
    with source.open("rb") as stream:
        stamp = _file_stamp(stream, os.fstat(stream.fileno()))
        if not stamp[1] or not stamp[-1]:
            return probe()
        signature = _signature(stream, stamp)
    # Bump when packet interpretation changes. The proof is valid across the
    # host interpreters and does not require loading PyAV again on a warm read.
    version = 1
    record = Path(cache) / ("c-" + _key(source)[:24] + ".json")
    saved = _read_record(record)
    capture = saved.get("capture")
    reusable = (
        saved.get("signature") == signature and saved.get("version") == version
        and isinstance(capture, dict) and capture.get("source") == str(source)
        and capture.get("profile") in {"unknown", "normal", "d-log", "hlg", "d-log-m"}
        and {"model", "firmware", "evidence"} <= capture.keys()
        and isinstance(capture["evidence"], dict)
        and (source_digest is None or saved.get("sha256") == source_digest)
    )
    if not reusable:
        capture = probe()
    if source_stamp(source) != stamp:
        raise ValueError("Source changed while its capture color was checked")
    if capture["evidence"]["reason"] in {"pyav_unavailable", "packet_read_failed"}:
        return capture
    if not reusable or (source_digest and not saved.get("sha256")):
        _write_record(record, {"signature": signature, "version": version, "capture": capture,
                               "sha256": source_digest})
    return capture


def cached_metadata(source, probe_fn, cache=None):
    """Reuse verified container/stream metadata across sessions when the local file is unchanged."""
    source = Path(source).resolve(strict=True)
    if cache is None:
        return probe_fn(source)
    with source.open("rb") as stream:
        stamp = _file_stamp(stream, os.fstat(stream.fileno()))
        if not stamp[1] or not stamp[-1]:
            return probe_fn(source)
        signature = _signature(stream, stamp)
    version = 2
    record = Path(cache) / ("m-" + _key(source)[:24] + ".json")
    saved = _read_record(record)
    info = saved.get("metadata")
    reusable = (
        saved.get("signature") == signature
        and saved.get("version") == version
        and isinstance(info, dict)
        and isinstance(info.get("streams"), list)
        and isinstance(info.get("format"), dict)
    )
    if not reusable:
        info = probe_fn(source)
    if source_stamp(source) != stamp:
        raise ValueError("Source changed while its metadata was read")
    if not reusable:
        _write_record(record, {"signature": signature, "version": version, "metadata": info})
    return info


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".i-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def packet_index(source):
    """Fast ordinal proof for conforming progressive AVC or HEVC samples on a simple MP4 timeline."""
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
            (codec.name, codec.codec_tag) not in {("h264", "avc1"), ("hevc", "hvc1")}
            or getattr(codec, "field_order", None) != 1
            or stream.start_time != 0
            or not stream.frames
            or not stream.time_base
        ):
            return None
        # An avc1 or hvc1 MP4 sample is one access unit. Require progressive pictures, a single
        # description, no edit-list preroll/discards, constant packet duration, and an exact
        # bijection of presentation timestamps onto 0, step, ..., (count - 1) * step.
        has_b = bool(codec.has_b_frames)
        count = 0
        step = None
        seen_pts = set() if has_b else None
        max_pts = -1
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
                packet.duration != step
                or packet.is_discard
                or packet.is_corrupt
                or not hasattr(packet, "has_sidedata")
                or packet.has_sidedata("new_extradata")
            ):
                return None
            if has_b:
                pts = packet.pts
                if pts is None or pts < 0 or pts % step != 0 or pts in seen_pts:
                    return None
                seen_pts.add(pts)
                if pts > max_pts:
                    max_pts = pts
            else:
                if packet.dts != count * step or packet.pts != packet.dts:
                    return None
            count += 1
        if not step or count != stream.frames or stream.duration != count * step:
            return None
        if has_b and max_pts != (count - 1) * step:
            return None
        return stream.time_base, range(0, count * step, step)


def terminal_time(source, unit, pts):
    """Return the end of the final presentation interval when the stream declares it."""
    import av

    with av.open(str(source)) as container:
        stream = container.streams.video[0]
        if stream.duration is not None and stream.time_base is not None:
            origin = stream.start_time * stream.time_base if stream.start_time is not None else pts[0] * unit
            end = origin + stream.duration * stream.time_base
            if end > pts[-1] * unit:
                return end
    return None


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
    scale = Fraction(scale)
    if scale <= 0 or not pts:
        raise ValueError("Invalid timestamp index time base or frame count")
    if sys.byteorder == "big":
        pts.byteswap()
    for i in range(1, len(pts)):
        if pts[i] <= 0:
            raise ValueError("Timestamp index is not strictly increasing")
        pts[i] += pts[i - 1]
    return route, Fraction(scale), pts
