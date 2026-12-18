import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import controller
import model_cards
import runtime_remote
import tool_registry


class TestV021HotSwapAndIndependent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ref_a = self.root / "a.png"
        self.ref_b = self.root / "b.png"
        self.ref_c = self.root / "c.png"
        self.ref_a.write_bytes(b"png-image-alpha")
        self.ref_b.write_bytes(b"png-image-beta")
        self.ref_c.write_bytes(b"png-image-alpha")  # same bytes as ref_a -> must deduplicate

    def tearDown(self):
        self.tmp.cleanup()

    def test_five_independent_shots_and_up_to_16_segments(self):
        segs = [{"id": f"shot{i}", "prompt": f"scene {i}, no dialogue", "seconds": 5} for i in range(1, 6)]
        plan = model_cards.make_plan(
            self.root,
            {
                "card": "h3-r2v",
                "resolution": "480p",
                "aspect_ratio": "16:9",
                "takes": 1,
                "continuation": "independent",
                "references": {"image_1": str(self.ref_a)},
                "segments": segs,
            },
            {},
        )
        self.assertEqual(plan["continuation"], "independent")
        self.assertEqual(len(plan["segments"]), 5)
        for seg_meta in plan["segments"]:
            self.assertNotIn("overlap_frames", seg_meta)
        for cand_seg in plan["candidates"][0]["segments"]:
            self.assertNotIn("previous_tail", cand_seg)

        # Up to 16 segments allowed; 17 rejected
        segs_10 = [{"id": f"s{i}", "prompt": f"shot {i}, quiet ambient", "seconds": 5} for i in range(1, 11)]
        plan_10 = model_cards.make_plan(
            self.root,
            {
                "card": "h3-r2v",
                "resolution": "480p",
                "aspect_ratio": "16:9",
                "takes": 1,
                "continuation": "independent",
                "references": {"image_1": str(self.ref_a)},
                "segments": segs_10,
            },
            {},
        )
        self.assertEqual(len(plan_10["segments"]), 10)

        segs_17 = [{"id": f"s{i}", "prompt": "x", "seconds": 5} for i in range(1, 18)]
        with self.assertRaisesRegex(ValueError, "2 to 16"):
            model_cards.make_plan(
                self.root,
                {
                    "card": "h3-r2v",
                    "resolution": "480p",
                    "aspect_ratio": "16:9",
                    "takes": 1,
                    "continuation": "independent",
                    "references": {"image_1": str(self.ref_a)},
                    "segments": segs_17,
                },
                {},
            )

    def test_per_segment_continuation_override_and_deduped_references(self):
        plan = model_cards.make_plan(
            self.root,
            {
                "card": "h3-r2v",
                "resolution": "480p",
                "aspect_ratio": "16:9",
                "takes": 1,
                "continuation": "previous_tail",
                "segments": [
                    {"id": "s1", "prompt": "open <Picture 1>, quiet", "seconds": 5, "references": {"image_1": str(self.ref_a)}},
                    {"id": "s2", "prompt": "continue <Picture 1>, quiet", "seconds": 5, "references": {"image_1": str(self.ref_c)}},
                    {"id": "s3", "prompt": "new scene <Picture 1>, quiet", "seconds": 5, "continuation": "independent", "references": {"image_1": str(self.ref_b)}},
                    {"id": "s4", "prompt": "follow s3 <Picture 1>, quiet", "seconds": 5, "continuation": "previous_tail", "references": {"image_1": str(self.ref_b)}},
                ],
            },
            {},
        )
        cand = plan["candidates"][0]
        # ref_a and ref_c have identical bytes -> only 2 reference uploads total!
        ref_uploads = [u for u in cand["uploads"] if u["name"].startswith("reference-")]
        self.assertEqual(len(ref_uploads), 2)
        c_segs = cand["segments"]
        self.assertNotIn("previous_tail", c_segs[0])
        self.assertIn("previous_tail", c_segs[1])
        self.assertNotIn("previous_tail", c_segs[2])  # s3 explicitly independent!
        self.assertIn("previous_tail", c_segs[3])

        # Verify s3 uses ref_b while s1 uses ref_a in ComfyUI LoadImage node
        def _loaded_images(graph):
            return {n["inputs"]["image"] for n in graph.values() if n.get("class_type") == "LoadImage"}

        self.assertNotEqual(_loaded_images(c_segs[0]["graph"]), _loaded_images(c_segs[2]["graph"]))
        self.assertEqual(_loaded_images(c_segs[0]["graph"]), _loaded_images(c_segs[1]["graph"]))

        # index 0 cannot set previous_tail
        with self.assertRaisesRegex(ValueError, "index > 0"):
            model_cards.make_plan(
                self.root,
                {
                    "card": "h3-r2v",
                    "resolution": "480p",
                    "aspect_ratio": "16:9",
                    "takes": 1,
                    "segments": [
                        {"id": "s1", "prompt": "a", "seconds": 5, "continuation": "previous_tail", "references": {"image_1": str(self.ref_a)}},
                        {"id": "s2", "prompt": "b", "seconds": 5, "references": {"image_1": str(self.ref_a)}},
                    ],
                },
                {},
            )

    def test_remote_control_interrupt_and_detached_log_request(self):
        ctrl_path = self.root / "control.json"
        ctrl_path.write_text(json.dumps({
            "request_id": "req-1", "action": "replace", "keep_comfy": True, "target_nonce": "nonce-a"
        }), encoding="utf-8")
        # Nonce mismatch must NOT consume
        self.assertIsNone(runtime_remote._consume_control_interrupt(ctrl_path, port=None, expected_nonce="nonce-b"))
        self.assertTrue(ctrl_path.is_file())
        # Matching nonce consumes and triggers ComfyUI interrupt
        with patch.object(runtime_remote, "_comfy_interrupt_and_clear") as mock_int:
            got = runtime_remote._consume_control_interrupt(ctrl_path, port=8188, expected_nonce="nonce-a")
        mock_int.assert_called_once_with(8188)
        self.assertEqual(got, {"request_id": "req-1", "action": "replace", "keep_comfy": True})
        self.assertFalse(ctrl_path.is_file())

        snippet = controller.detached_log_request(
            "/content/h3-test", 0, wait_seconds=2,
            control={"request_id": "r2", "action": "interrupt", "keep_comfy": True},
        )
        self.assertIn("control.json", snippet)
        self.assertIn("/interrupt", snippet)

    def test_cancel_keep_runtime_and_mid_sampling_resume_video(self):
        with patch.object(controller, "ROOT", self.root):
            job_id = "h3-" + "a" * 24
            rep_id = "h3-" + "b" * 24
            job = controller.directory(job_id)
            rep_job = controller.directory(rep_id)
            base_plan = {
                "job_id": job_id, "account": "acc", "profile_id": "p1", "profile_fingerprint": "fp",
                "card": "h3-r2v", "comfy_revision": "rev1", "timeout_seconds": 3600,
                "setup_timeout_seconds": 600, "preflight_only": False,
                "candidates": [{"gpu": "A100", "variant": "full-bf16", "assets": [], "uploads": []}],
            }
            rep_plan = {**base_plan, "job_id": rep_id}
            controller.save(job / "plan.json", base_plan)
            controller.save(rep_job / "plan.json", rep_plan)
            rep_sha = controller.sha256(rep_job / "plan.json")
            (job / "started").write_text(controller.sha256(job / "plan.json"), encoding="utf-8")
            controller.save(job / "lease.json", {"session": f"{job_id}-1", "released": False, "new_outcome": "returned"})
            controller.save(job / "status.json", {
                "job_id": job_id, "phase": "sampling", "gpu": "A100", "variant": "full-bf16",
                "session": f"{job_id}-1", "runtime_released": False, "updated_at": time.time(),
            })

            # cancel_video(keep_runtime=True) must write interrupt.json and NOT touch cancel
            res = controller.cancel_video(job_id, keep_runtime=True, idle_timeout_seconds=900)
            self.assertTrue(res["interrupt_requested"])
            self.assertTrue(res["keep_runtime"])
            self.assertEqual(res["idle_timeout_seconds"], 900)
            self.assertFalse((job / "cancel").exists())
            self.assertTrue((job / "interrupt.json").is_file())
            self.assertEqual(controller.read_json(job / "interrupt.json")["action"], "interrupt")

            # resume_video directly during sampling must write BOTH resume.json and interrupt.json(action='replace')
            swap = controller.resume_video(job_id, rep_id, rep_sha, authorize_cloud=True, keep_runtime=True)
            self.assertEqual(swap["phase"], "replace_requested")
            self.assertTrue(swap["interrupting_current"])
            r_data = controller.read_json(job / "resume.json")
            i_data = controller.read_json(job / "interrupt.json")
            self.assertEqual(r_data["job_id"], rep_id)
            self.assertTrue(r_data["keep_runtime"])
            self.assertEqual(i_data["action"], "replace")
            self.assertEqual(i_data["request_id"], r_data["request_id"])

            # Default cancel_video(keep_runtime=False) still writes cancel
            stop = controller.cancel_video(job_id)
            self.assertTrue(stop["cancel_requested"])
            self.assertFalse(stop["keep_runtime"])
            self.assertTrue((job / "cancel").exists())

    def test_tool_registry_exposes_new_parameters(self):
        _, plan_schema = tool_registry.TOOLS["plan_video"]
        props = plan_schema["inputSchema"]["properties"]
        self.assertIn("keep_runtime", props)
        self.assertIn("idle_timeout_seconds", props)
        self.assertEqual(props["segments"]["maxItems"], 16)
        seg_props = props["segments"]["items"]["properties"]
        self.assertIn("continuation", seg_props)
        self.assertIn("references", seg_props)
        self.assertIn("design_references", seg_props)

        _, cancel_schema = tool_registry.TOOLS["cancel_video"]
        self.assertIn("keep_runtime", cancel_schema["inputSchema"]["properties"])
        self.assertIn("idle_timeout_seconds", cancel_schema["inputSchema"]["properties"])

        _, resume_schema = tool_registry.TOOLS["resume_video"]
        self.assertIn("keep_runtime", resume_schema["inputSchema"]["properties"])
        self.assertIn("extend_seconds", resume_schema["inputSchema"]["properties"])

        _, watch_schema = tool_registry.TOOLS["prepare_video_watch"]
        self.assertIn("warm_idle", watch_schema["inputSchema"]["properties"]["phases"]["items"]["enum"])

    def test_render_prompt_interrupt_on_error_and_dead_reused_pid(self):
        ctrl_path = self.root / "control.json"
        out_dir = self.root / "out"
        out_dir.mkdir()
        log_path = self.root / "comfy.log"
        log_path.write_text("", encoding="utf-8")
        pid_uuid = "11111111-1111-1111-1111-111111111111"
        cfg = {"job_id": "h3-" + "a" * 24, "nonce": "n-int"}

        # 1) When POST /interrupt causes ComfyUI /history to report error right after control.json is written,
        #    render_prompt must raise GenerationInterrupted (keeping ComfyUI warm) instead of RuntimeFailure.
        def fake_req(port, method, route, deadline, body=None):
            if route == "/prompt":
                return {"prompt_id": pid_uuid}
            if route.startswith("/history/"):
                ctrl_path.write_text(json.dumps({
                    "request_id": "req-race", "action": "replace", "keep_comfy": True, "target_nonce": "n-int",
                }), encoding="utf-8")
                return {pid_uuid: {"status": {"status_str": "error", "messages": [["execution_interrupted", {}]]}}}
            return {}

        class _AliveProc:
            def poll(self):
                return None

        with patch.object(runtime_remote, "request_json", side_effect=fake_req), \
                patch.object(runtime_remote, "_watch_ws_progress"), \
                patch.object(runtime_remote, "_comfy_interrupt_and_clear"):
            with self.assertRaises(runtime_remote.GenerationInterrupted) as ctx:
                runtime_remote.render_prompt(
                    cfg, {}, {}, "1", 8188, _AliveProc(), out_dir, log_path,
                    time.monotonic() + 10, control_path=ctrl_path, comfy_pid=12345,
                )
        self.assertTrue(ctx.exception.keep_comfy)
        self.assertEqual(ctx.exception.request_id, "req-race")

        # 2) When reusing a warm ComfyUI (process is None) and comfy_pid dies, fail immediately.
        with patch.object(runtime_remote, "request_json", return_value={"prompt_id": pid_uuid}), \
                patch.object(runtime_remote, "_watch_ws_progress"), \
                patch.object(runtime_remote, "_pid_alive", return_value=False):
            with self.assertRaises(runtime_remote.RuntimeFailure):
                runtime_remote.render_prompt(
                    cfg, {}, {}, "1", 8188, None, out_dir, log_path,
                    time.monotonic() + 10, control_path=ctrl_path, comfy_pid=99999,
                )

    def test_worker_mid_sampling_hot_swap_reuses_single_vm_and_archives_round_one(self):
        import ast
        from hashlib import sha256 as hash_bytes
        import test_controller as tc

        with patch.object(controller, "ROOT", self.root):
            job_id = "h3-" + "a" * 24
            rep_id = "h3-" + "d" * 24
            job = controller.directory(job_id)
            job.mkdir(parents=True)
            profile = {"name": "test", "id": "b" * 32, "credential_file": str(self.root / "adc.json"),
                       "transport": "wsl", "distribution": "Ubuntu-24.04"}
            pool = tc.Pool()
            accounts = tc.AccountStore(profile)

            def _make(jid, segs, continuation="independent", keep_runtime=False):
                base = model_cards.make_plan(self.root, {
                    "card": "h3-t2v", "gpus": ["A100"], "takes": 1,
                    "continuation": continuation, "segments": segs,
                }, {})
                return {**base, "job_id": jid, "account": "test", "profile_id": profile["id"],
                        "profile_fingerprint": controller.snapshot_profile(profile),
                        "timeout_seconds": 300, "setup_timeout_seconds": 100, "runtime_options": {},
                        "keep_runtime": keep_runtime, "idle_timeout_seconds": 120,
                        "runner_sha256": model_cards.sha256(controller.HERE / "runtime_remote.py")}

            plan1 = _make(job_id, [{"id": "s1", "prompt": "old 1", "seconds": 5},
                                   {"id": "s2", "prompt": "old 2", "seconds": 5}])
            plan2 = _make(rep_id, [{"id": "n1", "prompt": "new 1", "seconds": 5},
                                   {"id": "n2", "prompt": "new 2", "seconds": 5}], continuation="independent")
            controller.save(job / "plan.json", plan1)
            (job / "started").write_text(model_cards.sha256(job / "plan.json"), encoding="utf-8")
            rep_path = controller.directory(rep_id) / "plan.json"
            controller.save(rep_path, plan2)
            rep_sha = model_cards.sha256(rep_path)

            class HotSwapFixture(tc.ColabFixture):
                def __init__(self):
                    super().__init__()
                    self.interrupts_received = []
                    self.interrupted_ev = threading.Event()
                    self.s1_downloaded = threading.Event()
                    self.nonces = []

                def run_colab(self, account, argv, timeout_seconds, stdin=None, on_output=None):
                    if argv[0] == "exec" and stdin and "control.json" in stdin and not stdin.startswith("CONFIG"):
                        self.calls.append(argv[:])
                        self.interrupts_received.append(stdin)
                        self.interrupted_ev.set()
                        return {"exit_code": 0, "stdout": "", "stderr": ""}
                    if argv[0] == "exec" and stdin and stdin.startswith("CONFIG"):
                        conf = ast.literal_eval(stdin.splitlines()[0].partition("=")[2].strip())
                        if not conf.get("preflight_only") and not conf.get("prepare_only") and "segments" in conf:
                            self.calls.append(argv[:])
                            self.generation_configs.append(conf)
                            self.nonces.append(conf["nonce"])
                            def send(phase, **data):
                                on_output(controller.MARK + json.dumps({
                                    "job_id": conf["job_id"], "nonce": conf["nonce"], "phase": phase, **data,
                                }) + "\n")
                            if len(self.generation_configs) == 1:
                                payload = b"round1-s1-bytes"
                                self.batch_video["video-s1.mp4"] = payload
                                send("sampling", segment_id="s1")
                                send("output_ready", size_bytes=len(payload),
                                     sha256=hash_bytes(payload).hexdigest(), segment_id="s1")
                                self.s1_downloaded.wait(5)
                                send("sampling", segment_id="s2")
                                # Wait for mid-sampling resume_video hot-swap interrupt
                                self.assert_got = self.interrupted_ev.wait(8)
                                send("generation_interrupted", request_id="r-swap", action="replace", keep_comfy=True)
                                send("comfy_kept_warm", port=8188, pid=4242)
                                return {"exit_code": 0, "stdout": "", "stderr": ""}
                            for seg in conf["segments"]:
                                sid = seg["id"]
                                payload = f"round2-{sid}-bytes".encode()
                                self.batch_video[f"video-{sid}.mp4"] = payload
                                send("sampling", segment_id=sid)
                                send("output_ready", size_bytes=len(payload),
                                     sha256=hash_bytes(payload).hexdigest(), segment_id=sid)
                            return {"exit_code": 0, "stdout": "", "stderr": ""}
                    res = super().run_colab(account, argv, timeout_seconds, stdin=stdin, on_output=on_output)
                    if argv[0] == "download" and argv[-2].endswith("video-s1.mp4"):
                        self.s1_downloaded.set()
                    return res

            provider = HotSwapFixture()
            original_update = controller.update
            swapped = {"done": False}

            def trigger_swap(j, phase, **data):
                original_update(j, phase, **data)
                if phase == "sampling" and not swapped["done"]:
                    rm = data.get("remote_marker") or {}
                    if rm.get("segment_id") == "s2":
                        swapped["done"] = True
                        threading.Thread(
                            target=lambda: controller.resume_video(job_id, rep_id, rep_sha, authorize_cloud=True),
                            daemon=True,
                        ).start()

            with patch.object(controller, "identity", return_value=(accounts, provider, pool)), \
                    patch.object(controller, "backend", return_value=(accounts, provider, pool)), \
                    patch.object(controller, "notify"), \
                    patch.object(controller, "update", side_effect=trigger_swap):
                controller.run_worker(job, plan1)
                controller.finish(job, plan1, "completed")

            ops = [c[0] for c in provider.calls]
            self.assertEqual(ops.count("new"), 1)
            self.assertEqual(ops.count("stop"), 1)
            self.assertEqual(len({c[2] for c in provider.calls if len(c) > 2}), 1)
            self.assertTrue(swapped["done"])
            self.assertEqual(len(provider.generation_configs), 2)
            self.assertNotEqual(provider.nonces[0], provider.nonces[1])
            self.assertTrue(provider.interrupts_received)
            # Round 1 partial output must be safely archived into round-1/
            self.assertEqual((job / "round-1" / "video-s1.mp4").read_bytes(), b"round1-s1-bytes")
            history = controller.read_json(job / "round-outputs-history.json")
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["round"], 1)
            # Final artifact contains round 2 outputs
            art = controller.read_json(job / "artifact.json")
            self.assertEqual([s["id"] for s in art["segment_outputs"]], ["n1", "n2"])

    def test_worker_keep_runtime_single_video_round_events_isolation_and_warm_idle(self):
        import ast
        from hashlib import sha256 as hash_bytes
        import test_controller as tc

        with patch.object(controller, "ROOT", self.root):
            job_id = "h3-" + "e" * 24
            rep_id = "h3-" + "f" * 24
            job = controller.directory(job_id)
            job.mkdir(parents=True)
            profile = {"name": "test", "id": "b" * 32, "credential_file": str(self.root / "adc.json"),
                       "transport": "wsl", "distribution": "Ubuntu-24.04"}
            pool = tc.Pool()
            accounts = tc.AccountStore(profile)

            def _single(jid, prompt, keep_runtime):
                base = model_cards.make_plan(self.root, {
                    "card": "h3-t2v", "gpus": ["A100"], "takes": 1, "prompt": prompt, "seconds": 5,
                }, {})
                return {**base, "job_id": jid, "account": "test", "profile_id": profile["id"],
                        "profile_fingerprint": controller.snapshot_profile(profile),
                        "timeout_seconds": 300, "setup_timeout_seconds": 100, "runtime_options": {},
                        "keep_runtime": keep_runtime, "idle_timeout_seconds": 120,
                        "runner_sha256": model_cards.sha256(controller.HERE / "runtime_remote.py")}

            plan1 = _single(job_id, "single r1", keep_runtime=True)
            plan2 = _single(rep_id, "single r2", keep_runtime=False)
            controller.save(job / "plan.json", plan1)
            (job / "started").write_text(model_cards.sha256(job / "plan.json"), encoding="utf-8")
            rep_path = controller.directory(rep_id) / "plan.json"
            controller.save(rep_path, plan2)
            rep_sha = model_cards.sha256(rep_path)

            class SingleWarmFixture(tc.ColabFixture):
                def __init__(self):
                    super().__init__()
                    self.rounds = 0

                def run_colab(self, account, argv, timeout_seconds, stdin=None, on_output=None):
                    if argv[0] == "exec" and stdin and stdin.startswith("CONFIG"):
                        conf = ast.literal_eval(stdin.splitlines()[0].partition("=")[2].strip())
                        if not conf.get("preflight_only") and not conf.get("prepare_only") and "segments" not in conf:
                            self.calls.append(argv[:])
                            self.generation_configs.append(conf)
                            self.rounds += 1
                            payload = f"single-round-{self.rounds}".encode()
                            self.video = payload
                            on_output(controller.MARK + json.dumps({
                                "job_id": conf["job_id"], "nonce": conf["nonce"], "phase": "output_ready",
                                "size_bytes": len(payload), "sha256": hash_bytes(payload).hexdigest(),
                            }) + "\n")
                            time.sleep(0.05)  # simulate trailing thread exit after single-video early return
                            return {"exit_code": 0, "stdout": "", "stderr": ""}
                    return super().run_colab(account, argv, timeout_seconds, stdin=stdin, on_output=on_output)

            provider = SingleWarmFixture()
            original_update = controller.update
            resumed = {"done": False}

            def on_warm_idle(j, phase, **data):
                original_update(j, phase, **data)
                if phase == "warm_idle" and not resumed["done"]:
                    resumed["done"] = True
                    controller.resume_video(job_id, rep_id, rep_sha, authorize_cloud=True, keep_runtime=False)

            with patch.object(controller, "identity", return_value=(accounts, provider, pool)), \
                    patch.object(controller, "backend", return_value=(accounts, provider, pool)), \
                    patch.object(controller, "notify"), \
                    patch.object(controller, "update", side_effect=on_warm_idle):
                controller.run_worker(job, plan1)
                controller.finish(job, plan1, "completed")

            ops = [c[0] for c in provider.calls]
            self.assertEqual(ops.count("new"), 1)
            self.assertEqual(ops.count("stop"), 1)
            self.assertTrue(resumed["done"])
            self.assertEqual(provider.rounds, 2)
            self.assertTrue(provider.generation_configs[0]["keep_runtime_alive"])
            self.assertFalse(provider.generation_configs[1]["keep_runtime_alive"])
            self.assertEqual((job / "round-1" / "video.mp4").read_bytes(), b"single-round-1")
            self.assertEqual((job / "video.mp4").read_bytes(), b"single-round-2")


if __name__ == "__main__":
    unittest.main()
