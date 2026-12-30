"""Shared input resolution (local path / file:// / Studio Vault ID / cached HTTP(S) URL),
managed edit cache (~/.minimax-design/cache), and polite local resource defaults.

Pure stdlib at import time so every tool and CLI script can import this with ~0ms overhead.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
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


# --------------------------------------------------------------------------------------------------
# Universal Multi-Generation Media Provenance ("源片的源片" -> 中间片 -> 成片)
# --------------------------------------------------------------------------------------------------

def _norm_path_key(path: str | Path) -> str:
    try:
        p = Path(path).expanduser().resolve()
    except OSError:
        p = Path(path).expanduser()
    return os.path.normcase(str(p))


def fast_content_id(path: str | Path) -> str | None:
    """Fast (<0.5ms) content fingerprint (size + head/mid/tail 256KB SHA-256) surviving renames/copies."""
    p = Path(path)
    try:
        st = p.stat()
        size = int(st.st_size)
        if size <= 0:
            return None
        chunk = 262144
        h = hashlib.sha256()
        h.update(f"cid-v1|{size}|".encode("utf-8"))
        with p.open("rb") as fh:
            if size <= chunk * 3:
                h.update(fh.read())
            else:
                h.update(fh.read(chunk))
                fh.seek(max(0, (size // 2) - (chunk // 2)))
                h.update(fh.read(chunk))
                fh.seek(max(0, size - chunk))
                h.update(fh.read(chunk))
        return h.hexdigest()[:28]
    except OSError:
        return None


def _provenance_dir() -> Path:
    return edit_cache_subdir("provenance")


def _prov_by_cid_file(cid: str) -> Path:
    return _provenance_dir() / f"cid-{cid}.json"


def _prov_by_path_file(path_key: str) -> Path:
    digest = hashlib.sha256(path_key.encode("utf-8")).hexdigest()[:28]
    return _provenance_dir() / f"path-{digest}.json"


def load_media_provenance(target: str | Path) -> dict | None:
    """Load recorded provenance receipt for `target` by live content_id first, then by normalized path."""
    p = Path(target).expanduser()
    if p.is_file():
        cid = fast_content_id(p)
        if cid:
            cf = _prov_by_cid_file(cid)
            if cf.is_file():
                try:
                    doc = json.loads(cf.read_text(encoding="utf-8"))
                    if isinstance(doc, dict) and doc.get("schema") == 1:
                        return doc
                except Exception:
                    pass
    pf = _prov_by_path_file(_norm_path_key(p))
    if pf.is_file():
        try:
            doc = json.loads(pf.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and doc.get("schema") == 1:
                if p.is_file():
                    # Guard against an overwritten path whose content changed without provenance update
                    cur_cid = fast_content_id(p)
                    if doc.get("output_content_id") and cur_cid and doc["output_content_id"] != cur_cid:
                        return None
                return doc
        except Exception:
            pass
    return None


def record_media_provenance(
    output_path: str | Path,
    *,
    operation: str,
    parents: list[dict],
    extra: dict | None = None,
) -> dict | None:
    """Persist multi-hop provenance for a generated/edited media file, eagerly embedding upstream ancestors.

    Eager embedding guarantees that even if intermediate files (M1, M2) are later deleted during cleanup,
    the final deliverable still retains its complete chain back to every root master ("源片的源片").
    """
    try:
        out_p = Path(output_path).expanduser().resolve()
        if not out_p.is_file():
            return None
        out_st = out_p.stat()
        out_cid = fast_content_id(out_p)
        out_pk = _norm_path_key(out_p)

        norm_parents: list[dict] = []
        embedded_upstream: dict[str, dict] = {}
        seen_parent_keys: set[tuple] = set()

        for raw in parents or []:
            if not isinstance(raw, dict) or not raw.get("path"):
                continue
            pp = Path(str(raw["path"])).expanduser()
            try:
                pp_res = pp.resolve()
            except OSError:
                pp_res = pp
            p_pk = _norm_path_key(pp_res)
            if p_pk == out_pk:
                continue
            p_cid = fast_content_id(pp_res) if pp_res.is_file() else raw.get("content_id")
            p_size = pp_res.stat().st_size if pp_res.is_file() else raw.get("size_bytes")
            role = str(raw.get("role") or "source")
            dedupe_k = (p_pk, role, raw.get("start_frame"), raw.get("end_frame"), raw.get("start_s"), raw.get("end_s"))
            if dedupe_k in seen_parent_keys:
                continue
            seen_parent_keys.add(dedupe_k)

            entry: dict = {
                "path": str(pp_res),
                "role": role,
                "content_id": p_cid,
                "size_bytes": p_size,
            }
            for opt_k in ("start_frame", "end_frame", "start_s", "end_s", "speed", "note"):
                if raw.get(opt_k) is not None:
                    entry[opt_k] = raw[opt_k]

            up_doc = load_media_provenance(pp_res)
            if up_doc is not None:
                entry["derived_by"] = up_doc.get("operation")
                up_key = p_cid or p_pk
                embedded_upstream[up_key] = {
                    "output_path": up_doc.get("output_path") or str(pp_res),
                    "output_content_id": up_doc.get("output_content_id") or p_cid,
                    "operation": up_doc.get("operation"),
                    "parents": up_doc.get("parents") or [],
                }
                for k_emb, v_emb in (up_doc.get("embedded_upstream") or {}).items():
                    if len(embedded_upstream) < 64:
                        embedded_upstream.setdefault(k_emb, v_emb)
            norm_parents.append(entry)

        if not norm_parents:
            return None

        doc = {
            "schema": 1,
            "output_path": str(out_p),
            "output_content_id": out_cid,
            "output_size_bytes": int(out_st.st_size),
            "output_mtime_ns": int(out_st.st_mtime_ns),
            "operation": operation,
            "parents": norm_parents,
            "embedded_upstream": embedded_upstream,
            "recorded_at": round(time.time(), 3),
            **({"extra": extra} if extra else {}),
        }
        payload = json.dumps(doc, ensure_ascii=False)
        targets = [_prov_by_path_file(out_pk)]
        if out_cid:
            targets.append(_prov_by_cid_file(out_cid))
        for tf in targets:
            tmp_f = tf.with_name(f".{tf.name}.{os.getpid()}.tmp")
            try:
                tmp_f.write_text(payload, encoding="utf-8")
                os.replace(tmp_f, tf)
            finally:
                if tmp_f.exists():
                    tmp_f.unlink(missing_ok=True)
        return doc
    except Exception:
        return None


def trace_media_provenance(target: str | Path, *, max_depth: int = 12) -> dict:
    """Recursively resolve direct sources, intermediate derived media, and true root masters ('源片的源片')."""
    p = Path(target).expanduser()
    try:
        p_res = p.resolve()
    except OSError:
        p_res = p
    root_doc = load_media_provenance(p_res)
    if root_doc is None:
        return {
            "target": str(p_res),
            "tracked": False,
            "direct_sources": [],
            "intermediate_sources": [],
            "root_sources": [],
            "edges": [],
            "max_generation_depth": 0,
        }

    embedded_Pool: dict[str, dict] = dict(root_doc.get("embedded_upstream") or {})
    edges: list[dict] = []
    direct_sources: list[dict] = []
    intermediate_map: dict[str, dict] = {}
    root_map: dict[str, dict] = {}
    visited_nodes: set[str] = {_norm_path_key(p_res)}
    if root_doc.get("output_content_id"):
        visited_nodes.add(str(root_doc["output_content_id"]))
    max_gen = 0

    def _lookup_node_doc(node_path: str, node_cid: str | None) -> dict | None:
        live = load_media_provenance(node_path)
        if live is not None:
            for k_e, v_e in (live.get("embedded_upstream") or {}).items():
                embedded_Pool.setdefault(k_e, v_e)
            return live
        if node_cid and node_cid in embedded_Pool:
            return embedded_Pool[node_cid]
        pk = _norm_path_key(node_path)
        if pk in embedded_Pool:
            return embedded_Pool[pk]
        if node_cid:
            cf = _prov_by_cid_file(node_cid)
            if cf.is_file():
                try:
                    return json.loads(cf.read_text(encoding="utf-8"))
                except Exception:
                    pass
        pf = _prov_by_path_file(pk)
        if pf.is_file():
            try:
                return json.loads(pf.read_text(encoding="utf-8"))
            except Exception:
                pass
        return None

    def _walk(child_path: str, doc: dict, level: int) -> None:
        nonlocal max_gen
        if level > max_depth:
            return
        max_gen = max(max_gen, level)
        op = str(doc.get("operation") or "edit")
        for par in doc.get("parents") or []:
            par_path = str(par["path"])
            par_cid = par.get("content_id")
            par_pk = _norm_path_key(par_path)
            node_id = str(par_cid or par_pk)
            exists = Path(par_path).is_file()
            role = str(par.get("role") or "source")

            interval = {}
            for k_int in ("start_frame", "end_frame", "start_s", "end_s", "speed"):
                if par.get(k_int) is not None:
                    interval[k_int] = par[k_int]

            edge = {
                "level": level,
                "child_path": child_path,
                "parent_path": par_path,
                "parent_content_id": par_cid,
                "operation": op,
                "role": role,
                "exists": exists,
                **interval,
            }
            edges.append(edge)

            if level == 1:
                direct_sources.append({
                    "path": par_path,
                    "role": role,
                    "content_id": par_cid,
                    "exists": exists,
                    **interval,
                })

            up_doc = None if node_id in visited_nodes else _lookup_node_doc(par_path, par_cid)
            if up_doc is not None and (up_doc.get("parents") or []):
                visited_nodes.add(node_id)
                visited_nodes.add(par_pk)
                inter_rec = intermediate_map.setdefault(par_pk, {
                    "path": par_path,
                    "content_id": par_cid,
                    "operation": up_doc.get("operation"),
                    "level": level,
                    "exists": exists,
                })
                inter_rec["level"] = min(int(inter_rec["level"]), level)
                _walk(par_path, up_doc, level + 1)
            else:
                r_rec = root_map.setdefault(par_pk, {
                    "path": par_path,
                    "content_id": par_cid,
                    "size_bytes": par.get("size_bytes"),
                    "exists": exists,
                    "roles": [],
                    "min_level": level,
                    "max_level": level,
                    "intervals": [],
                })
                if role not in r_rec["roles"]:
                    r_rec["roles"].append(role)
                r_rec["min_level"] = min(int(r_rec["min_level"]), level)
                r_rec["max_level"] = max(int(r_rec["max_level"]), level)
                if interval and interval not in r_rec["intervals"] and len(r_rec["intervals"]) < 32:
                    r_rec["intervals"].append(interval)

    _walk(str(p_res), root_doc, 1)
    return {
        "target": str(p_res),
        "target_content_id": root_doc.get("output_content_id"),
        "operation": root_doc.get("operation"),
        "tracked": True,
        "max_generation_depth": max_gen,
        "direct_sources": direct_sources,
        "intermediate_sources": list(intermediate_map.values()),
        "root_sources": list(root_map.values()),
        "edges": edges,
    }
