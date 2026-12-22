"""Comprehensive regression tests for MiniMax Design Plugin v0.3.0 upgrades and bug fixes."""
from __future__ import annotations

import base64
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parents[1]
EDIT_SCRIPTS = PLUGIN_DIR / "skills" / "edit-from-source" / "scripts"
AUDIO_SCRIPTS = PLUGIN_DIR / "skills" / "audio-separation" / "scripts"

for _p in (str(PLUGIN_DIR), str(REPO_ROOT), str(EDIT_SCRIPTS), str(AUDIO_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audio_separation
import controller
import install as root_install
import install_hosts
import managed_cli
import media_acceleration
import model_cards
import read_tools
import runtime_remote
import tool_registry


def _make_fake_png(path: Path, payload: bytes = b"test") -> Path:
    # Minimal valid PNG header + chunk bytes so magic-byte check passes cleanly.
    data = b"\x89PNG\r\n\x1a\n" + payload + b"\x00" * 32
    path.write_bytes(data)
    return path


def _make_fake_mp4(path: Path) -> Path:
    data = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
    path.write_bytes(data)
    return path


def _make_fake_wav(path: Path, seconds: float = 1.0, sr: int = 44100, freq: float = 440.0) -> Path:
    import numpy as np
    import soundfile as sf

    t = np.arange(int(round(seconds * sr)), dtype=np.float32) / float(sr)
    sig = 0.25 * np.sin(2.0 * np.pi * freq * t).astype(np.float32)
    stereo = np.stack([sig, sig * 0.8], axis=1)
    sf.write(str(path), stereo, sr, subtype="PCM_24")
    return path


def _ws_server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        hdr = bytes([b0, n])
    elif n < 65536:
        hdr = bytes([b0, 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([b0, 127]) + struct.pack("!Q", n)
    return hdr + payload


class TestComfyUIAndModelCardsV030(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def test_semantic_node_ids_and_comfy_options_in_native_graph(self):
        img = _make_fake_png(self.root / "hero.png", b"hero-img")
        plan_cfg = model_cards.make_plan(
            self.state,
            {
                "card": "h3-r2v",
                "prompt": "A cinematic shot of <Picture 1> smiling softly.",
                "resolution": "480p",
                "aspect_ratio": "16:9",
                "seconds": 5,
                "takes": 1,
                "steps": 18,
                "sampler": "dpmpp_2m",
                "scheduler": "karras",
                "denoise": 0.85,
                "references": {"image_1": str(img)},
                "comfy_options": {
                    "preview_method": "latent2rgb",
                    "vram_mode": "highvram",
                    "weight_dtype": "fp8_e4m3fn",
                    "clip_device": "cpu",
                    "vae_decode_tiled": True,
                    "fast": ["fp16_accumulation"],
                    "attention": "flash",
                    "cache_lru": 8,
                    "async_offload": True,
                    "reserve_vram_gib": 2.0,
                },
            },
            {"gpus": ["H100", "A100"]},
        )
        cand = plan_cfg["candidates"][0]
        graph = cand["graph"]
        # Semantic stable node IDs (not sequential "1","2","3")
        for expected_id in ("unet", "clip", "video_vae", "audio_vae", "ref_img_0", "sampler_select", "scheduler", "sampler", "vae_decode", "save_video"):
            self.assertIn(expected_id, graph)
        self.assertEqual(graph["unet"]["inputs"]["weight_dtype"], "fp8_e4m3fn")
        self.assertEqual(graph["clip"]["inputs"]["device"], "cpu")
        self.assertEqual(graph["vae_decode"]["class_type"], "VAEDecodeTiled")
        self.assertAlmostEqual(graph["scheduler"]["inputs"]["denoise"], 0.85)
        self.assertEqual(graph["sampler_select"]["inputs"]["sampler_name"], "dpmpp_2m")
        self.assertEqual(graph["scheduler"]["inputs"]["scheduler"], "karras")
        # Content-addressed reference upload name
        ref_names = [u["name"] for u in cand["uploads"]]
        self.assertTrue(any(n.startswith("reference-") and n.endswith(".png") and len(n) > len("reference-1.png") for n in ref_names))

        # Verify _build_comfy_args emits all configured ComfyUI flags
        argv = runtime_remote._build_comfy_args(
            8188,
            self.root / "in",
            self.root / "out",
            self.root / "user",
            {"comfy_options": plan_cfg["comfy_options"]},
        )
        self.assertIn("--preview-method", argv)
        self.assertIn("latent2rgb", argv)
        self.assertIn("--highvram", argv)
        self.assertIn("--reserve-vram", argv)
        self.assertIn("--async-offload", argv)
        self.assertIn("--cache-lru", argv)
        self.assertIn("--fast", argv)
        self.assertIn("--use-flash-attention", argv)
        self.assertIn("--disable-all-custom-nodes", argv)

        # When custom_nodes are declared, --disable-all-custom-nodes must NOT be passed!
        argv_cn = runtime_remote._build_comfy_args(
            8188, self.root / "in", self.root / "out", self.root / "user",
            {"custom_nodes": [{"id": "n1", "repo": "https://github.com/example/node", "commit": "a" * 40}]},
        )
        self.assertNotIn("--disable-all-custom-nodes", argv_cn)

    def test_warm_comfy_reuse_preserves_dag_cache_by_default(self):
        posted = []

        def fake_request_json(port, method, path, deadline, payload=None):
            if path == "/object_info":
                return {"UNETLoader": {}}
            if path == "/free":
                posted.append(payload)
            return {}

        info_dir = self.root / "job"
        info_dir.mkdir()
        sig = runtime_remote._comfy_launch_signature({}, [])
        (info_dir / "comfy-server.json").write_text(json.dumps({
            "pid": os.getpid(),
            "port": 8188,
            "start_ticks": runtime_remote._proc_start_ticks(os.getpid()),
            "launch_sig": sig,
        }), encoding="utf-8")

        dl = time.monotonic() + 300
        with patch.object(runtime_remote, "request_json", side_effect=fake_request_json), \
             patch.object(runtime_remote, "_pid_alive", return_value=True):
            # Default warm reuse: MUST NOT wipe DAG cache via /free
            res = runtime_remote._try_reuse_warm_comfy(info_dir, dl, dl, expected_sig=sig)
            self.assertIsNotNone(res)
            self.assertEqual(posted, [])

            # Cross-weight swap with unload_models=True: MUST call /free with unload_models=True
            res2 = runtime_remote._try_reuse_warm_comfy(info_dir, dl, dl, expected_sig=sig, unload_models=True)
            self.assertIsNotNone(res2)
            self.assertEqual(len(posted), 1)
            self.assertTrue(posted[0]["unload_models"])
            self.assertTrue(posted[0]["free_memory"])

    def test_ws_progress_fragmented_ping_pong_and_binary_preview(self):
        # Local mock RFC 6455 WebSocket server testing fragmentation, ping/pong, executing node & JPEG preview!
        received_pongs = []
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.bind(("127.0.0.1", 0))
        port = server_sock.getsockname()[1]
        server_sock.listen(1)

        fake_jpeg = b"\xff\xd8\xff\xe0" + b"JFIF-TEST" + b"\xff\xd9"

        def serve():
            conn, _ = server_sock.accept()
            with conn:
                req = b""
                while b"\r\n\r\n" not in req:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    req += chunk
                key_line = [ln for ln in req.decode().splitlines() if ln.lower().startswith("sec-websocket-key:")][0]
                ws_key = key_line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                conn.sendall(
                    f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
                )
                # 1) Send a Ping frame (opcode 0x9) and verify client replies with masked Pong (0xA)
                conn.sendall(_ws_server_frame(0x9, b"hi"))
                conn.settimeout(3.0)
                pong_hdr = conn.recv(2)
                if len(pong_hdr) == 2 and (pong_hdr[0] & 0x0F) == 0xA:
                    plen = pong_hdr[1] & 0x7F
                    mask_and_body = conn.recv(4 + plen)
                    mask = mask_and_body[:4]
                    unmasked = bytes(b ^ mask[i % 4] for i, b in enumerate(mask_and_body[4:]))
                    received_pongs.append(unmasked)
                # 2) Send fragmented text frame for "executing" node
                msg_exec = json.dumps({"type": "executing", "data": {"prompt_id": "p1", "node": "sampler"}}).encode()
                conn.sendall(_ws_server_frame(0x1, msg_exec[:20], fin=False))
                conn.sendall(_ws_server_frame(0x0, msg_exec[20:], fin=True))
                # 3) Send progress step 1/5
                msg_prog = json.dumps({"type": "progress", "data": {"prompt_id": "p1", "value": 1, "max": 5}}).encode()
                conn.sendall(_ws_server_frame(0x1, msg_prog))
                # 4) Send binary PREVIEW_IMAGE frame (type=1, format=1 JPEG)
                conn.sendall(_ws_server_frame(0x2, struct.pack(">II", 1, 1) + fake_jpeg))
                time.sleep(0.3)
            server_sock.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        stop = threading.Event()
        state = {"step": 0, "max": 0, "step_times": [], "lock": threading.Lock()}
        preview_dir = self.root / "previews"
        preview_dir.mkdir()
        ws_thread = threading.Thread(
            target=runtime_remote._watch_ws_progress,
            args=(port, "cid-1", stop, state),
            kwargs={"graph": {"sampler": {"class_type": "SamplerCustomAdvanced"}},
                    "preview_dir": preview_dir},
            daemon=True,
        )
        ws_thread.start()
        t.join(timeout=5)
        stop.set()
        ws_thread.join(timeout=3)

        self.assertEqual(received_pongs, [b"hi"])
        self.assertEqual(state["step"], 1)
        self.assertEqual(state["max_steps"], 5)
        self.assertEqual(state["executing_node"], "sampler")
        self.assertEqual(state["executing_node_type"], "SamplerCustomAdvanced")
        self.assertTrue(state.get("preview_path"))
        self.assertEqual(Path(state["preview_path"]).read_bytes(), fake_jpeg)

    def test_modular_components_and_compose_card_magi2_gguf(self):
        w_file = self.root / "magi2-q4.gguf"
        w_file.write_bytes(b"GGUF" + b"\x00" * 64)
        w_sha = hashlib.sha256(w_file.read_bytes()).hexdigest()

        model_cards.build_component("weight", "magi2-gguf", {
            "path": "diffusion_models/magi2-q4.gguf",
            "local_path": str(w_file),
            "sha256": w_sha,
            "size_bytes": w_file.stat().st_size,
        })
        with patch.object(controller, "ROOT", self.state):
            controller.register_component("weight", "magi2-gguf", {
                "path": "diffusion_models/magi2-q4.gguf",
                "local_path": str(w_file),
                "sha256": w_sha,
                "size_bytes": w_file.stat().st_size,
            })
            controller.register_component("custom_node", "magi2-nodes", {
                "repo": "https://github.com/example/ComfyUI-MAGI2",
                "commit": "1" * 40,
                "requirements": "requirements.txt",
            })
            controller.register_component("engine", "comfy-magi-fork", {
                "comfy_repository": "https://github.com/appmana/ComfyUI",
                "comfy_revision": "2" * 40,
                "comfy_options": {"vram_mode": "lowvram", "preview_method": "latent2rgb"},
            })
            controller.register_component("workflow", "magi2-graph", {
                "graph": {
                    "load": {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": "magi2-q4.gguf"}},
                    "save": {"class_type": "SaveVideo", "inputs": {"video": ["load", 0], "filename_prefix": "out"}},
                },
                "output_node": "save",
            })
            listed = controller.list_components()
            kinds = {item["kind"] for item in listed["items"]}
            self.assertEqual(kinds, {"weight", "custom_node", "engine", "workflow"})

            card_res = controller.compose_card(
                card_id="magi2-preview-local",
                engine="comfy-magi-fork",
                workflow="magi2-graph",
                custom_nodes=["magi2-nodes"],
                variants=[{
                    "id": "gguf-q4",
                    "precision": "int8",
                    "min_vram_gib": 24,
                    "min_ram_gib": 32,
                    "assets": {"unet": "magi2-gguf"},
                }],
            )
            self.assertEqual(card_res["id"], "magi2-preview-local")
            all_cards = model_cards.load_cards(self.state)
            self.assertIn("magi2-preview-local", all_cards)
            mcard = all_cards["magi2-preview-local"]
            self.assertEqual(mcard["comfy_repository"], "https://github.com/appmana/ComfyUI")
            self.assertEqual(len(mcard["custom_nodes"]), 1)

            # Built-in cards cannot be unregistered, custom cards can!
            with self.assertRaises(ValueError):
                controller.unregister_card("h3-r2v")
            rm = controller.unregister_card("magi2-preview-local")
            self.assertTrue(rm["removed"])
            self.assertNotIn("magi2-preview-local", model_cards.load_cards(self.state))

    def test_per_segment_overrides_sweep_takes_and_branching(self):
        img1 = _make_fake_png(self.root / "a.png", b"img-a")
        img2 = _make_fake_png(self.root / "b.png", b"img-b")
        guide_mp4 = _make_fake_mp4(self.root / "guide.mp4")

        # 1) Sweep expansion: 2 seeds x 2 steps -> 4 independent segments
        sw = model_cards.make_plan(
            self.state,
            {
                "card": "h3-t2v",
                "prompt": "Ocean waves crashing in golden sunset, quiet ambient surf only.",
                "resolution": "480p",
                "aspect_ratio": "16:9",
                "seconds": 5,
                "takes": 1,
                "sweep": {"seed": [101, 202], "steps": [12, 20]},
            },
            {"gpus": ["H100"]},
        )
        self.assertEqual(len(sw["segments"]), 4)
        self.assertEqual(sw["continuation"], "independent")
        cand_sw = sw["candidates"][0]
        self.assertEqual([s["graph"]["scheduler"]["inputs"]["steps"] for s in cand_sw["segments"]], [12, 20, 12, 20])
        self.assertEqual([s["graph"]["noise"]["inputs"]["noise_seed"] for s in cand_sw["segments"]], [101, 101, 202, 202])

        # 2) Takes up to 4 + per-segment audio_mode, resolution, sampler, continue_from branching, guide_video, priority
        seg_plan = model_cards.make_plan(
            self.state,
            {
                "card": "h3-r2v",
                "resolution": "768p",
                "aspect_ratio": "16:9",
                "takes": 1,
                "references": {"image_1": str(img1)},
                "segments": [
                    {"id": "base", "prompt": "Scene 1 <Picture 1>", "seconds": 5, "audio_mode": "generated", "priority": "front"},
                    {"id": "branchA", "prompt": "Branch A <Picture 1>", "seconds": 5, "continue_from": "base",
                     "audio_mode": "mute", "steps": 15, "sampler": "euler", "scheduler": "karras", "denoise": 0.9},
                    {"id": "branchB", "prompt": "Branch B <Picture 1>", "seconds": 5, "continue_from": "base",
                     "resolution": "480p", "aspect_ratio": "16:9", "references": {"image_1": str(img2)}},
                    {"id": "ext", "prompt": "External guide <Picture 1>", "seconds": 5, "continuation": "independent",
                     "guide_video": str(guide_mp4), "guide_frame_idx": 0},
                ],
            },
            {"gpus": ["H100"]},
        )
        segs = seg_plan["candidates"][0]["segments"]
        self.assertEqual(segs[0]["priority"], "front")
        self.assertEqual(segs[1]["previous_tail"]["source"], "segment:base")
        self.assertEqual(segs[1]["audio_mode"], "mute")
        self.assertEqual(segs[1]["graph"]["scheduler"]["inputs"]["steps"], 15)
        self.assertEqual(segs[2]["previous_tail"]["source"], "segment:base")
        self.assertEqual(segs[2]["graph"]["condition"]["inputs"]["width"], 864)
        self.assertTrue(segs[3]["previous_tail"]["source"].startswith("input:reference-"))
        self.assertEqual(segs[3]["graph"]["add_guide"]["inputs"]["frame_idx"], 0)

        # 3) Direct HTTPS LoRA registration & unregister
        with patch.object(controller, "ROOT", self.state):
            res = controller.register_lora(
                card_id="h3-r2v", lora_id="style-url-lora", variants=["full-bf16"],
                url="https://example.com/style.safetensors",
                sha256="a" * 64,
                size_bytes=4096,
            )
            self.assertEqual(res["lora_id"], "style-url-lora")
            rm = controller.unregister_lora("h3-r2v", "style-url-lora")
            self.assertTrue(rm["removed"])


class TestColabControlAndBugFixesV030(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def test_managed_cli_uses_uv_not_uvw_and_no_nested_create_no_window(self):
        cmd = managed_cli.prefix("0.8.1")
        self.assertEqual(Path(cmd[0]).stem.lower(), "uv")
        self.assertNotIn("uvw", cmd[0].lower())
        src = (PLUGIN_DIR / "managed_cli.py").read_text(encoding="utf-8")
        # run_installed must NOT pass creationflags=CREATE_NO_WINDOW on inner subprocess.call
        fn_block = src.split("def run_installed(", 1)[1].split("\ndef ", 1)[0]
        code_lines = [ln for ln in fn_block.splitlines() if not ln.lstrip().startswith("#")]
        self.assertNotIn("CREATE_NO_WINDOW", "\n".join(code_lines))

    def test_cancel_video_auto_stops_relax_watchers(self):
        job_id = "h3-" + "a" * 24
        job = self.state / "jobs" / job_id
        job.mkdir(parents=True)
        (job / "status.json").write_text(json.dumps({"job_id": job_id, "phase": "sampling"}), encoding="utf-8")
        (job / "plan.json").write_text(json.dumps({"job_id": job_id, "timeout_seconds": 3600}), encoding="utf-8")
        (job / "started").write_text("digest", encoding="utf-8")
        auth_dir = job / "watch-authorizations"
        auth_dir.mkdir()
        (auth_dir / "w1.prepared.json").write_text(json.dumps({"watch_id": "watch-abc-1"}), encoding="utf-8")

        stopped_ids = []

        class _FakeStageWatch:
            @staticmethod
            def stop(wid):
                stopped_ids.append(wid)
                return {"stopped": True}

        with patch.object(controller, "ROOT", self.state), \
             patch.object(controller, "load_relax_path", lambda: None), \
             patch.dict(sys.modules, {"stage_watch": _FakeStageWatch()}):
            out = controller.cancel_video(job_id)
        self.assertEqual(stopped_ids, ["watch-abc-1"])
        self.assertEqual(out.get("stopped_watches"), ["watch-abc-1"])
        self.assertTrue((job / "cancel").exists())

    def test_auto_reconcile_releases_already_released_claim_with_zero_180s_delay(self):
        job_id = "h3-" + "b" * 24
        job = self.state / "jobs" / job_id
        job.mkdir(parents=True)
        # Fresh heartbeat (1 second ago!) AND lease["released"] == True -> must reconcile IMMEDIATELY!
        (job / "monitor-heartbeat").write_text("", encoding="utf-8")
        (job / "status.json").write_text(json.dumps({"job_id": job_id, "phase": "completed", "runtime_released": True}), encoding="utf-8")
        (job / "lease.json").write_text(json.dumps({
            "session": f"{job_id}-1", "released": True, "release_evidence": "stop_ack", "new_outcome": "returned",
        }), encoding="utf-8")
        (job / "claim.json").write_text(json.dumps({"id": "claim-999"}), encoding="utf-8")

        released_calls = []

        class _FakePool:
            def status(self, **kw):
                return {
                    "usage": [{"total": 2, "total_limit": 2, "active_claim_ids": ["claim-999"]}],
                    "claims": [{
                        "id": "claim-999", "run_id": job_id, "notebook_ref": job_id, "thread_id": job_id,
                        "state": "running", "accelerator": "gpu", "external": False, "created_at": time.time() - 30,
                    }],
                }
            def release(self, cid, final_state, run_id, evidence=None, **kw):
                released_calls.append((cid, final_state, run_id, evidence))
                return {"status": "released", "usage": {"total": 1, "total_limit": 2}}

        with patch.object(controller, "ROOT", self.state):
            reconciled = controller._auto_reconcile_stale_claims(
                {"profile_id": "acct-1", "account": "default"}, _FakePool()
            )
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["claim_id"], "claim-999")
        self.assertEqual(reconciled[0]["evidence"], "stop_ack")
        self.assertEqual(len(released_calls), 1)

    def test_cross_card_hot_swap_and_review_auto_release_and_preview_stream(self):
        img = _make_fake_png(self.root / "ref.png", b"ref1")
        p1 = model_cards.make_plan(
            self.state,
            {"card": "h3-r2v", "prompt": "Shot 1 <Picture 1>", "resolution": "480p", "aspect_ratio": "16:9",
             "seconds": 5, "takes": 1, "references": {"image_1": str(img)}},
            {"gpus": ["H100"]},
        )
        p2 = model_cards.make_plan(
            self.state,
            {"card": "h3-r2v-1080", "prompt": "Shot 1 <Picture 1>", "resolution": "1080p", "aspect_ratio": "16:9",
             "seconds": 5, "takes": 1, "references": {"image_1": str(img)}},
            {"gpus": ["H100"]},
        )
        p3 = model_cards.make_plan(
            self.state,
            {"card": "h3-t2v", "prompt": "Pure text shot", "resolution": "480p", "aspect_ratio": "16:9",
             "seconds": 5, "takes": 1},
            {"gpus": ["H100"]},
        )
        # h3-r2v -> h3-r2v-1080 shares identical base weights -> zero unload!
        for pl in (p1, p2, p3):
            pl.update(account="acct", profile_id="prof-1", profile_fingerprint="fp-1",
                      comfy_revision="rev1", cli_transport="auto", drive_cache_relative=None)
        cand_1080 = controller.replacement_candidate(p1, p2, "H100", "full-bf16")
        self.assertEqual(cand_1080["gpu"], "H100")
        self.assertFalse(controller.replacement_base_weights_changed(p1, p2, "H100", "full-bf16", cand_1080["variant"]))
        # h3-r2v -> h3-t2v uses fl2va vs ref2va -> allowed on same VM WITH unload_models=True!
        cand_t2v = controller.replacement_candidate(p1, p3, "H100", "full-bf16")
        self.assertTrue(controller.replacement_base_weights_changed(p1, p3, "H100", "full-bf16", cand_t2v["variant"]))

        # Test remote_stream preview saving & telemetry persistence
        job_id = "h3-" + "c" * 24
        job = self.state / "jobs" / job_id
        job.mkdir(parents=True)
        (job / "status.json").write_text(json.dumps({"job_id": job_id, "phase": "sampling"}), encoding="utf-8")
        markers = {}
        from queue import Queue
        out_q = Queue()
        reconn = threading.Event()
        with patch.object(controller, "ROOT", self.state):
            with controller.RunLog(job / "run.log") as rlog:
                stream, flush = controller.remote_stream(job, f"{job_id}-1", "nonce1", rlog, markers, out_q, reconn, lambda m: None)
                hb = {
                    "job_id": job_id, "nonce": "nonce1", "phase": "sampling_heartbeat",
                    "step": 3, "max_steps": 20, "executing_node": "sampler",
                    "executing_node_type": "SamplerCustomAdvanced",
                    "system_stats": {"vram_used_gib": 31.2, "vram_total_gib": 80.0},
                }
                stream(controller.MARK + json.dumps(hb) + "\n")
                pv = {
                    "job_id": job_id, "nonce": "nonce1", "phase": "preview_ready",
                    "step": 3, "max_steps": 20, "format": "jpeg",
                    "preview_b64": base64.b64encode(b"\xff\xd8\xff\xe0TEST\xff\xd9").decode(),
                }
                stream(controller.MARK + json.dumps(pv) + "\n")
        st = json.loads((job / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["phase"], "sampling")
        self.assertEqual(st["sampling_progress"]["executing_node"], "sampler")
        self.assertEqual(st["system_stats"]["vram_used_gib"], 31.2)
        self.assertTrue(Path(st["latest_preview"]["path"]).is_file())

        # Test review_pending automatic timeout release
        job2_id = "h3-" + "d" * 24
        job2 = self.state / "jobs" / job2_id
        job2.mkdir(parents=True)
        (job2 / "status.json").write_text(json.dumps({
            "job_id": job2_id, "phase": "review_pending", "outcome": "failed",
            "runtime_released": False,
            "runtime_review": {"session": f"{job2_id}-1", "decision": "pending", "auto_release_at": time.time() - 1.0},
        }), encoding="utf-8")
        (job2 / "lease.json").write_text(json.dumps({"session": f"{job2_id}-1", "released": False, "new_outcome": "returned"}), encoding="utf-8")
        released_flag = []
        with patch.object(controller, "ROOT", self.state), \
             patch.object(controller, "release_reviewed_runtime", side_effect=lambda j, p: released_flag.append(j.name)):
            controller._wait_review_auto_release(job2, {"job_id": job2_id}, 1)
        self.assertEqual(released_flag, [job2_id])
        self.assertTrue((job2 / "runtime-review-release.json").is_file())


class TestAudioStemCacheV030(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.audio_home = self.root / "audio_home"
        self.audio_home.mkdir()

    def test_fast_mode_reuses_full_stems_for_sub_interval_with_zero_inference(self):
        src = _make_fake_wav(self.root / "scene.wav", seconds=1.2, sr=44100, freq=440.0)
        reuse_dir = self.root / "cached_stems"
        reuse_dir.mkdir()
        _make_fake_wav(reuse_dir / "vocals.wav", seconds=1.2, sr=44100, freq=520.0)
        _make_fake_wav(reuse_dir / "accompaniment.wav", seconds=1.2, sr=44100, freq=220.0)
        out_wav = self.root / "cleaned_sub.wav"

        with patch.dict(os.environ, {"MINIMAX_DESIGN_AUDIO_HOME": str(self.audio_home)}):
            res = audio_separation.process_audio_bgm(
                mode="remove_bgm",
                source=str(src),
                output=str(out_wav),
                start=0.2,
                end=0.8,
                reuse_stems_dir=str(reuse_dir),
                execution="sync",
            )
        self.assertEqual(res["status"], "completed")
        self.assertTrue(res["stem_cache_hit"])
        self.assertEqual(res["stem_cache_source"], "reuse_stems_dir")
        self.assertEqual(res["engine"], "stem_cache")
        self.assertEqual(res["chunks"], 0)
        self.assertTrue(out_wav.is_file())

    def test_high_quality_mode_slices_cached_full_stems_with_zero_gpu_inference(self):
        src = _make_fake_wav(self.root / "movie.wav", seconds=1.5, sr=48000, freq=440.0)
        src_sha = audio_separation._sha256_file(src)
        with patch.dict(os.environ, {"MINIMAX_DESIGN_AUDIO_HOME": str(self.audio_home)}):
            # Populate full-file HQ stem cache
            ckey = audio_separation._hq_stem_cache_key(src_sha, 0, "cinematic_ensemble", None, None)
            entry = audio_separation._hq_stem_cache_root() / ckey
            entry.mkdir(parents=True)
            _make_fake_wav(entry / "speech.wav", seconds=1.5, sr=48000, freq=500.0)
            _make_fake_wav(entry / "sfx.wav", seconds=1.5, sr=48000, freq=1200.0)
            _make_fake_wav(entry / "music_removed.wav", seconds=1.5, sr=48000, freq=250.0)
            _make_fake_wav(entry / "clean_ensemble.wav", seconds=1.5, sr=48000, freq=500.0)
            (entry / "meta.json").write_text(json.dumps({
                "source_sha256": src_sha, "audio_stream": 0, "model_preset": "cinematic_ensemble",
                "start": None, "end": None, "created_at": time.time(), "accessed_at": time.time(),
            }), encoding="utf-8")

            out_sp = self.root / "sub_speech.wav"
            out_sfx = self.root / "sub_sfx.wav"
            out_mus = self.root / "sub_music.wav"
            # Mock _run_cinematic_cli to fail if called (proving ZERO GPU re-inference!)
            with patch.object(audio_separation, "_run_cinematic_cli", side_effect=AssertionError("Must not re-run ML inference!")):
                res = audio_separation.process_audio_bgm(
                    mode="separate",
                    quality="high",
                    source=str(src),
                    start=0.2,
                    end=0.8,
                    vocals_output=str(out_sp),
                    sfx_output=str(out_sfx),
                    bgm_output=str(out_mus),
                )
        self.assertTrue(res["stem_cache_hit"])
        self.assertEqual(res["stem_cache_source"], "full_file_cache")
        import soundfile as sf
        info = sf.info(str(out_sp))
        self.assertAlmostEqual(info.frames / info.samplerate, 0.6, delta=0.02)


class TestVideoQualityAndInstallersV030(unittest.TestCase):
    def test_video_export_quality_fixes_and_no_amf_qvbr(self):
        self.assertGreaterEqual(media_acceleration.SCHEMA, 4)
        amf_pic = media_acceleration.adapt_codec_options(
            "h264_amf", [], "picture", source_bitrate_bps=4_000_000, width=1920, height=1080
        )
        self.assertNotIn("qvbr", amf_pic)
        self.assertIn("cqp", amf_pic)
        self.assertIn("quality", amf_pic)

        x264_sub = media_acceleration.adapt_codec_options(
            "libx264", [], "subtitle-export", source_bitrate_bps=4_000_000, width=1920, height=1080
        )
        self.assertLessEqual(int(x264_sub[x264_sub.index("-crf") + 1]), 14)
        vt_pic = media_acceleration.adapt_codec_options(
            "h264_videotoolbox", [], "picture", source_bitrate_bps=4_000_000, width=1920, height=1080
        )
        self.assertGreaterEqual(int(vt_pic[vt_pic.index("-q:v") + 1]), 82)

        import h3_edit_trim
        args = h3_edit_trim.picture_codec_args([])
        self.assertIn("yuv420p", args)
        self.assertIn("bt709", args)

    def test_macos_zero_clt_guards_and_install_scripts(self):
        # 1) install.sh uses --python-preference only-managed and has tarball fallback
        sh_text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("--python-preference only-managed", sh_text)
        self.assertIn("install_uv_tarball_fallback", sh_text)
        # 2) install.ps1 exists and uses --python-preference only-managed
        ps_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("--python-preference only-managed", ps_text)
        # 3) _git_usable() returns False on macOS when xcode-select -p fails (never triggers CLT popup)
        old_cache = install_hosts._GIT_USABLE_CACHE
        try:
            install_hosts._GIT_USABLE_CACHE = None
            with patch.object(install_hosts.sys, "platform", "darwin"), \
                 patch.object(install_hosts.shutil, "which", return_value="/usr/bin/git"), \
                 patch.object(install_hosts.subprocess, "run", return_value=SimpleNamespace(returncode=2)):
                self.assertFalse(install_hosts._git_usable())
        finally:
            install_hosts._GIT_USABLE_CACHE = old_cache
        # 4) _ensure_darwin_managed_python injects --python-preference only-managed on darwin
        entry = {"command": "/Users/test/.local/bin/uv", "args": ["run", "--no-project", "--python", ">=3.11", "python", "-B", "server.py"]}
        with patch.object(install_hosts.sys, "platform", "darwin"):
            changed = install_hosts._ensure_darwin_managed_python(entry)
        self.assertTrue(changed)
        self.assertIn("--python-preference", entry["args"])
        self.assertIn("only-managed", entry["args"])
        # 5) marketplace_source(optional=True) does not crash when codex is absent
        with patch.object(root_install.subprocess, "run", side_effect=FileNotFoundError("codex")):
            reg, avail = root_install.marketplace_source(optional=True)
        self.assertIsNone(reg)
        self.assertFalse(avail)

    def test_new_v030_tools_exposed_in_tool_registry(self):
        expected_new = (
            "unregister_card", "unregister_lora",
            "register_component", "list_components", "unregister_component", "compose_card",
            "patch_video", "control_video_queue",
        )
        for name in expected_new:
            self.assertIn(name, tool_registry.TOOLS)
            _, schema = tool_registry.TOOLS[name]
            self.assertFalse(schema["inputSchema"]["additionalProperties"])
        self.assertIn("list_components", read_tools.LOCAL_READS)
        _, proc_schema = tool_registry.TOOLS["process_audio_bgm"]
        self.assertIn("use_stem_cache", proc_schema["inputSchema"]["properties"])
        self.assertIn("reuse_stems_dir", proc_schema["inputSchema"]["properties"])
        _, watch_schema = tool_registry.TOOLS["prepare_video_watch"]
        phases = watch_schema["inputSchema"]["properties"]["phases"]["items"]["enum"]
        for p in ("output_ready", "sampling", "preview_ready", "warm_idle"):
            self.assertIn(p, phases)


if __name__ == "__main__":
    unittest.main()
