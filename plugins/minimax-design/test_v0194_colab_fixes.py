"""Regression tests for v0.1.94 Colab H3 model cards, multimodal refs, official resolutions,
A100-40G/80G auto-adaptation, history hints, zombie-claim auto-reconciliation, live timeout control,
and download/setup/poll optimizations.
"""

from contextlib import nullcontext
import ast
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import colab_workflow
import controller
import managed_cli
import model_cards
import runtime_remote
import server
from model_cards import sha256
from test_controller import AccountStore, ColabFixture, Pool


class V0194ColabFixesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patch_root = patch.object(controller, "ROOT", self.root)
        self.patch_root.start()
        self.profile = {
            "id": "prof-1",
            "name": "primary",
            "transport": "wsl",
            "distribution": "Ubuntu-24.04",
            "executable": "/opt/colab/bin/colab",
            "credential_file": str(self.root / "adc.json"),
            "config_path": str(self.root / "sessions.json"),
            "verified_email": "user@example.com",
            "expected_email": "user@example.com",
            "network_route_spec": "",
            "network_route_sha256": "",
        }
        self.accounts = AccountStore(self.profile)
        self.pool = Pool()
        self.job_id = "h3-" + "a" * 24
        self.job = controller.directory(self.job_id)

    def tearDown(self):
        self.patch_root.stop()
        self.temp.cleanup()

    def _plan_via_controller(self, **kwargs):
        with patch.object(controller, "backend", return_value=(self.accounts, None, self.pool)):
            return controller.plan_video(**kwargs)

    # ------------------------------------------------------------------
    # 1. Unified Ref2VA multimodal refs on h3-r2v (image + video + audio)
    # ------------------------------------------------------------------
    def test_h3_r2v_supports_audio_and_video_refs_and_shifts_previous_tail(self):
        img = self.root / "char.png"
        aud = self.root / "voice.wav"
        vid = self.root / "motion.mp4"
        img.write_bytes(b"png-bytes")
        aud.write_bytes(b"wav-bytes")
        vid.write_bytes(b"mp4-bytes")

        plan = model_cards.make_plan(
            self.root,
            {
                "card": "h3-r2v",
                "gpus": ["A100"],
                "takes": 1,
                "continuation": "previous_tail",
                "references": {
                    "image_1": str(img),
                    "audio_1": str(aud),
                    "video_1": str(vid),
                },
                "segments": [
                    {"id": "seg1", "prompt": "<Picture 1> speaks with <Audio 1> moving like <Video 1>", "seconds": 6},
                    {"id": "seg2", "prompt": "Continue from <Video 2> while keeping <Picture 1>", "seconds": 6},
                ],
            },
            {},
        )
        candidate = plan["candidates"][0]
        by_path = {item["local_path"]: item["name"] for item in candidate["uploads"]}
        self.assertEqual(len(by_path), 3)

        g1 = candidate["segments"][0]["graph"]
        cond1 = next(n["inputs"] for n in g1.values() if n["class_type"] == "MiniMaxH3ReferenceToVideo")
        self.assertIn("ref_images.ref_image_0", cond1)
        self.assertIn("ref_audios.ref_audio_0", cond1)
        self.assertIn("ref_videos.ref_video_0", cond1)
        self.assertNotIn("ref_videos.ref_video_1", cond1)
        audio_loader = g1[cond1["ref_audios.ref_audio_0"][0]]
        self.assertEqual(audio_loader["class_type"], "LoadAudio")
        self.assertEqual(audio_loader["inputs"]["audio"], by_path[str(aud.resolve())])
        video_comp = g1[cond1["ref_videos.ref_video_0"][0]]
        self.assertEqual(video_comp["class_type"], "GetVideoComponents")
        video_loader = g1[video_comp["inputs"]["video"][0]]
        self.assertEqual(video_loader["class_type"], "LoadVideo")
        self.assertEqual(video_loader["inputs"]["file"], by_path[str(vid.resolve())])

        g2 = candidate["segments"][1]["graph"]
        cond2 = next(n["inputs"] for n in g2.values() if n["class_type"] == "MiniMaxH3ReferenceToVideo")
        # Native AV-overlap uses MiniMaxH3AddGuide directly without consuming any ref_videos slot!
        self.assertIn("ref_videos.ref_video_0", cond2)
        self.assertNotIn("ref_videos.ref_video_1", cond2)
        guide2 = next(n["inputs"] for n in g2.values() if n["class_type"] == "MiniMaxH3AddGuide")
        self.assertEqual(guide2["frame_idx"], 0)
        tail_comp = g2[guide2["image"][0]]
        self.assertEqual(tail_comp["class_type"], "GetVideoComponents")
        self.assertEqual(g2[tail_comp["inputs"]["video"][0]]["inputs"]["file"], "continuation-tail-1.mp4")
        self.assertEqual(g2[guide2["audio"][0]]["inputs"]["audio"], "continuation-tail-1.wav")
        self.assertIn("audio_vae", guide2)

        # All 3 user video reference slots remain usable even with previous_tail enabled!
        vid2 = self.root / "v2.mp4"
        vid3 = self.root / "v3.mp4"
        vid4 = self.root / "v4.mp4"
        for p in (vid2, vid3, vid4):
            p.write_bytes(b"vid")
        three_vids = model_cards.make_plan(
            self.root,
            {
                "card": "h3-r2v",
                "gpus": ["A100"],
                "takes": 1,
                "continuation": "previous_tail",
                "references": {
                    "image_1": str(img),
                    "video_1": str(vid),
                    "video_2": str(vid2),
                    "video_3": str(vid3),
                },
                "segments": [
                    {"id": "s1", "prompt": "a", "seconds": 5},
                    {"id": "s2", "prompt": "b", "seconds": 5},
                ],
            },
            {},
        )
        self.assertEqual(three_vids["continuation"], "previous_tail")
        self.assertEqual(three_vids["segments"][1]["overlap_frames"], 22)
        with self.assertRaisesRegex(ValueError, "accepts up to 3 video files"):
            model_cards.make_plan(
                self.root,
                {
                    "card": "h3-r2v",
                    "gpus": ["A100"],
                    "takes": 1,
                    "continuation": "previous_tail",
                    "references": {
                        "image_1": str(img),
                        "video_1": str(vid),
                        "video_2": str(vid2),
                        "video_3": str(vid3),
                        "video_4": str(vid4),
                    },
                    "segments": [
                        {"id": "s1", "prompt": "a", "seconds": 5},
                        {"id": "s2", "prompt": "b", "seconds": 5},
                    ],
                },
                {},
            )

    # ------------------------------------------------------------------
    # 2. h3-r2v-1080 LoRA sharing & 1080p portrait/landscape cropping
    # ------------------------------------------------------------------
    def test_h3_r2v_1080_inherits_r2v_loras_and_supports_portrait_1080p(self):
        img = self.root / "ref.png"
        img.write_bytes(b"img")
        lora_file = self.root / "style.safetensors"
        header = json.dumps({"diffusion_model.blocks.0.attn.lora_A.weight": {"shape": [16, 128]}}).encode("utf-8")
        lora_file.write_bytes(len(header).to_bytes(8, "little") + header + b"\x00" * 16)

        reg = controller.register_lora(
            card_id="h3-r2v",
            lora_id="shared-style",
            variants=["full-bf16", "pruned-bf16"],
            local_path=str(lora_file),
        )
        self.assertEqual(reg["lora_id"], "shared-style")

        cards = model_cards.load_cards(self.root)
        self.assertIn("shared-style", cards["h3-r2v-1080"]["loras"])
        self.assertEqual(
            sorted(cards["h3-r2v-1080"]["loras"]["shared-style"]["variants"]),
            ["full-bf16", "pruned-bf16"],
        )

        # Portrait 1080p on h3-r2v-1080 with shared LoRA
        plan = model_cards.make_plan(
            self.root,
            {
                "card": "h3-r2v-1080",
                "gpus": ["H100"],
                "takes": 1,
                "resolution": "1080p",
                "aspect_ratio": "9:16",
                "references": {"image_1": str(img)},
                "loras": {"shared-style": 0.8},
                "prompt": "<Picture 1> portrait shot",
                "seconds": 5,
            },
            {},
        )
        self.assertEqual((plan["width"], plan["height"]), (1080, 1920))
        self.assertEqual(plan["official_resolution"], {"tier": "1080p", "aspect_ratio": "9:16"})
        graph = plan["candidates"][0]["graph"]
        cond = next(n["inputs"] for n in graph.values() if n["class_type"] == "MiniMaxH3ReferenceToVideo")
        self.assertEqual((cond["width"], cond["height"]), (1088, 1920))
        crop = next(n["inputs"] for n in graph.values() if n["class_type"] == "ImageCrop")
        self.assertEqual({k: crop[k] for k in ("width", "height", "x", "y")},
                         {"width": 1080, "height": 1920, "x": 4, "y": 0})
        lora_nodes = [n for n in graph.values() if n["class_type"] == "LoraLoaderModelOnly"]
        self.assertEqual(len(lora_nodes), 1)

    # ------------------------------------------------------------------
    # 3. Official H3 resolution presets & non-standard size warning
    # ------------------------------------------------------------------
    def test_official_h3_resolution_presets_and_nonstandard_warning(self):
        cards = {item["id"]: item for item in controller.list_cards()}
        self.assertIn("official_resolutions", cards["h3-r2v"])
        self.assertEqual(cards["h3-r2v"]["official_resolutions"]["768p"]["16:9"], [1344, 768])
        self.assertEqual(cards["h3-r2v"]["official_resolutions"]["768p"]["1:1"], [1024, 1024])
        self.assertEqual(cards["h3-r2v"]["official_resolutions"]["768p"]["21:9"], [1536, 672])
        self.assertEqual(cards["h3-r2v"]["official_resolutions"]["480p"]["9:16"], [480, 864])
        self.assertEqual(cards["h3-r2v-1080"]["official_resolutions"]["1080p"]["9:16"], [1080, 1920])
        self.assertIn("A100", cards["h3-r2v"]["variants"][0]["gpus"])

        img = self.root / "r.png"
        img.write_bytes(b"img")

        for tier, ratio, expected in (
            ("768p", "16:9", (1344, 768)),
            ("768p", "1:1", (1024, 1024)),
            ("768p", "21:9", (1536, 672)),
            ("480p", "9:16", (480, 864)),
        ):
            receipt = self._plan_via_controller(
                card="h3-r2v",
                gpus=["A100"],
                takes=1,
                resolution=tier,
                aspect_ratio=ratio,
                references={"image_1": str(img)},
                prompt="<Picture 1> calm indoor scene. No dialogue, no speech; quiet room tone only.",
                seconds=5,
            )
            self.assertEqual((receipt["width"], receipt["height"]), expected)
            self.assertEqual(receipt["official_resolution"], {"tier": tier, "aspect_ratio": ratio})
            self.assertFalse(any("non-standard" in w for w in receipt.get("warnings", [])))

        # Custom 32px-aligned non-standard size still works but warns with nearest official preset
        custom = self._plan_via_controller(
            card="h3-r2v",
            gpus=["A100"],
            takes=1,
            width=1280,
            height=736,
            references={"image_1": str(img)},
            prompt="<Picture 1> calm indoor scene. No dialogue, no speech; quiet room tone only.",
            seconds=5,
        )
        self.assertEqual((custom["width"], custom["height"]), (1280, 736))
        self.assertNotIn("official_resolution", custom)
        self.assertTrue(any("1344x768" in w for w in custom.get("warnings", [])))

    # ------------------------------------------------------------------
    # 4. A100-80G planning + automatic in-session A100-40G adaptation
    # ------------------------------------------------------------------
    def test_a100_40gb_adapts_in_place_from_full_bf16_to_pruned_bf16(self):
        img = self.root / "r.png"
        img.write_bytes(b"img")
        receipt = self._plan_via_controller(
            card="h3-r2v",
            gpus=["A100"],
            takes=1,
            resolution="768p",
            aspect_ratio="16:9",
            references={"image_1": str(img)},
            prompt="<Picture 1> scene. No dialogue.",
            seconds=5,
        )
        job = controller.directory(receipt["job_id"])
        plan = controller.read_json(job / "plan.json")
        self.assertEqual(plan["candidates"][0]["variant"], "full-bf16")
        self.assertEqual(plan["candidates"][1]["variant"], "pruned-bf16")

        provider = ColabFixture()
        original = provider.run_colab

        def simulate_a100_40g(account, argv, timeout_seconds, stdin=None, on_output=None):
            if argv[0] == "exec" and stdin and stdin.startswith("CONFIG"):
                config = ast.literal_eval(stdin.splitlines()[0].partition("=")[2].strip())
                if config.get("preflight_only") and config["min_vram_gib"] > 40:
                    provider.calls.append(argv[:])
                    provider.preflights.append(config)
                    on_output(controller.MARK + json.dumps({
                        "job_id": config["job_id"],
                        "nonce": config["nonce"],
                        "phase": "failed",
                        "error_kind": "capacity_mismatch",
                        "message": "可用显存 39.5 GiB 低于所选模型变体要求的 72 GiB。",
                        "gpu": "NVIDIA A100-SXM4-40GB",
                        "vram_gib": 40.0,
                        "free_vram_gib": 39.5,
                        "ram_gib": 83.5,
                    }) + "\n")
                    return {"exit_code": 1, "stdout": "", "stderr": ""}
            return original(account, argv, timeout_seconds, stdin, on_output)

        with (patch.object(provider, "run_colab", side_effect=simulate_a100_40g),
              patch.object(controller, "identity", return_value=(self.accounts, provider, self.pool)),
              patch.object(controller, "backend", return_value=(self.accounts, provider, self.pool)),
              patch.object(controller, "notify")):
            controller.run_worker(job, plan)
            controller.finish(job, plan, "completed")

        # Same single Colab VM allocated once, preflight retried with pruned-bf16, generation succeeded!
        new_calls = [c for c in provider.calls if c[0] == "new"]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(len(provider.preflights), 2)
        self.assertEqual(provider.preflights[0]["min_vram_gib"], 72)
        self.assertEqual(provider.preflights[1]["min_vram_gib"], 38)
        state = controller.status(job.name)
        self.assertEqual(state["phase"], "completed")
        self.assertEqual(state["variant"], "pruned-bf16")
        events = [json.loads(line) for line in (job / "events.jsonl").read_text().splitlines()]
        adapted = [e for e in events if e["event"] == "variant_adapted_to_hardware"]
        self.assertEqual(len(adapted), 1)
        self.assertEqual((adapted[0]["from_variant"], adapted[0]["to_variant"]), ("full-bf16", "pruned-bf16"))

    # ------------------------------------------------------------------
    # 5. History summary, colab_overview history & plan_video hints
    # ------------------------------------------------------------------
    def test_colab_history_summary_and_timeout_hint_warning(self):
        past_id = "h3-" + "b" * 24
        past_dir = controller.directory(past_id)
        now = time.time()
        controller.save(past_dir / "plan.json", {
            "job_id": past_id,
            "card": "h3-r2v",
            "width": 1344,
            "height": 768,
            "frames": 362,
            "seconds": 15.08,
            "segments": [{"id": "seg1", "frames": 362, "seconds": 15.08, "edit_frames": 360}],
        })
        controller.save(past_dir / "status.json", {
            "job_id": past_id,
            "phase": "completed",
            "gpu": "A100",
            "variant": "pruned-bf16",
            "updated_at": now - 60,
        })
        events = [
            {"event": "allocation_started", "at": now - 3600},
            {"event": "gpu_verified", "at": now - 3400, "gpu": "NVIDIA A100-SXM4-40GB", "vram_gib": 40.0},
            {"event": "environment_setup_started", "at": now - 3390},
            {"event": "assets_ready", "at": now - 3000},
        ]
        (past_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        hb_lines = [
            controller.MARK + json.dumps({"phase": "sampling_heartbeat", "segment_id": "seg1", "step": 1, "max_steps": 20, "elapsed_seconds": 120.0}),
            controller.MARK + json.dumps({"phase": "sampling_heartbeat", "segment_id": "seg1", "step": 11, "max_steps": 20, "elapsed_seconds": 1320.0}),
            controller.MARK + json.dumps({"phase": "sampling_heartbeat", "segment_id": "seg1", "step": 20, "max_steps": 20, "elapsed_seconds": 2400.0}),
        ]
        (past_dir / "run.log").write_text("\n".join(hb_lines) + "\n", encoding="utf-8")

        summary = controller.colab_history_summary()
        self.assertEqual(summary["scanned_jobs"], 1)
        self.assertEqual(summary["gpu_stats"]["A100"]["completed"], 1)
        self.assertEqual(len(summary["profiles"]), 1)
        prof = summary["profiles"][0]
        self.assertEqual((prof["card"], prof["variant"], prof["resolution"]), ("h3-r2v", "pruned-bf16", "1344x768"))
        self.assertAlmostEqual(prof["median_seconds_per_step"], 120.0, delta=5.0)
        self.assertGreater(prof["estimated_minutes_per_segment"], 35.0)

        with (patch.object(colab_workflow.relax_dependency, "dependency_status", return_value={"path": ""}),
              patch.object(controller, "list_cards", return_value=[]),
              patch.object(controller, "list_loras", return_value=[]),
              patch.object(controller, "settings", return_value={}),
              patch.object(colab_workflow.design_bridge, "list_handoffs", return_value={"items": []})):
            ov = colab_workflow.colab_overview()
        self.assertEqual(ov["history"]["scanned_jobs"], 1)

        # Now plan a 4-segment 768p job with too-short timeout_seconds=3600 -> history_hints + warning!
        img = self.root / "r.png"
        img.write_bytes(b"img")
        receipt = self._plan_via_controller(
            card="h3-r2v",
            gpus=["A100"],
            takes=1,
            resolution="768p",
            aspect_ratio="16:9",
            timeout_seconds=3600,
            references={"image_1": str(img)},
            segments=[{"id": f"s{i}", "prompt": "<Picture 1> scene. No dialogue.", "seconds": 15} for i in range(1, 5)],
        )
        self.assertIn("history_hints", receipt)
        self.assertTrue(any("local history" in w and "exceeds timeout_seconds" in w for w in receipt.get("warnings", [])))

    # ------------------------------------------------------------------
    # 6. Zombie claim audit, reconcile & auto-reconcile in start_video
    # ------------------------------------------------------------------
    def test_zombie_review_pending_claim_audits_and_auto_reconciles_on_full_capacity(self):
        stale_receipt = self._plan_via_controller(
            card="h3-t2v", gpus=["A100"], takes=1, prompt="old clip. No dialogue.", seconds=5, timeout_seconds=3600,
        )
        stale_id = stale_receipt["job_id"]
        stale_job = controller.directory(stale_id)
        (stale_job / "started").write_text(stale_receipt["plan_sha256"], encoding="utf-8")
        session = stale_id + "-1"
        controller.save(stale_job / "lease.json", {
            "session": session,
            "released": False,
            "new_outcome": "returned",
            "allocation_deadline": time.time() - 8 * 86400,
        })
        old_ts = time.time() - 8 * 86400
        claim = {
            "id": "zombie-claim-1",
            "provider": "colab",
            "account_id": "prof-1",
            "run_id": stale_id,
            "notebook_ref": stale_id,
            "thread_id": stale_id,
            "state": "running",
            "accelerator": "A100",
            "external": False,
            "created_at": old_ts,
        }
        controller.save(stale_job / "claim.json", claim)
        controller.save(stale_job / "status.json", {
            "job_id": stale_id,
            "phase": "review_pending",
            "session": session,
            "runtime_released": False,
            "runtime_review": {"session": session, "decision": "pending"},
            "updated_at": old_ts,
        })
        hb = stale_job / "monitor-heartbeat"
        hb.write_text("old", encoding="utf-8")
        os.utime(hb, (old_ts, old_ts))

        # Build a pool holding 2/2 slots (zombie + 1 active external slot)
        active_other = {
            "id": "live-claim-2",
            "provider": "colab",
            "account_id": "prof-1",
            "run_id": "other",
            "notebook_ref": "other",
            "thread_id": "other",
            "state": "running",
            "accelerator": "A100",
            "external": True,
            "created_at": time.time() - 30,
        }

        class FullPool:
            def __init__(self):
                self.claims = [dict(claim), dict(active_other)]
                self.released = []

            def status(self, provider=None, account_id=None, active_only=False):
                active = [c for c in self.claims if c["state"] not in {"completed", "failed", "cancelled"}]
                return {
                    "usage": [{"total": len(active), "total_limit": 2, "active_claim_ids": [c["id"] for c in active]}],
                    "claims": active if active_only else list(self.claims),
                }

            def release(self, claim_id, final_phase, job_id, evidence=None):
                for c in self.claims:
                    if c["id"] == claim_id:
                        c["state"] = final_phase
                self.released.append((claim_id, final_phase, job_id))
                return {"status": "released", "usage": self.status()["usage"][0]}

        pool = FullPool()
        # Fake provider confirming no active sessions on Colab (exact CLI 0.8 output format)
        transport = SimpleNamespace(run_colab=lambda account, argv, timeout_seconds=20: (
            {"exit_code": 0, "stdout": "[colab] No active sessions found on server.\n", "stderr": ""}
            if argv[0] == "sessions"
            else {"exit_code": 0, "stdout": f"[colab] Session '{session}' not found.\n", "stderr": ""}
        ))

        # 1) audit_video_claims marks zombie as stale_claim & reconcilable
        with patch.object(controller, "backend", return_value=(self.accounts, transport, pool)):
            audit = controller.audit_video_claims(stale_id)
        zombie_row = next(item for item in audit["active_claims"] if item["claim_id"] == "zombie-claim-1")
        self.assertTrue(zombie_row["stale_claim"])
        self.assertTrue(zombie_row["reconcilable"])

        # 2) New plan can start_video despite 2/2 full capacity because zombie auto-reconciles!
        new_receipt = self._plan_via_controller(
            card="h3-t2v", gpus=["A100"], takes=1, prompt="calm waves. No dialogue.", seconds=5,
        )
        with (patch.object(controller, "backend", return_value=(self.accounts, transport, pool)),
              patch.object(controller, "identity", return_value=(self.accounts, transport, pool)),
              patch.object(controller, "background", return_value=SimpleNamespace(pid=4567)),
              patch.object(controller, "notify")):
            started = controller.start_video(new_receipt["job_id"], new_receipt["plan_sha256"], authorize_cloud=True)

        self.assertEqual(started["phase"], "queued")
        self.assertEqual(len(started["auto_reconciled_claims"]), 1)
        self.assertEqual(started["auto_reconciled_claims"][0]["claim_id"], "zombie-claim-1")
        self.assertEqual(pool.released, [("zombie-claim-1", "failed", stale_id)])
        stale_after = controller.status(stale_id)
        self.assertEqual(stale_after["phase"], "failed")
        self.assertTrue(stale_after["runtime_released"])

    # ------------------------------------------------------------------
    # 7. 24h timeout ceiling, resolution-aware defaults & live update_video_timeout
    # ------------------------------------------------------------------
    def test_24h_timeout_resolution_defaults_and_live_timeout_override(self):
        img = self.root / "r.png"
        img.write_bytes(b"img")

        # Resolution-aware default for 4x15s 768p exceeds old 10800s cap (1800 + 3600*4 = 16200)
        auto_plan = self._plan_via_controller(
            card="h3-r2v",
            gpus=["A100"],
            takes=1,
            resolution="768p",
            aspect_ratio="16:9",
            references={"image_1": str(img)},
            segments=[{"id": f"s{i}", "prompt": "<Picture 1> scene. No dialogue.", "seconds": 15} for i in range(1, 5)],
        )
        self.assertEqual(auto_plan["timeout_seconds"], 16200)

        # Explicit 24h succeeds; 86401 rejected
        day_plan = self._plan_via_controller(
            card="h3-t2v", gpus=["A100"], takes=1, prompt="waves. No dialogue.", seconds=5, timeout_seconds=86400,
        )
        self.assertEqual(day_plan["timeout_seconds"], 86400)
        with self.assertRaisesRegex(ValueError, "86400"):
            self._plan_via_controller(
                card="h3-t2v", gpus=["A100"], takes=1, prompt="waves. No dialogue.", seconds=5, timeout_seconds=86401,
            )

        # Live timeout extension via MCP tool preserves immutable plan_sha256
        job_id = auto_plan["job_id"]
        job_dir = controller.directory(job_id)
        orig_sha = sha256(job_dir / "plan.json")
        (job_dir / "started").write_text(orig_sha, encoding="utf-8")
        controller.update(job_dir, "sampling")

        packet = server.dispatch({
            "method": "tools/call",
            "params": {
                "name": "update_video_timeout",
                "arguments": {"job_id": job_id, "extend_seconds": 3600, "reason": "extra time for seg4"},
            },
        })
        self.assertNotIn("isError", packet, packet)
        updated = json.loads(packet["content"][0]["text"])
        self.assertGreaterEqual(updated["effective_timeout_seconds"], 16200 + 3590)
        self.assertEqual(sha256(job_dir / "plan.json"), orig_sha)
        self.assertGreater(controller._effective_deadline(job_dir, time.time() + 100), time.time() + 19000)

        # detached_log_request embeds deadline-override.json update & LiveDeadline picks it up live!
        remote_dir = self.root / "remote_job"
        remote_dir.mkdir()
        new_epoch = time.time() + 12345.0
        snippet = controller.detached_log_request(str(remote_dir), 0, 1, deadline_epoch=new_epoch)
        self.assertIn("deadline-override.json", snippet)
        # Execute just the override block by writing an empty run.log and exit.code so the snippet finishes immediately
        (remote_dir / "run.log").write_bytes(b"")
        (remote_dir / "exit.code").write_text("0", encoding="utf-8")
        exec(compile(snippet, "<poll>", "exec"), {})
        override_file = remote_dir / "deadline-override.json"
        self.assertTrue(override_file.is_file())

        live = runtime_remote.LiveDeadline(time.monotonic() + 30.0, override_file)
        live._last_check = 0.0
        rem = runtime_remote.remaining(live)
        self.assertGreater(rem, 12000.0)

        # COMFY_GUARD must compile cleanly (no SyntaxError from nonlocal)
        compile(runtime_remote.COMFY_GUARD, "<comfy_guard>", "exec")

    # ------------------------------------------------------------------
    # 8. Parallel HTTP Range download & single-stream fallback
    # ------------------------------------------------------------------
    def test_parallel_range_download_and_non_range_fallback(self):
        payload = os.urandom(256 * 1024 + 37)
        expected_sha = hashlib.sha256(payload).hexdigest()
        mode = {"range": True, "range_requests": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                rng = self.headers.get("Range")
                if mode["range"] and rng and rng.startswith("bytes="):
                    mode["range_requests"] += 1
                    m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng)
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else len(payload) - 1
                    chunk = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{port}/model.safetensors"
            with (patch.object(runtime_remote, "verify_public_resolution"),
                  patch.object(runtime_remote, "PARALLEL_DOWNLOAD_MIN_BYTES", 1024)):
                p1 = self.root / "parallel.part"
                h1 = runtime_remote.download_model(
                    url, p1, len(payload), time.monotonic() + 30, lambda done, total: None, verify_hash=True,
                )
                self.assertEqual(h1, expected_sha)
                self.assertEqual(p1.read_bytes(), payload)
                self.assertGreaterEqual(mode["range_requests"], 5)  # 1 probe + 4 streams

                # Fallback when server ignores Range and returns 200
                mode["range"] = False
                p2 = self.root / "fallback.part"
                h2 = runtime_remote.download_model(
                    url, p2, len(payload), time.monotonic() + 30, lambda done, total: None, verify_hash=True,
                )
                self.assertEqual(h2, expected_sha)
                self.assertEqual(p2.read_bytes(), payload)
        finally:
            srv.shutdown()
            srv.server_close()

    # ------------------------------------------------------------------
    # 9. uv pip install fast-path & managed_cli update-check silencer
    # ------------------------------------------------------------------
    def test_prepare_comfy_prefers_uv_and_falls_back_to_pip(self):
        rev = "a" * 40
        cache = self.root / "cache"
        run_root = self.root / "run"
        run_root.mkdir(parents=True, exist_ok=True)
        checkout = cache / "comfy" / rev
        checkout.mkdir(parents=True, exist_ok=True)
        (checkout / "main.py").write_text("# comfy\n", encoding="utf-8")
        (checkout / "requirements.txt").write_text("dummy==1.0\n", encoding="utf-8")
        fake_py = self.root / "venv_py"
        fake_py.write_text("", encoding="utf-8")

        def run_case(uv_fails):
            calls = []

            def fake_cmd(argv, deadline, cwd=None, log=None, stage=None):
                calls.append([str(x) for x in argv])
                if argv[:3] == ["git", "rev-parse", "HEAD"]:
                    return rev
                if argv[:2] == ["git", "status"]:
                    return ""
                if str(argv[0]) == "/usr/bin/uv" and uv_fails:
                    raise runtime_remote.RuntimeFailure("environment", "uv unavailable")
                return ""

            with (patch.object(runtime_remote, "file_lock", lambda *a, **k: nullcontext()),
                  patch.object(runtime_remote, "command", side_effect=fake_cmd),
                  patch.object(runtime_remote, "dependency_version", return_value="2.5.0"),
                  patch.object(runtime_remote, "create_comfy_venv", return_value=(fake_py, [str(fake_py), "-m", "pip"])),
                  patch.object(runtime_remote.shutil, "which", side_effect=lambda name: "/usr/bin/uv" if name == "uv" else None)):
                runtime_remote.prepare_comfy(
                    {"comfy_revision": rev, "job_id": self.job_id}, cache, run_root, time.monotonic() + 120,
                )
            return calls

        calls_uv = run_case(uv_fails=False)
        self.assertTrue(any(cmd[:3] == ["/usr/bin/uv", "pip", "install"] for cmd in calls_uv))
        self.assertFalse(any("install" in cmd and "-m" in cmd and "pip" in cmd for cmd in calls_uv))

        # Remove cached ready.json so second run exercises uv-failure -> pip fallback
        for ready in cache.rglob("ready.json"):
            ready.unlink()
        calls_pip = run_case(uv_fails=True)
        self.assertTrue(any(cmd[:3] == ["/usr/bin/uv", "pip", "install"] for cmd in calls_pip))
        self.assertTrue(any("-m" in cmd and "pip" in cmd and "install" in cmd for cmd in calls_pip))

        # _silence_colab_update_check neuters colab_cli update hooks if present
        fake_upd = SimpleNamespace(check_for_updates=lambda *a, **k: "network-call")
        fake_pkg = SimpleNamespace(update_check=fake_upd)
        with patch.dict(sys.modules, {"colab_cli": fake_pkg, "colab_cli.update_check": fake_upd}):
            managed_cli._silence_colab_update_check()
            self.assertIsNone(fake_upd.check_for_updates())

    # ------------------------------------------------------------------
    # 10. Native AV Overlap: 4x15s auto-continuation, h3-i2v/t2v & MEDIA_PREP
    # ------------------------------------------------------------------
    def test_native_av_overlap_auto_60s_h3_i2v_and_media_prep_lossless_extraction(self):
        img = self.root / "char.png"
        img.write_bytes(b"img")

        # 4x15s portrait 9:16 on h3-r2v auto-enables previous_tail with exact 1440 delivered frames (60.0s)
        plan_60 = self._plan_via_controller(
            card="h3-r2v",
            gpus=["A100"],
            takes=1,
            resolution="768p",
            aspect_ratio="9:16",
            references={"image_1": str(img)},
            segments=[{"id": f"s{i}", "prompt": "<Picture 1> scene. No dialogue.", "seconds": 15} for i in range(1, 5)],
        )
        self.assertEqual(plan_60["continuation"], "previous_tail")
        self.assertEqual([s.get("overlap_frames", 0) for s in plan_60["segments"]], [0, 22, 22, 22])
        self.assertEqual([s["edit_frames"] for s in plan_60["segments"]], [360, 382, 382, 382])
        self.assertEqual(sum(s["edit_frames"] - s.get("overlap_frames", 0) for s in plan_60["segments"]), 1440)
        frozen = controller.read_json(controller.directory(plan_60["job_id"]) / "plan.json")
        tails = [seg.get("previous_tail") for seg in frozen["candidates"][0]["segments"]]
        self.assertIsNone(tails[0])
        self.assertEqual([t["end_frame"] for t in tails[1:]], [360, 382, 382])
        self.assertTrue(all(t["frames"] == 22 and t["include_audio"] is True for t in tails[1:]))

        # h3-i2v also supports explicit previous_tail, omitting first_frame on seg2 so AddGuide owns frame_idx=0
        i2v_plan = model_cards.make_plan(
            self.root,
            {
                "card": "h3-i2v",
                "gpus": ["A100"],
                "takes": 1,
                "continuation": "previous_tail",
                "references": {"first_frame": str(img)},
                "segments": [
                    {"id": "a", "prompt": "shot 1", "seconds": 5},
                    {"id": "b", "prompt": "shot 2", "seconds": 5},
                ],
            },
            {},
        )
        g1, g2 = [s["graph"] for s in i2v_plan["candidates"][0]["segments"]]
        c1 = next(n["inputs"] for n in g1.values() if n["class_type"] == "MiniMaxH3ImageToVideo")
        c2 = next(n["inputs"] for n in g2.values() if n["class_type"] == "MiniMaxH3ImageToVideo")
        self.assertIn("first_frame", c1)
        self.assertNotIn("first_frame", c2)
        self.assertTrue(any(n["class_type"] == "MiniMaxH3AddGuide" for n in g2.values()))

        # Exercise actual runtime_remote.MEDIA_PREP "tail" extraction (lossless crf=0 video + exact 22-frame WAV)
        import subprocess
        import wave
        import av
        src_mp4 = self.root / "seg1.mp4"
        scripts_dir = str(PLUGIN_DIR / "skills" / "edit-from-source" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from fast_media import ffmpeg as ffmpeg_path
        ff = ffmpeg_path()
        subprocess.run([
            ff, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=2",
            "-f", "lavfi", "-i", "sine=f=440:r=48000:d=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", str(src_mp4),
        ], check=True)
        out_tail = self.root / "continuation-tail-1.mp4"
        subprocess.run(
            [sys.executable, "-c", runtime_remote.MEDIA_PREP, "tail", str(src_mp4), str(out_tail), "26", "48", "with_audio"],
            check=True,
        )
        self.assertTrue(out_tail.is_file())
        with av.open(str(out_tail)) as reader:
            frames = list(reader.decode(video=0))
        self.assertEqual(len(frames), 22)
        out_wav = out_tail.with_suffix(".wav")
        self.assertTrue(out_wav.is_file())
        with wave.open(str(out_wav), "rb") as wf:
            self.assertEqual(wf.getframerate(), 48000)
            self.assertEqual(wf.getnchannels(), 2)
            self.assertEqual(wf.getnframes(), 44000)

    # ------------------------------------------------------------------
    # 11. Cancelled-during-allocation releasing settle, heartbeat & reconcile
    # ------------------------------------------------------------------
    def test_queue_cancelled_releasing_tightens_settle_keeps_heartbeat_and_reconciles(self):
        # 1) allocation_has_settled & allocation_settle_remaining edge cases
        now = time.time()
        self.assertTrue(controller.allocation_has_settled({"released": True, "new_outcome": "unknown", "allocation_deadline": now + 300}))
        self.assertTrue(controller.allocation_has_settled({"released": False, "new_outcome": "not_issued"}))
        self.assertTrue(controller.allocation_has_settled({"released": False, "new_outcome": "rejected"}))
        self.assertTrue(controller.allocation_has_settled({"released": False, "new_outcome": "unknown", "began_at": now - 500}))
        self.assertFalse(controller.allocation_has_settled({"released": False, "new_outcome": "unknown", "began_at": now - 30}))
        self.assertGreater(controller.allocation_settle_remaining({"released": False, "new_outcome": "unknown", "allocation_deadline": now + 90}), 0)

        # 2) Replay h3-b488baf500bc4483b05dd838: user cancels during allocating ->
        #    monitor kills worker tree, tightens settle deadline from +405s to +20s,
        #    keeps monitor-heartbeat alive while waiting, and releases claim cleanly.
        plan_rec = self._plan_via_controller(
            card="h3-t2v", gpus=["A100"], takes=1, prompt="calm waves. No dialogue.", seconds=5, timeout_seconds=3600,
        )
        job_id = plan_rec["job_id"]
        job_dir = controller.directory(job_id)
        plan = controller.read_json(job_dir / "plan.json")
        (job_dir / "started").write_text(plan_rec["plan_sha256"], encoding="utf-8")
        session = job_id + "-1"
        fake_now = [1000.0]
        claim = {
            "id": "cancel-claim-1", "provider": "colab", "account_id": "prof-1",
            "run_id": job_id, "notebook_ref": job_id, "thread_id": job_id,
            "state": "submitting", "accelerator": "gpu", "external": False, "created_at": 1000.0,
        }
        controller.save(job_dir / "claim.json", claim)
        controller.save(job_dir / "lease.json", {
            "session": session, "released": False, "new_outcome": "unknown",
            "began_at": 1000.0, "allocation_deadline": 1405.0,
        })
        controller.save(job_dir / "queue-hook.json", {"job_id": job_id, "phase": "allocating", "terminal": False})
        controller.update(job_dir, "allocating", session=session, runtime_released=False)

        class FakeWorker:
            def __init__(self):
                self.killed = False
                self.polls = 0

            def poll(self):
                self.polls += 1
                if self.killed:
                    return 1
                if self.polls == 2:
                    fake_now[0] = 1160.0
                    (job_dir / "cancel").write_text("", encoding="utf-8")
                return None

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                return 1

        class CancelPool:
            def __init__(self):
                self.claims = [dict(claim)]
                self.released = []

            def status(self, provider=None, account_id=None, active_only=False):
                active = [c for c in self.claims if c["state"] not in {"completed", "failed", "cancelled"}]
                return {
                    "usage": [{"total": len(active), "total_limit": 2, "active_claim_ids": [c["id"] for c in active]}],
                    "claims": active if active_only else list(self.claims),
                }

            def release(self, claim_id, final_phase, jid, evidence=None):
                for c in self.claims:
                    if c["id"] == claim_id:
                        c["state"] = final_phase
                self.released.append((claim_id, final_phase, jid))
                return {"status": "released", "usage": self.status()["usage"][0]}

            def update(self, claim_id, state, jid):
                for c in self.claims:
                    if c["id"] == claim_id:
                        c["state"] = state

        pool = CancelPool()
        transport = SimpleNamespace(run_colab=lambda account, argv, timeout_seconds=20: (
            {"exit_code": 0, "stdout": "[colab] No active sessions found on server.\n", "stderr": ""}
            if argv[0] == "sessions"
            else {"exit_code": 0, "stdout": f"[colab] Session '{session}' not found.\n", "stderr": ""}
        ))
        sleep_calls = []

        def fake_sleep(sec):
            sleep_calls.append(sec)
            fake_now[0] += max(0.0, float(sec))

        worker = FakeWorker()
        with (patch.object(controller, "background", return_value=worker),
              patch.object(controller, "backend", return_value=(self.accounts, transport, pool)),
              patch.object(controller, "identity", return_value=(self.accounts, transport, pool)),
              patch.object(controller, "notify"),
              patch.object(controller.time, "time", side_effect=lambda: fake_now[0]),
              patch.object(controller.time, "sleep", side_effect=fake_sleep)):
            controller.monitor(job_dir, plan)

        self.assertTrue(worker.killed)
        # Tightened from 1405s to 1160 + 20 = 1180s (waited ~20s, NOT 245s!)
        self.assertLess(fake_now[0], 1220.0)
        lease_after = controller.read_json(job_dir / "lease.json")
        self.assertTrue(lease_after["released"])
        self.assertEqual(lease_after["allocation_deadline"], 1160.0 + controller.COLAB_CANCEL_ALLOCATION_SETTLE)
        self.assertEqual(pool.released, [("cancel-claim-1", "cancelled", job_id)])
        st_after = controller.status(job_id)
        self.assertEqual(st_after["phase"], "cancelled")
        self.assertTrue(st_after["runtime_released"])
        self.assertNotIn("release_settle_until", st_after)

        # 3) Stuck releasing claim after queue_cancelled: audit + reconcile behavior before & after deadline
        rec2 = self._plan_via_controller(
            card="h3-t2v", gpus=["A100"], takes=1, prompt="calm waves 2. No dialogue.", seconds=5, timeout_seconds=3600,
        )
        jid2 = rec2["job_id"]
        jdir2 = controller.directory(jid2)
        (jdir2 / "started").write_text(rec2["plan_sha256"], encoding="utf-8")
        sess2 = jid2 + "-1"
        c2 = {
            "id": "stuck-rel-claim", "provider": "colab", "account_id": "prof-1",
            "run_id": jid2, "notebook_ref": jid2, "thread_id": jid2,
            "state": "submitting", "accelerator": "gpu", "external": False, "created_at": now - 600,
        }
        controller.save(jdir2 / "claim.json", c2)
        controller.save(jdir2 / "queue-hook.json", {"job_id": jid2, "phase": "queue_cancelled", "terminal": True})
        controller.save(jdir2 / "lease.json", {
            "session": sess2, "released": False, "new_outcome": "unknown",
            "began_at": now - 100, "allocation_deadline": now + 120,
        })
        controller.save(jdir2 / "status.json", {
            "job_id": jid2, "phase": "releasing", "session": sess2,
            "runtime_released": False, "updated_at": now - 10,
        })
        hb2 = jdir2 / "monitor-heartbeat"
        hb2.write_text("", encoding="utf-8")

        pool2 = CancelPool()
        pool2.claims = [dict(c2)]
        transport2 = SimpleNamespace(run_colab=lambda account, argv, timeout_seconds=20: (
            {"exit_code": 0, "stdout": "[colab] No active sessions found on server.\n", "stderr": ""}
            if argv[0] == "sessions"
            else {"exit_code": 0, "stdout": f"[colab] Session '{sess2}' not found.\n", "stderr": ""}
        ))

        # 3a) Active releasing (fresh heartbeat): audit marks releasing_in_progress=True, reconcilable=False
        with patch.object(controller, "backend", return_value=(self.accounts, transport2, pool2)):
            aud_active = controller.audit_video_claims(jid2)["active_claims"][0]
        self.assertTrue(aud_active["releasing_in_progress"])
        self.assertFalse(aud_active["reconcilable"])
        self.assertFalse(aud_active["allocation_settled"])
        self.assertGreater(aud_active["allocation_settle_remaining_seconds"], 0)

        # 3b) Dead monitor (stale heartbeat) BEFORE settle deadline -> exact actionable error message
        old_ts = now - 300
        os.utime(hb2, (old_ts, old_ts))
        with (patch.object(controller, "backend", return_value=(self.accounts, transport2, pool2)),
              patch.object(controller, "identity", return_value=(self.accounts, transport2, pool2))):
            aud_waiting = controller.audit_video_claims(jid2)["active_claims"][0]
            self.assertTrue(aud_waiting["stale_claim"])
            self.assertFalse(aud_waiting["reconcilable"])
            with self.assertRaisesRegex(ValueError, "Allocation settle window has not elapsed yet"):
                controller.reconcile_video_claim(jid2, "stuck-rel-claim", confirm=True)

        # 3c) Dead monitor AFTER settle deadline -> audit marks reconcilable=True & reconcile finishes as cancelled!
        controller.save(jdir2 / "lease.json", {
            "session": sess2, "released": False, "new_outcome": "unknown",
            "began_at": now - 500, "allocation_deadline": now - 5,
        })
        with (patch.object(controller, "backend", return_value=(self.accounts, transport2, pool2)),
              patch.object(controller, "identity", return_value=(self.accounts, transport2, pool2))):
            aud_ready = controller.audit_video_claims(jid2)["active_claims"][0]
            self.assertTrue(aud_ready["stale_claim"])
            self.assertTrue(aud_ready["reconcilable"])
            self.assertTrue(aud_ready["allocation_settled"])
            res = controller.reconcile_video_claim(jid2, "stuck-rel-claim", confirm=True)
        self.assertEqual(res["status"], "released")
        self.assertEqual(pool2.released, [("stuck-rel-claim", "cancelled", jid2)])
        self.assertEqual(controller.status(jid2)["phase"], "cancelled")
        self.assertTrue(controller.status(jid2)["runtime_released"])


if __name__ == "__main__":
    unittest.main()
