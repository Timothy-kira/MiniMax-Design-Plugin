"""Exercise local audio separation, BGM removal, streaming mix/remux, and authorized model download."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

import audio_separation as sep_mod
import server
from tool_registry import TOOLS, valid_arguments


SCRIPTS_DIR = Path(__file__).resolve().parent / "skills" / "audio-separation" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _call(name: str, **arguments):
    return server.dispatch({"method": "tools/call", "params": {"name": name, "arguments": arguments}})


def _call_ok(name: str, **arguments):
    reply = _call(name, **arguments)
    assert not reply.get("isError"), reply
    return reply["structuredContent"]


@pytest.fixture
def isolated_audio_env(tmp_path, monkeypatch):
    home = tmp_path / "audio-home"
    models = tmp_path / "models"
    monkeypatch.setenv("MINIMAX_DESIGN_AUDIO_HOME", str(home))
    monkeypatch.setenv("MINIMAX_DESIGN_AUDIO_MODEL_DIR", str(models))
    monkeypatch.delenv("MINIMAX_DESIGN_UVR_MODEL", raising=False)
    sep_mod._HASH_CACHE.clear()
    return home, models


def _start_range_http_server(payload: bytes, *, cut_first_at: int | None = None):
    state = {"requests": 0, "range_headers": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            state["requests"] += 1
            rng = self.headers.get("Range")
            state["range_headers"].append(rng)
            total = len(payload)
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=", 1)[1].split("-", 1)[0])
                chunk = payload[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.end_headers()
            if cut_first_at is not None and state["requests"] == 1:
                self.wfile.write(payload[:cut_first_at])
                self.wfile.flush()
                return
            self.wfile.write(payload)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}/model.onnx", state


def test_tool_schemas_strict_and_read_batch_registered():
    for name in ("audio_separation_status", "prepare_audio_separation_model", "process_audio_bgm"):
        assert name in TOOLS
        _, schema = TOOLS[name]
        assert schema["inputSchema"]["additionalProperties"] is False

    _, status_schema = TOOLS["audio_separation_status"]
    assert status_schema.get("annotations", {}).get("readOnlyHint") is True
    assert valid_arguments(status_schema, {})
    assert not valid_arguments(status_schema, {"unknown_arg": 1})

    _, proc_schema = TOOLS["process_audio_bgm"]
    assert not valid_arguments(proc_schema, {})  # missing required 'mode'
    assert valid_arguments(proc_schema, {
        "mode": "separate", "source": "/tmp/a.wav",
        "sfx_output": "/tmp/a_sfx.wav", "bgm_output": "/tmp/a_bgm.wav", "separate_sfx": True,
    })
    assert not valid_arguments(proc_schema, {"mode": "separate", "bogus": True})

    # Verify read_batch lists audio_separation_status
    _, batch_schema = TOOLS["read_batch"]
    batch_tools = batch_schema["inputSchema"]["properties"]["operations"]["items"]["properties"]["tool"]["enum"]
    assert "audio_separation_status" in batch_tools


def test_canonical_model_dir_registry_local_discovery_and_zero_download_adopt(tmp_path, monkeypatch):
    fake_payload = b"UVR_CANONICAL_MODEL_PAYLOAD_" * 4096
    fake_sha = hashlib.sha256(fake_payload).hexdigest()
    monkeypatch.setattr(sep_mod, "MODEL_BYTES", len(fake_payload))
    monkeypatch.setattr(sep_mod, "MODEL_SHA256", fake_sha)
    monkeypatch.setattr(sep_mod, "_HASH_CACHE", {})

    # Clear explicit single-dir overrides so canonical + registry + local discovery run
    for var in ("MINIMAX_DESIGN_AUDIO_MODEL_DIR", "MINIMAX_DESIGN_AUDIO_HOME", "MINIMAX_DESIGN_UVR_MODEL"):
        monkeypatch.delenv(var, raising=False)
    fake_home = tmp_path / "home"
    models_root = fake_home / ".minimax-design" / "models"
    monkeypatch.setenv("MINIMAX_DESIGN_MODELS_DIR", str(models_root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    def fail_network(*_args, **_kwargs):
        raise AssertionError("Existing verified local model must never trigger network download")

    monkeypatch.setattr(sep_mod, "_open_url", fail_network)
    monkeypatch.setattr(sep_mod, "urlopen", fail_network)

    # 1. Model sitting in a subdirectory under cwd (like voice_extract_*/UVR-MDX-NET-Voc_FT.onnx) is discovered automatically!
    work_dir = tmp_path / "workspace"
    existing_dir = work_dir / "voice_extract_existing"
    existing_dir.mkdir(parents=True)
    existing_file = existing_dir / sep_mod.MODEL_FILENAME
    existing_file.write_bytes(fake_payload)
    monkeypatch.chdir(work_dir)

    found = sep_mod.inspect_model()
    assert found["status"] == "ready"
    assert found["resolved_via"] == "discovered_local"
    assert Path(found["path"]).resolve() == existing_file.resolve()
    assert found["canonical_path"] == str((models_root / "audio-separation" / sep_mod.MODEL_FILENAME).resolve())

    # prepare_audio_separation_model sees it as already_ready and never downloads
    prep = _call_ok("prepare_audio_separation_model", authorized=False)
    assert prep["action"] == "already_ready"
    assert prep["status"] == "ready"
    # And recorded it into models.json so even from an unrelated cwd it is still found!
    other_cwd = tmp_path / "other_workspace"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    via_reg = sep_mod.inspect_model()
    assert via_reg["status"] == "ready"
    assert via_reg["resolved_via"] == "registry"

    # 2. Adopting an existing local file via source_path hardlinks/places it in canonical dir with zero network
    adopted = _call_ok("prepare_audio_separation_model", source_path=str(existing_file), adopt_mode="hardlink")
    assert adopted["action"] == "adopted"
    assert adopted["status"] == "ready"
    canonical_file = models_root / "audio-separation" / sep_mod.MODEL_FILENAME
    assert canonical_file.is_file()
    assert existing_file.is_file()  # original untouched!
    via_canon = sep_mod.inspect_model()
    assert via_canon["status"] == "ready"
    assert via_canon["resolved_via"] == "canonical"

    # 3. Rejects corrupt file passed to source_path
    corrupt = tmp_path / "corrupt.onnx"
    corrupt.write_bytes(b"X" * len(fake_payload))
    bad = _call("prepare_audio_separation_model", source_path=str(corrupt))
    assert bad.get("isError") is True


def test_missing_model_returns_download_request_without_silent_download(isolated_audio_env, monkeypatch, tmp_path):
    _, models = isolated_audio_env
    called_urls = []

    def fail_urlopen(*args, **kwargs):
        called_urls.append(args)
        raise AssertionError("Must never touch network without authorized=True")

    monkeypatch.setattr(sep_mod, "urlopen", fail_urlopen)
    monkeypatch.setattr(sep_mod, "_open_url", fail_urlopen)

    # 1. Read-only status reports model_required + download_request
    status = _call_ok("audio_separation_status")
    assert status["model"]["status"] == "missing"
    assert status["download_requires_authorization"] is True
    assert status["download_request"]["expected_bytes"] == sep_mod.MODEL_BYTES
    assert status["download_request"]["expected_sha256"] == sep_mod.MODEL_SHA256

    # 2. prepare_audio_separation_model without authorization refuses to download
    prep_default = _call_ok("prepare_audio_separation_model")
    prep_false = _call_ok("prepare_audio_separation_model", authorized=False)
    prep_str = _call_ok("prepare_audio_separation_model", authorized="true")
    assert prep_default["action"] == prep_false["action"] == prep_str["action"] == "authorization_required"
    assert called_urls == []
    assert not (models / sep_mod.MODEL_FILENAME).exists()

    # 3. process_audio_bgm(mode="separate") with missing model returns structured model_required (does NOT crash!)
    src = tmp_path / "dummy.wav"
    src.write_bytes(b"RIFF0000WAVEfmt ")
    monkeypatch.setattr(
        sep_mod,
        "_select_python",
        lambda require_uvr=True: (
            sys.executable,
            {"av": True, "numpy": True, "scipy": True, "soundfile": True, "onnxruntime": True, "sherpa_onnx": False},
            [],
        ),
    )
    res = _call_ok("process_audio_bgm", mode="separate", source=str(src))
    assert res["status"] == "model_required"
    assert res["download_requires_authorization"] is True
    assert res["download_request"]["expected_sha256"] == sep_mod.MODEL_SHA256
    assert called_urls == []


def test_missing_dependencies_gives_actionable_install_guidance(isolated_audio_env, monkeypatch, tmp_path):
    monkeypatch.setattr(
        sep_mod,
        "_select_python",
        lambda require_uvr=True: (
            sys.executable,
            {"av": False, "numpy": True, "scipy": False, "soundfile": False, "onnxruntime": False, "sherpa_onnx": False},
            [{"python": sys.executable, "modules": {}}],
        ),
    )
    status = _call_ok("audio_separation_status")
    assert status["status"] == "missing_dependencies"
    assert status["dependencies_ready"] is False
    assert "av" in status["missing_dependencies"]
    assert "onnxruntime" in status["missing_dependencies"]
    assert "pip install" in status["dependency_guidance"]["install_command"]
    assert "MINIMAX_MEDIA_PYTHON" in status["dependency_guidance"]["env_override_hint"]

    src = tmp_path / "dummy.wav"
    src.write_bytes(b"1234")
    err = _call("process_audio_bgm", mode="separate", source=str(src))
    assert err.get("isError") is True
    text = err["content"][0]["text"]
    assert "pip install" in text and "MINIMAX_MEDIA_PYTHON" in text


def test_authorized_download_resume_verify_and_corrupt_rejection(isolated_audio_env, monkeypatch):
    _, models = isolated_audio_env
    payload = os.urandom(128 * 1024 + 321)
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(sep_mod, "MODEL_BYTES", len(payload))
    monkeypatch.setattr(sep_mod, "MODEL_SHA256", digest)

    # First server cuts connection mid-download -> leaves .part -> second call resumes via HTTP Range 206!
    srv, url, state = _start_range_http_server(payload, cut_first_at=40960)
    try:
        monkeypatch.setattr(sep_mod, "MODEL_MIRRORS", ({"id": "local_test", "label": "local", "url": url},))
        with pytest.raises(RuntimeError, match="断点"):
            sep_mod.prepare_audio_separation_model(authorized=True)

        target = models / sep_mod.MODEL_FILENAME
        part = models / (sep_mod.MODEL_FILENAME + ".part")
        assert not target.exists()
        assert part.is_file() and part.stat().st_size == 40960

        mid_status = sep_mod.inspect_model()
        assert mid_status["status"] == "missing"
        assert mid_status["resumable_bytes"] == 40960

        res = _call_ok("prepare_audio_separation_model", authorized=True)
        assert res["action"] == "downloaded"
        assert res["status"] == "ready"
        assert res["download"]["resumed_from_bytes"] == 40960
        assert res["download"]["downloaded_bytes"] == len(payload) - 40960
        assert state["range_headers"][-1] == "bytes=40960-"
        assert target.is_file() and target.read_bytes() == payload
        assert not part.exists()

        # Idempotent re-call does not re-download
        again = _call_ok("prepare_audio_separation_model", authorized=True)
        assert again["action"] == "already_ready"
        assert state["requests"] == 2
    finally:
        srv.shutdown()

    # Corrupt checksum must be rejected and NEVER leave a fake model behind!
    bad_payload = b"X" * len(payload)
    srv_bad, bad_url, _ = _start_range_http_server(bad_payload)
    try:
        (models / sep_mod.MODEL_FILENAME).unlink()
        monkeypatch.setattr(sep_mod, "MODEL_MIRRORS", ({"id": "bad_local", "label": "bad", "url": bad_url},))
        with pytest.raises(ValueError, match="SHA-256"):
            sep_mod.prepare_audio_separation_model(authorized=True)
        assert not (models / sep_mod.MODEL_FILENAME).exists()
        assert not (models / (sep_mod.MODEL_FILENAME + ".part")).exists()
    finally:
        srv_bad.shutdown()


def test_corrupt_and_incomplete_model_states(isolated_audio_env):
    _, models = isolated_audio_env
    models.mkdir(parents=True, exist_ok=True)
    target = models / sep_mod.MODEL_FILENAME

    # Incomplete size
    target.write_bytes(b"short")
    info = sep_mod.inspect_model()
    assert info["status"] == "incomplete"
    assert info["download_requires_authorization"] is True

    # Correct size but wrong hash
    monkeypatch_bytes = 1024
    orig_bytes = sep_mod.MODEL_BYTES
    try:
        sep_mod.MODEL_BYTES = monkeypatch_bytes
        target.write_bytes(b"A" * monkeypatch_bytes)
        info2 = sep_mod.inspect_model()
        assert info2["status"] == "checksum_mismatch"
        assert info2["download_requires_authorization"] is True
    finally:
        sep_mod.MODEL_BYTES = orig_bytes


def test_parameter_validation_and_source_protection(isolated_audio_env, tmp_path):
    src = tmp_path / "source.wav"
    src.write_bytes(b"1234")

    # Relative path rejected
    err_rel = _call("process_audio_bgm", mode="separate", source="relative.wav")
    assert err_rel.get("isError") is True

    # Invalid range end <= start
    err_rng = _call("process_audio_bgm", mode="remove_bgm", source=str(src), start=5.0, end=3.0)
    assert err_rng.get("isError") is True

    # Overwriting source rejected
    err_same = _call("process_audio_bgm", mode="mix_bgm", source=str(src), new_bgm_path=str(src), output=str(src), overwrite=True)
    assert err_same.get("isError") is True
    assert "源文件" in err_same["content"][0]["text"] or "依赖" in err_same["content"][0]["text"]


def _has_media_stack() -> bool:
    return all(importlib.util.find_spec(m) is not None for m in ("av", "numpy", "scipy", "soundfile"))


@pytest.mark.skipif(not _has_media_stack(), reason="Requires av, numpy, scipy, soundfile")
def test_bgm_mask_streaming_exact_and_splice_crossfade_and_mix_remux(isolated_audio_env, tmp_path):
    import av
    import numpy as np
    import soundfile as sf
    import separate_audio as worker

    sr = 44100
    dur = 4.0
    n = int(sr * dur)
    t = np.arange(n, dtype=np.float32) / sr
    voice = 0.25 * np.sin(2 * np.pi * 180.0 * t) * ((t >= 1.0) & (t <= 3.0))
    bgm = 0.20 * np.sin(2 * np.pi * 330.0 * t) + 0.15 * np.sin(2 * np.pi * 440.0 * t)
    voc = np.stack([voice, voice], axis=1).astype(np.float32)
    acc = np.stack([bgm, bgm * 0.9], axis=1).astype(np.float32)

    # 1. Verify threaded BGM removal mask & standalone SFX/BGM stem extraction are bit-identical and energy-exact
    ref, ref_sfx, ref_bgm = worker._apply_bgm_removal_mask(voc, acc, sr, 0, n, workers=1)
    par, par_sfx, par_bgm = worker._apply_bgm_removal_mask(voc, acc, sr, 0, n, workers=4)
    assert float(np.max(np.abs(ref - par))) == 0.0
    assert float(np.max(np.abs(ref_sfx - par_sfx))) == 0.0
    assert float(np.max(np.abs(ref_bgm - par_bgm))) == 0.0
    # Perfect reconstruction: voc + sfx + bgm == voc + acc (zero lost audio energy!)
    assert float(np.max(np.abs((voc + par_sfx + par_bgm) - (voc + acc)))) < 1e-6
    # Verify percussive wideband SFX transient is preserved in standalone sfx stem while continuous tone goes to bgm stem
    rng = np.random.default_rng(7)
    sfx_click = np.zeros((n, 2), dtype=np.float32)
    click_pos = sr // 2
    burst = (0.5 * np.exp(-np.arange(800, dtype=np.float32) / 140.0) * rng.standard_normal(800)).astype(np.float32)
    sfx_click[click_pos : click_pos + 800] = np.stack([burst, burst], axis=1)
    _, sfx_sep, bgm_sep = worker._apply_bgm_removal_mask(voc, acc + sfx_click, sr, 0, n, workers=4)
    # Compare high-frequency transient recovery (pure SFX energy above continuous BGM tones)
    _, sfx_only_in_sfx, _ = worker._apply_bgm_removal_mask(np.zeros_like(voc), sfx_click, sr, 0, n, workers=4)
    assert float(np.sqrt(np.mean(sfx_only_in_sfx[click_pos : click_pos + 800] ** 2))) > 0.7 * float(np.sqrt(np.mean(sfx_click[click_pos : click_pos + 800] ** 2)))
    assert float(np.sqrt(np.mean(sfx_sep[click_pos : click_pos + 800] ** 2))) > float(np.sqrt(np.mean(par_sfx[click_pos : click_pos + 800] ** 2))) * 3.0
    # Verify continuous harmonic BGM in non-speech section (0..0.8s) was attenuated significantly
    orig_gap_rms = float(np.sqrt(np.mean((voc[:30000] + acc[:30000]) ** 2)))
    proc_gap_rms = float(np.sqrt(np.mean(par[:30000] ** 2)))
    drop_db = 20.0 * np.log10((orig_gap_rms + 1e-12) / (proc_gap_rms + 1e-12))
    assert drop_db > 6.0

    # 2. Verify region splice keeps outside-region original bit-identical & crossfades smoothly
    orig_wav = tmp_path / "中文 路径 源.wav"
    reg_wav = tmp_path / "region.wav"
    spliced_wav = tmp_path / "spliced.wav"
    sf.write(str(orig_wav), voc + acc, sr, subtype="FLOAT")
    reg_start, reg_end = sr, 3 * sr
    sf.write(str(reg_wav), par[reg_start:reg_end], sr, subtype="FLOAT")
    worker._splice_region_with_crossfade(
        orig_wav, reg_wav, spliced_wav, sr=sr, channels=2, subtype="FLOAT",
        reg_start=reg_start, reg_end=reg_end, crossfade_seconds=0.1,
    )
    out_data, out_sr = sf.read(str(spliced_wav), dtype="float32", always_2d=True)
    assert out_sr == sr and out_data.shape == (n, 2)
    # Outside [reg_start, reg_end) must be untouched!
    assert float(np.max(np.abs(out_data[:reg_start] - (voc + acc)[:reg_start]))) < 1e-6
    assert float(np.max(np.abs(out_data[reg_end:] - (voc + acc)[reg_end:]))) < 1e-6

    # 3. Verify end-to-end MCP mix_bgm + zero-reencode PyAV video remux (with Chinese+space paths!)
    zh_dir = tmp_path / "测试 目录"
    zh_dir.mkdir()
    src_mp4 = zh_dir / "原片 测试.mp4"
    new_bgm = zh_dir / "新配乐 48k 单声道.wav"
    out_wav = zh_dir / "混音 导出.wav"
    out_mp4 = zh_dir / "无重编 回填.mp4"

    # Build tiny valid MP4 with video + 48kHz mono audio
    with av.open(str(src_mp4), "w") as c:
        vs = c.add_stream("mpeg4", rate=24)
        vs.width, vs.height, vs.pix_fmt = 64, 64, "yuv420p"
        aus = c.add_stream("aac", rate=48000)
        aus.layout = "mono"
        for i in range(48):  # 2 seconds @ 24fps
            vf = av.VideoFrame(64, 64, "yuv420p")
            vf.pts = i
            for pkt in vs.encode(vf):
                c.mux(pkt)
        for pkt in vs.encode():
            c.mux(pkt)
        t48 = np.arange(48000 * 2, dtype=np.float32) / 48000.0
        a48 = (0.15 * np.sin(2 * np.pi * 220 * t48)).reshape(1, -1)
        for off in range(0, a48.shape[1], 1024):
            seg = np.ascontiguousarray(a48[:, off : off + 1024], dtype=np.float32)
            af = av.AudioFrame.from_ndarray(seg, format="fltp", layout="mono")
            af.sample_rate = 48000
            af.pts = off
            for pkt in aus.encode(af):
                c.mux(pkt)
        for pkt in aus.encode():
            c.mux(pkt)

    # New BGM: 1s mono 48kHz (tests looping + fade + gain)
    sf.write(str(new_bgm), 0.25 * np.sin(2 * np.pi * 523.25 * np.arange(48000, dtype=np.float32) / 48000.0), 48000, subtype="PCM_24")

    res = _call_ok(
        "process_audio_bgm",
        mode="mix_bgm",
        source=str(src_mp4),
        new_bgm_path=str(new_bgm),
        output=str(out_wav),
        output_video=str(out_mp4),
        bgm_gain_db=-10.0,
        bgm_fade_in=0.2,
        bgm_fade_out=0.2,
        bgm_loop=True,
    )
    assert res["status"] == "completed"
    assert res["outputs"]["audio"] == str(out_wav.resolve())
    assert res["outputs"]["video"] == str(out_mp4.resolve())
    assert res["video_remux"]["video_reencoded"] is False
    assert res["video_remux"]["video_codec"] == "mpeg4"
    assert res["video_remux"]["video_packets_copied"] == 48
    assert sf.info(str(out_wav)).subtype == "PCM_24"
    assert sf.info(str(out_wav)).samplerate == 48000

    # 4. Verify no-audio video returns clear error
    no_audio = zh_dir / "无音轨.mp4"
    with av.open(str(no_audio), "w") as c:
        vs = c.add_stream("mpeg4", rate=24)
        vs.width, vs.height, vs.pix_fmt = 64, 64, "yuv420p"
        for i in range(6):
            vf = av.VideoFrame(64, 64, "yuv420p")
            vf.pts = i
            for pkt in vs.encode(vf):
                c.mux(pkt)
        for pkt in vs.encode():
            c.mux(pkt)
    err = _call("process_audio_bgm", mode="mix_bgm", source=str(no_audio), new_bgm_path=str(new_bgm))
    assert err.get("isError") is True
    assert "音轨" in err["content"][0]["text"] or "音频流" in err["content"][0]["text"]


@pytest.mark.skipif(not _has_media_stack(), reason="Requires av, numpy, scipy, soundfile")
def test_detached_background_job_lifecycle_and_cancel(isolated_audio_env, tmp_path):
    import numpy as np
    import soundfile as sf

    sr = 44100
    src = tmp_path / "bg_src.wav"
    bgm = tmp_path / "bg_music.wav"
    out = tmp_path / "bg_out.wav"
    t = np.arange(sr * 2, dtype=np.float32) / sr
    sf.write(str(src), np.stack([0.2 * np.sin(2 * np.pi * 200 * t)] * 2, axis=1), sr, subtype="PCM_16")
    sf.write(str(bgm), np.stack([0.1 * np.sin(2 * np.pi * 400 * t)] * 2, axis=1), sr, subtype="PCM_16")

    started = _call_ok(
        "process_audio_bgm",
        mode="mix_bgm",
        source=str(src),
        new_bgm_path=str(bgm),
        output=str(out),
        execution="background",
    )
    assert started["status"] == "started"
    job_id = started["job_id"]
    assert sep_mod.JOB_ID_RE.fullmatch(job_id)

    # Poll via read-only audio_separation_status(job_id=...) and via read_batch
    deadline = time.time() + 30.0
    final_state = None
    while time.time() < deadline:
        st = _call_ok("audio_separation_status", job_id=job_id)
        if st["phase"] in {"completed", "failed", "cancelled", "interrupted"}:
            final_state = st
            break
        time.sleep(0.25)

    assert final_state is not None, "Background job did not finish in time"
    assert final_state["phase"] == "completed", final_state
    assert out.is_file()
    assert final_state["outputs"]["audio"] == str(out.resolve())

    # Batch read check
    batch = _call_ok("read_batch", operations=[{"tool": "audio_separation_status", "arguments": {"job_id": job_id}}])
    assert batch["results"][0]["ok"] is True
    assert batch["results"][0]["result"]["phase"] == "completed"

    # Cancellation flag check on a synthetic queued job
    fake_id = f"asep-{'a' * 24}"
    fake_dir = sep_mod.audio_home() / "jobs" / fake_id
    fake_dir.mkdir(parents=True, exist_ok=True)
    sep_mod.controller.save(fake_dir / "status.json", {
        "job_id": fake_id, "phase": "queued", "mode": "separate", "source": str(src),
        "created_at": time.time(), "updated_at": time.time(),
    })
    cancelled = _call_ok("process_audio_bgm", mode="cancel", job_id=fake_id)
    assert cancelled["cancel_requested"] is True
    assert cancelled["phase"] == "cancelled"
