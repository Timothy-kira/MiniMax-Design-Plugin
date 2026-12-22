"""Choose local encoder and decoder routes by timing and verifying visual fidelity."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
from functools import lru_cache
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

SCHEMA = 4
SAMPLE_TIMEOUT = 20
PROFILE_TIMEOUT = 64
QUALITY_MODES = ("high", "master", "balanced")
DEFAULT_QUALITY_MODE = "high"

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

HIGH_QUALITY_OPTIONS = {
    "libx264": ["-preset", "medium", "-crf", "14"],
    "h264_nvenc": [
        "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "14", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
        "-rc-lookahead", "32", "-multipass", "fullres",
    ],
    "h264_qsv": ["-preset", "slower", "-global_quality", "14", "-look_ahead", "1"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "13", "-qp_p", "14"],
    "h264_videotoolbox": ["-q:v", "88", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "14"],
}

SUBTITLE_EXPORT_OPTIONS = {
    "libx264": ["-preset", "medium", "-crf", "13"],
    "h264_nvenc": [
        "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "13", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
        "-rc-lookahead", "32", "-multipass", "fullres",
    ],
    "h264_qsv": ["-preset", "slower", "-global_quality", "13", "-look_ahead", "1"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "12", "-qp_p", "13"],
    "h264_videotoolbox": ["-q:v", "90", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "13"],
}

BALANCED_QUALITY_OPTIONS = {
    "libx264": ["-preset", "fast", "-crf", "17"],
    "h264_nvenc": [
        "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "18", "-b:v", "0",
        "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "24",
    ],
    "h264_qsv": ["-preset", "medium", "-global_quality", "18", "-look_ahead", "1"],
    "h264_amf": ["-quality", "quality", "-rc", "cqp", "-qp_i", "17", "-qp_p", "18"],
    "h264_videotoolbox": ["-q:v", "74", "-allow_sw", "0"],
    "h264_vaapi": ["-rc_mode", "CQP", "-qp", "17"],
}

MASTER_LIBX264_OPTIONS = ["-preset", "medium", "-crf", "11"]

# Quality gate thresholds preventing low-fidelity hardware encoders from beating libx264 on speed alone.
MIN_ABSOLUTE_SSIM = 0.985
MAX_SSIM_DROP_VS_X264 = 0.0025
MIN_ABSOLUTE_PSNR_DB = 42.0
MAX_PSNR_DROP_VS_X264_DB = 1.2
MIN_SIZE_RATIO_VS_X264 = 0.45

_SSIM_RE = re.compile(r"All:([0-9]+(?:\.[0-9]+)?)")
_PSNR_RE = re.compile(r"average:([0-9]+(?:\.[0-9]+)?|inf)")


def validate_quality_mode(quality_mode):
    mode = DEFAULT_QUALITY_MODE if quality_mode is None else quality_mode
    if not isinstance(mode, str) or mode not in QUALITY_MODES:
        raise ValueError(f"quality_mode must be one of {QUALITY_MODES}, got {quality_mode!r}")
    return mode


@lru_cache(maxsize=8)
def ass_supports_alpha(ffmpeg_exe):
    """Detect whether the local FFmpeg libass filter supports alpha=1 for untouched-pixel compositing."""
    try:
        out = subprocess.check_output(
            [str(ffmpeg_exe), "-hide_banner", "-h", "filter=ass"],
            stderr=subprocess.STDOUT,
            timeout=5,
        ).decode("utf-8", "replace")
        return bool(re.search(r"^\s+alpha\s+<boolean>", out, flags=re.M))
    except (OSError, subprocess.SubprocessError):
        return False


def subtitle_filter(filename):
    """Legacy single-chain fallback filter with explicit accurate rounding and full chroma preservation."""
    return (
        f"scale=2*iw:2*ih:flags=neighbor+accurate_rnd+full_chroma_int,"
        f"ass=filename={filename},"
        "scale=iw/2:ih/2:flags=area+accurate_rnd+full_chroma_int"
    )


def subtitle_overlay_graph(in_label, out_label, filename, *, ffmpeg_exe=None, tag="sub", is_10bit=False):
    """Composite 2x supersampled ASS captions on a transparent RGBA layer over untouched source pixels.

    Pixels outside subtitle alpha boxes stay 100% bit-exact (PSNR=inf, zero full-frame scaling or RGB
    roundtrip) while captions keep crisp 2x supersampled anti-aliased edges and exact input PTS.
    """
    use_alpha = True if ffmpeg_exe is None else ass_supports_alpha(str(ffmpeg_exe))
    if not use_alpha:
        return f"[{in_label}]{subtitle_filter(filename)}[{out_label}]"
    vid = f"{tag}_vid"
    base = f"{tag}_base"
    layer = f"{tag}_layer"
    overlay_fmt = "yuv420p10" if is_10bit else "yuv420"
    return (
        f"[{in_label}]split=2[{vid}][{base}];"
        f"[{base}]format=rgba,lutrgb=r=0:g=0:b=0:a=0,"
        f"scale=2*iw:2*ih:flags=neighbor,ass=filename={filename}:alpha=1,"
        f"scale=iw/2:ih/2:flags=area,unpremultiply=inplace=1[{layer}];"
        f"[{vid}][{layer}]overlay=0:0:format={overlay_fmt}:alpha=straight[{out_label}]"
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
    """Snap VBV ceilings to clean tiers for stable calibration caching."""
    tiers = (2500, 3500, 4500, 6000, 8000, 10000, 14000, 18000, 24000, 32000, 42000, 60000)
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


def adapt_codec_options(
    name,
    base_options,
    workload,
    *,
    source_bitrate_bps=None,
    width=None,
    height=None,
    quality_mode=DEFAULT_QUALITY_MODE,
):
    """Select faithful studio codec flags without tight VBV choking.

    - ``master``: pure unconstrained libx264 CRF 11 (zero VBV ceiling).
    - ``high`` (default): visually lossless CRF 13-14 / AQ-tuned HW encoders without tight
      1.55x/1.0x VBV choking; only applies a wide runaway safety ceiling (>=3.5x with 2.0x
      bufsize and generous per-resolution floors) on low-bitrate sources, and NEVER attaches
      conflicting -maxrate/-bufsize to macOS h264_videotoolbox -q:v.
    - ``balanced``: size-conscious CRF 17 / CQ 18 with smooth 2.0x maxrate and 2.0x bufsize.
    """
    mode = validate_quality_mode(quality_mode)
    if workload == "proxy":
        return list(base_options)
    if mode == "master":
        return list(MASTER_LIBX264_OPTIONS) if name == "libx264" else list(base_options)

    is_sub = workload in SUBTITLE_WORKLOADS
    if mode == "balanced":
        opts = list(BALANCED_QUALITY_OPTIONS.get(name, base_options))
    else:
        opts = list(SUBTITLE_EXPORT_OPTIONS.get(name, HIGH_QUALITY_OPTIONS.get(name, base_options))
                    if is_sub else HIGH_QUALITY_OPTIONS.get(name, base_options))

    if source_bitrate_bps is None or source_bitrate_bps >= 20_000_000:
        return opts
    pixels = (int(width) * int(height)) if (width and height) else None
    if pixels is not None and pixels < 100_000:
        return opts

    # VideoToolbox -q:v conflicts with -maxrate/-bufsize on several FFmpeg builds (causes rate collapse).
    if name in {"h264_videotoolbox", "h264_amf", "h264_vaapi"}:
        return opts

    if mode == "balanced":
        headroom = 2.2 if is_sub else 2.0
        if pixels is not None and pixels >= 3_800_000:
            floor_kbps = 22000
        elif pixels is not None and pixels >= 1_800_000:
            floor_kbps = 6500 if is_sub else 5500
        elif pixels is not None and pixels >= 800_000:
            floor_kbps = 4000 if is_sub else 3500
        else:
            floor_kbps = 2500
    else:
        # High mode: pure quality with only a wide runaway safety ceiling (2.0x buffer prevents QP spikes).
        headroom = 4.0 if is_sub else 3.5
        if pixels is not None and pixels >= 3_800_000:
            floor_kbps = 42000
        elif pixels is not None and pixels >= 1_800_000:
            floor_kbps = 16000 if is_sub else 14000
        elif pixels is not None and pixels >= 800_000:
            floor_kbps = 8000 if is_sub else 7000
        else:
            floor_kbps = 4500

    raw_kbps = max(floor_kbps, round(source_bitrate_bps * headroom / 1000.0))
    max_k = _quantize_kbps(min(60000, raw_kbps))
    buf_k = max_k * 2
    if name in {"libx264", "h264_nvenc", "h264_qsv"}:
        return [*opts, "-maxrate", f"{max_k}k", "-bufsize", f"{buf_k}k"]
    return opts


def _calibration_route_key(route):
    """Mask dynamic runaway VBV ceilings so one hardware calibration serves all bitrate tiers."""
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


def _is_10bit_pix_fmt(pix_fmt):
    if not pix_fmt:
        return False
    text = str(pix_fmt).lower()
    return "10" in text or "12" in text or "16" in text or "p010" in text


def build_routes(
    requested,
    workload,
    codec_options,
    threads,
    *,
    source_bitrate_bps=None,
    width=None,
    height=None,
    quality_mode=DEFAULT_QUALITY_MODE,
    source_pix_fmt=None,
):
    mode = validate_quality_mode(quality_mode)
    preserve_10bit = mode == "master" and workload != "proxy" and _is_10bit_pix_fmt(source_pix_fmt)

    def make(name, decoder=(), devices=(), video_filter=""):
        options = codec_options[name]
        if workload == "proxy":
            options = PROXY_OPTIONS[name]
        else:
            options = adapt_codec_options(
                name,
                options,
                workload,
                source_bitrate_bps=source_bitrate_bps,
                width=width,
                height=height,
                quality_mode=mode,
            )
        if name == "libx264" and preserve_10bit:
            pixel_format = "yuv420p10le"
        elif name == "h264_vaapi":
            pixel_format = "vaapi"
        elif name == "h264_qsv":
            pixel_format = "nv12"
        else:
            pixel_format = "yuv420p"
        out = ["-c:v", name, *options]
        if name == "libx264" and preserve_10bit:
            out += ["-profile:v", "high10"]
        if name == "libx264" and workload != "proxy":
            out += ["-threads", str(threads)]
        if workload == "proxy":
            out += ["-maxrate", "1800k", "-bufsize", "3600k"]
        return EncoderRoute(
            name, (*devices, *decoder), (*out, "-pix_fmt", pixel_format), video_filter
        )

    cpu = make("libx264")
    if requested == "libx264" or (mode == "master" and requested == "auto" and workload != "proxy"):
        return [cpu]
    if requested != "auto":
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
        yield True


def _read_profile(path, ids):
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
        if profile["schema"] == SCHEMA and isinstance(profile["results"], list):
            success = [row for row in profile["results"] if "seconds" in row and not row.get("quality_rejected")]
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


def measure_visual_fidelity(ffmpeg, distorted, reference, *, timeout=15):
    """Compute SSIM (All) and average PSNR (dB) of ``distorted`` against ``reference`` via FFmpeg."""
    try:
        proc = subprocess.run(
            [
                str(ffmpeg), "-hide_banner", "-loglevel", "info", "-nostdin",
                "-i", str(distorted), "-i", str(reference),
                "-lavfi",
                "[0:v]format=yuv420p,split=2[d1][d2];[1:v]format=yuv420p,split=2[r1][r2];"
                "[d1][r1]ssim;[d2][r2]psnr",
                "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None, None
        stderr = proc.stderr.decode("utf-8", "replace")
        ssim_match = _SSIM_RE.findall(stderr)
        psnr_match = _PSNR_RE.findall(stderr)
        ssim_val = float(ssim_match[-1]) if ssim_match else None
        psnr_val = None
        if psnr_match:
            raw = psnr_match[-1]
            psnr_val = 99.0 if raw == "inf" else float(raw)
        return ssim_val, psnr_val
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None


def _build_sample_graph(video_index, workload, *, ffmpeg_exe, has_overlay, route_video_filter=""):
    steps = [f"[0:{video_index}]setpts=PTS-STARTPTS[s0]"]
    cur = "s0"
    if workload == "proxy":
        steps.append(f"[{cur}]{PROXY_SCALE}[s_px]")
        cur = "s_px"
    if workload in SUBTITLE_WORKLOADS:
        steps.append(subtitle_overlay_graph(cur, "s_sub", "sample.ass", ffmpeg_exe=ffmpeg_exe, tag="cal"))
        cur = "s_sub"
    if has_overlay:
        steps.append(f"[{cur}][1:v]overlay=x=0:y=0[s_ov]")
        cur = "s_ov"
    if route_video_filter:
        steps.append(f"[{cur}]{route_video_filter.lstrip(',')}[encoded]")
    else:
        steps.append(f"[{cur}]null[encoded]")
    return ";".join(steps)


def _measure(
    ffmpeg, source, routes, video_index, workload, start, duration, length, root,
    *, faststart=True, quality_mode=DEFAULT_QUALITY_MODE,
):
    available = _advertised(ffmpeg)
    wanted, max_seconds = {"short": (16, 1.0), "medium": (48, 2.0), "long": (120, 5.0)}[length]
    time_limit = min(duration, max_seconds) if duration and duration > 0 else max_seconds
    if length == "long" and duration:
        start += max(0.0, min(duration * 0.25, duration - time_limit))
    audio = ["-map", "0:a?", "-c:a", "aac", "-b:a", "96k"] if workload == "proxy" else ["-an"]
    report = []
    check_quality = workload != "proxy"

    with tempfile.TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        if workload in SUBTITLE_WORKLOADS:
            (stage / "sample.ass").write_text(SAMPLE_ASS, encoding="utf-8")
        has_overlay = workload in OVERLAY_WORKLOADS
        inputs = (
            ["-f", "lavfi", "-i", "color=white@0.7:s=256x48:r=24:d=0.05,format=rgba"]
            if has_overlay
            else []
        )

        # Render one lossless pre-encode reference sample so every route's SSIM/PSNR is measured honestly.
        ref_path = stage / "reference.mkv"
        if check_quality:
            ref_graph = _build_sample_graph(video_index, workload, ffmpeg_exe=ffmpeg, has_overlay=has_overlay)
            try:
                ref_proc = subprocess.run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-abort_on", "empty_output",
                        "-ss", str(start), "-i", str(source), *inputs,
                        "-filter_complex_threads", "4", "-filter_complex", ref_graph,
                        "-map", "[encoded]", "-an", "-fps_mode", "passthrough",
                        "-frames:v", str(wanted), "-t", str(time_limit),
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "0", "-pix_fmt", "yuv420p",
                        ref_path.name,
                    ],
                    cwd=stage,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=SAMPLE_TIMEOUT,
                )
                if ref_proc.returncode != 0 or not ref_path.is_file() or ref_path.stat().st_size == 0:
                    ref_path = None
            except (OSError, subprocess.SubprocessError):
                ref_path = None
        else:
            ref_path = None

        deadline = perf_counter() + PROFILE_TIMEOUT
        for idx, route in enumerate(routes):
            if route.name not in available:
                report.append({"id": route.id, "status": "not-advertised"})
                continue
            remaining = deadline - perf_counter()
            if remaining <= 0:
                report.append({"id": route.id, "status": "budget"})
                continue
            dst = stage / f"sample-{idx}.mp4"
            dst.unlink(missing_ok=True)
            graph = _build_sample_graph(
                video_index, workload, ffmpeg_exe=ffmpeg, has_overlay=has_overlay,
                route_video_filter=route.video_filter,
            )
            begin = perf_counter()
            try:
                process = subprocess.run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-abort_on", "empty_output",
                        *route.input_args,
                        "-ss", str(start), "-i", str(source), *inputs,
                        "-filter_complex_threads", "4", "-filter_complex", graph,
                        "-map", "[encoded]", *audio,
                        "-fps_mode", "passthrough",
                        "-frames:v", str(wanted), "-t", str(time_limit),
                        *route.output_args,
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
                stderr = process.stderr.decode("utf-8", "replace").replace(str(source), "<source>")
                report.append({"id": route.id, "status": "failed", "detail": stderr.strip()[-500:]})
                continue
            elapsed = round(perf_counter() - begin, 5)
            out_bytes = dst.stat().st_size
            entry = {"id": route.id, "name": route.name, "seconds": elapsed, "bytes": out_bytes}
            if ref_path is not None:
                ssim_val, psnr_val = measure_visual_fidelity(ffmpeg, dst, ref_path, timeout=min(12, max(4, remaining)))
                if ssim_val is not None:
                    entry["ssim"] = round(ssim_val, 5)
                if psnr_val is not None:
                    entry["psnr"] = round(psnr_val, 2)
            report.append(entry)

        # Apply strict visual fidelity gate relative to libx264 baseline (non-proxy workloads).
        if check_quality:
            x264_row = next((r for r in report if r.get("name") == "libx264" and "seconds" in r), None)
            base_ssim = x264_row.get("ssim") if x264_row else None
            base_psnr = x264_row.get("psnr") if x264_row else None
            base_bytes = x264_row.get("bytes") if x264_row else None
            ssim_floor = (
                min(base_ssim - MAX_SSIM_DROP_VS_X264, MIN_ABSOLUTE_SSIM)
                if base_ssim is not None else 0.980
            )
            psnr_floor = (
                min(base_psnr - MAX_PSNR_DROP_VS_X264_DB, MIN_ABSOLUTE_PSNR_DB)
                if base_psnr is not None else 40.0
            )
            if quality_mode == "balanced":
                ssim_floor = max(0.965, ssim_floor - 0.012)
                psnr_floor = max(37.0, psnr_floor - 3.0)
            for row in report:
                if row.get("name") == "libx264" or "seconds" not in row:
                    continue
                reasons = []
                if row.get("ssim") is not None and row["ssim"] < ssim_floor:
                    reasons.append(f"ssim {row['ssim']:.5f} < floor {ssim_floor:.5f}")
                if row.get("psnr") is not None and row["psnr"] < psnr_floor:
                    reasons.append(f"psnr {row['psnr']:.2f}dB < floor {psnr_floor:.2f}dB")
                if base_bytes and row.get("bytes") and row["bytes"] < base_bytes * MIN_SIZE_RATIO_VS_X264:
                    reasons.append(f"size_collapse {row['bytes']} < {int(base_bytes * MIN_SIZE_RATIO_VS_X264)}")
                if reasons:
                    row["quality_rejected"] = True
                    row["status"] = "quality_rejected"
                    row["rejection_reasons"] = reasons
    return report


def _selected(routes, profile):
    ranks = sorted(
        (row for row in profile["results"] if "seconds" in row and not row.get("quality_rejected")),
        key=lambda row: row["seconds"],
    )
    by_id = {route.id: route for route in routes}
    ordered = [by_id[row["id"]] for row in ranks if row["id"] in by_id]
    if routes[0] not in ordered:
        ordered.append(routes[0])
    return ordered


def calibrated_routes(
    ffmpeg,
    source,
    routes,
    stream,
    workload,
    threads,
    start,
    duration,
    *,
    faststart=True,
    quality_mode=DEFAULT_QUALITY_MODE,
):
    """Calibrate at first relevant use with speed + SSIM/PSNR fidelity gate, then reuse cached routes."""
    mode = validate_quality_mode(quality_mode)
    if len(routes) <= 1:
        return routes, {"status": "single_route", "quality_mode": mode}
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
            custom_qsv = {"MFX_HOME", "ONEVPL_SEARCH_PATH"} & hardware.get("accelerator_env", {}).keys()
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
            mode,
            stream.get("codec_name"),
            stream.get("pix_fmt"),
            size,
            length,
            [_calibration_route_key(route) for route in routes],
        ]
        if workload in SUBTITLE_WORKLOADS:
            key.append(subtitle_overlay_graph("s0", "s_sub", "sample.ass", ffmpeg_exe=target, tag="cal"))
        if not faststart:
            key.append("mdat-first")
        profile_id = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        root = _cache_root()
        root.mkdir(parents=True, exist_ok=True)
        path = root / (profile_id + ".json")
        ids = {route.id for route in routes}
        profile = _read_profile(path, ids)
        if profile:
            return _selected(routes, profile), {**profile, "status": "cached", "profile_id": profile_id}
        with _try_lock(root) as locked:
            if not locked:
                return routes[:1], {"status": "another process is calibrating"}
            profile = _read_profile(path, ids)
            if profile:
                return _selected(routes, profile), {**profile, "status": "cached", "profile_id": profile_id}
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
                faststart=faststart,
                quality_mode=mode,
            )
            profile = {
                "schema": SCHEMA,
                "workload": workload,
                "quality_mode": mode,
                "hardware": hardware,
                "results": results,
                "excluded_routes": excluded,
                "calibration_seconds": round(perf_counter() - begin, 3),
                "sample_class": length,
            }
            status = "measured"
            if any("seconds" in row and not row.get("quality_rejected") for row in results):
                try:
                    _write_profile(path, profile)
                except OSError:
                    status = "measured without persistent cache"
            else:
                status = "no usable sample"
        return _selected(routes, profile), {**profile, "status": status, "profile_id": profile_id}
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
        r"cannot create compression session|videotoolbox.*(failed|error|unavailable)|"
        r"invalid argument|could not open encoder",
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
