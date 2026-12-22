"""Execute one pinned ComfyUI video graph in a dedicated Colab runtime.

The local controller prepends CONFIG and owns provider allocation and release.
This file runs in the Colab kernel without importing any controller modules.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import base64
import hashlib
from http.client import HTTPException
import importlib.metadata
import ipaddress
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
from threading import Event, Thread
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


COMFY_REPOSITORY = "https://github.com/Comfy-Org/ComfyUI.git"
COLAB_CONTENT_ROOT = Path("/content")
BUFFER_SIZE = 4 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
JOB_NAME = re.compile(r"h3-[0-9a-f]{8,64}\Z")
SEGMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
GPU_MODELS = {
    "T4": r"\bT4\b",
    "L4": r"\bL4\b",
    "A100": r"\bA100\b",
    "H100": r"\bH100\b",
    "G4": r"\bRTX PRO 6000\b.*\bBlackwell\b",
}


ALLOWED_MODEL_SUFFIXES = frozenset({".safetensors", ".gguf", ".pt", ".pth", ".ckpt", ".bin"})
CUSTOM_NODE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")
MAX_INLINE_PREVIEW_B64 = 48 * 1024


class RuntimeFailure(Exception):
    def __init__(self, kind, message, *, details=None):
        super().__init__(message)
        self.kind = kind
        self.details = details or {}


class SegmentSkipped(Exception):
    """Raised when the local controller requests skipping ONLY the active segment."""

    def __init__(self, request_id):
        super().__init__(f"Segment skipped (request_id={request_id})")
        self.request_id = request_id


class GenerationInterrupted(Exception):
    """Raised when the local controller sends a live interrupt/hot-replace control signal."""

    def __init__(self, request_id, action="interrupt", keep_comfy=True):
        super().__init__(f"Generation interrupted ({action}, request_id={request_id})")
        self.request_id = request_id
        self.action = action
        self.keep_comfy = bool(keep_comfy)


def error_kind(failure):
    if isinstance(failure, RuntimeFailure):
        return failure.kind
    if isinstance(failure, subprocess.TimeoutExpired):
        return "timeout"
    return type(failure).__name__


class LiveDeadline:
    """Wall-clock deadline that honors dynamic /content/<job_id>/deadline-override.json extensions."""

    def __init__(self, deadline_epoch, override_path=None):
        self.deadline_epoch = float(deadline_epoch)
        self.override_path = Path(override_path) if override_path else None
        self._last_check = 0.0

    def effective_epoch(self):
        now = time.monotonic()
        if self.override_path is not None and now - self._last_check >= 3.0:
            self._last_check = now
            data = read_json(self.override_path)
            if isinstance(data, dict):
                raw = data.get("deadline_epoch")
                if isinstance(raw, (int, float)) and math.isfinite(raw) and raw > 0:
                    self.deadline_epoch = float(raw)
        return self.deadline_epoch

    def seconds_left(self):
        return self.effective_epoch() - time.time()


class SetupBudget:
    def __init__(self, end, cancelled=None):
        self.end = end
        self.cancelled = cancelled if cancelled is not None else Event()


def emit(config, phase, **fields):
    marker = {"job_id": config["job_id"], "nonce": config["nonce"], "phase": phase, **fields}
    print("H3COLAB " + json.dumps(marker, ensure_ascii=True, separators=(",", ":")), flush=True)


def remaining(deadline, cap=None):
    if isinstance(deadline, SetupBudget):
        if deadline.cancelled.is_set():
            raise RuntimeFailure("setup_cancelled", "另一项并行准备失败，停止剩余准备。")
        deadline = deadline.end
    if isinstance(deadline, LiveDeadline):
        seconds = deadline.seconds_left()
    else:
        seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise RuntimeFailure("timeout", "运行阶段超时。")
    return min(seconds, cap) if cap else seconds


def within(deadline, seconds):
    limit = time.monotonic() + seconds
    if isinstance(deadline, SetupBudget):
        return SetupBudget(min(deadline.end, limit), deadline.cancelled)
    if isinstance(deadline, LiveDeadline):
        return min(time.monotonic() + max(0.0, deadline.seconds_left()), limit)
    return min(deadline, limit)


def safe_relative(value):
    if not isinstance(value, str) or not value or any(char in value for char in "\\:\x00\n\r"):
        raise RuntimeFailure("configuration", "资源路径无效。")
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or str(path) != value or any(part in (".", "..") for part in path.parts):
        raise RuntimeFailure("configuration", "资源只能使用目录内的规范相对路径。")
    return path


def safe_name(value):
    path = safe_relative(value)
    if len(path.parts) != 1:
        raise RuntimeFailure("configuration", "上传文件只能使用文件名。")
    return path.name


def rooted(root, relative):
    path = root / safe_relative(relative)
    if not path.resolve().is_relative_to(root.resolve()):
        raise RuntimeFailure("configuration", "资源路径超出任务目录。")
    return path


def file_hasher(path, deadline):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(BUFFER_SIZE):
            remaining(deadline)
            value.update(data)
    return value


def digest(path, deadline):
    return file_hasher(path, deadline).hexdigest()


def write_json(path, value):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=True)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def reap(process, timeout):
    # Cleanup waits stay bounded: a process that cannot be reaped must not decide the run's outcome.
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def kill_group(process):
    # Reap the group even when its leader exited before its children did.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    reap(process, 2)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return reap(process, 5)


def command(args, deadline, *, cwd=None, log=None, env=None, stage=None):
    # The process is not a context manager: leaving the block must not wait on a
    # process that kill_group could not reap after a deadline or a failure.
    process = subprocess.Popen(
        [str(arg) for arg in args], cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=log if log is not None else subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", start_new_session=True, env=env,
    )
    try:
        try:
            while True:
                try:
                    interval = remaining(deadline, 2 if isinstance(deadline, SetupBudget) else None)
                    output, _ = process.communicate(timeout=interval)
                    break
                except subprocess.TimeoutExpired:
                    remaining(deadline)
        except BaseException:
            kill_group(process)
            raise
        if process.returncode:
            detail = ""
            if log is not None and getattr(log, "name", None) and Path(log.name).is_file():
                try:
                    log.flush()
                    detail = " " + log_excerpt(Path(log.name))
                except OSError:
                    detail = ""
            elif output:
                detail = " " + " ".join(output.split())[-400:]
            program = Path(args[0]).name
            label = f"{stage}（{program}）" if stage else program
            raise RuntimeFailure("subprocess", f"{label} 退出码 {process.returncode}。{detail}".strip())
        return (output or "").strip()
    finally:
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()


@contextmanager
def file_lock(path, deadline):
    # Locks are released by the OS even when a Colab kernel is interrupted.
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(remaining(deadline, 0.2))
        yield


def verify_gpu(config, deadline):
    expected = GPU_MODELS.get(config["gpu"])
    if expected is None:
        raise RuntimeFailure("configuration", "未识别的 Colab GPU 类型。")
    try:
        output = command([
            "nvidia-smi", "--query-gpu=uuid,name,memory.total,memory.free",
            "--format=csv,noheader,nounits",
        ], within(deadline, 12))
    except (OSError, RuntimeFailure, subprocess.TimeoutExpired) as error:
        raise RuntimeFailure("capacity_mismatch", "Colab 未提供可验证的 NVIDIA GPU。") from error
    minimum_vram = float(config["min_vram_gib"])
    minimum_ram = float(config["min_ram_gib"])
    if any(not math.isfinite(value) or value < 0 for value in (minimum_vram, minimum_ram)):
        raise RuntimeFailure("configuration", "GPU 和系统内存最低要求必须是有效非负数。")
    devices = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 4 or not re.fullmatch(r"GPU-[0-9A-Fa-f-]+", parts[0]):
            continue
        uuid, name, total, available = parts
        if total.isdecimal() and available.isdecimal() and re.search(expected, name, re.I):
            devices.append((int(available) / 1024, int(total) / 1024, name, uuid))
    ram_match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", Path("/proc/meminfo").read_text(), re.M)
    ram = int(ram_match.group(1)) / (1024 * 1024) if ram_match else 0.0
    limit_path = Path("/sys/fs/cgroup/memory.max")
    usage_path = Path("/sys/fs/cgroup/memory.current")
    if limit_path.is_file() and usage_path.is_file():
        limit, usage = limit_path.read_text().strip(), usage_path.read_text().strip()
        if limit.isdecimal() and usage.isdecimal():
            ram = min(ram, max(0.0, (int(limit) - int(usage)) / 1024**3))
    if not devices:
        raise RuntimeFailure("capacity_mismatch", f"实际 GPU 与申请的 {config['gpu']} 不符。")
    free, total, name, uuid = max(devices)
    if free < minimum_vram or ram < minimum_ram:
        raise RuntimeFailure(
            "capacity_mismatch",
            f"{name} 可用显存 {free:.1f} GiB、系统内存 {ram:.1f} GiB，低于模型卡要求。",
            details={"gpu": name, "vram_gib": round(total, 2), "free_vram_gib": round(free, 2), "ram_gib": round(ram, 2)},
        )
    emit(config, "gpu_verified", gpu=name, vram_gib=round(total, 2), free_vram_gib=round(free, 2), ram_gib=round(ram, 2))
    return uuid


def verify_torch(device, deadline):
    code = "import torch; x = torch.ones(1, device='cuda'); x.add_(1).item()"
    try:
        command([sys.executable, "-c", code], within(deadline, 18),
                env={**os.environ, "CUDA_VISIBLE_DEVICES": device})
    except (RuntimeFailure, OSError) as error:
        raise RuntimeFailure("environment", "Colab 基础 PyTorch 无法在已分配 GPU 上完成最小 CUDA 运算。") from error


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


def validate_safetensors(path):
    with path.open("rb") as file:
        raw_size = file.read(8)
        if len(raw_size) != 8:
            raise RuntimeFailure("asset_integrity", "模型权重缺少 safetensors 文件头。")
        size = struct.unpack("<Q", raw_size)[0]
        if not 2 <= size <= min(64 * 1024 * 1024, path.stat().st_size - 8):
            raise RuntimeFailure("asset_integrity", "safetensors 模型权重的文件头长度无效。")
        try:
            header = json.loads(file.read(size))
            if not isinstance(header, dict) or not any(name != "__metadata__" for name in header):
                raise ValueError("no tensor")
        except (UnicodeError, ValueError) as error:
            raise RuntimeFailure("asset_integrity", "模型权重的 safetensors 元数据无效。") from error


def matches_asset(path, asset, deadline):
    if not path.is_file():
        return False
    expected_size, expected_hash = asset.get("size_bytes"), asset.get("sha256")
    stat = path.stat()
    if expected_size and stat.st_size != expected_size:
        return False
    marker = path.with_suffix(".verified.json")
    receipt = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "expected_sha256": expected_hash}
    if read_json(marker) == receipt:
        return True
    validate_safetensors(path)
    if expected_hash and digest(path, deadline) != expected_hash:
        return False
    write_json(marker, receipt)
    return True


def cached_receipt(path, asset, marker):
    if not path.is_file():
        return False
    stat = path.stat()
    size = asset.get("size_bytes")
    return (not size or stat.st_size == size) and read_json(marker) == {
        "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "expected_sha256": asset.get("sha256"),
    }


def asset_url(asset):
    url = asset.get("url")
    if not url:
        return None
    value = checked_url(url)
    if asset.get("sha256"):
        return url
    if value.netloc != "huggingface.co" or value.query:
        raise RuntimeFailure("configuration", "非固定 Hugging Face 文件需要指定 SHA256。")
    parts = safe_relative(unquote(value.path.removeprefix("/"))).parts
    if len(parts) < 5 or parts[2] != "resolve" or not GIT_SHA.fullmatch(parts[3]):
        raise RuntimeFailure("configuration", "模型源须固定 Hugging Face 提交版本或提供 SHA256。")
    return url


def checked_url(value):
    url = urlparse(value)
    host = url.hostname or ""
    try:
        port = url.port
    except ValueError as error:
        raise RuntimeFailure("asset_source", "模型下载链接的端口无效。") from error
    if url.scheme != "https" or not host or url.username or url.password or url.fragment or port not in (None, 443):
        raise RuntimeFailure("asset_source", "模型源与跳转只能使用无凭据的 HTTPS 下载链接。")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if "." in host and not host.lower().rstrip(".").endswith((".localhost", ".local", ".internal")):
            return url
    raise RuntimeFailure("asset_source", "模型下载地址须使用公网域名。")


def verify_public_resolution(url):
    host = checked_url(url).hostname
    addresses = {entry[4][0] for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise RuntimeFailure("asset_source", "模型下载地址未解析到公网。")


def validate_gguf(path):
    """Verify GGUF container magic header for quantized model files."""
    with path.open("rb") as stream:
        magic = stream.read(4)
    if magic != b"GGUF":
        raise RuntimeFailure("asset_integrity", "GGUF 权重文件头无效。")


def validate_model_file(path):
    suffix = path.suffix.lower()
    if suffix == ".safetensors":
        validate_safetensors(path)
    elif suffix == ".gguf":
        validate_gguf(path)
    elif suffix in ALLOWED_MODEL_SUFFIXES:
        if not path.is_file() or path.stat().st_size < 16:
            raise RuntimeFailure("asset_integrity", "模型权重文件为空或损坏。")


def _auth_headers_for_url(url, auth_token=None):
    token = auth_token if auth_token is not None else os.environ.get("HF_TOKEN")
    if not token:
        return {}
    host = (urlparse(url).hostname or "").lower()
    if host == "huggingface.co" or host.endswith(".huggingface.co"):
        return {"Authorization": f"Bearer {token.strip()}"}
    return {}


class ModelRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        verify_public_resolution(newurl)
        new_req = super().redirect_request(request, fp, code, message, headers, newurl)
        if new_req is not None:
            old_host = (urlparse(request.full_url).hostname or "").lower()
            new_host = (urlparse(newurl).hostname or "").lower()
            if old_host != new_host:
                new_req.remove_header("Authorization")
                new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


PARALLEL_DOWNLOAD_MIN_BYTES = 512 * 1024 * 1024
PARALLEL_DOWNLOAD_STREAMS = 12


def _download_model_aria2c(url, partial, expected_size, deadline, progress, *, expected_hash=None, auth_token=None, streams=16):
    """Fast C++ multi-connection download via aria2c when installed on the Colab VM."""
    aria2 = shutil.which("aria2c")
    if not aria2 or not expected_size or expected_size < PARALLEL_DOWNLOAD_MIN_BYTES:
        return False, None
    verify_public_resolution(url)
    if shutil.disk_usage(partial.parent).free < expected_size:
        raise RuntimeFailure("storage", "模型缓存磁盘空间不足。")
    conns = max(1, min(16, int(streams or 16)))
    cmd = [
        aria2, "--allow-overwrite=true", "--auto-file-renaming=false", "--continue=true",
        "--file-allocation=none", "--console-log-level=error", "--summary-interval=0",
        "--max-tries=3", "--retry-wait=2", "--timeout=25", "--connect-timeout=15",
        f"--max-connection-per-server={conns}", f"--split={conns}", "--min-split-size=16M",
        "--user-agent=minimax-design-colab/1.0",
        "--dir", str(partial.parent), "--out", partial.name,
    ]
    resolved_url = url
    auth_hdrs = _auth_headers_for_url(url, auth_token)
    if auth_hdrs:
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(
                Request(url, headers={"User-Agent": "minimax-design-colab/1.0", **auth_hdrs}, method="HEAD"),
                timeout=remaining(deadline, 12),
            ):
                pass
        except HTTPError as redir:
            loc = redir.headers.get("Location") if redir.code in (301, 302, 303, 307, 308) else None
            if loc:
                verify_public_resolution(loc)
                resolved_url = loc
                if (urlparse(loc).hostname or "").lower() != (urlparse(url).hostname or "").lower():
                    auth_hdrs = {}
        except Exception:
            pass
    for hk, hv in auth_hdrs.items():
        cmd.extend(["--header", f"{hk}: {hv}"])
    if expected_hash and SHA256.fullmatch(expected_hash):
        cmd.extend(["--checksum", f"sha-256={expected_hash}"])
    cmd.append(resolved_url)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    last_bytes, last_update = 0, time.monotonic()
    try:
        while proc.poll() is None:
            remaining(deadline)
            now = time.monotonic()
            if partial.is_file():
                cur = min(expected_size, partial.stat().st_size)
                if cur - last_bytes >= 512 * 1024**2 or now - last_update >= 20:
                    progress(cur, expected_size)
                    last_bytes, last_update = cur, now
            time.sleep(min(1.0, remaining(deadline, 1.0)))
        if proc.returncode == 0 and partial.is_file() and partial.stat().st_size == expected_size:
            progress(expected_size, expected_size)
            return True, (expected_hash if expected_hash and SHA256.fullmatch(expected_hash) else None)
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            reap(proc, 3)
        raise
    finally:
        if proc.stderr:
            proc.stderr.close()
    return False, None


def _download_model_parallel(url, partial, expected_size, deadline, progress, *, verify_hash=False,
                             auth_token=None, streams=None):
    """Download a large file via bounded parallel HTTP Range streams with pipelined in-order SHA-256 hashing."""
    verify_public_resolution(url)
    base_headers = {"User-Agent": "minimax-design-colab/1.0", "Accept-Encoding": "identity",
                    **_auth_headers_for_url(url, auth_token)}
    opener = build_opener(ProxyHandler({}), ModelRedirect())
    probe_req = Request(url, headers={**base_headers, "Range": "bytes=0-0"})
    with opener.open(probe_req, timeout=remaining(deadline, 12)) as probe:
        if probe.status != 206:
            return False, None
        match = re.fullmatch(r"bytes 0-0/(\d+)", probe.headers.get("Content-Range", ""))
        if not match or int(match.group(1)) != expected_size:
            return False, None
        probe.read(1)
    if shutil.disk_usage(partial.parent).free < expected_size:
        raise RuntimeFailure("storage", "模型缓存磁盘空间不足。")
    num_streams = max(1, min(16, int(streams or PARALLEL_DOWNLOAD_STREAMS)))
    chunk_span = math.ceil(expected_size / num_streams)
    ranges = [(i * chunk_span, min(expected_size - 1, (i + 1) * chunk_span - 1)) for i in range(num_streams) if i * chunk_span < expected_size]
    with partial.open("wb") as prealloc:
        prealloc.truncate(expected_size)
    threading_mod = __import__("threading")
    progress_lock = threading_mod.Lock()
    state = {"done": 0, "last_bytes": 0, "last_update": time.monotonic()}
    fd = os.open(str(partial), os.O_RDWR | getattr(os, "O_BINARY", 0))
    use_pwrite = hasattr(os, "pwrite")
    write_lock = threading_mod.Lock()

    # Pipeline SHA-256 over completed ranges in index order while later ranges are still hot in OS page cache.
    done_cond = threading_mod.Condition()
    completed_indices = set()
    hash_result = {"digest": None, "error": None, "abort": False}

    def hash_pipeline():
        try:
            h = hashlib.sha256()
            # buffering=0 avoids user-space read-ahead caching preallocated zeros from unfinished adjacent chunks!
            with partial.open("rb", buffering=0) as reader:
                for idx, (r_start, r_end) in enumerate(ranges):
                    with done_cond:
                        while idx not in completed_indices and not hash_result["abort"]:
                            done_cond.wait(timeout=0.5)
                        if hash_result["abort"]:
                            return
                    reader.seek(r_start)
                    left = r_end - r_start + 1
                    while left > 0 and not hash_result["abort"]:
                        remaining(deadline)
                        block = reader.read(min(BUFFER_SIZE, left))
                        if not block:
                            raise RuntimeFailure("asset_integrity", "并发校验读取模型分片提前结束。")
                        h.update(block)
                        left -= len(block)
            if not hash_result["abort"]:
                hash_result["digest"] = h.hexdigest()
        except BaseException as exc:
            hash_result["error"] = exc

    hasher_thread = None
    if verify_hash:
        hasher_thread = Thread(target=hash_pipeline, daemon=True)
        hasher_thread.start()

    def fetch_range(idx, start, end):
        pos = start
        for attempt in range(3):
            try:
                req = Request(url, headers={**base_headers, "Range": f"bytes={pos}-{end}"})
                range_opener = build_opener(ProxyHandler({}), ModelRedirect())
                with range_opener.open(req, timeout=remaining(deadline, 20)) as resp:
                    if resp.status != 206:
                        raise RuntimeFailure("asset_source", f"并发分片返回 HTTP {resp.status}。")
                    while data := resp.read1(BUFFER_SIZE):
                        remaining(deadline)
                        if pos + len(data) > end + 1:
                            raise RuntimeFailure("asset_integrity", "模型分片下载超出范围。")
                        if use_pwrite:
                            written = 0
                            while written < len(data):
                                written += os.pwrite(fd, data[written:], pos + written)
                        else:
                            with write_lock:
                                os.lseek(fd, pos, os.SEEK_SET)
                                view = memoryview(data)
                                written = 0
                                while written < len(data):
                                    written += os.write(fd, view[written:])
                        pos += len(data)
                        with progress_lock:
                            state["done"] += len(data)
                            now = time.monotonic()
                            if state["done"] - state["last_bytes"] >= 512 * 1024**2 or now - state["last_update"] >= 20:
                                progress(state["done"], expected_size)
                                state["last_bytes"], state["last_update"] = state["done"], now
                if pos == end + 1:
                    with done_cond:
                        completed_indices.add(idx)
                        done_cond.notify_all()
                    return
                if attempt == 2:
                    raise RuntimeFailure("asset_source", "并发分片提前中断。")
            except RuntimeFailure as err:
                if attempt == 2 or err.kind in ("timeout", "setup_cancelled", "storage", "asset_integrity"):
                    raise
                time.sleep(remaining(deadline, 1.0 + attempt))
            except (HTTPException, OSError):
                if attempt == 2:
                    raise
                time.sleep(remaining(deadline, 1.0 + attempt))

    try:
        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            futures = [pool.submit(fetch_range, idx, start, end) for idx, (start, end) in enumerate(ranges)]
            for fut in futures:
                fut.result()
    except BaseException:
        with done_cond:
            hash_result["abort"] = True
            done_cond.notify_all()
        if hasher_thread is not None:
            hasher_thread.join(timeout=5)
        raise
    finally:
        os.close(fd)
    if partial.stat().st_size != expected_size:
        raise RuntimeFailure("asset_integrity", "并发下载后的模型文件大小不一致。")
    if hasher_thread is not None:
        hasher_thread.join()
        if hash_result["error"] is not None:
            raise hash_result["error"]
        return True, hash_result["digest"]
    return True, None


def download_model(url, partial, expected_size, deadline, progress, *, verify_hash=False,
                   expected_hash=None, auth_token=None, streams=None):
    """Resume only when the server confirms the same byte range and total size."""
    offset = partial.stat().st_size if partial.exists() else 0
    if expected_size and expected_size >= PARALLEL_DOWNLOAD_MIN_BYTES and (offset == 0 or shutil.which("aria2c")):
        try:
            used_aria, aria_hash = _download_model_aria2c(
                url, partial, expected_size, deadline, progress,
                expected_hash=expected_hash if verify_hash else None,
                auth_token=auth_token, streams=streams or PARALLEL_DOWNLOAD_STREAMS,
            )
            if used_aria:
                return aria_hash
        except RuntimeFailure as error:
            if error.kind in ("storage", "timeout", "setup_cancelled"):
                raise
        except (HTTPException, OSError):
            pass
    offset = partial.stat().st_size if partial.exists() else 0
    if offset == 0 and expected_size and expected_size >= PARALLEL_DOWNLOAD_MIN_BYTES:
        try:
            used_parallel, parallel_hash = _download_model_parallel(
                url, partial, expected_size, deadline, progress, verify_hash=verify_hash,
                auth_token=auth_token, streams=streams,
            )
            if used_parallel:
                return parallel_hash
        except RuntimeFailure as error:
            if error.kind in ("storage", "timeout", "setup_cancelled"):
                raise
            partial.unlink(missing_ok=True)
        except (HTTPException, OSError):
            partial.unlink(missing_ok=True)
    offset = partial.stat().st_size if partial.exists() else 0
    hasher = None
    if verify_hash:
        hasher = file_hasher(partial, deadline) if offset else hashlib.sha256()
    headers = {"User-Agent": "minimax-design-colab/1.0", "Accept-Encoding": "identity",
               **_auth_headers_for_url(url, auth_token)}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    verify_public_resolution(url)
    opener = build_opener(ProxyHandler({}), ModelRedirect())
    with opener.open(Request(url, headers=headers), timeout=remaining(deadline, 12)) as response:
        range_header = response.headers.get("Content-Range", "")
        total = expected_size
        if response.status == 206:
            content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", range_header)
            if not content_range:
                raise RuntimeFailure("asset_integrity", "远端返回无法验证的下载范围。")
            start, end, total = map(int, content_range.groups())
            if start != offset or end + 1 != total or expected_size and total != expected_size:
                raise RuntimeFailure("asset_integrity", "远端返回的下载范围与已缓存文件不一致。")
        elif response.status == 200:
            if offset and hasher is not None:
                hasher = hashlib.sha256()
            offset = 0
            content_length = response.headers.get("Content-Length", "")
            if content_length.isdecimal():
                total = int(content_length)
                if expected_size and total != expected_size:
                    raise RuntimeFailure("asset_integrity", "远端权重大小与模型卡不一致。")
        else:
            raise RuntimeFailure("asset_source", f"模型源返回 HTTP {response.status}。")
        if total and shutil.disk_usage(partial.parent).free < total - offset:
            raise RuntimeFailure("storage", "模型缓存磁盘空间不足。")
        last_bytes, last_update = offset, time.monotonic()
        with partial.open("ab" if offset else "wb") as target:
            while data := response.read1(BUFFER_SIZE):
                remaining(deadline)
                offset += len(data)
                if total and offset > total:
                    raise RuntimeFailure("asset_integrity", "模型下载超过约定文件大小。")
                target.write(data)
                if hasher is not None:
                    hasher.update(data)
                now = time.monotonic()
                if offset - last_bytes >= 512 * 1024**2 or now - last_update >= 20:
                    progress(offset, total)
                    last_bytes, last_update = offset, now
            if not offset or total and offset != total:
                raise RuntimeFailure("asset_source", "模型下载提前中断。")
    return hasher.hexdigest() if hasher is not None else None


def copy_model(source, destination, deadline):
    if shutil.disk_usage(destination.parent).free < source.stat().st_size:
        raise RuntimeFailure("storage", "模型缓存磁盘空间不足。")
    hasher = hashlib.sha256()
    with source.open("rb") as original, destination.open("wb") as staged:
        while data := original.read(BUFFER_SIZE):
            remaining(deadline)
            staged.write(data)
            hasher.update(data)
    return hasher.hexdigest()


def asset_cache_path(cache, identity):
    return rooted(cache, f"weights/{identity[:2]}/{identity}.safetensors")


def verify_preseeded(seed, target, asset, deadline):
    stat = seed.stat()
    expected_hash, size = asset.get("sha256"), asset.get("size_bytes")
    receipt_path = target.with_suffix(".preseeded.json")
    receipt = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "expected_sha256": expected_hash}
    if size and stat.st_size != size:
        raise RuntimeFailure("asset_integrity", f"预置模型大小不符 {asset['path']}。")
    if read_json(receipt_path) != receipt:
        validate_safetensors(seed)
        if expected_hash and digest(seed, deadline) != expected_hash:
            raise RuntimeFailure("asset_integrity", f"预置模型 SHA256 不符 {asset['path']}。")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json(receipt_path, receipt)


def check_cache(config, cache, local, deadline):
    if config.get("cache_dir") and not cache.is_dir():
        raise RuntimeFailure("cache_miss", "配置的持久缓存目录未在当前运行时挂载。")
    hits = []
    writes = {}
    local_upload_bytes = 0
    for asset in config.get("assets", []):
        remaining(deadline)
        identity = asset.get("sha256")
        if not isinstance(identity, str) or not SHA256.fullmatch(identity) or identity in writes or identity in hits:
            continue
        target = asset_cache_path(cache, identity)
        if cached_receipt(target, asset, target.with_suffix(".verified.json")):
            hits.append(identity)
            continue
        seed = rooted(cache / "preseeded", asset["path"])
        if seed.is_file():
            if cached_receipt(seed, asset, target.with_suffix(".preseeded.json")):
                hits.append(identity)
            continue
        size = asset.get("size_bytes", 0)
        if target.is_file() and target.stat().st_size == size:
            if asset.get("upload_name"):
                local_upload_bytes += size
            continue
        partial = target.with_suffix(".part")
        if asset.get("upload_name"):
            local_upload_bytes += size
        writes[identity] = max(0, size - (partial.stat().st_size if partial.is_file() and not asset.get("upload_name") else 0))
    local_free = shutil.disk_usage(local).free
    cache_free = shutil.disk_usage(cache).free if cache.is_dir() else local_free
    size = sum(writes.values())
    if size > cache_free or local_upload_bytes > local_free:
        raise RuntimeFailure("capacity_mismatch", "当前 Colab 的可用磁盘空间容纳不了所选模型。")
    return hits


def prepare_asset(asset, config, cache, run_root, deadline):
    relative = safe_relative(asset["path"])
    if relative.suffix.lower() not in ALLOWED_MODEL_SUFFIXES or len(relative.parts) < 2:
        raise RuntimeFailure("configuration", "模型与 LoRA 须使用 ComfyUI 子目录下受支持的权重格式（safetensors/gguf/pt/ckpt）。")
    expected_hash, size = asset.get("sha256"), asset.get("size_bytes")
    if expected_hash is not None and not SHA256.fullmatch(expected_hash):
        raise RuntimeFailure("configuration", "模型 SHA256 必须是 64 位小写十六进制。")
    if size is not None and (type(size) is not int or size < 1):
        raise RuntimeFailure("configuration", "模型大小必须是正整数。")
    url, upload_name = asset_url(asset), asset.get("upload_name")
    if upload_name and (url or not expected_hash):
        raise RuntimeFailure("configuration", "本地权重上传必须带 SHA256 且与 URL 互斥。")
    stage_root = run_root / "models"
    if stage_root.is_symlink():
        raise RuntimeFailure("configuration", "模型目录必须位于当前任务内。")
    # Staged model links may point outside models, but only into this run's verified cache.
    destination = rooted(stage_root, relative.parent.as_posix()) / relative.name
    if destination.is_symlink():
        if not destination.resolve().is_relative_to(cache.resolve()):
            raise RuntimeFailure("configuration", "现有模型链接超出当前缓存目录。")
    elif destination.exists():
        raise RuntimeFailure("configuration", "模型路径已被其他文件占用。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    seed = rooted(cache / "preseeded", relative.as_posix())
    if not (expected_hash or url or seed.is_file()):
        raise RuntimeFailure("asset_source", f"未配置模型来源或预置缓存 {relative.as_posix()}。")
    identity = expected_hash or hashlib.sha256((url or relative.as_posix()).encode()).hexdigest()
    target = asset_cache_path(cache, identity)
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(target.with_suffix(".lock"), deadline):
        source = None
        try:
            if matches_asset(target, asset, deadline):
                source = target
        except RuntimeFailure as error:
            if error.kind != "asset_integrity":
                raise
        if source is None and seed.is_file():
            verify_preseeded(seed, target, asset, deadline)
            source = seed
        if source is None:
            partial = target.with_suffix(".part")
            if upload_name:
                upload = rooted(run_root / "input", safe_name(upload_name))
                if not upload.is_file() or size and upload.stat().st_size != size:
                    raise RuntimeFailure("asset_integrity", f"上传权重缺失或大小不符 {relative.as_posix()}。")
                validate_model_file(upload)
                same_volume = upload.stat().st_dev == partial.parent.stat().st_dev
                actual_hash = digest(upload, deadline) if same_volume else copy_model(upload, partial, deadline)
                if actual_hash != expected_hash:
                    if not same_volume:
                        partial.unlink(missing_ok=True)
                    raise RuntimeFailure("asset_integrity", f"上传权重 SHA256 不符 {relative.as_posix()}。")
                if same_volume:
                    upload.replace(partial)
            else:
                if config.get("offline") or not url:
                    raise RuntimeFailure("cache_miss", f"离线缓存缺少模型 {relative.as_posix()}。")
                downloaded_sha = None
                if size and partial.exists() and partial.stat().st_size > size:
                    partial.unlink()
                if not size or not partial.is_file() or partial.stat().st_size < size:
                    for attempt in range(2):
                        try:
                            downloaded_sha = download_model(
                                url, partial, size, deadline,
                                lambda done, total: emit(config, "asset_progress", asset=relative.as_posix(),
                                                         transferred_bytes=done, total_bytes=total),
                                verify_hash=bool(expected_hash),
                                expected_hash=expected_hash,
                                auth_token=config.get("hf_token") or os.environ.get("HF_TOKEN"),
                                streams=config.get("download_streams"),
                            )
                            break
                        except (HTTPException, OSError, RuntimeFailure) as error:
                            if isinstance(error, RuntimeFailure) and error.kind != "asset_source":
                                raise
                            if isinstance(error, HTTPError) and error.code == 416 and attempt == 0:
                                partial.unlink(missing_ok=True)
                            elif attempt or isinstance(error, HTTPError) and error.code not in (429, 500, 502, 503, 504):
                                raise RuntimeFailure("asset_source", f"无法获取模型 {relative.as_posix()}，请检查许可授权、源可达性和缓存。") from error
                            time.sleep(remaining(deadline, 1.0))
                try:
                    validate_model_file(partial)
                    if expected_hash and (downloaded_sha or digest(partial, deadline)) != expected_hash:
                        raise RuntimeFailure("asset_integrity", f"模型 SHA256 不符 {relative.as_posix()}。")
                except RuntimeFailure as error:
                    if error.kind == "asset_integrity":
                        partial.unlink(missing_ok=True)
                    raise
            partial.replace(target)
            stat = target.stat()
            write_json(target.with_suffix(".verified.json"), {
                "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "expected_sha256": expected_hash,
            })
            source = target
        if not destination.is_symlink():
            destination.symlink_to(source)
        elif destination.resolve() != source.resolve():
            with TemporaryDirectory(dir=destination.parent, prefix=".asset-") as staged:
                link = Path(staged) / destination.name
                link.symlink_to(source)
                link.replace(destination)


def dependency_version(package):
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError as error:
        raise RuntimeFailure("environment", f"Colab 基础环境缺少 {package}，需要兼容的运行时版本。") from error


def create_comfy_venv(directory, deadline, log):
    executable = directory / "bin" / "python"
    create = [sys.executable, "-m", "venv", "--clear", "--system-site-packages"]
    try:
        pip_version = re.match(r"(\d+)\.(\d+)", importlib.metadata.version("pip"))
    except importlib.metadata.PackageNotFoundError:
        pip_version = None
    if pip_version and tuple(map(int, pip_version.groups())) >= (22, 3):
        command([*create, "--without-pip", directory], deadline, log=log,
                stage="创建不自带 pip 的 ComfyUI 虚拟环境")
        installer = [sys.executable, "-m", "pip", "--python", executable]
    else:
        command([*create, directory], deadline, log=log, stage="创建 ComfyUI 虚拟环境")
        installer = [executable, "-m", "pip"]
    return executable, installer


def _comfy_repository_url(config):
    repo = config.get("comfy_repository") or COMFY_REPOSITORY
    parsed = urlparse(str(repo))
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise RuntimeFailure("configuration", "ComfyUI 仓库地址必须是无凭据的 HTTPS URL。")
    return str(repo)


def _comfy_checkout_dir(cache, config):
    revision = config["comfy_revision"]
    repo = _comfy_repository_url(config)
    if repo == COMFY_REPOSITORY:
        return cache / "comfy" / revision
    tag = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:12]
    return cache / "comfy" / f"{tag}-{revision}"


def prepare_comfy(config, cache, run_root, deadline):
    revision = config["comfy_revision"]
    if not GIT_SHA.fullmatch(revision):
        raise RuntimeFailure("configuration", "ComfyUI 必须固定到完整的 Git 提交 SHA。")
    repo_url = _comfy_repository_url(config)
    checkout_root = cache / "comfy"
    checkout = _comfy_checkout_dir(cache, config)
    checkout_root.mkdir(parents=True, exist_ok=True)
    with file_lock(checkout_root / (checkout.name + ".lock"), deadline), (run_root / "bootstrap.log").open("a", encoding="utf-8") as log:
        if not (checkout / "main.py").is_file():
            if config.get("offline"):
                raise RuntimeFailure("cache_miss", "离线缓存缺少固定版本的 ComfyUI 源码。")
            verify_public_resolution(repo_url)
            staging = checkout_root / (checkout.name + "-" + config["job_id"])
            staging.mkdir(exist_ok=False)
            try:
                command(["git", "init", "--quiet", staging], deadline, log=log)
                command(["git", "fetch", "--quiet", "--depth=1", repo_url, revision], deadline, cwd=staging, log=log)
                command(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], deadline, cwd=staging, log=log)
                staging.replace(checkout)
            finally:
                if staging.is_dir():
                    shutil.rmtree(staging)
        head = command(["git", "rev-parse", "HEAD"], deadline, cwd=checkout)
        dirty = command(["git", "status", "--porcelain", "--untracked-files=no"], deadline, cwd=checkout)
        if head != revision or dirty:
            raise RuntimeFailure("environment", "ComfyUI 缓存版本或受跟踪文件与固定提交不一致。")
        versions = {package: dependency_version(package) for package in ("torch", "torchvision")}
        wheelhouse = config.get("wheelhouse") or ""
        identity = {
            "python": sys.version, "base_prefix": sys.base_prefix, "packages": versions,
            "requirements": digest(checkout / "requirements.txt", deadline),
            "comfy_repository": repo_url,
            "comfy_revision": revision, "bootstrap_schema": 2,
        }
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
        env_root = cache / "envs" / key
        env_root.mkdir(parents=True, exist_ok=True)
        executable = env_root / "venv" / "bin" / "python"
        receipt = env_root / "ready.json"
        if executable.is_file() and read_json(receipt) == identity:
            try:
                command([executable, "-c", "import torch, torchvision, av, aiohttp, safetensors"], within(deadline, 35), log=log)
                return checkout, executable, True
            except (RuntimeFailure, OSError, subprocess.TimeoutExpired):
                receipt.unlink(missing_ok=True)
        if config.get("offline") and not wheelhouse:
            raise RuntimeFailure("cache_miss", "离线缓存缺少兼容的 ComfyUI 环境或本地 wheelhouse。")
        if wheelhouse and (not Path(wheelhouse).is_absolute() or not Path(wheelhouse).is_dir()):
            raise RuntimeFailure("environment", "wheelhouse 路径必须是运行时可用的绝对目录。")
        executable, installer = create_comfy_venv(env_root / "venv", deadline, log)
        constraints = env_root / "constraints.txt"
        constraints.write_text("\n".join(f"{name}=={version}" for name, version in versions.items()) + "\n", encoding="ascii")
        uv_bin = shutil.which("uv") if not wheelhouse and not config.get("offline") else None
        uv_installed = False
        if uv_bin:
            try:
                command(
                    [uv_bin, "pip", "install", "--python", executable, "--constraint", constraints,
                     "--requirement", checkout / "requirements.txt"],
                    deadline, log=log, stage="使用 uv 快速安装 ComfyUI Python 依赖",
                )
                uv_installed = True
            except RuntimeFailure as error:
                if error.kind in ("timeout", "setup_cancelled"):
                    raise
        if not uv_installed:
            pip = [*installer, "install", "--disable-pip-version-check", "--no-input", "--timeout", "15", "--retries", "1", "--cache-dir", cache / "pip", "--constraint", constraints]
            if wheelhouse:
                pip.extend(["--no-index", "--find-links", wheelhouse])
            for attempt in range(2):
                try:
                    command([*pip, "--requirement", checkout / "requirements.txt"], deadline, log=log,
                            stage="安装 ComfyUI Python 依赖")
                    break
                except RuntimeFailure:
                    if attempt or wheelhouse or config.get("offline"):
                        raise
                    time.sleep(remaining(deadline, 2.0))
        command([executable, "-c", "import torch, torchvision, av, aiohttp, safetensors"], within(deadline, 35),
                log=log, stage="导入 ComfyUI Python 依赖")
        write_json(receipt, identity)
        return checkout, executable, False


def prepare_custom_nodes(config, cache, run_root, executable, deadline):
    """Clone and link SHA-pinned allowlisted custom nodes into run_root/custom_nodes."""
    nodes = config.get("custom_nodes") or []
    if not nodes:
        return []
    cn_cache = cache / "custom_nodes"
    cn_cache.mkdir(parents=True, exist_ok=True)
    cn_stage = run_root / "custom_nodes"
    cn_stage.mkdir(parents=True, exist_ok=True)
    installed = []
    with (run_root / "bootstrap.log").open("a", encoding="utf-8") as log:
        for entry in nodes:
            if not isinstance(entry, dict):
                raise RuntimeFailure("configuration", "自定义节点条目必须是对象。")
            name = str(entry.get("name") or "")
            repo = str(entry.get("repo") or "")
            revision = str(entry.get("revision") or "")
            if not CUSTOM_NODE_NAME.fullmatch(name) or not GIT_SHA.fullmatch(revision):
                raise RuntimeFailure("configuration", f"自定义节点 {name!r} 缺少合法名称或 40 位 Git SHA。")
            parsed = urlparse(repo)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise RuntimeFailure("configuration", f"自定义节点 {name!r} 仓库地址须为无凭据 HTTPS。")
            verify_public_resolution(repo)
            checkout = cn_cache / f"{name}-{revision[:16]}"
            with file_lock(cn_cache / f"{name}-{revision[:16]}.lock", deadline):
                if not checkout.is_dir() or not (checkout / ".git").exists():
                    staging = cn_cache / f"{name}-{config['job_id']}"
                    if staging.exists():
                        shutil.rmtree(staging)
                    staging.mkdir(parents=True, exist_ok=True)
                    try:
                        command(["git", "init", "--quiet", staging], deadline, log=log)
                        command(["git", "fetch", "--quiet", "--depth=1", repo, revision], deadline, cwd=staging, log=log)
                        command(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], deadline, cwd=staging, log=log)
                        staging.replace(checkout)
                    finally:
                        if staging.exists():
                            shutil.rmtree(staging)
                head = command(["git", "rev-parse", "HEAD"], deadline, cwd=checkout)
                if head != revision:
                    raise RuntimeFailure("environment", f"自定义节点 {name} 缓存版本与固定 SHA 不一致。")
                req_file = checkout / "requirements.txt"
                marker = checkout / ".deps-ready.json"
                if entry.get("install_requirements", True) and req_file.is_file():
                    req_sha = digest(req_file, deadline)
                    if read_json(marker) != {"python": str(executable), "req_sha": req_sha}:
                        uv_bin = shutil.which("uv")
                        if uv_bin:
                            try:
                                command([uv_bin, "pip", "install", "--python", executable, "-r", req_file],
                                        deadline, log=log, stage=f"安装自定义节点依赖 {name}")
                            except RuntimeFailure:
                                command([executable, "-m", "pip", "install", "--disable-pip-version-check",
                                         "--no-input", "-r", req_file], deadline, log=log, stage=f"安装自定义节点依赖 {name}")
                        else:
                            command([executable, "-m", "pip", "install", "--disable-pip-version-check",
                                     "--no-input", "-r", req_file], deadline, log=log, stage=f"安装自定义节点依赖 {name}")
                        write_json(marker, {"python": str(executable), "req_sha": req_sha})
            dest = cn_stage / name
            if dest.is_symlink():
                if dest.resolve() != checkout.resolve():
                    dest.unlink()
                    dest.symlink_to(checkout)
            elif not dest.exists():
                dest.symlink_to(checkout)
            installed.append(f"{name}@{revision[:12]}")
    return installed


def local_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def request_json(port, method, route, deadline, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(f"http://127.0.0.1:{port}{route}", data, {"Content-Type": "application/json"}, method=method)
    with build_opener(ProxyHandler({})).open(request, timeout=remaining(deadline, 5)) as response:
        return json.load(response)


def graph_for_output(graph, selected):
    if not isinstance(graph, dict) or not isinstance(graph.get(selected), dict) or graph[selected].get("class_type") != "SaveVideo":
        raise RuntimeFailure("graph", "指定输出节点须是 ComfyUI SaveVideo。")
    compiled = {}
    pending = [selected]
    while pending:
        node_id = pending.pop()
        if node_id in compiled:
            continue
        node = graph[node_id]
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict) or not isinstance(node.get("class_type"), str):
            raise RuntimeFailure("graph", f"节点 {node_id} 缺少 class_type 或 inputs。")
        compiled[node_id] = {**node, "inputs": dict(node["inputs"])}
        for item in node["inputs"].values():
            if isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], int) and item[0] in graph:
                pending.append(item[0])
    return compiled


def log_excerpt(path):
    with path.open("rb") as log:
        log.seek(max(0, log.seek(0, os.SEEK_END) - 1400))
        tail = log.read().decode("utf-8", errors="replace")
    tail = re.sub(r"https?://\S+|(?i:bearer\s+\S+)", "[已隐藏]", tail)
    return " ".join(tail.split())[-700:]


def find_output(history, selected, output_dir):
    status = history.get("status", {})
    if status.get("status_str") == "error":
        messages = status.get("messages", [])
        for kind, details in reversed(messages):
            if kind == "execution_error" and isinstance(details, dict):
                raise RuntimeFailure("generation", f"ComfyUI 节点 {details.get('node_id', '?')} 执行失败（{details.get('exception_type', 'error')}）。")
        raise RuntimeFailure("generation", "ComfyUI 视频工作流执行失败。")
    if not status.get("completed"):
        return None
    outputs = history.get("outputs", {}).get(selected, {})
    paths = []
    for entries in outputs.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "output":
                continue
            name = safe_name(entry.get("filename", ""))
            if not name.lower().endswith(".mp4"):
                continue
            folder = entry.get("subfolder", "")
            candidate = rooted(output_dir, f"{folder}/{name}" if folder else name)
            if candidate.is_file() and candidate not in paths:
                paths.append(candidate)
    if len(paths) != 1:
        raise RuntimeFailure("artifact", "选定的视频保存节点必须产出一个 MP4 文件。")
    return paths[0]


def validate_mp4(path, deadline):
    """Read ISO-BMFF top-level boxes and use ffprobe when installed."""
    size = path.stat().st_size
    kinds = set()
    with path.open("rb") as file:
        position = 0
        while position < size:
            remaining(deadline)
            file.seek(position)
            header = file.read(8)
            if len(header) != 8:
                break
            box_size, kind = struct.unpack(">I4s", header)
            header_length = 8
            if box_size == 1:
                extended = file.read(8)
                if len(extended) != 8:
                    break
                box_size = struct.unpack(">Q", extended)[0]
                header_length = 16
            elif box_size == 0:
                box_size = size - position
            if box_size < header_length or position + box_size > size:
                break
            if box_size > header_length:
                kinds.add(kind)
            position += box_size
    if position != size or not {b"ftyp", b"moov", b"mdat"} <= kinds:
        raise RuntimeFailure("artifact", "成片 MP4 缺少完整的容器结构。")
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        media = json.loads(command([
            ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=codec_type,width,height:format=duration", "-of", "json", path,
        ], within(deadline, 20)))
        if not media.get("streams") or float(media.get("format", {}).get("duration", 0)) <= 0:
            raise RuntimeFailure("artifact", "成片无可识别的视频流或时长。")


# Use PyAV from ComfyUI's own environment for lossless AV continuation extraction and audio removal.
MEDIA_PREP = r"""
from fractions import Fraction
from pathlib import Path
import sys
import wave

import av
import numpy as np

operation, source, target = sys.argv[1:4]
if operation == "tail":
    want_frames = None
    if sys.argv[5] == "end":
        want_frames = int(sys.argv[4])
        with av.open(source) as probe_in:
            ps = probe_in.streams.video[0]
            total = sum(1 for _ in probe_in.decode(ps))
        end = total
        start = max(0, end - want_frames)
    else:
        start, end = map(int, sys.argv[4:6])
    want_audio = len(sys.argv) > 6 and sys.argv[6] == "with_audio"
    with av.open(source) as input_video, av.open(target, "w") as output_video:
        source_stream = input_video.streams.video[0]
        stream = output_video.add_stream("libx264", rate=24, options={"preset": "ultrafast", "crf": "0"})
        stream.width, stream.height = source_stream.width, source_stream.height
        stream.pix_fmt = "yuv420p"
        count = 0
        for index, frame in enumerate(input_video.decode(source_stream)):
            if index >= end:
                break
            if index < start:
                continue
            frame.pts, frame.time_base = count, Fraction(1, 24)
            output_video.mux(stream.encode(frame))
            count += 1
        output_video.mux(stream.encode())
    if count != end - start:
        raise ValueError(f"Continuation needs {end-start} frames, got {count}")
    if want_audio:
        audio_target = Path(target).with_suffix(".wav")
        sr, ch = 48000, 2
        with av.open(source) as av_in:
            if av_in.streams.audio:
                a_stream = av_in.streams.audio[0]
                sr = a_stream.rate or 48000
                ch = 2 if (a_stream.channels or 2) >= 2 else 1
                resampler = av.AudioResampler(format="fltp", layout="stereo" if ch == 2 else "mono", rate=sr)
                chunks = []
                skip_neg = None
                for aframe in av_in.decode(a_stream):
                    t0 = (float(aframe.pts * aframe.time_base)
                          if aframe.pts is not None and aframe.time_base is not None else None)
                    for rf in resampler.resample(aframe):
                        arr = rf.to_ndarray().T
                        if skip_neg is None:
                            skip_neg = min(arr.shape[0], round(-t0 * sr)) if (t0 is not None and t0 < 0) else 0
                            if skip_neg:
                                arr = arr[skip_neg:]
                        if arr.shape[0]:
                            chunks.append(arr)
                for rf in resampler.resample(None):
                    arr = rf.to_ndarray().T
                    if arr.shape[0]:
                        chunks.append(arr)
                full = np.concatenate(chunks, axis=0) if chunks else np.zeros((0, ch), dtype=np.float32)
            else:
                full = np.zeros((0, ch), dtype=np.float32)
        s0, s1 = round(start * sr / 24), round(end * sr / 24)
        want_len = max(1, s1 - s0)
        sliced = full[s0:s1]
        if sliced.shape[0] < want_len:
            sliced = np.concatenate([sliced, np.zeros((want_len - sliced.shape[0], ch), dtype=np.float32)], axis=0)
        pcm16 = np.clip(np.round(sliced * 32767.0), -32768, 32767).astype("<i2")
        with wave.open(str(audio_target), "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())
else:
    with av.open(source) as input_video:
        if input_video.streams.audio:
            with av.open(target, "w", options={"movflags": "+faststart"}) as output_video:
                original = input_video.streams.video[0]
                stream = output_video.add_stream_from_template(original)
                for packet in input_video.demux(original):
                    if packet.dts is not None:
                        packet.stream = stream
                        output_video.mux(packet)
    clean = target if Path(target).is_file() else source
    with av.open(clean) as output_video:
        if not output_video.streams.video or output_video.streams.audio:
            raise ValueError("Silent export needs a video stream and zero audio streams")
"""


def prepare_media(executable, operation, source, target, deadline, *frame_range):
    command([executable, "-c", MEDIA_PREP, operation, source, target, *frame_range],
            within(deadline, 60), stage="artifact")


COMFY_GUARD = """
import json, os, signal, sys, time
from pathlib import Path

pid = int(sys.argv[1])
expires_epoch = float(sys.argv[2])
override_path = Path(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else None
state = Path(f'/proc/{pid}/stat')
def identity():
    return state.read_text().rsplit(') ', 1)[1].split()[19]
def effective_epoch():
    global expires_epoch
    if override_path and override_path.is_file():
        try:
            data = json.loads(override_path.read_text(encoding='utf-8'))
            raw = data.get('deadline_epoch')
            if isinstance(raw, (int, float)) and raw > 0:
                expires_epoch = float(raw)
        except Exception:
            pass
    return expires_epoch
try:
    original = identity()
    while True:
        left = effective_epoch() - time.time()
        if left <= 0:
            break
        if identity() != original:
            break
        time.sleep(min(2.0, max(0.2, left)))
    if time.time() >= effective_epoch() and identity() == original and os.getpgid(pid) == pid:
        os.killpg(pid, signal.SIGKILL)
except (FileNotFoundError, ProcessLookupError):
    pass
"""


def _workflow_item(segment):
    """Build a normalized 5-tuple (segment_id, output_node, graph, previous_tail, meta)."""
    segment_id = segment.get("id") if isinstance(segment, dict) else None
    if segment_id is not None and (not isinstance(segment_id, str) or not SEGMENT_ID.fullmatch(segment_id)):
        raise RuntimeFailure("configuration", "分段 ID 无效。")
    selected = str(segment.get("output_node"))
    meta = {k: segment[k] for k in ("audio_mode", "priority") if k in segment}
    return (segment_id, selected, graph_for_output(segment.get("graph"), selected),
            segment.get("previous_tail"), meta)


def render_workflows(config):
    if "segments" not in config:
        selected = str(config["output_node"])
        return [(None, selected, graph_for_output(config["graph"], selected), None, {})]
    segments = config["segments"]
    if not isinstance(segments, list) or not segments:
        raise RuntimeFailure("configuration", "分段工作流须是非空列表。")
    seen = set()
    workflows = []
    for segment in segments:
        segment_id = segment.get("id") if isinstance(segment, dict) else None
        if not isinstance(segment_id, str) or not SEGMENT_ID.fullmatch(segment_id) or segment_id.lower() in seen:
            raise RuntimeFailure("configuration", "分段 ID 无效或重复。")
        seen.add(segment_id.lower())
        workflows.append(_workflow_item(segment))
    return workflows


def _send_ws_frame(sock, opcode, payload=b""):
    """Send a client-masked RFC 6455 WebSocket frame (e.g. pong in reply to ping)."""
    mask = os.urandom(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + mask + masked)


def _decode_comfy_preview(payload):
    """Parse ComfyUI binary WS preview payload (event 1 = PREVIEW_IMAGE, event 4 = PREVIEW_IMAGE_WITH_METADATA)."""
    if len(payload) < 8:
        return None, None
    event_type = struct.unpack("!I", payload[0:4])[0]
    if event_type == 1:
        img_type = struct.unpack("!I", payload[4:8])[0]
        ext = "jpg" if img_type == 1 else "png" if img_type == 2 else None
        if ext:
            return ext, payload[8:]
        return None, None
    if event_type == 4:
        meta_len = struct.unpack("!I", payload[4:8])[0]
        img_start = 8 + meta_len
        if img_start < len(payload):
            raw = payload[img_start:]
            ext = "png" if raw.startswith(b"\x89PNG") else "jpg" if raw.startswith(b"\xff\xd8") else None
            if ext:
                return ext, raw
    return None, None


def _watch_ws_progress(port, client_id, stop_event, state, *, graph=None, preview_dir=None):
    """RFC 6455 WebSocket listener for ComfyUI progress, executing nodes, cache hits, previews & ping/pong."""
    node_types = {str(k): v.get("class_type", "") for k, v in (graph or {}).items() if isinstance(v, dict)}
    frag_opcode = None
    frag_buf = bytearray()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET /ws?clientId={client_id} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf and not stop_event.is_set():
                chunk = sock.recv(4096)
                if not chunk:
                    return
                buf += chunk
            _, _, rest = buf.partition(b"\r\n\r\n")
            sock.settimeout(1.0)
            while not stop_event.is_set():
                while len(rest) < 2:
                    try:
                        chunk = sock.recv(4096)
                    except TimeoutError:
                        if stop_event.is_set():
                            return
                        continue
                    if not chunk:
                        return
                    rest += chunk
                fin = (rest[0] & 0x80) != 0
                opcode = rest[0] & 0x0F
                masked = (rest[1] & 0x80) != 0
                length = rest[1] & 0x7F
                offset = 2
                if length == 126:
                    while len(rest) < offset + 2:
                        rest += sock.recv(4096)
                    length = struct.unpack("!H", rest[offset:offset + 2])[0]
                    offset += 2
                elif length == 127:
                    while len(rest) < offset + 8:
                        rest += sock.recv(4096)
                    length = struct.unpack("!Q", rest[offset:offset + 8])[0]
                    offset += 8
                mask_len = 4 if masked else 0
                if length > 16 * 1024 * 1024:
                    return
                while len(rest) < offset + mask_len + length:
                    try:
                        chunk = sock.recv(min(65536, offset + mask_len + length - len(rest)))
                    except TimeoutError:
                        if stop_event.is_set():
                            return
                        continue
                    if not chunk:
                        return
                    rest += chunk
                raw_payload = rest[offset + mask_len:offset + mask_len + length]
                if masked:
                    mkey = rest[offset:offset + 4]
                    payload = bytes(b ^ mkey[i & 3] for i, b in enumerate(raw_payload))
                else:
                    payload = raw_payload
                rest = rest[offset + mask_len + length:]
                if opcode == 0x8:
                    return
                if opcode == 0x9:  # ping -> masked pong
                    try:
                        _send_ws_frame(sock, 0xA, payload[:125])
                    except OSError:
                        return
                    continue
                if opcode == 0xA:  # pong
                    continue
                if opcode == 0x0:
                    if frag_opcode is None:
                        continue
                    frag_buf.extend(payload)
                    if not fin:
                        continue
                    opcode = frag_opcode
                    payload = bytes(frag_buf)
                    frag_opcode = None
                    frag_buf.clear()
                elif not fin:
                    frag_opcode = opcode
                    frag_buf = bytearray(payload)
                    continue
                if opcode == 0x2 and preview_dir is not None:
                    ext, img_bytes = _decode_comfy_preview(payload)
                    if ext and img_bytes and len(img_bytes) <= 256 * 1024:
                        now_mono = time.monotonic()
                        if now_mono - float(state.get("preview_at") or 0.0) >= 2.0:
                            try:
                                out_file = Path(preview_dir) / f"latest-preview.{ext}"
                                tmp_file = out_file.with_suffix(".tmp")
                                tmp_file.write_bytes(img_bytes)
                                tmp_file.replace(out_file)
                                state["preview_path"] = str(out_file)
                                state["preview_ext"] = ext
                                state["preview_at"] = now_mono
                                state["preview_seq"] = int(state.get("preview_seq") or 0) + 1
                                state["preview_step"] = state.get("step")
                            except OSError:
                                pass
                    continue
                if opcode == 0x1:
                    msg = json.loads(payload.decode("utf-8", errors="replace"))
                    mtype = msg.get("type")
                    data = msg.get("data") or {}
                    if mtype == "progress":
                        val, mx = data.get("value"), data.get("max")
                        if isinstance(val, int) and isinstance(mx, int) and mx > 0:
                            now_mono = time.monotonic()
                            prev_step = state.get("step")
                            state["step"] = val
                            state["max_steps"] = mx
                            if val != prev_step:
                                state["step_mono"] = now_mono
                                history = state.setdefault("step_timestamps", {})
                                history.setdefault(val, now_mono)
                    elif mtype == "progress_state":
                        nodes_map = data.get("nodes") or {}
                        for nid, ninfo in nodes_map.items():
                            if isinstance(ninfo, dict) and ninfo.get("state") == "running":
                                state["executing_node"] = str(nid)
                                state["executing_node_type"] = node_types.get(str(nid), "")
                                val, mx = ninfo.get("value"), ninfo.get("max")
                                if isinstance(val, (int, float)) and isinstance(mx, (int, float)) and mx > 0:
                                    iv, im = int(val), int(mx)
                                    prev_step = state.get("step")
                                    state["step"] = iv
                                    state["max_steps"] = im
                                    if iv != prev_step and iv >= 1:
                                        now_mono = time.monotonic()
                                        state["step_mono"] = now_mono
                                        state.setdefault("step_timestamps", {}).setdefault(iv, now_mono)
                                break
                    elif mtype == "executing":
                        nid = data.get("node")
                        if nid is None:
                            state["executing_done"] = True
                        else:
                            nid_s = str(nid)
                            if state.get("executing_node") != nid_s:
                                state["executing_node"] = nid_s
                                state["executing_node_type"] = node_types.get(nid_s, "")
                                state["node_changed_at"] = time.monotonic()
                    elif mtype == "execution_cached":
                        cached = data.get("nodes")
                        if isinstance(cached, list):
                            state["cached_node_count"] = len(cached)
                    elif mtype == "execution_interrupted":
                        state["ws_interrupted"] = True
                    elif mtype == "status":
                        rem = ((data.get("status") or {}).get("exec_info") or {}).get("queue_remaining")
                        if isinstance(rem, int):
                            state["queue_remaining"] = rem
    except (OSError, ValueError, RuntimeError):
        return


def _proc_start_ticks(pid):
    try:
        stat = Path(f"/proc/{int(pid)}/stat")
        if stat.is_file():
            return stat.read_text(encoding="utf-8").rsplit(") ", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        pass
    return None


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _comfy_interrupt_and_clear(port):
    """Best-effort immediate ComfyUI sampling interrupt + queue clear without killing the server."""
    short = time.monotonic() + 5.0
    for route, body in (("/interrupt", {}), ("/queue", {"clear": True})):
        try:
            request_json(port, "POST", route, short, body)
        except Exception:
            pass


def _fetch_system_stats(port):
    """Best-effort compact telemetry from ComfyUI GET /system_stats."""
    try:
        raw = request_json(port, "GET", "/system_stats", time.monotonic() + 3.0)
        if not isinstance(raw, dict):
            return None
        sys_info = raw.get("system") or {}
        devs = raw.get("devices") or []
        out = {}
        if sys_info.get("comfyui_version"):
            out["comfyui_version"] = str(sys_info["comfyui_version"])
        if sys_info.get("pytorch_version"):
            out["pytorch_version"] = str(sys_info["pytorch_version"])
        if isinstance(sys_info.get("ram_total"), (int, float)) and sys_info["ram_total"] > 0:
            rt = float(sys_info["ram_total"]) / 1024**3
            rf = float(sys_info.get("ram_free") or 0.0) / 1024**3
            out["ram_total_gib"] = round(rt, 2)
            out["ram_free_gib"] = round(rf, 2)
        if devs and isinstance(devs[0], dict):
            d0 = devs[0]
            vt = float(d0.get("vram_total") or 0.0) / 1024**3
            vf = float(d0.get("vram_free") or 0.0) / 1024**3
            if vt > 0:
                out["vram_total_gib"] = round(vt, 2)
                out["vram_free_gib"] = round(vf, 2)
                out["vram_used_gib"] = round(max(0.0, vt - vf), 2)
        return out or None
    except Exception:
        return None


def _build_comfy_args(executable, checkout, run_root, port, config):
    """Build ComfyUI CLI arguments honoring validated comfy_options and allowlisted custom_nodes."""
    opts = config.get("comfy_options") if isinstance(config.get("comfy_options"), dict) else {}
    args = [
        executable, checkout / "main.py",
        "--base-directory", run_root,
        "--listen", "127.0.0.1",
        "--port", str(port),
        "--offline", "--disable-metadata", "--disable-assets",
    ]
    if not (config.get("custom_nodes") or []):
        args.append("--disable-all-custom-nodes")
    preview = str(opts.get("preview_method") or "latent2rgb").lower()
    if preview in ("latent2rgb", "taesd", "auto"):
        args.extend(["--preview-method", preview])
    vram_mode = str(opts.get("vram_mode") or "auto").lower()
    vram_flag = {
        "gpu_only": "--gpu-only", "highvram": "--highvram", "normalvram": "--normalvram",
        "lowvram": "--lowvram", "novram": "--novram", "cpu": "--cpu",
    }.get(vram_mode)
    if vram_flag:
        args.append(vram_flag)
    reserve = opts.get("reserve_vram_gib")
    if isinstance(reserve, (int, float)) and 0 < float(reserve) <= 64:
        args.extend(["--reserve-vram", f"{float(reserve):.2f}"])
    if opts.get("async_offload"):
        args.append("--async-offload")
    cache_lru = opts.get("cache_lru")
    if type(cache_lru) is int and 1 <= cache_lru <= 256:
        args.extend(["--cache-lru", str(cache_lru)])
    fast = opts.get("fast")
    if fast is True:
        args.append("--fast")
    elif isinstance(fast, list) and fast:
        allowed_fast = {"fp16_accumulation", "fp8_matrix_mult", "cublas_ops", "autotune", "pinned_memory", "dynamic_vram"}
        tokens = [str(t) for t in fast if str(t) in allowed_fast]
        if tokens:
            args.extend(["--fast", *tokens])
    attn = str(opts.get("attention") or "auto").lower()
    attn_flag = {
        "pytorch": "--use-pytorch-cross-attention",
        "flash": "--use-flash-attention",
        "sage": "--use-sage-attention",
        "quad": "--use-quad-cross-attention",
        "split": "--use-split-cross-attention",
    }.get(attn)
    if attn_flag:
        args.append(attn_flag)
    if opts.get("force_fp8_unet"):
        args.append("--fp8_e4m3fn-unet")
    if opts.get("force_fp8_text_enc"):
        args.append("--fp8_e4m3fn-text-enc")
    return args


def _comfy_launch_signature(config, custom_node_tags):
    opts = config.get("comfy_options") if isinstance(config.get("comfy_options"), dict) else {}
    return hashlib.sha256(json.dumps({
        "repo": _comfy_repository_url(config),
        "rev": config.get("comfy_revision"),
        "opts": {k: opts.get(k) for k in sorted(opts)},
        "nodes": sorted(custom_node_tags),
    }, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def _consume_control_interrupt(control_path, port=None, expected_nonce=None, *, queue_state=None):
    """Check /content/<job_id>/control.json for interrupt, replace, skip_segment, or live queue ops."""
    if not control_path or not control_path.is_file():
        return None
    data = read_json(control_path)
    if not isinstance(data, dict):
        return None
    action = data.get("action")
    if action not in ("interrupt", "replace", "skip_segment", "append_segments", "delete_segments"):
        return None
    target_nonce = data.get("target_nonce")
    if target_nonce and expected_nonce and target_nonce != expected_nonce:
        return None
    req_id = str(data.get("request_id") or "")
    if action in ("append_segments", "delete_segments"):
        if queue_state is None:
            return None
        if action == "append_segments":
            segs = data.get("segments")
            if isinstance(segs, list) and segs:
                queue_state.setdefault("append", []).extend(segs)
        else:
            ids = data.get("segment_ids")
            if isinstance(ids, list) and ids:
                queue_state.setdefault("delete", set()).update(str(x) for x in ids)
        queue_state.setdefault("applied_ids", []).append(req_id)
        try:
            control_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    keep_comfy = bool(data.get("keep_comfy", True))
    if port is not None:
        _comfy_interrupt_and_clear(port)
    try:
        control_path.unlink(missing_ok=True)
    except OSError:
        pass
    return {"request_id": req_id, "action": action, "keep_comfy": keep_comfy}


def _try_reuse_warm_comfy(run_root, deadline, setup_deadline, *, expected_sig=None,
                          unload_models=False, free_memory=False):
    """Attach to a running warm ComfyUI process if PID, start ticks, launch signature and /object_info match.

    Preserves ComfyUI's DAG node execution cache by default (does NOT call /free free_memory=True) unless
    unload_models or free_memory is explicitly requested (e.g. cross-card/cross-variant weight swap).
    """
    server_file = run_root / "comfy-server.json"
    if not server_file.is_file():
        return None
    meta = read_json(server_file)
    if not isinstance(meta, dict):
        return None
    pid = meta.get("pid")
    port = meta.get("port")
    expected_ticks = meta.get("start_ticks")
    if type(pid) is not int or type(port) is not int or pid <= 0 or not (1024 <= port <= 65535):
        return None
    if not _pid_alive(pid):
        server_file.unlink(missing_ok=True)
        return None
    cur_ticks = _proc_start_ticks(pid)
    if expected_ticks is not None and cur_ticks is not None and cur_ticks != expected_ticks:
        server_file.unlink(missing_ok=True)
        return None
    if expected_sig and meta.get("launch_sig") and meta.get("launch_sig") != expected_sig:
        # Launch flags or custom_nodes changed: stop old ComfyUI cleanly so the new one binds cleanly.
        try:
            if hasattr(os, "killpg"):
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        time.sleep(1.0)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        server_file.unlink(missing_ok=True)
        return None
    # Refresh COMFY_GUARD deadline file immediately so reused server stays alive for the new round.
    if isinstance(deadline, LiveDeadline) and deadline.override_path:
        try:
            tmp = deadline.override_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"deadline_epoch": deadline.effective_epoch()}), encoding="utf-8")
            tmp.replace(deadline.override_path)
        except OSError:
            pass
    try:
        info = request_json(port, "GET", "/object_info", min(within(setup_deadline, 10), time.monotonic() + 10))
    except Exception:
        return None
    try:
        short = time.monotonic() + 5.0
        request_json(port, "POST", "/queue", short, {"clear": True})
        if unload_models or free_memory:
            request_json(port, "POST", "/free", short, {
                "unload_models": bool(unload_models), "free_memory": bool(free_memory or unload_models),
            })
    except Exception:
        pass
    return {"pid": pid, "port": port, "info": info, "start_ticks": cur_ticks, "unloaded_models": bool(unload_models)}


def render_prompt(config, segment_fields, graph, selected, port, process, output, log_path, deadline,
                  control_path=None, comfy_pid=None, *, front=False, preview_dir=None, queue_state=None):
    client_id = uuid.uuid4().hex
    progress_state = {}
    stop_ws = Event()
    ws_thread = Thread(
        target=_watch_ws_progress,
        args=(port, client_id, stop_ws, progress_state),
        kwargs={"graph": graph, "preview_dir": preview_dir},
        daemon=True,
    )
    ws_thread.start()
    try:
        ctrl = _consume_control_interrupt(control_path, port=port, expected_nonce=config.get("nonce"),
                                          queue_state=queue_state)
        if ctrl:
            if ctrl["action"] == "skip_segment":
                emit(config, "segment_skipped", request_id=ctrl["request_id"], **segment_fields)
                raise SegmentSkipped(ctrl["request_id"])
            emit(config, "generation_interrupted", **ctrl, **segment_fields)
            raise GenerationInterrupted(ctrl["request_id"], ctrl["action"], ctrl["keep_comfy"])
        try:
            body = {"prompt": graph, "client_id": client_id}
            if front:
                body["front"] = True
            submitted = request_json(port, "POST", "/prompt", deadline, body)
        except HTTPError as error:
            try:
                details = json.loads(error.read(65536))
                problem_nodes = sorted(details.get("node_errors", {}))
                error_kind = details.get("error", {}).get("type", "unknown")
            except (ValueError, TypeError, AttributeError):
                problem_nodes, error_kind = [], "unknown"
            raise RuntimeFailure("graph", f"ComfyUI 校验拒绝 HTTP {error.code}，类型 {error_kind}，节点 {', '.join(problem_nodes) or '未知'}。") from error
        prompt_id = submitted.get("prompt_id", "")
        if not re.fullmatch(r"[0-9a-f-]{36}", prompt_id):
            raise RuntimeFailure("graph", "ComfyUI 未返回明确的工作流任务 ID。")
        emit(config, "sampling", prompt_id=prompt_id, **segment_fields)
        started_at = time.monotonic()
        last_heartbeat = started_at
        last_stats_at = 0.0
        cached_stats = None
        last_emitted_step = None
        last_emitted_node = None
        last_preview_seq = 0
        while True:
            ctrl = _consume_control_interrupt(control_path, port=port, expected_nonce=config.get("nonce"),
                                              queue_state=queue_state)
            if ctrl:
                if ctrl["action"] == "skip_segment":
                    emit(config, "segment_skipped", prompt_id=prompt_id, request_id=ctrl["request_id"], **segment_fields)
                    raise SegmentSkipped(ctrl["request_id"])
                emit(config, "generation_interrupted", prompt_id=prompt_id, **ctrl, **segment_fields)
                raise GenerationInterrupted(ctrl["request_id"], ctrl["action"], ctrl["keep_comfy"])
            if process is not None and process.poll() is not None:
                raise RuntimeFailure("generation", f"ComfyUI 在采样时提前退出。{log_excerpt(log_path)}")
            if process is None and comfy_pid is not None and not _pid_alive(comfy_pid):
                raise RuntimeFailure("generation", f"复用的 ComfyUI 进程在采样时提前退出。{log_excerpt(log_path)}")
            try:
                response = request_json(port, "GET", "/history/" + prompt_id, deadline)
                result = find_output(response.get(prompt_id, {}), selected, output)
                if result:
                    return result
            except RuntimeFailure:
                ctrl = _consume_control_interrupt(control_path, port=port, expected_nonce=config.get("nonce"))
                if ctrl:
                    if ctrl["action"] == "skip_segment":
                        emit(config, "segment_skipped", prompt_id=prompt_id, request_id=ctrl["request_id"], **segment_fields)
                        raise SegmentSkipped(ctrl["request_id"])
                    emit(config, "generation_interrupted", prompt_id=prompt_id, **ctrl, **segment_fields)
                    raise GenerationInterrupted(ctrl["request_id"], ctrl["action"], ctrl["keep_comfy"])
                raise
            except (URLError, TimeoutError, ConnectionError):
                pass
            now = time.monotonic()
            # Emit compact inline preview when a new WS binary preview frame arrives.
            p_seq = int(progress_state.get("preview_seq") or 0)
            if p_seq > last_preview_seq and progress_state.get("preview_path"):
                last_preview_seq = p_seq
                try:
                    p_file = Path(progress_state["preview_path"])
                    p_ext = str(progress_state.get("preview_ext") or "jpg")
                    raw = p_file.read_bytes()
                    b64 = base64.b64encode(raw).decode("ascii")
                    p_extra = {"ext": p_ext, "step": progress_state.get("preview_step")}
                    if len(b64) <= MAX_INLINE_PREVIEW_B64:
                        p_extra["preview_b64"] = b64
                    else:
                        p_extra["preview_file"] = p_file.name
                    emit(config, "preview_ready", **p_extra, **segment_fields)
                except OSError:
                    pass
            cur_step = progress_state.get("step")
            cur_node = progress_state.get("executing_node")
            step_changed = isinstance(cur_step, int) and cur_step != last_emitted_step and (now - last_heartbeat >= 5.0)
            node_changed = cur_node is not None and cur_node != last_emitted_node and (now - last_heartbeat >= 1.5)
            if now - last_heartbeat >= 30 or step_changed or node_changed:
                if now - last_stats_at >= 30.0:
                    cached_stats = _fetch_system_stats(port) or cached_stats
                    last_stats_at = now
                extra = {k: progress_state[k] for k in ("step", "max_steps", "executing_node",
                                                        "executing_node_type", "cached_node_count",
                                                        "queue_remaining") if k in progress_state}
                if cached_stats:
                    extra["system_stats"] = cached_stats
                step_mono = progress_state.get("step_mono")
                if isinstance(step_mono, float) and step_mono >= started_at:
                    extra["step_elapsed_seconds"] = round(step_mono - started_at, 2)
                step_hist = progress_state.get("step_timestamps")
                if isinstance(step_hist, dict) and step_hist:
                    extra["step_times"] = [
                        [s, round(max(0.0, t - started_at), 2)]
                        for s, t in sorted(step_hist.items()) if isinstance(s, int) and s >= 1
                    ][-64:]
                emit(config, "sampling_heartbeat", elapsed_seconds=int(now - started_at), **extra, **segment_fields)
                last_heartbeat = now
                if isinstance(cur_step, int):
                    last_emitted_step = cur_step
                if cur_node is not None:
                    last_emitted_node = cur_node
            time.sleep(remaining(deadline, 0.5))
    finally:
        stop_ws.set()


def parse_lora_log_diagnostics(log_path, offset=0):
    """Inspect newly written ComfyUI log lines for unloaded LoRA keys."""
    try:
        with Path(log_path).open("r", encoding="utf-8", errors="replace") as stream:
            if offset > 0:
                stream.seek(offset)
            text = stream.read()
    except OSError:
        return None
    unloaded = []
    for line in text.splitlines():
        if "lora key not loaded" in line.lower():
            _, _, key = line.partition(":")
            key_text = key.strip() or line.strip()
            unloaded.append(key_text)
    if not unloaded:
        return None
    return {
        "unloaded_key_count": len(unloaded),
        "sample_unloaded_keys": unloaded[:8],
        "has_audio_head_keys": any("audio_patch_proj" in k or "audio_out" in k for k in unloaded),
    }


def render(config, checkout, executable, run_root, device, setup_deadline, deadline, *, custom_node_tags=()):
    workflows = list(render_workflows(config))
    output = run_root / "output"
    log_path = run_root / "comfy.log"
    control_path = run_root / "control.json"
    server_file = run_root / "comfy-server.json"
    if control_path.is_file():
        stale_ctrl = read_json(control_path)
        stale_nonce = stale_ctrl.get("target_nonce") if isinstance(stale_ctrl, dict) else None
        if stale_nonce and config.get("nonce") and stale_nonce != config.get("nonce"):
            control_path.unlink(missing_ok=True)
    output.mkdir(exist_ok=True)
    (run_root / "user").mkdir(exist_ok=True)
    (run_root / "models").mkdir(exist_ok=True)
    # Remove stale deliverables & continuation tails from previous warm-VM rounds before starting a new round.
    for stale in list(output.glob("deliverable*.mp4")):
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass
    input_dir = run_root / "input"
    if input_dir.is_dir():
        for stale in list(input_dir.glob("continuation-tail-*")):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
    launch_sig = _comfy_launch_signature(config, custom_node_tags)
    reused = _try_reuse_warm_comfy(
        run_root, deadline, setup_deadline,
        expected_sig=launch_sig,
        unload_models=bool(config.get("unload_models_before_render", False)),
        free_memory=bool(config.get("free_memory_before_render", False)),
    )
    process = None
    guard = None
    reaped = True
    keep_comfy_alive = bool(config.get("keep_runtime_alive", False))
    comfy_pid = None
    if reused is not None:
        port = reused["port"]
        info = reused["info"]
        comfy_pid = reused["pid"]
        emit(config, "comfy_reused", port=port, pid=comfy_pid,
             unloaded_models=reused.get("unloaded_models", False))
        log_mode = "a"
    else:
        port = local_port()
        log_mode = "w"
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": device, "PYTHONUNBUFFERED": "1"}
    args = _build_comfy_args(executable, checkout, run_root, port, config)
    with log_path.open(log_mode, encoding="utf-8") as log:
        if reused is None:
            process = subprocess.Popen(
                [str(arg) for arg in args], cwd=checkout, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, env=env, start_new_session=True,
            )
            comfy_pid = process.pid
        try:
            if reused is None:
                guard_epoch = deadline.effective_epoch() if isinstance(deadline, LiveDeadline) else (time.time() + max(0.0, deadline - time.monotonic()))
                override_arg = str(deadline.override_path) if isinstance(deadline, LiveDeadline) and deadline.override_path else ""
                guard = subprocess.Popen([sys.executable, "-c", COMFY_GUARD, str(process.pid), str(guard_epoch), override_arg],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
                while True:
                    ctrl = _consume_control_interrupt(control_path, port=None, expected_nonce=config.get("nonce"))
                    if ctrl:
                        emit(config, "generation_interrupted", **ctrl)
                        raise GenerationInterrupted(ctrl["request_id"], ctrl["action"], ctrl["keep_comfy"])
                    if process.poll() is not None:
                        raise RuntimeFailure("environment", f"ComfyUI 未能启动。{log_excerpt(log_path)}")
                    try:
                        info = request_json(port, "GET", "/object_info", setup_deadline)
                        break
                    except (URLError, TimeoutError, ConnectionError):
                        time.sleep(remaining(setup_deadline, 0.5))
                try:
                    server_file.write_text(json.dumps({
                        "pid": process.pid, "port": port, "start_ticks": _proc_start_ticks(process.pid),
                        "launch_sig": launch_sig, "comfy_revision": config.get("comfy_revision"),
                        "comfy_repository": _comfy_repository_url(config),
                    }), encoding="utf-8")
                except OSError:
                    pass
            node_types = {node["class_type"] for _, _, graph, _, _ in workflows for node in graph.values()}
            unsupported = sorted(node_types - info.keys())
            if unsupported:
                raise RuntimeFailure("graph", "固定 ComfyUI 环境缺少这些节点 " + ", ".join(unsupported))
            previous_output = None
            segment_outputs_map = {}
            default_mute = config.get("audio_mode") == "mute"
            queue_state = {"append": [], "delete": set(), "applied_ids": []}
            wf_idx = 0
            while wf_idx < len(workflows):
                # Drain any live append_segments / delete_segments queue ops queued while previous segment ran.
                _consume_control_interrupt(control_path, port=None, expected_nonce=config.get("nonce"),
                                           queue_state=queue_state)
                if queue_state["append"]:
                    for raw_seg in queue_state["append"]:
                        item_wf = _workflow_item(raw_seg)
                        extra_missing = sorted({n["class_type"] for n in item_wf[2].values()} - info.keys())
                        if extra_missing:
                            raise RuntimeFailure("graph", "追加分段缺少这些节点 " + ", ".join(extra_missing))
                        workflows.append(item_wf)
                    emit(config, "queue_appended", count=len(queue_state["append"]), total=len(workflows))
                    queue_state["append"].clear()
                segment_id, selected, graph, tail, seg_meta = workflows[wf_idx]
                wf_idx += 1
                if segment_id is not None and segment_id in queue_state["delete"]:
                    queue_state["delete"].discard(segment_id)
                    emit(config, "segment_deleted", segment_id=segment_id)
                    continue
                segment_fields = {} if segment_id is None else {"segment_id": segment_id}
                seg_mute = (seg_meta.get("audio_mode") == "mute") if "audio_mode" in seg_meta else default_mute
                ctrl = _consume_control_interrupt(control_path, port=port, expected_nonce=config.get("nonce"),
                                                  queue_state=queue_state)
                if ctrl:
                    if ctrl["action"] == "skip_segment":
                        emit(config, "segment_skipped", request_id=ctrl["request_id"], **segment_fields)
                        continue
                    emit(config, "generation_interrupted", **ctrl, **segment_fields)
                    raise GenerationInterrupted(ctrl["request_id"], ctrl["action"], ctrl["keep_comfy"])
                if tail is not None:
                    tail_src_spec = tail.get("source")
                    if isinstance(tail_src_spec, str) and tail_src_spec.startswith("segment:"):
                        ref_sid = tail_src_spec.split(":", 1)[1]
                        tail_source = segment_outputs_map.get(ref_sid)
                        if tail_source is None:
                            candidate_on_disk = run_root / f"video-{safe_name(ref_sid)}.mp4"
                            tail_source = candidate_on_disk if candidate_on_disk.is_file() else None
                    elif isinstance(tail_src_spec, str) and tail_src_spec.startswith("input:"):
                        tail_source = rooted(run_root / "input", safe_name(tail_src_spec.split(":", 1)[1]))
                    elif isinstance(tail_src_spec, str) and tail_src_spec.startswith("file:"):
                        tail_source = run_root / safe_name(tail_src_spec.split(":", 1)[1])
                    else:
                        tail_source = previous_output
                    if tail_source is None or not Path(tail_source).is_file():
                        raise RuntimeFailure("configuration", f"续接分段缺少前序或指定的源视频（{tail_src_spec or 'previous_output'}）。")
                    end = tail.get("end_frame")
                    want_frames = int(tail["frames"])
                    target = run_root / "input" / safe_name(tail["file"])
                    include_audio = bool(tail.get("include_audio", not seg_mute))
                    if end == "end" or end is None:
                        prepare_media(executable, "tail", tail_source, target, deadline,
                                      want_frames, "end", "with_audio" if include_audio else "video_only")
                        emit(config, "continuation_ready", frames=want_frames, end_frame="end",
                             source=tail_src_spec or "previous_output", include_audio=include_audio, **segment_fields)
                    else:
                        start = int(end) - want_frames
                        prepare_media(executable, "tail", tail_source, target, deadline,
                                      start, int(end), "with_audio" if include_audio else "video_only")
                        emit(config, "continuation_ready", start_frame=start, end_frame=int(end),
                             source=tail_src_spec or "previous_output", include_audio=include_audio, **segment_fields)
                log.flush()
                log_offset = log_path.stat().st_size if log_path.is_file() else 0
                try:
                    source = render_prompt(
                        config, segment_fields, graph, selected, port, process, output, log_path, deadline,
                        control_path=control_path, comfy_pid=comfy_pid,
                        front=(seg_meta.get("priority") == "front"),
                        preview_dir=run_root,
                        queue_state=queue_state,
                    )
                except SegmentSkipped:
                    # Wait briefly for ComfyUI to unwind the interrupted step before launching the next segment.
                    continue
                log.flush()
                lora_diag = parse_lora_log_diagnostics(log_path, log_offset)
                if lora_diag:
                    segment_fields["lora_diagnostics"] = lora_diag
                if seg_mute:
                    silent = source.with_name(source.stem + "-muted.mp4")
                    prepare_media(executable, "mute", source, silent, deadline)
                    if silent.is_file():
                        silent.replace(source)
                    segment_fields["audio_tracks"] = 0
                validate_mp4(source, deadline)
                sha = digest(source, deadline)
                size = source.stat().st_size
                filename = "video.mp4" if segment_id is None else f"video-{segment_id}.mp4"
                previous_output = source.replace(run_root / filename)
                if segment_id is not None:
                    segment_outputs_map[segment_id] = previous_output
                emit(config, "output_ready", sha256=sha, size_bytes=size, **segment_fields)
        except GenerationInterrupted as exc:
            keep_comfy_alive = bool(exc.keep_comfy)
        except BaseException:
            keep_comfy_alive = False
            raise
        finally:
            alive_now = (process.poll() is None) if process is not None else (comfy_pid is not None and _pid_alive(comfy_pid))
            if keep_comfy_alive and alive_now and server_file.is_file():
                _comfy_interrupt_and_clear(port)
                emit(config, "comfy_kept_warm", port=port, pid=comfy_pid)
            else:
                try:
                    if process is not None:
                        reaped = kill_group(process)
                    elif comfy_pid is not None and _pid_alive(comfy_pid):
                        try:
                            if hasattr(os, "killpg"):
                                os.killpg(os.getpgid(comfy_pid), signal.SIGKILL)
                            else:
                                os.kill(comfy_pid, signal.SIGKILL)
                        except OSError:
                            try:
                                os.kill(comfy_pid, signal.SIGKILL)
                            except OSError:
                                pass
                finally:
                    server_file.unlink(missing_ok=True)
                    if guard is not None:
                        if guard.poll() is None:
                            guard.terminate()
                            if not reap(guard, 3):
                                guard.kill()
                                reap(guard, 3)
                if not reaped:
                    print("cleanup: the ComfyUI process group was not reaped after SIGKILL", flush=True)


def run(config):
    name = config["job_id"]
    if not JOB_NAME.fullmatch(name):
        raise RuntimeFailure("configuration", "运行任务 ID 无效。")
    prepare_only = config.get("prepare_only", False)
    if type(prepare_only) is not bool or (prepare_only and config.get("preflight_only")):
        raise RuntimeFailure("configuration", "准备模式须为布尔值，且与预检模式互斥。")
    timeout = int(config["timeout_seconds"])
    setup_timeout = int(config["setup_timeout_seconds"])
    if not 1 <= timeout <= 86400 or not 1 <= setup_timeout <= timeout:
        raise RuntimeFailure("configuration", "运行与准备阶段的时间预算无效。")
    started = time.monotonic()
    content_root = COLAB_CONTENT_ROOT
    run_root = content_root / name
    deadline_epoch = float(config.get("deadline_epoch") or (time.time() + timeout))
    deadline = LiveDeadline(deadline_epoch, override_path=run_root / "deadline-override.json")
    if config.get("preflight_only"):
        setup_timeout = min(setup_timeout, 30)
    setup_deadline = SetupBudget(started + setup_timeout)
    device = verify_gpu(config, setup_deadline)
    verify_torch(device, setup_deadline)
    configured_cache = config.get("cache_dir")
    cache = Path(configured_cache or run_root / "cache")
    if not cache.is_absolute() or ".." in cache.parts or cache == Path("/"):
        raise RuntimeFailure("configuration", "缓存位置必须是规范的绝对目录。")
    if config.get("preflight_only"):
        hits = check_cache(config, cache, content_root, setup_deadline)
        emit(config, "preflight_ready", cached_asset_sha256=hits)
        return
    if run_root.is_symlink() or (run_root.exists() and not run_root.is_dir()):
        raise RuntimeFailure("configuration", "任务目录无法安全建立。")
    run_root.mkdir(exist_ok=True)
    if configured_cache and not cache.is_dir():
        raise RuntimeFailure("cache_miss", "配置的持久缓存目录未在当前运行时挂载。")
    cache.mkdir(exist_ok=True)
    inputs = run_root / "input"
    inputs.mkdir(exist_ok=True)
    if inputs.is_symlink():
        raise RuntimeFailure("configuration", "输入目录必须位于当前任务内。")
    for reference in config.get("reference_uploads", []):
        path = rooted(inputs, safe_name(reference["name"]))
        if not path.is_file() or digest(path, setup_deadline) != reference["sha256"]:
            raise RuntimeFailure("asset_integrity", "任务参考文件 SHA256 不符。")
    assets = config["assets"]
    if len({asset["path"] for asset in assets}) != len(assets):
        raise RuntimeFailure("configuration", "模型卡有重复的模型目标路径。")
    # Fast warm-reuse path: when a live ComfyUI server already exists for this job/revision and
    # the environment + already-linked assets are verified, skip redundant subprocess import probes.
    fast_warm = False
    srv_meta = read_json(run_root / "comfy-server.json") if (run_root / "comfy-server.json").is_file() else None
    if (isinstance(srv_meta, dict) and not prepare_only and not config.get("custom_nodes")
            and srv_meta.get("comfy_revision") == config.get("comfy_revision")
            and srv_meta.get("comfy_repository", COMFY_REPOSITORY) == _comfy_repository_url(config)
            and isinstance(srv_meta.get("pid"), int) and _pid_alive(srv_meta["pid"])):
        environment_cache = run_root / "runtime-env" if config.get("local_environment") else cache
        co = _comfy_checkout_dir(environment_cache, config)
        if (co / "main.py").is_file():
            envs_dir = environment_cache / "envs"
            py_hit = None
            if envs_dir.is_dir():
                for rd in sorted(envs_dir.glob("*/ready.json")):
                    cand_py = rd.parent / "venv" / "bin" / "python"
                    if cand_py.is_file():
                        py_hit = cand_py
                        break
            if py_hit is not None:
                checkout, python, cache_hit = co, py_hit, True
                fast_warm = True
                emit(config, "environment_ready", stage="environment", cache_hit=True,
                     fast_warm=True, revision=config["comfy_revision"])
                # Only prepare assets whose staged symlink does not already point to a valid cached file.
                pending_list = []
                for asset in assets:
                    rel = safe_relative(asset["path"])
                    dest = rooted(run_root / "models", rel.parent.as_posix()) / rel.name
                    if not (dest.is_symlink() and dest.is_file() and dest.resolve().is_relative_to(cache.resolve())
                            and cached_receipt(dest.resolve(), asset, dest.resolve().with_suffix(".verified.json"))):
                        pending_list.append(asset)
                if pending_list:
                    with ThreadPoolExecutor(max_workers=max(1, min(6, int(config.get("asset_workers", 3))))) as apool:
                        for fut in [apool.submit(prepare_asset, a, config, cache, run_root, setup_deadline) for a in pending_list]:
                            fut.result()
                emit(config, "assets_ready", stage="assets", count=len(assets),
                     shared_cache=bool(configured_cache), fast_warm=True)
    custom_node_tags = []
    if not fast_warm:
        workers = max(1, min(6, int(config.get("asset_workers", 3))))
        with ThreadPoolExecutor(max_workers=workers + 1) as pool:
            environment_cache = run_root / "runtime-env" if config.get("local_environment") else cache
            emit(config, "environment_setup_started", stage="environment", revision=config["comfy_revision"],
                 shared_cache=environment_cache == cache and bool(configured_cache))
            boot = pool.submit(prepare_comfy, config, environment_cache, run_root, setup_deadline)
            model_tasks = [pool.submit(prepare_asset, asset, config, cache, run_root, setup_deadline) for asset in assets]
            tasks = [boot, *model_tasks]
            pending_assets = len(model_tasks)
            if not pending_assets:
                emit(config, "assets_ready", stage="assets", count=0, shared_cache=bool(configured_cache))
            try:
                for task in as_completed(tasks):
                    stage = "environment" if task is boot else "assets"
                    try:
                        result = task.result()
                    except BaseException as failure:
                        emit(config, "setup_failed", stage=stage, error_kind=error_kind(failure))
                        raise
                    if task is boot:
                        checkout, python, cache_hit = result
                        emit(config, "environment_ready", stage=stage, cache_hit=cache_hit,
                             revision=config["comfy_revision"])
                    else:
                        pending_assets -= 1
                        if not pending_assets:
                            emit(config, "assets_ready", stage=stage, count=len(assets),
                                 shared_cache=bool(configured_cache))
            except BaseException:
                setup_deadline.cancelled.set()
                for task in tasks:
                    task.cancel()
                raise
        if config.get("custom_nodes"):
            custom_node_tags = prepare_custom_nodes(config, cache, run_root, python, setup_deadline)
            emit(config, "custom_nodes_ready", count=len(custom_node_tags), nodes=custom_node_tags)
    if prepare_only:
        emit(config, "prepared", asset_count=len(assets), environment_cache_hit=cache_hit)
        return
    render(config, checkout, python, run_root, device, setup_deadline, deadline, custom_node_tags=custom_node_tags)


def launch_detached(config):
    run_root = Path("/content") / safe_name(config["job_id"])
    run_root.mkdir(parents=True, exist_ok=True)
    runner_path = run_root / "remote_runner.py"
    log_path = run_root / "remote.log"
    exit_path = run_root / "remote.exit"
    exit_path.unlink(missing_ok=True)
    log_path.write_text("", encoding="utf-8")
    inner_code = base64.b64decode(config["_runner_b64"].encode("ascii")).decode("utf-8")
    runner_path.write_text(inner_code, encoding="utf-8")
    child_env = os.environ.copy()
    hf_tok = config.get("_hf_token")
    if isinstance(hf_tok, str) and hf_tok.strip():
        child_env["HF_TOKEN"] = hf_tok.strip()
    wrapper = (
        "import subprocess, sys\n"
        f"with open({str(log_path)!r}, 'ab', buffering=0) as log:\n"
        f"    rc = subprocess.call([sys.executable, '-u', {str(runner_path)!r}], stdout=log, stderr=log, stdin=subprocess.DEVNULL)\n"
        f"open({str(exit_path)!r}, 'w').write(str(rc))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", wrapper],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=child_env,
        start_new_session=True,
    )
    emit(config, "detached_started", pid=proc.pid)


if "CONFIG" in globals():
    try:
        if CONFIG.get("detached") and "_runner_b64" in CONFIG:
            launch_detached(CONFIG)
        else:
            run(CONFIG)
    except BaseException as failure:
        kind = error_kind(failure)
        text = str(failure) if isinstance(failure, RuntimeFailure) else kind
        extra = failure.details if isinstance(failure, RuntimeFailure) else {}
        emit(CONFIG, "failed", error_kind=kind, message=text, **extra)
        raise RuntimeError(text) from None
