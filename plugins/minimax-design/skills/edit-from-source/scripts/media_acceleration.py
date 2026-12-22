"""Choose local encoder and decoder routes by timing a bounded sample."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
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

from capture_color_lut import REC709_FRAME_FILTER, REC709_TAGS, SEGMENT_LUT_FILTER, stage_lut

SCHEMA = 3
SAMPLE_TIMEOUT = 15
PROFILE_TIMEOUT = 48
PROXY_SCALE = "scale=w='max(2,trunc(min(iw,960)/2)*2)':h=-2"
PROXY_OPTIONS = {
    "libx264": ["-preset", "veryfast", "-crf", "27"],
    "h264_nvenc": ["-preset", "p4", "-rc", "vbr", "-cq", "26", "-b:v", "0"],
    "h264_qsv": ["-global_quality", "26"],
    "h264_amf": ["-quality", "balanced", "-rc", "vbr_peak", "-b:v", "1400k"],
    "h264_videotoolbox": ["-q:v", "52", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "VBR", "-b:v", "1400k"],
}
SUBTITLE_WORKLOADS = {"subtitle", "subtitle+overlay", "subtitle-export", "subtitle-export+overlay"}
OVERLAY_WORKLOADS = {"overlay", "subtitle+overlay", "subtitle-export+overlay"}
SUBTITLE_EXPORT_OPTIONS = {
    "libx264": ["-preset", "fast", "-crf", "14"],
    "h264_nvenc": ["-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "15", "-b:v", "0"],
    "h264_qsv": ["-global_quality", "15"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "14", "-qp_p", "15"],
    "h264_videotoolbox": ["-q:v", "85", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "14"],
}


def subtitle_filter(filename):
    # Exact 2x nearest-neighbor expansion and area reduction preserve unpainted
    # pixels at the original size. libass paints every layer on the 2x grid.
    return (
        f"scale=2*iw:2*ih:flags=neighbor,ass=filename={filename},"
        "scale=iw/2:ih/2:flags=area"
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
            # IOKit's PCI registry includes eGPUs and discrete adapters.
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
    """Snap VBV rate caps to clean tiers for stable caching and predictable sizing."""
    tiers = (1200, 1600, 2000, 2400, 3000, 4000, 5500, 7500, 10000, 14000, 19000, 26000, 35000)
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


def adapt_codec_options(name, base_options, workload, *, source_bitrate_bps=None, width=None, height=None):
    """Preserve studio visual fidelity without runaway file-size bloat on compressed web/AI sources.

    Camera originals (>= 16 Mbps), tiny test frames (< 100k px), or unknown-bitrate sources
    keep the base studio options. Already-compressed videos (< 16 Mbps) stay at high visual
    quality (CRF 14-15 / CQP 14-16 / VideoToolbox q=82-85) with generous VBV headroom so fine
    skin/hair detail and subtitles never degrade or macroblock (avoiding broken AMF qvbr).
    """
    if workload == "proxy" or source_bitrate_bps is None or source_bitrate_bps >= 16_000_000:
        return list(base_options)
    pixels = (int(width) * int(height)) if (width and height) else None
    if pixels is not None and pixels < 100_000:
        return list(base_options)
    is_sub = workload in SUBTITLE_WORKLOADS
    headroom = 1.95 if is_sub else 1.55
    if pixels is not None and pixels >= 1_800_000:
        floor_kbps = 3500 if is_sub else 2500
    elif pixels is not None and pixels >= 800_000:
        floor_kbps = 2200 if is_sub else 1600
    else:
        floor_kbps = 1600 if is_sub else 1200
    raw_kbps = max(floor_kbps, round(source_bitrate_bps * headroom / 1000.0))
    max_k = _quantize_kbps(min(35000, raw_kbps))
    buf_k = round(max_k * 1.5) if is_sub else max_k
    if name == "libx264":
        return ["-preset", "fast", "-crf", "14" if is_sub else "16", "-maxrate", f"{max_k}k", "-bufsize", f"{buf_k}k"]
    if name == "h264_amf":
        # Avoid AMF -rc qvbr which collapses to low-bitrate macroblocks; CQP preserves crisp quality.
        return ["-quality", "quality", "-rc", "cqp",
                "-qp_i", "14" if is_sub else "15", "-qp_p", "15" if is_sub else "16"]
    if name == "h264_nvenc":
        return ["-preset", "p5", "-tune", "hq", "-rc", "vbr",
                "-cq", "15" if is_sub else "16", "-b:v", "0", "-maxrate", f"{max_k}k", "-bufsize", f"{buf_k}k"]
    if name == "h264_qsv":
        return ["-global_quality", "15" if is_sub else "16", "-maxrate", f"{max_k}k", "-bufsize", f"{buf_k}k"]
    if name == "h264_videotoolbox":
        return ["-q:v", "85" if is_sub else "82", "-maxrate", f"{max_k}k", "-bufsize", f"{buf_k}k", "-allow_sw", "0"]
    if name == "h264_vaapi":
        return ["-rc_mode", "CQP", "-qp", "15" if is_sub else "16"]
    return list(base_options)


def _calibration_route_key(route):
    """Mask dynamic VBV caps so one hardware calibration serves all compressed bitrate tiers."""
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


def build_routes(requested, workload, codec_options, threads, *, source_bitrate_bps=None, width=None, height=None):
    def make(name, decoder=(), devices=(), video_filter=""):
        options = codec_options[name]
        if workload == "proxy":
            options = PROXY_OPTIONS[name]
        elif workload in SUBTITLE_WORKLOADS:
            options = SUBTITLE_EXPORT_OPTIONS.get(name, options)
        options = adapt_codec_options(
            name, options, workload, source_bitrate_bps=source_bitrate_bps, width=width, height=height
        )
        pixel_format = (
            "vaapi"
            if name == "h264_vaapi"
            else ("nv12" if name == "h264_qsv" else "yuv420p")
        )
        out = ["-c:v", name, *options]
        if name == "libx264" and workload != "proxy":
            out += ["-threads", str(threads)]
        if workload == "proxy":
            out += ["-maxrate", "1800k", "-bufsize", "3600k"]
        return EncoderRoute(
            name, (*devices, *decoder), (*out, "-pix_fmt", pixel_format), video_filter
        )

    cpu = make("libx264")
    if requested == "libx264":
        return [cpu]
    if requested != "auto":
        # Keep explicit requests on their legacy decode path.
        return [make(requested), cpu]
    routes = [cpu]
    if sys.platform == "darwin":
        routes += [
            make("h264_videotoolbox"),
            make("h264_videotoolbox", ("-hwaccel", "videotoolbox")),
        ]
    else:
        routes += [
            make("h264_nvenc"),
            make("h264_nvenc", ("-hwaccel", "cuda")),
            make("h264_qsv"),
            make("h264_qsv", ("-hwaccel", "qsv")),
            make("h264_amf"),
        ]
        if sys.platform == "win32":
            routes += [
                make("h264_qsv", ("-hwaccel", "d3d11va")),
                make("h264_amf", ("-hwaccel", "d3d11va")),
            ]
        elif sys.platform.startswith("linux"):
            for node in sorted(Path("/dev/dri").glob("renderD*")):
                devices = ("-vaapi_device", str(node))
                routes.append(
                    make(
                        "h264_vaapi",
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
        # Closing fd releases the lock even if calibration fails.
        yield True


def _read_profile(path, ids):
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
        if profile["schema"] == SCHEMA and isinstance(profile["results"], list):
            success = [row for row in profile["results"] if "seconds" in row]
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
    # A killed process must not leave a valid-looking partial profile.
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


def _measure(
    ffmpeg, source, routes, video_index, workload, start, duration, length, root,
    *, lut=None, faststart=True,
):
    available = _advertised(ffmpeg)
    wanted, max_seconds = {"short": (16, 1.0), "medium": (72, 3.0), "long": (240, 10.0)}[
        length
    ]
    time_limit = (
        min(duration, max_seconds) if duration and duration > 0 else max_seconds
    )
    if length == "long" and duration:
        # Very short samples overemphasize encoder startup; avoid title frames
        # when timing a longer timeline and keep the sample within the cut.
        start += max(0.0, min(duration * 0.25, duration - time_limit))
    audio = (
        ["-map", "0:a?", "-c:a", "aac", "-b:a", "96k"]
        if workload == "proxy"
        else ["-an"]
    )
    report = []
    with tempfile.TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        filters = ["setpts=PTS-STARTPTS"]
        if workload == "proxy":
            filters.append(PROXY_SCALE)
        if lut is not None:
            stage_lut(lut["path"], stage, expected=lut["sha256"])
            filters.append(SEGMENT_LUT_FILTER)
        if workload in SUBTITLE_WORKLOADS:
            (stage / "sample.ass").write_text(SAMPLE_ASS, encoding="utf-8")
            filters.append(subtitle_filter("sample.ass"))
        if workload in OVERLAY_WORKLOADS:
            # Use the actual overlay filter with a small synthetic still.
            inputs = [
                "-f",
                "lavfi",
                "-i",
                "color=white@0.7:s=256x48:r=24:d=0.05,format=rgba",
            ]
        else:
            inputs = []
        deadline = perf_counter() + PROFILE_TIMEOUT
        for route in routes:
            if route.name not in available:
                report.append({"id": route.id, "status": "not-advertised"})
                continue
            remaining = deadline - perf_counter()
            if remaining <= 0:
                report.append({"id": route.id, "status": "budget"})
                continue
            dst = stage / "sample.mp4"
            dst.unlink(missing_ok=True)
            graph = f"[0:{video_index}]" + ",".join(filters)
            graph += "[sample];[sample][1:v]overlay=x=0:y=0" if inputs else ""
            if lut is not None:
                graph += "," + REC709_FRAME_FILTER
            graph += route.video_filter + "[encoded]"
            begin = perf_counter()
            try:
                process = subprocess.run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-nostdin",
                        "-y",
                        "-abort_on",
                        "empty_output",
                        *route.input_args,
                        "-ss",
                        str(start),
                        "-i",
                        str(source),
                        *inputs,
                        "-filter_complex_threads",
                        "4",
                        "-filter_complex",
                        graph,
                        "-map",
                        "[encoded]",
                        *audio,
                        "-fps_mode",
                        "passthrough",
                        "-frames:v",
                        str(wanted),
                        "-t",
                        str(time_limit),
                        *route.output_args,
                        *(REC709_TAGS if lut is not None else ()),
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
                stderr = process.stderr.decode("utf-8", "replace").replace(
                    str(source), "<source>"
                )
                report.append(
                    {
                        "id": route.id,
                        "status": "failed",
                        "detail": stderr.strip()[-500:],
                    }
                )
                continue
            report.append({"id": route.id, "seconds": round(perf_counter() - begin, 5)})
    return report


def _selected(routes, profile):
    ranks = sorted(
        (row for row in profile["results"] if "seconds" in row),
        key=lambda row: row["seconds"],
    )
    by_id = {route.id: route for route in routes}
    ordered = [by_id[row["id"]] for row in ranks]
    if routes[0] not in ordered:
        ordered.append(routes[0])
    return ordered


def calibrated_routes(
    ffmpeg, source, routes, stream, workload, threads, start, duration, *, lut=None, faststart=True
):
    """Calibrate at first relevant use, then reuse the compatible timed routes."""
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
        excluded = []
        if sys.platform == "win32":
            vendors = set(hardware.get("graphics", {}).get("present_pci_vendors", []))
            custom_qsv = {"MFX_HOME", "ONEVPL_SEARCH_PATH"} & hardware.get(
                "accelerator_env", {}
            ).keys()
            if vendors and vendors <= {"1002", "10DE"} and not custom_qsv:
                excluded = [
                    {"id": route.id, "reason": "no present Intel display adapter"}
                    for route in routes
                    if route.name == "h264_qsv"
                ]
                routes = [route for route in routes if route.name != "h264_qsv"]
        key = [
            SCHEMA,
            str(target),
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ino,
            hardware,
            workload,
            stream.get("codec_name"),
            stream.get("pix_fmt"),
            size,
            length,
            [_calibration_route_key(route) for route in routes],
        ]
        if workload in SUBTITLE_WORKLOADS:
            key.append(subtitle_filter("sample.ass"))
        if lut is not None:
            key.append([
                "rec709-lut", lut["sha256"], SEGMENT_LUT_FILTER, REC709_FRAME_FILTER, REC709_TAGS,
            ])
        if not faststart:
            key.append("mdat-first")
        profile_id = hashlib.sha256(
            json.dumps(key, sort_keys=True).encode()
        ).hexdigest()
        root = _cache_root()
        root.mkdir(parents=True, exist_ok=True)
        path = root / (profile_id + ".json")
        ids = {route.id for route in routes}
        profile = _read_profile(path, ids)
        if profile:
            return _selected(routes, profile), {
                **profile,
                "status": "cached",
                "profile_id": profile_id,
            }
        with _try_lock(root) as locked:
            if not locked:
                return routes[:1], {"status": "another process is calibrating"}
            profile = _read_profile(path, ids)
            if profile:
                return _selected(routes, profile), {
                    **profile,
                    "status": "cached",
                    "profile_id": profile_id,
                }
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
                lut=lut,
                faststart=faststart,
            )
            profile = {
                "schema": SCHEMA,
                "workload": workload,
                "hardware": hardware,
                "results": results,
                "excluded_routes": excluded,
                "calibration_seconds": round(perf_counter() - begin, 3),
                "sample_class": length,
            }
            if lut is not None:
                profile["lut_sha256"] = lut["sha256"]
            status = "measured"
            if any("seconds" in row for row in results):
                # An unwritable cache must not discard a successful ranking.
                try:
                    _write_profile(path, profile)
                except OSError:
                    status = "measured without persistent cache"
            else:
                status = "no usable sample"
        return _selected(routes, profile), {
            **profile,
            "status": status,
            "profile_id": profile_id,
        }
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        return routes[:1], {"status": "calibration unavailable", "detail": str(exc)}


def mark_route_failed(route, record, error):
    """Invalidate a cached route only on a positive device/driver rejection."""
    if not record or route.name == "libx264":
        return
    if not re.search(
        r"no (capable devices|supported devices|va display|device available)|"
        r"cannot load (libcuda|nvcuda)|driver does not support|unsupported device|"
        r"device (lost|removed)|cuda_error_no_device|"
        r"error initializing an mfx session|mfx.*(failed|error|unavailable)|"
        r"qsv.*(failed|error|unavailable)|amf.*(failed|error|unavailable)|"
        r"cannot create compression session|videotoolbox.*(failed|error|unavailable)",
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
