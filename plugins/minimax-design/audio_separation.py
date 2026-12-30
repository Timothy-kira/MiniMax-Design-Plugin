"""Local UVR vocal/accompaniment separation, BGM removal, new-BGM mixing,
and zero-reencode video remux orchestration for MiniMax Design MCP.

Keep top-level imports strictly stdlib + lightweight plugin modules so the MCP
server starts cleanly even when audio ML dependencies are not installed in the
server interpreter (e.g. uv-managed Python).
"""

from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPException, IncompleteRead
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, urlopen
import uuid

import controller

MODEL_ID = "uvr-mdx-net-voc-ft"
MODEL_FILENAME = "UVR-MDX-NET-Voc_FT.onnx"
MODEL_BYTES = 66762795
MODEL_SHA256 = "e411182ce2c53541fefdcc99a8f46f2fe03978eb22038b9497c1d9d95a00fad4"
MODEL_MIRRORS = (
    {
        "id": "github_release",
        "label": "GitHub Releases (k2-fsa/sherpa-onnx)",
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/source-separation-models/UVR-MDX-NET-Voc_FT.onnx",
    },
    {
        "id": "hf_mirror",
        "label": "HF-Mirror (China-friendly mirror)",
        "url": "https://hf-mirror.com/k2-fsa/sherpa-onnx-models/resolve/main/source-separation-models/UVR-MDX-NET-Voc_FT.onnx",
    },
    {
        "id": "huggingface",
        "label": "Hugging Face (k2-fsa/sherpa-onnx-models)",
        "url": "https://huggingface.co/k2-fsa/sherpa-onnx-models/resolve/main/source-separation-models/UVR-MDX-NET-Voc_FT.onnx",
    },
)
VALID_MODES = frozenset({"separate", "remove_bgm", "remove_vocals", "replace_bgm", "mix_bgm", "cancel"})
VALID_QUALITIES = frozenset({"fast", "high"})
VALID_COMPUTE_TARGETS = frozenset({"local", "kaggle"})
VALID_MODEL_PRESETS = frozenset({"cinematic_ensemble", "bandit_v2_only"})
VALID_ENGINES = frozenset({"auto", "onnxruntime", "sherpa_onnx"})
VALID_PROVIDERS = frozenset({"auto", "cpu", "cuda", "dml", "coreml", "rocm", "openvino"})
VALID_EXECUTIONS = frozenset({"auto", "sync", "background"})
VALID_VIDEO_AUDIO_CODECS = frozenset({"auto", "aac", "pcm_s24le", "flac"})
JOB_ID_RE = re.compile(r"asep-[0-9a-f]{24}")
ACTIVE_PHASES = frozenset({"queued", "running"})
STARTUP_GRACE_SECONDS = 30.0
SYNC_UVR_REGION_LIMIT_SECONDS = 50.0
SYNC_MIX_DURATION_LIMIT_SECONDS = 600.0
SYNC_SUBPROCESS_TIMEOUT_SECONDS = 110
DOWNLOAD_CHUNK_BYTES = 64 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 45

VALID_ADOPT_MODES = frozenset({"hardlink", "copy", "register"})
WORKER_SCRIPT = Path(__file__).resolve().parent / "skills" / "audio-separation" / "scripts" / "separate_audio.py"
CINEMATIC_SCRIPT = Path(__file__).resolve().parent / "skills" / "audio-separation" / "scripts" / "cloud_cinematic_sep.py"
_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_DISCOVERY_MAX_ENTRIES = 300


def models_root() -> Path:
    """Canonical shared local models root across all plugin skills (~/.minimax-design/models)."""
    override = os.environ.get("MINIMAX_DESIGN_MODELS_DIR")
    base = Path(override).expanduser() if override else (Path.home() / ".minimax-design" / "models")
    return base.resolve()


def model_registry_path() -> Path:
    return models_root() / "models.json"


def audio_home() -> Path:
    override = os.environ.get("MINIMAX_DESIGN_AUDIO_HOME")
    base = Path(override).expanduser() if override else (Path.home() / ".minimax-design" / "audio-separation")
    return base.resolve()


def _is_isolated_model_override(model_path: str | None = None, model_dir: str | None = None) -> bool:
    return bool(
        model_path
        or model_dir
        or os.environ.get("MINIMAX_DESIGN_UVR_MODEL")
        or os.environ.get("MINIMAX_DESIGN_AUDIO_MODEL_DIR")
        or os.environ.get("MINIMAX_DESIGN_AUDIO_HOME")
    )


def default_model_dir(model_dir: str | None = None) -> Path:
    if model_dir:
        path = Path(model_dir).expanduser()
        if not path.is_absolute():
            raise ValueError("model_dir 必须是绝对路径")
        return path.resolve()
    override = os.environ.get("MINIMAX_DESIGN_AUDIO_MODEL_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.environ.get("MINIMAX_DESIGN_AUDIO_HOME"):
        return audio_home() / "models"
    return models_root() / "audio-separation"


def resolve_model_path(model_path: str | None = None, model_dir: str | None = None) -> Path:
    if model_path:
        path = Path(model_path).expanduser()
        if not path.is_absolute():
            raise ValueError("model_path 必须是绝对路径")
        return path.resolve()
    env_file = os.environ.get("MINIMAX_DESIGN_UVR_MODEL")
    if env_file and not model_dir:
        return Path(env_file).expanduser().resolve()
    return default_model_dir(model_dir) / MODEL_FILENAME


def _read_model_registry() -> dict:
    reg_file = model_registry_path()
    if not reg_file.is_file():
        return {}
    try:
        data = json.loads(reg_file.read_text(encoding="utf-8"))
        models = data.get("models") if isinstance(data, dict) else None
        return models if isinstance(models, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_model_registry(path: Path) -> None:
    """Persist a verified local model path in ~/.minimax-design/models/models.json."""
    try:
        reg_file = model_registry_path()
        reg_file.parent.mkdir(parents=True, exist_ok=True)
        lock = reg_file.with_name(".models-registry.lock")
        with controller.exclusive_file_lock(lock, "模型登记表正在更新，请稍后再试"):
            data = {}
            if reg_file.is_file():
                try:
                    loaded = json.loads(reg_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, ValueError):
                    data = {}
            models = data.get("models")
            if not isinstance(models, dict):
                models = {}
            models[MODEL_ID] = {
                "model_name": MODEL_FILENAME,
                "path": str(path.resolve()),
                "bytes": MODEL_BYTES,
                "sha256": MODEL_SHA256,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            data["schema"] = "minimax-design.models.v1"
            data["models_dir"] = str(models_root())
            data["models"] = models
            controller.save(reg_file, data)
    except OSError:
        return


def _verify_candidate_file(candidate: Path) -> bool:
    """Return True iff candidate is a regular file matching exact byte size and SHA-256."""
    try:
        if not candidate.is_file():
            return False
        if candidate.stat().st_size != MODEL_BYTES:
            return False
        return _sha256_file(candidate) == MODEL_SHA256
    except OSError:
        return False


def _discover_local_model(extra_roots: list[Path] | None = None) -> tuple[Path, str] | None:
    """Search standardized locations, shared registry, and bounded local paths for an exact verified copy."""
    canonical = models_root() / "audio-separation" / MODEL_FILENAME
    fixed_candidates: list[tuple[Path, str]] = [
        (canonical, "canonical"),
        (models_root() / MODEL_FILENAME, "canonical_root"),
        (Path.home() / ".minimax-design" / "audio-separation" / "models" / MODEL_FILENAME, "legacy_dir"),
    ]
    reg = _read_model_registry().get(MODEL_ID)
    if isinstance(reg, dict) and isinstance(reg.get("path"), str) and reg["path"].strip():
        fixed_candidates.append((Path(reg["path"]).expanduser(), "registry"))

    seen: set[str] = set()
    for cand, tag in fixed_candidates:
        try:
            key = os.path.normcase(str(cand.resolve()))
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        if _verify_candidate_file(cand):
            return cand.resolve(), tag

    # Bounded shallow scan (depth <= 2, size pre-filter before SHA-256) in cwd & common model dirs
    roots: list[Path] = []
    if extra_roots:
        roots.extend(extra_roots)
    for r in (Path.cwd(), Path.home() / "models", Path.home() / ".cache" / "sherpa-onnx"):
        roots.append(r)

    scanned = 0
    for root in roots:
        if scanned >= _DISCOVERY_MAX_ENTRIES:
            break
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        direct = root / MODEL_FILENAME
        if _verify_candidate_file(direct):
            return direct.resolve(), "discovered_local"
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if scanned >= _DISCOVERY_MAX_ENTRIES:
                break
            scanned += 1
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name.startswith(".") and entry.name not in (".minimax-design", ".cache"):
                continue
            sub_cand = Path(entry.path) / MODEL_FILENAME
            if _verify_candidate_file(sub_cand):
                return sub_cand.resolve(), "discovered_local"
    return None


def _sha256_file(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    cached = _HASH_CACHE.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    _HASH_CACHE[key] = digest
    return digest


def inspect_model(
    model_path: str | None = None,
    model_dir: str | None = None,
    *,
    extra_roots: list[Path] | None = None,
) -> dict:
    canonical = default_model_dir(model_dir) / MODEL_FILENAME
    resolved_via = "explicit" if (model_path or model_dir) else "canonical"
    target = resolve_model_path(model_path=model_path, model_dir=model_dir)

    if not _is_isolated_model_override(model_path=model_path, model_dir=model_dir):
        discovered = _discover_local_model(extra_roots=extra_roots)
        if discovered is not None:
            target, resolved_via = discovered

    part_path = target.with_name(target.name + ".part")
    resumable_bytes = part_path.stat().st_size if part_path.is_file() else 0

    info = {
        "model_id": MODEL_ID,
        "model_name": MODEL_FILENAME,
        "path": str(target),
        "canonical_path": str(canonical),
        "resolved_via": resolved_via,
        "expected_bytes": MODEL_BYTES,
        "expected_sha256": MODEL_SHA256,
        "mirrors": [dict(m) for m in MODEL_MIRRORS],
        "resumable_bytes": resumable_bytes,
    }
    if not target.is_file():
        info.update({
            "status": "missing",
            "actual_bytes": 0,
            "actual_sha256": None,
            "download_requires_authorization": True,
        })
        return info

    size = target.stat().st_size
    if size != MODEL_BYTES:
        info.update({
            "status": "incomplete",
            "actual_bytes": size,
            "actual_sha256": None,
            "download_requires_authorization": True,
        })
        return info

    digest = _sha256_file(target)
    if digest != MODEL_SHA256:
        info.update({
            "status": "checksum_mismatch",
            "actual_bytes": size,
            "actual_sha256": digest,
            "download_requires_authorization": True,
        })
        return info

    info.update({
        "status": "ready",
        "actual_bytes": size,
        "actual_sha256": digest,
        "download_requires_authorization": False,
    })
    return info


def _build_download_request(model_info: dict) -> dict:
    state = model_info["status"]
    reason_map = {
        "missing": "本地尚未下载 UVR-MDX-NET 人声/伴奏分离模型（约 63.7 MiB）。",
        "incomplete": (
            f"模型文件大小不完整（当前 {model_info['actual_bytes']} 字节，期望 {MODEL_BYTES} 字节），"
            "需要重新校验下载。"
        ),
        "checksum_mismatch": "本地模型文件 SHA-256 指纹与官方校验值不符，需要重新下载替换。",
    }
    return {
        "model_id": MODEL_ID,
        "model_name": MODEL_FILENAME,
        "status": state,
        "target_path": model_info["path"],
        "expected_bytes": MODEL_BYTES,
        "expected_mb": round(MODEL_BYTES / (1024 * 1024), 2),
        "expected_sha256": MODEL_SHA256,
        "resumable_bytes": model_info.get("resumable_bytes", 0),
        "mirrors": model_info["mirrors"],
        "download_requires_authorization": True,
        "reason": reason_map.get(state, "需要下载并校验模型文件。"),
        "next_action": (
            "若本机已有 UVR-MDX-NET-Voc_FT.onnx，请直接调用 "
            "prepare_audio_separation_model(source_path='<已有模型绝对路径>') 将其纳管至规范目录（零重复下载）；"
            "否则向用户展示模型来源、体积（63.7 MiB）和 SHA-256 校验值并征求同意，"
            "获得明确授权后再调用 prepare_audio_separation_model(authorized=true)。"
        ),
    }


def _candidate_pythons() -> list[str]:
    override = os.environ.get("MINIMAX_MEDIA_PYTHON")
    candidates: list[str] = [override] if override else [sys.executable]
    if not override:
        for entry in os.get_exec_path():
            if not entry:
                continue
            for name in ("python", "python3"):
                found = shutil.which(name, path=entry)
                if found:
                    candidates.append(found)
    result: list[str] = []
    seen: set[str] = set()
    for cmd in candidates:
        if not cmd:
            continue
        key = os.path.normcase(os.path.abspath(cmd))
        if key in seen:
            continue
        try:
            if not override and os.name == "nt" and Path(cmd).stat().st_size == 0:
                continue
        except OSError:
            continue
        seen.add(key)
        result.append(cmd)
    return result


def _inspect_python_modules(python_exe: str) -> dict[str, bool] | None:
    check = (
        "import importlib.util as u, json, sys; "
        "mods=('av','numpy','scipy','soundfile','onnxruntime','sherpa_onnx','psutil'); "
        "print(json.dumps({m: bool(u.find_spec(m)) for m in mods}))"
    )
    try:
        proc = subprocess.run(
            [python_exe, "-X", "utf8", "-B", "-c", check],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=6,
        )
        if proc.returncode != 0:
            return None
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return None


def _select_python(require_uvr: bool = True) -> tuple[str | None, dict[str, bool], list[dict]]:
    inspected: list[dict] = []
    best_exe: str | None = None
    best_mods: dict[str, bool] = {}
    best_score = -1

    for exe in _candidate_pythons():
        mods = _inspect_python_modules(exe)
        if mods is None:
            continue
        base_ok = all(mods.get(m) for m in ("av", "numpy", "scipy", "soundfile"))
        engine_ok = bool(mods.get("onnxruntime") or mods.get("sherpa_onnx"))
        inspected.append({"python": exe, "modules": mods})
        if base_ok and (engine_ok or not require_uvr):
            return exe, mods, inspected
        score = sum(1 for k, v in mods.items() if v)
        if score > best_score:
            best_score = score
            best_exe = exe
            best_mods = mods

    return best_exe, best_mods, inspected


def _install_guidance(python_exe: str | None, missing: list[str]) -> dict:
    py_display = python_exe or sys.executable
    pkg_map = {
        "av": "av",
        "numpy": "numpy",
        "scipy": "scipy",
        "soundfile": "soundfile",
        "onnxruntime": "onnxruntime",
        "sherpa_onnx": "sherpa-onnx",
    }
    pkgs = [pkg_map.get(m, m) for m in missing]
    cmd = f'"{py_display}" -m pip install ' + " ".join(pkgs)
    system = platform.system()
    accel_hint = (
        "macOS Apple Silicon：标准 onnxruntime 已内置 CoreML 支持。"
        if system == "Darwin"
        else (
            "Windows GPU 可选：将 onnxruntime 替换为 onnxruntime-directml（AMD/Intel/NVIDIA 通用）或 onnxruntime-gpu（NVIDIA CUDA）。"
            if system == "Windows"
            else "Linux GPU 可选：NVIDIA 可装 onnxruntime-gpu，Intel 可装 onnxruntime-openvino。"
        )
    )
    return {
        "target_python": py_display,
        "missing_modules": missing,
        "install_command": cmd,
        "env_override_hint": "如已在其他 Python 环境安装依赖，可设置环境变量 MINIMAX_MEDIA_PYTHON 指向该解释器绝对路径。",
        "accelerator_hint": accel_hint,
    }


def _probe_cache_path() -> Path:
    return audio_home() / "runtime-probe-cache.json"


def _run_runtime_probe(
    python_exe: str,
    model_path: str | None,
    *,
    engine: str = "auto",
    provider: str = "auto",
    refresh: bool = False,
) -> dict:
    try:
        py_mtime = Path(python_exe).stat().st_mtime_ns
    except OSError:
        py_mtime = 0
    model_key = ""
    if model_path and Path(model_path).is_file():
        st = Path(model_path).stat()
        model_key = f"{model_path}:{st.st_size}:{st.st_mtime_ns}"
    cache_key = f"{os.path.normcase(os.path.abspath(python_exe))}|{py_mtime}|{model_key}|{engine}|{provider}"
    cache_file = _probe_cache_path()

    if not refresh and cache_file.is_file():
        try:
            cache = controller.read_json(cache_file)
            if isinstance(cache, dict) and isinstance(cache.get(cache_key), dict):
                return cache[cache_key]
        except (OSError, ValueError):
            pass

    cmd = [python_exe, "-X", "utf8", "-B", str(WORKER_SCRIPT), "probe-runtime",
           "--engine", engine, "--provider", provider]
    if model_path and Path(model_path).is_file():
        cmd += ["--model", model_path]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=45,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"运行环境探测失败：{proc.stderr.strip() or proc.stdout.strip()}")
    data = json.loads(proc.stdout.strip().splitlines()[-1])

    try:
        existing = controller.read_json(cache_file) if cache_file.is_file() else {}
        if not isinstance(existing, dict):
            existing = {}
        # Keep cache small (max 12 entries)
        if len(existing) > 12:
            existing = {}
        existing[cache_key] = data
        controller.save(cache_file, existing)
    except OSError:
        pass
    return data


def _probe_media_via_worker(python_exe: str, source: Path, audio_stream: int = 0) -> dict:
    proc = subprocess.run(
        [python_exe, "-X", "utf8", "-B", str(WORKER_SCRIPT), "probe-media",
         str(source), "--audio-stream", str(audio_stream)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=20,
    )
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"无法读取媒体信息：{source}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _job_dir(job_id: str) -> Path:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"无效的音频分离任务 ID：{job_id!r}")
    path = audio_home() / "jobs" / job_id
    if not path.is_dir():
        raise ValueError(f"找不到音频分离任务：{job_id}")
    return path


def _is_locked(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        with controller.exclusive_file_lock(path, "busy"):
            return False
    except ValueError:
        return True


def _job_status(job_id: str) -> dict:
    job = _job_dir(job_id)
    status_file = job / "status.json"
    if not status_file.is_file():
        raise ValueError(f"任务状态文件丢失：{status_file}")
    state = controller.read_json(status_file)
    progress_file = job / "progress.json"
    if progress_file.is_file():
        try:
            state["progress"] = controller.read_json(progress_file)
        except (OSError, ValueError):
            pass

    phase = state.get("phase", "unknown")
    if phase in ACTIVE_PHASES:
        locked = _is_locked(job / "worker.lock")
        if not locked:
            # Re-read status.json once after observing the lock unlocked to avoid
            # a race where the worker wrote terminal status and released the lock
            # right after our first read.
            state = controller.read_json(status_file)
            phase = state.get("phase", "unknown")
            if phase in ACTIVE_PHASES:
                age = time.time() - float(state.get("updated_at") or state.get("created_at") or 0)
                if phase != "queued" or age >= STARTUP_GRACE_SECONDS:
                    state["phase"] = "interrupted"
                    state["error"] = state.get("error") or "后台工作进程已意外退出，可重新发起任务。"

    state["job_id"] = job_id
    state["status_path"] = str(status_file)
    state["log_path"] = str(job / "worker.log")
    state["cancel_requested"] = (job / "cancel.request").exists()
    return state


def audio_separation_status(
    job_id: str | None = None,
    model_path: str | None = None,
    engine: str = "auto",
    provider: str = "auto",
    refresh: bool = False,
) -> dict:
    """Read-only probe for dependencies, model integrity, honest accelerator backend, or background job progress."""
    if job_id is not None:
        return _job_status(job_id)

    if engine not in VALID_ENGINES:
        raise ValueError(f"engine 必须是 {sorted(VALID_ENGINES)} 之一")
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"provider 必须是 {sorted(VALID_PROVIDERS)} 之一")
    if type(refresh) is not bool:
        raise ValueError("refresh 必须是布尔值")

    model_info = inspect_model(model_path=model_path)
    py_exe, py_mods, inspected = _select_python(require_uvr=True)
    base_missing = [m for m in ("av", "numpy", "scipy", "soundfile") if not py_mods.get(m)]
    has_engine = bool(py_mods.get("onnxruntime") or py_mods.get("sherpa_onnx"))
    missing = list(base_missing) + ([] if has_engine else ["onnxruntime"])

    if py_exe and not missing:
        probe = _run_runtime_probe(
            py_exe,
            model_info["path"] if model_info["status"] == "ready" else None,
            engine=engine,
            provider=provider,
            refresh=refresh,
        )
        effective_provider = probe.get("effective_provider", "cpu")
        effective_engine = probe.get("effective_engine", "onnxruntime")
        deps_ready = bool(probe.get("ready_for_separation"))
    else:
        probe = None
        effective_provider = "unavailable"
        effective_engine = "unavailable"
        deps_ready = False

    if not deps_ready:
        overall = "missing_dependencies"
        next_action = "先在目标 Python 环境中安装缺失依赖（见 dependency_guidance.install_command），再重试。"
    elif model_info["status"] != "ready":
        overall = "model_required"
        next_action = _build_download_request(model_info)["next_action"]
    else:
        overall = "ready"
        next_action = "环境与模型均已就绪，可直接调用 process_audio_bgm 执行分离、去背景音乐或流式换 BGM。"

    result = {
        "status": overall,
        "python": py_exe or sys.executable,
        "dependencies_ready": deps_ready,
        "dependencies": probe["dependencies"] if probe else py_mods,
        "missing_dependencies": missing,
        "effective_engine": effective_engine,
        "effective_provider": effective_provider,
        "provider_details": probe["provider"] if probe else None,
        "hardware": probe["hardware"] if probe else None,
        "recommended_defaults": probe["recommended_defaults"] if probe else None,
        "model": model_info,
        "download_requires_authorization": model_info["download_requires_authorization"],
        "next_action": next_action,
    }
    if not deps_ready:
        result["dependency_guidance"] = _install_guidance(py_exe, missing)
        result["inspected_pythons"] = [item["python"] for item in inspected]
    if model_info["status"] != "ready":
        result["download_request"] = _build_download_request(model_info)
    result["quality_tiers"] = {
        "fast": {
            "status": overall,
            "engine": effective_engine,
            "provider": effective_provider,
            "model": MODEL_FILENAME,
        },
        "high": _probe_high_quality_via_worker(py_exe or sys.executable),
    }
    return result


def _probe_high_quality_via_worker(py_exe: str) -> dict:
    """Isolated short-lived subprocess probe for cross-platform high-quality 3-stem readiness (zero torch in MCP)."""
    if not CINEMATIC_SCRIPT.is_file():
        return {"status": "unavailable", "reason": "cloud_cinematic_sep.py missing"}
    try:
        proc = subprocess.run(
            [py_exe, "-X", "utf8", "-B", str(CINEMATIC_SCRIPT), "probe-local"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=25,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip())
    except Exception as exc:
        return {"status": "probe_error", "error": str(exc)}
    return {"status": "setup_required", "execution_target": "local", "cloud_alternative": "kaggle"}


def _parse_content_range_total(header_val: str | None) -> tuple[int, int] | None:
    if not header_val:
        return None
    m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+)$", header_val.strip(), re.I)
    if not m:
        return None
    return int(m.group(1)), int(m.group(3))


def _open_url(req: Request, timeout: int):
    host = (req.host or "").split(":", 1)[0].strip("[]").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return build_opener(ProxyHandler({})).open(req, timeout=timeout)
    return urlopen(req, timeout=timeout)


def _download_with_resume(
    mirrors: list[dict],
    target: Path,
    expected_bytes: int,
    expected_sha256: str,
) -> dict:
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    if part.is_file() and part.stat().st_size > expected_bytes:
        part.unlink()

    errors: list[dict] = []
    used_mirror = None
    resumed_from = 0
    t0 = time.perf_counter()

    for mirror in mirrors:
        url = mirror["url"]
        existing = part.stat().st_size if part.is_file() else 0
        if existing == expected_bytes:
            used_mirror = mirror
            resumed_from = existing
            break
        headers = {"User-Agent": "MiniMax-Design-Plugin/0.1.90"}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        try:
            req = Request(url, headers=headers)
            with _open_url(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:
                code = getattr(resp, "status", 200)
                if existing > 0 and code == 206:
                    cr = _parse_content_range_total(resp.headers.get("Content-Range"))
                    if cr is None or cr[0] != existing or cr[1] != expected_bytes:
                        raise ValueError(
                            f"断点续传响应范围异常：Content-Range={resp.headers.get('Content-Range')!r}"
                        )
                    open_mode = "ab"
                    resumed_from = existing
                elif code in (200, 206):
                    open_mode = "wb"
                    resumed_from = 0
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) != expected_bytes:
                        raise ValueError(f"远端文件大小不符：{cl} != {expected_bytes}")
                else:
                    raise ValueError(f"HTTP 状态码异常：{code}")

                written = resumed_from
                with part.open(open_mode) as out:
                    try:
                        while True:
                            buf = resp.read(DOWNLOAD_CHUNK_BYTES)
                            if not buf:
                                break
                            written += len(buf)
                            if written > expected_bytes:
                                raise ValueError(f"下载字节数超出预期（>{expected_bytes}）")
                            out.write(buf)
                    except IncompleteRead as exc:
                        if exc.partial and (written + len(exc.partial)) <= expected_bytes:
                            out.write(exc.partial)
                            written += len(exc.partial)
                        out.flush()
                        os.fsync(out.fileno())
                        raise
                    out.flush()
                    os.fsync(out.fileno())
            if part.stat().st_size == expected_bytes:
                used_mirror = mirror
                break
            errors.append({"mirror": mirror["id"], "error": f"下载提前中断：{part.stat().st_size}/{expected_bytes} 字节"})
        except (HTTPError, URLError, HTTPException, OSError, ValueError) as exc:
            errors.append({"mirror": mirror["id"], "error": str(exc)})
            continue

    if not part.is_file() or part.stat().st_size != expected_bytes:
        got = part.stat().st_size if part.is_file() else 0
        raise RuntimeError(
            f"模型下载未完成（已保存断点 {got}/{expected_bytes} 字节，可重新授权后继续续传）。"
            f"各源失败详情：{json.dumps(errors, ensure_ascii=False)}"
        )

    # Full cryptographic SHA-256 verification before atomic promotion
    digest = _sha256_file(part)
    if digest != expected_sha256:
        part.unlink(missing_ok=True)
        raise ValueError(
            f"下载的模型文件 SHA-256 校验失败（实际 {digest}，期望 {expected_sha256}），"
            "已删除损坏的临时文件，不会留下假模型。"
        )

    os.replace(part, target)
    _HASH_CACHE.clear()
    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "mirror": used_mirror,
        "resumed_from_bytes": resumed_from,
        "downloaded_bytes": expected_bytes - resumed_from,
        "elapsed_seconds": elapsed,
        "errors_before_success": errors,
    }


def _adopt_local_model(source_path: str, target: Path, adopt_mode: str) -> dict:
    """Verify an existing local model file and adopt/register it without network access."""
    if adopt_mode not in VALID_ADOPT_MODES:
        raise ValueError(f"adopt_mode 必须是 {sorted(VALID_ADOPT_MODES)} 之一")
    src = Path(source_path).expanduser()
    if not src.is_absolute():
        raise ValueError("source_path 必须是绝对路径")
    src = src.resolve()
    if not src.is_file():
        raise ValueError(f"指定的本地模型文件不存在：{src}")
    size = src.stat().st_size
    if size != MODEL_BYTES:
        raise ValueError(f"指定的本地模型大小不符：实际 {size} 字节，期望 {MODEL_BYTES} 字节")
    digest = _sha256_file(src)
    if digest != MODEL_SHA256:
        raise ValueError(f"指定的本地模型 SHA-256 不符：实际 {digest}，期望 {MODEL_SHA256}")

    if adopt_mode == "register":
        _record_model_registry(src)
        return {"method": "registered", "source_path": str(src), "path": str(src)}

    target.parent.mkdir(parents=True, exist_ok=True)
    if os.path.normcase(str(src)) == os.path.normcase(str(target.resolve() if target.exists() else target)):
        _record_model_registry(target)
        return {"method": "already_canonical", "source_path": str(src), "path": str(target)}

    lock_path = target.parent / ".uvr-model-download.lock"
    method = adopt_mode
    with controller.exclusive_file_lock(lock_path, "另一个进程正在整理 UVR 分离模型，请稍后再试"):
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            if adopt_mode == "hardlink":
                try:
                    os.link(src, tmp)
                    method = "hardlink"
                except OSError:
                    shutil.copy2(src, tmp)
                    method = "copy_fallback"
            else:
                shutil.copy2(src, tmp)
                method = "copy"
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    _record_model_registry(target)
    return {"method": method, "source_path": str(src), "path": str(target)}


def prepare_audio_separation_model(
    authorized: bool = False,
    model_dir: str | None = None,
    mirror: str | None = None,
    force: bool = False,
    source_path: str | None = None,
    adopt_mode: str = "hardlink",
) -> dict:
    """Adopt an existing local model or run an authorization-gated resumable download with SHA-256 verification."""
    if type(force) is not bool:
        raise ValueError("force 必须是布尔值")
    if source_path is not None:
        target = default_model_dir(model_dir) / MODEL_FILENAME
        adopted = _adopt_local_model(source_path, target, adopt_mode)
        verified = inspect_model(
            model_path=adopted["path"] if adopt_mode == "register" else None,
            model_dir=model_dir,
        )
        return {
            "action": "adopted",
            "status": verified["status"],
            "adopt": adopted,
            "model": verified,
        }

    selected_mirrors = [dict(m) for m in MODEL_MIRRORS]
    if mirror is not None:
        matched = [m for m in selected_mirrors if m["id"] == mirror]
        if not matched:
            valid = [m["id"] for m in MODEL_MIRRORS]
            raise ValueError(f"未知镜像名 {mirror!r}，可选：{valid}")
        selected_mirrors = matched + [m for m in selected_mirrors if m["id"] != mirror]

    current = inspect_model(model_dir=model_dir)
    if current["status"] == "ready" and not force:
        if not _is_isolated_model_override(model_dir=model_dir):
            _record_model_registry(Path(current["path"]))
        return {
            "action": "already_ready",
            "status": "ready",
            "model": current,
        }

    if authorized is not True:
        req = _build_download_request(current)
        req["mirrors"] = selected_mirrors
        return {
            "action": "authorization_required",
            "status": current["status"],
            "download_requires_authorization": True,
            "download_request": req,
            "model": current,
        }

    target = Path(current["canonical_path"]) if force else Path(current["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / ".uvr-model-download.lock"
    with controller.exclusive_file_lock(lock_path, "另一个进程正在下载或校验 UVR 分离模型，请稍后再试"):
        if not force:
            rechecked = inspect_model(model_dir=model_dir)
            if rechecked["status"] == "ready":
                if not _is_isolated_model_override(model_dir=model_dir):
                    _record_model_registry(Path(rechecked["path"]))
                return {
                    "action": "already_ready",
                    "status": "ready",
                    "model": rechecked,
                }
        dl_info = _download_with_resume(selected_mirrors, target, MODEL_BYTES, MODEL_SHA256)
        if not _is_isolated_model_override(model_dir=model_dir):
            _record_model_registry(target)

    verified = inspect_model(model_dir=model_dir)
    return {
        "action": "downloaded",
        "status": verified["status"],
        "model": verified,
        "download": dl_info,
    }


def _check_output_safe(path: Path, protected: list[Path], overwrite: bool, label: str) -> None:
    if not path.is_absolute():
        raise ValueError(f"{label} 必须是绝对路径：{path}")
    resolved = path.resolve()
    for src in protected:
        if os.path.normcase(str(resolved)) == os.path.normcase(str(src.resolve())):
            raise ValueError(f"{label} 不能与输入源文件相同（源文件保持只读不动）：{resolved}")
    if resolved.exists() and not overwrite:
        raise ValueError(f"输出文件已存在：{resolved}。如需覆盖请显式传 overwrite=true，或指定新路径。")


def _validate_finite_num(val, name: str, *, lo: float | None = None, hi: float | None = None) -> float:
    if type(val) not in (int, float) or not math.isfinite(val):
        raise ValueError(f"{name} 必须是有限数值")
    f = float(val)
    if lo is not None and f < lo:
        raise ValueError(f"{name} 不能小于 {lo}")
    if hi is not None and f > hi:
        raise ValueError(f"{name} 不能大于 {hi}")
    return f


def _cancel_job(job_id: str | None) -> dict:
    if not job_id:
        raise ValueError("取消任务时必须提供 job_id")
    job = _job_dir(job_id)
    (job / "cancel.request").write_text(str(time.time()), encoding="utf-8")
    state = _job_status(job_id)
    state["cancel_requested"] = True
    if state.get("phase") == "queued" and not _is_locked(job / "worker.lock"):
        state["phase"] = "cancelled"
        state["updated_at"] = time.time()
        controller.save(job / "status.json", state)
    return state


def _run_cinematic_cli(py_exe: str, args: list[str], timeout: int = 600) -> dict:
    proc = subprocess.run(
        [py_exe, "-X", "utf8", "-B", str(CINEMATIC_SCRIPT), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"高质量影视三轨分离失败：{detail}")
    return json.loads(proc.stdout.strip())


def _hq_stem_cache_root() -> Path:
    return audio_home() / "stem-cache" / "high"


def _hq_stem_cache_key(src_sha: str, audio_stream: int, model_preset: str, start: float | None, end: float | None) -> str:
    span = "full" if (start is None and end is None) else f"{start}:{end}"
    return hashlib.sha256(f"hq-v1|{src_sha}|{audio_stream}|{model_preset}|{span}".encode("utf-8")).hexdigest()[:24]


def _resolve_hq_stems_in_dir(directory: Path) -> dict[str, str] | None:
    if not directory.is_dir():
        return None
    def _pick(*patterns: str) -> Path | None:
        for pat in patterns:
            matches = sorted(directory.glob(pat))
            if matches and matches[0].is_file():
                return matches[0]
        return None
    speech = _pick("speech_roformer.wav", "speech_bandit.wav", "speech.wav", "*_speech.wav", "vocals.wav", "*_vocals.wav")
    sfx = _pick("sfx_bandit.wav", "sfx.wav", "*_sfx.wav")
    if speech is None or sfx is None:
        return None
    music = _pick("music_removed.wav", "music.wav", "*_music.wav", "bgm.wav", "*_bgm.wav")
    clean = _pick("clean_ensemble_speech_sfx.wav", "clean_ensemble.wav", "clean_bandit_speech_sfx.wav")
    out = {"speech": str(speech), "sfx": str(sfx)}
    if music is not None:
        out["music_removed"] = str(music)
    if clean is not None:
        out["clean_ensemble"] = str(clean)
    return out


def _slice_hq_stems_worker(
    py_exe: str,
    src_stems: dict[str, str],
    work_root: Path,
    *,
    offset_s: float,
    end_s: float | None,
) -> dict[str, str]:
    """Slice cached full/covering high-quality stems to [offset_s, end_s] in a short-lived subprocess."""
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "import numpy as np, soundfile as sf\n"
        "req = json.loads(sys.argv[1])\n"
        "out_dir = Path(req['out_dir'])\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "off_s, end_s = float(req['offset_s']), req['end_s']\n"
        "result = {}\n"
        "for key, p in req['stems'].items():\n"
        "    info = sf.info(p)\n"
        "    sr = info.samplerate\n"
        "    i0 = max(0, min(info.frames, int(round(off_s * sr))))\n"
        "    i1 = info.frames if end_s is None else max(i0 + 1, min(info.frames, int(round(float(end_s) * sr))))\n"
        "    with sf.SoundFile(p, 'r') as rf:\n"
        "        rf.seek(i0)\n"
        "        data = rf.read(i1 - i0, dtype='float32', always_2d=True)\n"
        "    dst = out_dir / f'{key}.wav'\n"
        "    sf.write(str(dst), data, sr, subtype='PCM_24')\n"
        "    result[key] = str(dst)\n"
        "if 'clean_ensemble' not in result and 'speech' in result and 'sfx' in result:\n"
        "    sp, sr = sf.read(result['speech'], dtype='float32', always_2d=True)\n"
        "    sx, _ = sf.read(result['sfx'], dtype='float32', always_2d=True)\n"
        "    n = min(len(sp), len(sx))\n"
        "    dst = out_dir / 'clean_ensemble.wav'\n"
        "    sf.write(str(dst), np.clip(sp[:n] + sx[:n], -0.999, 0.999), sr, subtype='PCM_24')\n"
        "    result['clean_ensemble'] = str(dst)\n"
        "print(json.dumps(result))\n"
    )
    payload = json.dumps({"stems": src_stems, "out_dir": str(work_root / "sliced_stems"),
                          "offset_s": offset_s, "end_s": end_s})
    proc = subprocess.run(
        [py_exe, "-X", "utf8", "-B", "-c", script, payload],
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"缓存高质量分轨切片失败：{proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _prune_hq_stem_cache(cache_root: Path, max_entries: int = 12, max_bytes: int = 4 * 1024 * 1024 * 1024) -> None:
    if not cache_root.is_dir():
        return
    entries = []
    for child in cache_root.iterdir():
        if not child.is_dir():
            continue
        meta_p = child / "meta.json"
        accessed = child.stat().st_mtime
        if meta_p.is_file():
            try:
                accessed = float(json.loads(meta_p.read_text(encoding="utf-8")).get("accessed_at") or accessed)
            except Exception:
                pass
        sz = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
        entries.append((accessed, sz, child))
    entries.sort(key=lambda item: item[0])
    total = sum(item[1] for item in entries)
    while entries and (len(entries) > max_entries or total > max_bytes):
        _, sz, victim = entries.pop(0)
        shutil.rmtree(victim, ignore_errors=True)
        total -= sz


def _hq_stem_cache_lookup(
    py_exe: str,
    src_sha: str,
    audio_stream: int,
    model_preset: str,
    start: float | None,
    end: float | None,
    reuse_stems_dir: str | None,
    use_stem_cache: bool,
    work_root: Path,
) -> tuple[dict[str, str], str, Path] | None:
    if reuse_stems_dir:
        rdir = Path(reuse_stems_dir).expanduser().resolve()
        stems = _resolve_hq_stems_in_dir(rdir)
        if stems is not None:
            if start is not None or end is not None:
                stems = _slice_hq_stems_worker(py_exe, stems, work_root, offset_s=float(start or 0.0), end_s=end)
            return stems, "reuse_stems_dir", rdir

    if not use_stem_cache:
        return None
    cache_root = _hq_stem_cache_root()
    if not cache_root.is_dir():
        return None

    def _try_dir(entry_dir: Path, label: str) -> tuple[dict[str, str], str, Path] | None:
        meta_p = entry_dir / "meta.json"
        if not meta_p.is_file():
            return None
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (meta.get("source_sha256") != src_sha
                or int(meta.get("audio_stream", -1)) != audio_stream
                or meta.get("model_preset") != model_preset):
            return None
        stems = _resolve_hq_stems_in_dir(entry_dir)
        if stems is None:
            return None
        c_start = meta.get("start")
        c_end = meta.get("end")
        exact = (c_start == start and c_end == end)
        full_cov = (c_start is None and c_end is None)
        range_cov = (
            c_start is not None and start is not None and float(c_start) <= float(start)
            and (c_end is None or (end is not None and float(c_end) >= float(end)))
        )
        if not (exact or full_cov or range_cov):
            return None
        meta["accessed_at"] = time.time()
        try:
            controller.save(meta_p, meta)
        except OSError:
            pass
        if not exact:
            base_off = float(c_start or 0.0)
            rel_start = max(0.0, float(start or 0.0) - base_off)
            rel_end = None if end is None else max(rel_start + 0.01, float(end) - base_off)
            stems = _slice_hq_stems_worker(py_exe, stems, work_root, offset_s=rel_start, end_s=rel_end)
        return stems, label, entry_dir

    exact_key = _hq_stem_cache_key(src_sha, audio_stream, model_preset, start, end)
    hit = _try_dir(cache_root / exact_key, "exact_region_cache")
    if hit is not None:
        return hit
    full_key = _hq_stem_cache_key(src_sha, audio_stream, model_preset, None, None)
    if full_key != exact_key:
        hit = _try_dir(cache_root / full_key, "full_file_cache")
        if hit is not None:
            return hit
    for child in sorted(cache_root.iterdir()):
        if child.is_dir() and child.name not in (exact_key, full_key):
            hit = _try_dir(child, "covering_region_cache")
            if hit is not None:
                return hit
    return None


def _process_high_quality_audio(
    *,
    py_exe: str,
    mode: str,
    src_path: Path,
    compute_target: str,
    authorized: bool,
    kaggle_slug: str | None,
    model_preset: str,
    start: float | None,
    end: float | None,
    audio_stream: int,
    vocals_output: str | None,
    sfx_output: str | None,
    bgm_output: str | None,
    clean_audio: str | None,
    output: str | None,
    output_video: str | None,
    new_bgm_path: Path | None,
    bgm_gain_db: float | None,
    voice_gain_db: float,
    bgm_start: float,
    bgm_fade_in: float,
    bgm_fade_out: float,
    speech_duck_db: float,
    automation_json: str | None,
    overwrite: bool,
    crossfade_seconds: float = 0.1,
    bgm_region_only: bool = False,
    preserve_clean_intervals: bool = True,
    use_stem_cache: bool = True,
    reuse_stems_dir: str | None = None,
) -> dict:
    """Universal cross-platform high-quality 3-stem (Bandit-v2 DnR v3 + BS-RoFormer) orchestrator.

    Every heavy inference step runs inside a short-lived child subprocess so 0 bytes of GPU VRAM
    or PyTorch RAM ever remain resident in the MCP server. Reuses cached full/region stems automatically.
    """
    work_root = audio_home() / "tmp" / f"hq-{uuid.uuid4().hex[:12]}"
    work_root.mkdir(parents=True, exist_ok=True)
    if compute_target == "kaggle":
        slug = (kaggle_slug or "").strip()
        if not slug or "/" not in slug:
            raise ValueError("quality='high' 且 compute_target='kaggle' 时必须提供有效的 kaggle_slug（如 'owner/minimax-cinematic-sep'）")
        out_dir = Path(output).expanduser().resolve() if output else (src_path.parent / f"{src_path.stem}_kaggle_sep")
        cmd_args = ["prepare", str(src_path), str(out_dir), "--slug", slug, "--model-preset", model_preset, "--audio-stream", str(audio_stream)]
        if start is not None:
            cmd_args.extend(["--start", str(start)])
        if end is not None:
            cmd_args.extend(["--end", str(end)])
        res = _run_cinematic_cli(py_exe, cmd_args, timeout=180)
        res["quality"] = "high"
        res["compute_target"] = "kaggle"
        return res

    # Local high-quality execution across Windows / macOS MPS / Linux CUDA & ROCm / CPU
    try:
        src_sha = _sha256_file(src_path)
        cached = _hq_stem_cache_lookup(
            py_exe, src_sha, audio_stream, model_preset, start, end,
            reuse_stems_dir, use_stem_cache, work_root,
        )
        if cached is not None:
            outs, cache_source, cache_dir = cached
            sep_res = {
                "status": "completed",
                "quality": "high",
                "compute_target": "local",
                "model_preset": model_preset,
                "stem_cache_hit": True,
                "stem_cache_source": cache_source,
                "stem_cache_dir": str(cache_dir),
                "outputs": outs,
            }
        else:
            cmd_args = ["run-local", str(src_path), str(work_root), "--model-preset", model_preset, "--audio-stream", str(audio_stream)]
            if start is not None:
                cmd_args.extend(["--start", str(start)])
            if end is not None:
                cmd_args.extend(["--end", str(end)])
            if authorized:
                cmd_args.append("--authorized")
            sep_res = _run_cinematic_cli(py_exe, cmd_args, timeout=900)
            if sep_res.get("status") != "completed":
                sep_res["quality"] = "high"
                sep_res["compute_target"] = "local"
                return sep_res
            outs = sep_res["outputs"]
            sep_res["stem_cache_hit"] = False
            if use_stem_cache:
                cache_root = _hq_stem_cache_root()
                ckey = _hq_stem_cache_key(src_sha, audio_stream, model_preset, start, end)
                entry_dir = cache_root / ckey
                entry_dir.mkdir(parents=True, exist_ok=True)
                for key_name, fname in (
                    ("speech", "speech.wav"),
                    ("sfx", "sfx.wav"),
                    ("music_removed", "music_removed.wav"),
                    ("clean_ensemble", "clean_ensemble.wav"),
                ):
                    if outs.get(key_name) and Path(outs[key_name]).is_file():
                        shutil.copy2(outs[key_name], entry_dir / fname)
                now = time.time()
                controller.save(entry_dir / "meta.json", {
                    "source_sha256": src_sha, "audio_stream": audio_stream,
                    "model_preset": model_preset, "start": start, "end": end,
                    "created_at": now, "accessed_at": now,
                })
                _prune_hq_stem_cache(cache_root)
                sep_res["stem_cache_dir"] = str(entry_dir)

        delivered: dict[str, str] = {}
        parent = src_path.parent
        stem = src_path.stem

        def _deliver(src_f: str | None, dest_str: str | None, default_name: str | None = None) -> str | None:
            if not src_f or not Path(src_f).is_file():
                return None
            dest = Path(dest_str).expanduser().resolve() if dest_str else (parent / default_name if default_name else None)
            if dest is None:
                return None
            if dest.exists() and not overwrite:
                raise ValueError(f"输出文件已存在：{dest}（传 overwrite=true 可覆盖）")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dest)
            return str(dest)

        if mode == "separate":
            delivered["vocals"] = _deliver(outs.get("speech"), vocals_output, f"{stem}_speech.wav")
            delivered["sfx"] = _deliver(outs.get("sfx"), sfx_output, f"{stem}_sfx.wav")
            delivered["bgm"] = _deliver(outs.get("music_removed"), bgm_output, f"{stem}_music.wav")
            if clean_audio or output:
                delivered["clean_audio"] = _deliver(outs.get("clean_ensemble"), clean_audio or output)
            sep_res["outputs"] = {k: v for k, v in delivered.items() if v}
            return sep_res

        # remove_bgm / replace_bgm
        if vocals_output:
            delivered["vocals"] = _deliver(outs.get("speech"), vocals_output)
        if sfx_output:
            delivered["sfx"] = _deliver(outs.get("sfx"), sfx_output)
        if bgm_output:
            delivered["bgm"] = _deliver(outs.get("music_removed"), bgm_output)
        if clean_audio:
            delivered["clean_audio"] = _deliver(outs.get("clean_ensemble"), clean_audio)

        final_wav = Path(output).expanduser().resolve() if output else (work_root / "final_mix.wav")
        if mode == "remove_vocals":
            mix_args = [
                "mix-stems",
                "--speech", outs["speech"],
                "--sfx", outs["sfx"],
                "--output-wav", str(final_wav),
                "--speech-gain-db", "-120.0",
                "--sfx-gain-db", "0.0",
                "--duck-db", "0.0",
                "--source-audio", str(src_path),
                "--audio-stream", str(audio_stream),
                "--crossfade-seconds", str(crossfade_seconds),
            ]
            if outs.get("speech"):
                mix_args.extend(["--removed-stem", str(outs["speech"])])
            if outs.get("music_removed"):
                mix_args.extend([
                    "--bgm", str(outs["music_removed"]),
                    "--bgm-gain-db", "0.0",
                    "--bgm-start", "0.0",
                    "--bgm-fade-in", "0.0",
                    "--bgm-fade-out", "0.0",
                    "--bgm-region-only",
                ])
        else:
            mix_args = [
                "mix-stems",
                "--speech", outs["speech"],
                "--sfx", outs["sfx"],
                "--output-wav", str(final_wav),
                "--speech-gain-db", str(voice_gain_db),
                "--sfx-gain-db", "0.0",
                "--duck-db", str(speech_duck_db),
                "--source-audio", str(src_path),
                "--audio-stream", str(audio_stream),
                "--crossfade-seconds", str(crossfade_seconds),
            ]
            if outs.get("music_removed"):
                mix_args.extend(["--removed-stem", str(outs["music_removed"])])
            if mode == "replace_bgm" and new_bgm_path is not None:
                mix_args.extend([
                    "--bgm", str(new_bgm_path),
                    "--bgm-gain-db", str(bgm_gain_db if bgm_gain_db is not None else -10.0),
                    "--bgm-start", str(bgm_start),
                    "--bgm-fade-in", str(bgm_fade_in),
                    "--bgm-fade-out", str(bgm_fade_out),
                ])
                if bgm_region_only:
                    mix_args.append("--bgm-region-only")
        if start is not None:
            mix_args.extend(["--splice-start", str(start)])
        if end is not None:
            mix_args.extend(["--splice-end", str(end)])
        if not preserve_clean_intervals:
            mix_args.append("--no-preserve-clean-intervals")
        if automation_json:
            mix_args.extend(["--automation-json", str(automation_json)])
        if output_video:
            out_v = Path(output_video).expanduser().resolve()
            if out_v.exists() and not overwrite:
                raise ValueError(f"输出视频已存在：{out_v}（传 overwrite=true 可覆盖）")
            mix_args.extend(["--source-video", str(src_path), "--output-video", str(out_v)])

        mix_res = _run_cinematic_cli(py_exe, mix_args, timeout=300)
        if clean_audio and mode == "replace_bgm" and not new_bgm_path:
            delivered["clean_audio"] = str(final_wav)
        if output:
            delivered["audio"] = str(final_wav)
        if output_video:
            delivered["video"] = str(Path(output_video).expanduser().resolve())
        return {
            **sep_res,
            "mode": mode,
            "outputs": {k: v for k, v in delivered.items() if v},
            "mix": mix_res,
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def process_audio_bgm(
    mode: str,
    source: str | None = None,
    output: str | None = None,
    vocals_output: str | None = None,
    accompaniment_output: str | None = None,
    sfx_output: str | None = None,
    bgm_output: str | None = None,
    separate_sfx: bool = True,
    clean_audio: str | None = None,
    output_video: str | None = None,
    video_audio_codec: str = "auto",
    start: float | None = None,
    end: float | None = None,
    audio_stream: int = 0,
    bit_depth: int = 24,
    preserve_channels: bool = True,
    execution: str = "auto",
    job_id: str | None = None,
    overwrite: bool = False,
    engine: str = "auto",
    provider: str = "auto",
    num_threads: int | None = None,
    chunk_seconds: float | None = None,
    overlap_seconds: float | None = None,
    model_path: str | None = None,
    sfx_gain: float = 1.2,
    harmonic_weight: float = 1.25,
    crossfade_seconds: float = 0.1,
    new_bgm_path: str | None = None,
    new_bgm_asset_id: str | None = None,
    script_id: str | None = None,
    bgm_gain_db: float | None = None,
    voice_gain_db: float = 0.0,
    bgm_start: float = 0.0,
    bgm_fade_in: float = 0.5,
    bgm_fade_out: float = 1.0,
    bgm_loop: bool = True,
    bgm_region_only: bool = False,
    auto_align_bgm: bool | None = None,
    bgm_headroom_db: float = 10.0,
    reference_bgm_path: str | None = None,
    reference_bgm_db: float | None = None,
    bgm_loudness_group: str | None = None,
    quality: str = "fast",
    compute_target: str = "local",
    authorized: bool = False,
    kaggle_slug: str | None = None,
    model_preset: str = "cinematic_ensemble",
    speech_duck_db: float = -3.5,
    automation_json: str | None = None,
    preserve_clean_intervals: bool = True,
    use_stem_cache: bool = True,
    reuse_stems_dir: str | None = None,
) -> dict:
    """Unified workflow entry point for separate / remove_bgm / replace_bgm / mix_bgm / cancel."""
    if mode not in VALID_MODES:
        raise ValueError(f"mode 必须是 {sorted(VALID_MODES)} 之一")
    if quality not in VALID_QUALITIES:
        raise ValueError(f"quality 必须是 {sorted(VALID_QUALITIES)} 之一")
    if compute_target not in VALID_COMPUTE_TARGETS:
        raise ValueError(f"compute_target 必须是 {sorted(VALID_COMPUTE_TARGETS)} 之一")
    if model_preset not in VALID_MODEL_PRESETS:
        raise ValueError(f"model_preset 必须是 {sorted(VALID_MODEL_PRESETS)} 之一")
    if type(authorized) is not bool:
        raise ValueError("authorized 必须是布尔值")
    if type(use_stem_cache) is not bool:
        raise ValueError("use_stem_cache 必须是布尔值")
    if type(preserve_clean_intervals) is not bool:
        raise ValueError("preserve_clean_intervals 必须是布尔值")
    if reuse_stems_dir is not None:
        rdir = Path(reuse_stems_dir).expanduser()
        if not rdir.is_absolute() or not rdir.is_dir():
            raise ValueError(f"reuse_stems_dir 必须是已存在的绝对目录路径：{reuse_stems_dir}")
        reuse_stems_dir = str(rdir.resolve())
    speech_duck_db = _validate_finite_num(speech_duck_db, "speech_duck_db", lo=-24.0, hi=0.0)
    if mode == "cancel":
        return _cancel_job(job_id)

    if not source or not isinstance(source, str):
        raise ValueError("必须提供音视频路径或链接 source")
    if source.strip().lower().startswith(("http://", "https://", "file://")) or source.strip().startswith(("ast-", "ver-")):
        edit_scripts = Path(__file__).resolve().parent / "skills" / "edit-from-source" / "scripts"
        if str(edit_scripts) not in sys.path:
            sys.path.insert(0, str(edit_scripts))
        from media_input import resolve_media_input

        src_path = resolve_media_input(source, label="source")
    else:
        src_path = Path(source).expanduser()
        if not src_path.is_absolute():
            raise ValueError("source 必须是绝对路径、https:// URL 或 Studio Vault ast-... ID")
        if not src_path.is_file():
            raise ValueError(f"找不到源文件：{src_path}")
        src_path = src_path.resolve()

    if execution not in VALID_EXECUTIONS:
        raise ValueError(f"execution 必须是 {sorted(VALID_EXECUTIONS)} 之一")
    if engine not in VALID_ENGINES:
        raise ValueError(f"engine 必须是 {sorted(VALID_ENGINES)} 之一")
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"provider 必须是 {sorted(VALID_PROVIDERS)} 之一")
    if video_audio_codec not in VALID_VIDEO_AUDIO_CODECS:
        raise ValueError(f"video_audio_codec 必须是 {sorted(VALID_VIDEO_AUDIO_CODECS)} 之一")
    if bit_depth not in (16, 24, 32):
        raise ValueError("bit_depth 仅支持 16、24 或 32")
    if type(audio_stream) is not int or audio_stream < 0:
        raise ValueError("audio_stream 必须是非负整数")
    if (
        type(preserve_channels) is not bool
        or type(overwrite) is not bool
        or type(bgm_loop) is not bool
        or type(bgm_region_only) is not bool
        or type(separate_sfx) is not bool
        or (auto_align_bgm is not None and type(auto_align_bgm) is not bool)
    ):
        raise ValueError("布尔参数类型无效")
    if num_threads is not None and (type(num_threads) is not int or not 1 <= num_threads <= 32):
        raise ValueError("num_threads 必须是 1..32 的整数")
    if chunk_seconds is not None:
        chunk_seconds = _validate_finite_num(chunk_seconds, "chunk_seconds", lo=1.0, hi=60.0)
    if overlap_seconds is not None:
        overlap_seconds = _validate_finite_num(overlap_seconds, "overlap_seconds", lo=0.0, hi=10.0)
    if start is not None:
        start = _validate_finite_num(start, "start", lo=0.0)
    if end is not None:
        end = _validate_finite_num(end, "end", lo=0.0)
        if start is not None and end <= start:
            raise ValueError("end 必须大于 start")

    sfx_gain = _validate_finite_num(sfx_gain, "sfx_gain", lo=0.0, hi=4.0)
    harmonic_weight = _validate_finite_num(harmonic_weight, "harmonic_weight", lo=0.1, hi=10.0)
    crossfade_seconds = _validate_finite_num(crossfade_seconds, "crossfade_seconds", lo=0.0, hi=5.0)
    explicit_bgm_gain = bgm_gain_db is not None
    if explicit_bgm_gain:
        bgm_gain_db = _validate_finite_num(bgm_gain_db, "bgm_gain_db", lo=-60.0, hi=24.0)
    effective_auto_align = (not explicit_bgm_gain) if auto_align_bgm is None else auto_align_bgm
    bgm_headroom_db = _validate_finite_num(bgm_headroom_db, "bgm_headroom_db", lo=0.0, hi=36.0)
    if reference_bgm_db is not None:
        reference_bgm_db = _validate_finite_num(reference_bgm_db, "reference_bgm_db", lo=-60.0, hi=0.0)
    ref_bgm_path: Path | None = None
    if reference_bgm_path is not None:
        ref_bgm_path = Path(reference_bgm_path).expanduser()
        if not ref_bgm_path.is_absolute() or not ref_bgm_path.is_file():
            raise ValueError(f"reference_bgm_path 必须是已存在的绝对路径：{ref_bgm_path}")
        ref_bgm_path = ref_bgm_path.resolve()
    voice_gain_db = _validate_finite_num(voice_gain_db, "voice_gain_db", lo=-60.0, hi=24.0)
    bgm_start = _validate_finite_num(bgm_start, "bgm_start", lo=0.0)
    bgm_fade_in = _validate_finite_num(bgm_fade_in, "bgm_fade_in", lo=0.0, hi=30.0)
    bgm_fade_out = _validate_finite_num(bgm_fade_out, "bgm_fade_out", lo=0.0, hi=30.0)

    protected = [src_path]
    bgm_path: Path | None = None
    if mode in {"replace_bgm", "mix_bgm"}:
        if not new_bgm_path and new_bgm_asset_id:
            import asset_vault

            is_ver = isinstance(new_bgm_asset_id, str) and new_bgm_asset_id.startswith("ver-")
            resolved_bgm = asset_vault.resolve_asset_file_path(
                asset_id=None if is_ver else new_bgm_asset_id,
                version_id=new_bgm_asset_id if is_ver else None,
            )
            if not resolved_bgm:
                raise ValueError(f"无法从 Studio Vault 解析 new_bgm_asset_id：{new_bgm_asset_id}")
            new_bgm_path = resolved_bgm
        if not new_bgm_path or not isinstance(new_bgm_path, str):
            raise ValueError(f"{mode} 模式必须提供 new_bgm_path 或 new_bgm_asset_id")
        bgm_path = Path(new_bgm_path).expanduser()
        if not bgm_path.is_absolute() or not bgm_path.is_file():
            raise ValueError(f"new_bgm_path 必须是已存在的绝对路径：{bgm_path}")
        bgm_path = bgm_path.resolve()
        protected.append(bgm_path)
        if script_id and new_bgm_asset_id:
            try:
                import studio_audio

                studio_audio.studio_audio(
                    "usage",
                    asset=new_bgm_asset_id,
                    script_id=script_id,
                    usage_role="bgm",
                    in_s=start,
                    out_s=end,
                    gain_db=bgm_gain_db,
                    bgm_loudness_group=bgm_loudness_group,
                    record=True,
                )
            except Exception:
                pass

    clean_path: Path | None = None
    reusing_clean = False
    if clean_audio is not None:
        clean_path = Path(clean_audio).expanduser()
        if not clean_path.is_absolute():
            raise ValueError("clean_audio 必须是绝对路径")
        if mode in {"mix_bgm", "replace_bgm"} and clean_path.is_file():
            reusing_clean = True
            protected.append(clean_path.resolve())
        elif mode == "replace_bgm":
            _check_output_safe(clean_path, protected, overwrite, "clean_audio")

    needs_uvr = mode in {"separate", "remove_bgm", "remove_vocals"} or (mode == "replace_bgm" and not reusing_clean)

    # High-quality 3-stem cinematic route (local GPU/MPS/CPU or free Kaggle GPU)
    if quality == "high" and mode in {"separate", "remove_bgm", "remove_vocals", "replace_bgm"}:
        py_hq, hq_mods, _ = _select_python(require_uvr=False)
        hq_base_missing = [m for m in ("av", "numpy", "scipy", "soundfile") if not hq_mods.get(m)]
        if not py_hq or hq_base_missing:
            guidance = _install_guidance(py_hq, hq_base_missing)
            raise ValueError(f"缺少基础音频依赖：{', '.join(hq_base_missing)}。{guidance['install_command']}")
        return _process_high_quality_audio(
            py_exe=py_hq,
            mode=mode,
            src_path=src_path,
            compute_target=compute_target,
            authorized=authorized,
            kaggle_slug=kaggle_slug,
            model_preset=model_preset,
            start=start,
            end=end,
            audio_stream=audio_stream,
            vocals_output=vocals_output,
            sfx_output=sfx_output,
            bgm_output=bgm_output,
            clean_audio=clean_audio,
            output=output,
            output_video=output_video,
            new_bgm_path=bgm_path,
            bgm_gain_db=bgm_gain_db if explicit_bgm_gain else None,
            voice_gain_db=voice_gain_db,
            bgm_start=bgm_start,
            bgm_fade_in=bgm_fade_in,
            bgm_fade_out=bgm_fade_out,
            speech_duck_db=speech_duck_db,
            automation_json=automation_json,
            overwrite=overwrite,
            crossfade_seconds=crossfade_seconds,
            bgm_region_only=bgm_region_only,
            preserve_clean_intervals=preserve_clean_intervals,
            use_stem_cache=use_stem_cache,
            reuse_stems_dir=reuse_stems_dir,
        )

    # Check Python & dependencies first with actionable instructions
    has_reuse_stems = bool(reuse_stems_dir and (
        (Path(reuse_stems_dir) / "vocals.wav").is_file()
        or list(Path(reuse_stems_dir).glob("*_vocals.wav"))
    ))
    py_exe, py_mods, inspected = _select_python(require_uvr=needs_uvr and not has_reuse_stems)
    base_missing = [m for m in ("av", "numpy", "scipy", "soundfile") if not py_mods.get(m)]
    engine_missing = [] if (not needs_uvr or has_reuse_stems or py_mods.get("onnxruntime") or py_mods.get("sherpa_onnx")) else ["onnxruntime"]
    missing = base_missing + engine_missing
    if not py_exe or missing:
        guidance = _install_guidance(py_exe, missing)
        raise ValueError(
            f"缺少本地音频处理依赖：{', '.join(missing)}。"
            f"请在对应环境运行：{guidance['install_command']}；"
            f"{guidance['env_override_hint']}"
        )

    # Check model integrity (never silently download!)
    resolved_model_str: str | None = None
    resolved_model_sha: str | None = None
    if needs_uvr and not has_reuse_stems:
        model_info = inspect_model(model_path=model_path, extra_roots=[src_path.parent])
        if model_info["status"] != "ready":
            return {
                "status": "model_required",
                "mode": mode,
                "model": model_info,
                "download_requires_authorization": True,
                "download_request": _build_download_request(model_info),
                "next_action": _build_download_request(model_info)["next_action"],
            }
        resolved_model_str = model_info["path"]
        resolved_model_sha = model_info.get("actual_sha256") or MODEL_SHA256
        if not _is_isolated_model_override(model_path=None, model_dir=None):
            _record_model_registry(Path(resolved_model_str))

    # Resolve & validate output paths
    stem = src_path.stem
    parent = src_path.parent
    voc_path: Path | None = None
    acc_path: Path | None = None
    sfx_path: Path | None = None
    bgm_stem_path: Path | None = None
    out_audio_path: Path | None = None
    out_video_path: Path | None = None

    if mode == "separate":
        voc_path = Path(vocals_output).expanduser() if vocals_output else (parent / f"{stem}_vocals.wav")
        acc_path = Path(accompaniment_output).expanduser() if accompaniment_output else (parent / f"{stem}_accompaniment.wav")
        if sfx_output is not None:
            sfx_path = Path(sfx_output).expanduser()
        elif separate_sfx:
            sfx_path = parent / f"{stem}_sfx.wav"
        if bgm_output is not None:
            bgm_stem_path = Path(bgm_output).expanduser()
        elif separate_sfx:
            bgm_stem_path = parent / f"{stem}_bgm.wav"

        out_items = [("vocals_output", voc_path), ("accompaniment_output", acc_path)]
        if sfx_path is not None:
            out_items.append(("sfx_output", sfx_path))
        if bgm_stem_path is not None:
            out_items.append(("bgm_output", bgm_stem_path))
        seen_outputs: set[str] = set()
        for label, opath in out_items:
            _check_output_safe(opath, protected, overwrite, label)
            key = os.path.normcase(str(opath.resolve()))
            if key in seen_outputs:
                raise ValueError(f"分轨输出路径重复（{label}）：{opath}")
            seen_outputs.add(key)
    else:
        if output_video is not None:
            out_video_path = Path(output_video).expanduser()
            _check_output_safe(out_video_path, protected, overwrite, "output_video")
        if output is not None:
            out_audio_path = Path(output).expanduser()
            _check_output_safe(out_audio_path, protected, overwrite, "output")
        elif out_video_path is None:
            suffix = "_no_bgm.wav" if mode == "remove_bgm" else ("_no_vocals.wav" if mode == "remove_vocals" else "_new_bgm.wav")
            out_audio_path = parent / f"{stem}{suffix}"
            _check_output_safe(out_audio_path, protected, overwrite, "output")
        if vocals_output is not None:
            voc_path = Path(vocals_output).expanduser()
            _check_output_safe(voc_path, protected, overwrite, "vocals_output")
        if accompaniment_output is not None:
            acc_path = Path(accompaniment_output).expanduser()
            _check_output_safe(acc_path, protected, overwrite, "accompaniment_output")
        if sfx_output is not None:
            sfx_path = Path(sfx_output).expanduser()
            _check_output_safe(sfx_path, protected, overwrite, "sfx_output")
        if bgm_output is not None:
            bgm_stem_path = Path(bgm_output).expanduser()
            _check_output_safe(bgm_stem_path, protected, overwrite, "bgm_output")

    # Quick media probe to validate audio/video streams and decide sync vs background
    media_meta = _probe_media_via_worker(py_exe, src_path, audio_stream=audio_stream)
    if out_video_path is not None and not media_meta.get("has_video"):
        raise ValueError(f"指定了 output_video，但源文件不包含视频流：{src_path}")

    total_dur = float(media_meta.get("duration") or 0.0)
    eff_start = start if start is not None else 0.0
    eff_end = end if end is not None else total_dur
    region_dur = max(0.0, eff_end - eff_start) if total_dur > 0 else 0.0

    target_anchor_dir = (out_video_path or out_audio_path or src_path).resolve().parent
    loudness_group_key = (
        bgm_loudness_group.strip()
        if isinstance(bgm_loudness_group, str) and bgm_loudness_group.strip()
        else os.path.normcase(str(target_anchor_dir))
    )
    baseline_file = audio_home() / "bgm-loudness-baselines.json"

    spec = {
        "mode": mode,
        "source": str(src_path),
        "output": str(out_audio_path.resolve()) if out_audio_path else None,
        "vocals_output": str(voc_path.resolve()) if voc_path else None,
        "accompaniment_output": str(acc_path.resolve()) if acc_path else None,
        "sfx_output": str(sfx_path.resolve()) if sfx_path else None,
        "bgm_output": str(bgm_stem_path.resolve()) if bgm_stem_path else None,
        "separate_sfx": separate_sfx,
        "clean_audio": str(clean_path.resolve()) if clean_path else None,
        "output_video": str(out_video_path.resolve()) if out_video_path else None,
        "video_audio_codec": video_audio_codec,
        "start": start,
        "end": end,
        "audio_stream": audio_stream,
        "bit_depth": bit_depth,
        "preserve_channels": preserve_channels,
        "engine": engine,
        "provider": provider,
        "num_threads": num_threads,
        "chunk_seconds": chunk_seconds,
        "overlap_seconds": overlap_seconds,
        "model_path": resolved_model_str,
        "sfx_gain": sfx_gain,
        "harmonic_weight": harmonic_weight,
        "crossfade_seconds": crossfade_seconds,
        "new_bgm_path": str(bgm_path) if bgm_path else None,
        "bgm_gain_db": bgm_gain_db if explicit_bgm_gain else -12.0,
        "bgm_gain_explicit": explicit_bgm_gain,
        "auto_align_bgm": effective_auto_align,
        "bgm_headroom_db": bgm_headroom_db,
        "reference_bgm_path": str(ref_bgm_path) if ref_bgm_path else None,
        "reference_bgm_db": reference_bgm_db,
        "bgm_loudness_group": loudness_group_key,
        "bgm_baseline_file": str(baseline_file),
        "voice_gain_db": voice_gain_db,
        "bgm_start": bgm_start,
        "bgm_fade_in": bgm_fade_in,
        "bgm_fade_out": bgm_fade_out,
        "bgm_loop": bgm_loop,
        "bgm_region_only": bgm_region_only,
        "preserve_clean_intervals": preserve_clean_intervals,
        "use_stem_cache": use_stem_cache,
        "stem_cache_dir": str(audio_home() / "stem-cache" / "fast") if use_stem_cache else None,
        "reuse_stems_dir": reuse_stems_dir,
        "source_sha256": _sha256_file(src_path) if (use_stem_cache or reuse_stems_dir) else None,
        "model_sha256": resolved_model_sha,
    }

    if execution == "auto":
        threshold = SYNC_UVR_REGION_LIMIT_SECONDS if needs_uvr else SYNC_MIX_DURATION_LIMIT_SECONDS
        use_background = region_dur > threshold
    else:
        use_background = execution == "background"

    if use_background:
        return _start_background_job(py_exe, spec, region_dur, needs_uvr)

    # Synchronous execution inside isolated worker subprocess (zero RSS retention in MCP server!)
    jobs_tmp = audio_home() / "tmp"
    jobs_tmp.mkdir(parents=True, exist_ok=True)
    spec_file = jobs_tmp / f"sync-{uuid.uuid4().hex[:12]}.json"
    try:
        spec_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            [py_exe, "-X", "utf8", "-B", str(WORKER_SCRIPT), "process", "--spec", str(spec_file)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=SYNC_SUBPROCESS_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"worker exited with code {proc.returncode}"
            raise RuntimeError(f"音频处理失败：{detail}")
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(
            f"同步音频处理超过 {SYNC_SUBPROCESS_TIMEOUT_SECONDS} 秒上限；"
            "长音频请传 execution='background' 以后台独立进程运行并通过 audio_separation_status(job_id=...) 轮询进度。"
        ) from exc
    finally:
        spec_file.unlink(missing_ok=True)


def _start_background_job(py_exe: str, spec: dict, region_dur: float, needs_uvr: bool) -> dict:
    job_id = f"asep-{uuid.uuid4().hex[:24]}"
    job = audio_home() / "jobs" / job_id
    job.mkdir(parents=True, exist_ok=True)
    now = time.time()
    est_s = round(region_dur / 1.2 + 6.0, 1) if needs_uvr else round(max(2.0, region_dur / 40.0), 1)
    controller.save(job / "request.json", {"python": py_exe, "spec": spec, "created_at": now})
    controller.save(job / "status.json", {
        "job_id": job_id,
        "phase": "queued",
        "mode": spec["mode"],
        "source": spec["source"],
        "estimated_seconds": est_s,
        "created_at": now,
        "updated_at": now,
    })
    try:
        controller.background("worker", job, "worker.log", script=Path(__file__).resolve(), arguments=(str(job),))
    except OSError as exc:
        controller.save(job / "status.json", {
            "job_id": job_id,
            "phase": "failed",
            "mode": spec["mode"],
            "source": spec["source"],
            "error": f"启动后台进程失败：{exc}",
            "created_at": now,
            "updated_at": time.time(),
        })
        raise
    state = _job_status(job_id)
    state["status"] = "started"
    state["next_action"] = f"后台独立进程已启动，请用 audio_separation_status(job_id='{job_id}') 查看进度与成品。"
    return state


def _run_detached_worker(job_id: str, job_dir_arg: str | None = None) -> int:
    job = Path(job_dir_arg).resolve() if job_dir_arg else _job_dir(job_id)
    req = controller.read_json(job / "request.json")
    py_exe = req["python"]
    spec = req["spec"]
    spec_file = job / "worker-spec.json"
    progress_file = job / "progress.json"
    cancel_flag = job / "cancel.request"
    created_at = req.get("created_at", time.time())

    with controller.exclusive_file_lock(job / "worker.lock", "Audio separation job already active"):
        if cancel_flag.exists():
            controller.save(job / "status.json", {
                "job_id": job_id,
                "phase": "cancelled",
                "mode": spec["mode"],
                "source": spec["source"],
                "created_at": created_at,
                "updated_at": time.time(),
            })
            return 0

        controller.save(job / "status.json", {
            "job_id": job_id,
            "phase": "running",
            "mode": spec["mode"],
            "source": spec["source"],
            "pid": os.getpid(),
            "created_at": created_at,
            "updated_at": time.time(),
        })
        spec_file.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")

        try:
            proc = subprocess.Popen(
                [
                    py_exe, "-X", "utf8", "-B", str(WORKER_SCRIPT), "process",
                    "--spec", str(spec_file),
                    "--progress-file", str(progress_file),
                    "--cancel-flag", str(cancel_flag),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            stdout, stderr = proc.communicate()
            if proc.returncode == 3 or cancel_flag.exists():
                controller.save(job / "status.json", {
                    "job_id": job_id,
                    "phase": "cancelled",
                    "mode": spec["mode"],
                    "source": spec["source"],
                    "created_at": created_at,
                    "updated_at": time.time(),
                })
                return 0
            if proc.returncode != 0:
                err_msg = (stderr or "").strip() or (stdout or "").strip() or f"worker exited with code {proc.returncode}"
                controller.save(job / "status.json", {
                    "job_id": job_id,
                    "phase": "failed",
                    "mode": spec["mode"],
                    "source": spec["source"],
                    "error": err_msg,
                    "created_at": created_at,
                    "updated_at": time.time(),
                })
                return 1
            result = json.loads((stdout or "").strip().splitlines()[-1])
            controller.save(job / "status.json", {
                "job_id": job_id,
                "phase": "completed",
                "mode": spec["mode"],
                "source": spec["source"],
                "result": result,
                "outputs": result.get("outputs", {}),
                "metrics": result.get("metrics"),
                "bgm_mix": result.get("bgm_mix"),
                "video_remux": result.get("video_remux"),
                "elapsed_seconds": result.get("elapsed_seconds"),
                "peak_rss_mb": result.get("peak_rss_mb"),
                "effective_provider": result.get("effective_provider"),
                "engine": result.get("engine"),
                "created_at": created_at,
                "updated_at": time.time(),
            })
            return 0
        except Exception as exc:
            controller.save(job / "status.json", {
                "job_id": job_id,
                "phase": "failed",
                "mode": spec["mode"],
                "source": spec["source"],
                "error": str(exc),
                "created_at": created_at,
                "updated_at": time.time(),
            })
            return 1
        finally:
            spec_file.unlink(missing_ok=True)


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MiniMax Design audio separation background runner")
    parser.add_argument("command", choices=("worker", "status"))
    parser.add_argument("job_id")
    parser.add_argument("job_dir", nargs="?", default=None)
    parser.add_argument("--log-file", default=None)
    args = parser.parse_args(argv)
    if args.log_file:
        log_path = Path(args.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_path.open("a", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = log_handle
        sys.stderr = log_handle
    if args.command == "worker":
        return _run_detached_worker(args.job_id, args.job_dir)
    print(json.dumps(_job_status(args.job_id), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
