"""Shared input resolution (local path / file:// / Studio Vault ID / cached HTTP(S) URL),
managed edit cache (~/.minimax-design/cache), and polite local resource defaults.

Pure stdlib at import time so every tool and CLI script can import this with ~0ms overhead.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse
from urllib.request import Request, url2pathname, urlopen

DEFAULT_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
DEFAULT_DOWNLOAD_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
CACHE_ACTIVE_GRACE_SECONDS = 120.0
RESOURCE_MODES = ("polite", "performance")

KNOWN_MEDIA_EXTS = frozenset({
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".ts",
    ".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus",
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".ass", ".ssa", ".srt", ".vtt", ".json",
})

CONTENT_TYPE_EXTS = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/flac": ".flac",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def edit_cache_root() -> Path:
    """Canonical managed cache root (~/.minimax-design/cache), keeping user project folders clean."""
    override = os.environ.get("MINIMAX_EDIT_CACHE")
    base = Path(override).expanduser() if override else (Path.home() / ".minimax-design" / "cache")
    root = base.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def edit_cache_subdir(kind: str) -> Path:
    sub = edit_cache_root() / kind
    sub.mkdir(parents=True, exist_ok=True)
    return sub


def prune_edit_cache(max_bytes: int | None = None) -> dict:
    """LRU-prune managed cache subdirectories (downloads, inspect, segments) above max_bytes."""
    limit = int(os.environ.get("MINIMAX_EDIT_CACHE_MAX_BYTES") or (max_bytes or DEFAULT_CACHE_MAX_BYTES))
    root = edit_cache_root()
    now = time.time()
    files: list[tuple[float, int, Path]] = []
    total = 0
    for kind in ("downloads", "inspect", "segments"):
        sub = root / kind
        if not sub.is_dir():
            continue
        for entry in sub.rglob("*"):
            try:
                if not entry.is_file() or entry.name.endswith((".lock", ".part", ".tmp")):
                    continue
                st = entry.stat()
            except OSError:
                continue
            total += st.st_size
            files.append((st.st_mtime, st.st_size, entry))

    removed = 0
    freed = 0
    if total > limit:
        files.sort(key=lambda item: item[0])
        for mtime, size, path in files:
            if total <= limit:
                break
            if now - mtime < CACHE_ACTIVE_GRACE_SECONDS:
                continue
            try:
                path.unlink()
                total -= size
                freed += size
                removed += 1
            except OSError:
                continue
    return {"total_bytes": total, "max_bytes": limit, "removed_files": removed, "freed_bytes": freed}


def effective_resource_mode(mode: str | None = None) -> str:
    raw = (mode or os.environ.get("MINIMAX_RESOURCE_MODE") or "polite").strip().lower()
    if raw not in RESOURCE_MODES:
        raise ValueError(f"resource_mode must be one of {RESOURCE_MODES}, got {mode!r}")
    return raw


def polite_threads(total_cores: int | None = None, mode: str | None = None) -> int:
    """Leave ~30% logical CPU headroom in 'polite' mode so foreground apps never stutter."""
    cores = max(1, int(total_cores or os.cpu_count() or 1))
    rmode = effective_resource_mode(mode)
    if rmode == "performance" or cores <= 2:
        return cores
    return max(1, min(cores - 1, int(round(cores * 0.70))))


def subprocess_priority_kwargs(mode: str | None = None) -> dict:
    """OS-safe background process creation kwargs (Windows BELOW_NORMAL + CREATE_NO_WINDOW)."""
    rmode = effective_resource_mode(mode)
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if rmode == "polite":
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
        return {"creationflags": flags}
    return {}


def wrap_polite_command(cmd: list[str], mode: str | None = None) -> list[str]:
    """On POSIX, prefix heavy worker subprocesses with `nice -n 10` without unsafe fork preexec_fn."""
    rmode = effective_resource_mode(mode)
    if os.name != "nt" and rmode == "polite":
        nice_bin = shutil.which("nice")
        if nice_bin and cmd and os.path.basename(str(cmd[0])) != "nice":
            return [nice_bin, "-n", "10", *cmd]
    return list(cmd)


def _sniff_extension(url_path: str, content_type: str | None, head: bytes) -> str:
    ext = Path(unquote(url_path)).suffix.lower()
    if ext in KNOWN_MEDIA_EXTS:
        return ext
    if content_type:
        ctype = content_type.split(";", 1)[0].strip().lower()
        if ctype in CONTENT_TYPE_EXTS:
            return CONTENT_TYPE_EXTS[ctype]
    if len(head) >= 12:
        if head[4:8] == b"ftyp":
            return ".mp4"
        if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
            return ".wav"
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return ".webp"
        if head[:4] == b"fLaC":
            return ".flac"
        if head[:4] == b"OggS":
            return ".ogg"
        if head[:4] == b"\x1a\x45\xdf\xa3":
            return ".webm"
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return ".png"
        if head[:3] == b"\xff\xd8\xff":
            return ".jpg"
        if head[:3] == b"ID3" or head[:2] in {b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"}:
            return ".mp3"
    return ".mp4"


@contextmanager
def _file_lock(lock_path: Path, timeout_s: float = 180.0):
    deadline = time.monotonic() + timeout_s
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > timeout_s:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for cache download lock: {lock_path}")
            time.sleep(0.1)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _download_cached_url(url: str, *, max_bytes: int = DEFAULT_DOWNLOAD_MAX_BYTES, timeout_s: int = 120) -> Path:
    dl_dir = edit_cache_subdir("downloads")
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:28]

    def _find_cached() -> Path | None:
        matches = sorted(
            (p for p in dl_dir.glob(f"{key}.*") if p.suffix not in {".lock", ".part", ".tmp"} and p.is_file() and p.stat().st_size > 0),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return matches[0] if matches else None

    hit = _find_cached()
    if hit is not None:
        try:
            os.utime(hit, None)
        except OSError:
            pass
        return hit

    lock_path = dl_dir / f"{key}.lock"
    with _file_lock(lock_path):
        hit = _find_cached()
        if hit is not None:
            return hit

        parsed = urlparse(url)
        req = Request(url, headers={"User-Agent": "MiniMaxDesign-LocalMedia/0.9"})
        fd, tmp_name = tempfile.mkstemp(prefix=f"{key}-", suffix=".part", dir=str(dl_dir))
        tmp_path = Path(tmp_name)
        total = 0
        head = b""
        content_type = None
        try:
            with os.fdopen(fd, "wb") as out_fh:
                fd = None
                with urlopen(req, timeout=timeout_s) as resp:
                    content_type = resp.headers.get("Content-Type")
                    cl_header = resp.headers.get("Content-Length")
                    if cl_header and cl_header.isdigit() and int(cl_header) > max_bytes:
                        raise ValueError(f"Remote media exceeds {max_bytes} bytes limit ({cl_header} bytes): {url}")
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        if len(head) < 32:
                            head += chunk[: 32 - len(head)]
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"Remote media exceeds {max_bytes} bytes limit: {url}")
                        out_fh.write(chunk)
            if total == 0:
                raise ValueError(f"Remote URL returned an empty file: {url}")
            ext = _sniff_extension(parsed.path, content_type, head)
            final_path = dl_dir / f"{key}{ext}"
            os.replace(tmp_path, final_path)
        except (HTTPError, URLError) as exc:
            raise ValueError(f"Failed to download media URL {url}: {exc}") from exc
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    try:
        prune_edit_cache()
    except OSError:
        pass
    return final_path


def _apply_configured_path_maps(raw: str) -> Path | None:
    """Apply explicit user-configured MINIMAX_PATH_MAPS='remote_prefix=local_prefix;...' if set."""
    spec = os.environ.get("MINIMAX_PATH_MAPS") or ""
    if not spec.strip():
        return None
    norm = raw.replace("\\", "/")
    for item in spec.split(";"):
        item = item.strip()
        if "=" not in item:
            continue
        rem, loc = item.split("=", 1)
        rem_norm = rem.strip().replace("\\", "/").rstrip("/")
        if not rem_norm:
            continue
        if norm == rem_norm or norm.startswith(rem_norm + "/"):
            rel = norm[len(rem_norm):].lstrip("/")
            candidate = (Path(loc.strip()).expanduser() / Path(rel)) if rel else Path(loc.strip()).expanduser()
            if candidate.exists():
                return candidate.resolve()
    return None


def _resolve_vault_id(ref: str) -> Path:
    plugin_root = Path(__file__).resolve().parents[3]
    if str(plugin_root) not in sys.path:
        sys.path.insert(0, str(plugin_root))
    import asset_vault

    is_ver = ref.startswith("ver-")
    resolved = asset_vault.resolve_asset_file_path(
        asset_id=None if is_ver else ref,
        version_id=ref if is_ver else None,
    )
    if not resolved:
        raise ValueError(f"Studio Vault asset not found or has no local file: {ref}")
    p = Path(resolved).expanduser().resolve()
    if not p.is_file():
        raise ValueError(f"Studio Vault asset file is missing on disk: {p} ({ref})")
    return p


def resolve_media_input(
    ref: str | Path,
    *,
    label: str = "source",
    must_exist: bool = True,
    allow_download: bool = True,
    base_dir: Path | None = None,
) -> Path:
    """Resolve local path, file:// URI, Studio Vault ast-/ver- ID, or http(s):// attachment URL."""
    if isinstance(ref, Path):
        raw = str(ref)
    elif isinstance(ref, str):
        raw = ref.strip()
    else:
        raise ValueError(f"{label} must be a file path, https:// URL, or Studio Vault ast-... ID")
    if not raw:
        raise ValueError(f"{label} must not be empty")

    if raw.startswith(("ast-", "ver-")) and "/" not in raw and "\\" not in raw:
        return _resolve_vault_id(raw)

    low = raw.lower()
    if low.startswith(("http://", "https://")):
        if not allow_download:
            raise ValueError(f"{label} does not allow remote URLs: {raw}")
        return _download_cached_url(raw)

    if low.startswith("file://"):
        parsed = urlparse(raw)
        netloc = f"//{parsed.netloc}" if parsed.netloc and parsed.netloc.lower() != "localhost" else ""
        local_str = url2pathname(netloc + parsed.path)
        raw = local_str

    mapped = _apply_configured_path_maps(raw)
    if mapped is not None:
        return mapped

    if os.name == "nt" and raw.startswith("/"):
        direct = Path(raw)
        if not direct.exists():
            raise ValueError(
                f"{label} {raw!r} is a remote POSIX/sandbox path and does not exist on this local Windows machine. "
                "Pass the local Windows file path (e.g. C:\\Users\\...) or the attachment https:// URL instead."
            )

    path = Path(raw).expanduser()
    if not path.is_absolute():
        if base_dir is not None:
            path = base_dir / path
        else:
            raise ValueError(f"{label} must be an absolute local path, https:// URL, or ast-... ID: {raw!r}")

    if must_exist:
        if not path.is_file():
            raise ValueError(f"{label} file not found: {path}")
        return path.resolve()
    return path.resolve()
