"""Accuracy, stability, anti-jitter and end-to-end integration tests for colab_eta."""

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import colab_eta
import controller


class ColabEtaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patch_root = patch.object(controller, "ROOT", self.root)
        self.patch_root.start()

    def tearDown(self):
        self.patch_root.stop()
        self.temp.cleanup()

    def _base_plan(self, *, segs=1, width=1344, height=768, gpu="A100", variant="pruned-bf16", timeout=16200):
        segments = []
        if segs > 1:
            segments.append({"id": "seg1", "frames": 362, "edit_frames": 360, "seconds": 362 / 24})
            for i in range(2, segs + 1):
                segments.append({"id": f"seg{i}", "frames": 396, "edit_frames": 382, "overlap_frames": 22, "seconds": 396 / 24})
        plan = {
            "job_id": "h3-" + "a" * 24,
            "card": "h3-r2v",
            "width": width,
            "height": height,
            "frames": sum(s["frames"] for s in segments) if segments else 362,
            "timeout_seconds": timeout,
            "candidates": [{"gpu": gpu, "variant": variant, "graph": {"1": {"class_type": "BasicScheduler", "inputs": {"steps": 20}}}}],
        }
        if segments:
            plan["segments"] = segments
        return plan

    # ------------------------------------------------------------------
    # 1. Zero 1-second flicker inside freeze window
    # ------------------------------------------------------------------
    def test_polling_every_second_never_flickers_finish_clock(self):
        job_dir = self.root / "job_freeze"
        job_dir.mkdir()
        plan = self._base_plan(segs=1)
        t0 = 1_700_000_000.0
        step_times = [[1, 250.0], [2, 383.0], [3, 516.0], [4, 650.0]]
        state = {
            "phase": "sampling",
            "gpu": "A100",
            "variant": "pruned-bf16",
            "updated_at": t0,
            "sampling_progress": {
                "step": 4,
                "max_steps": 20,
                "elapsed_seconds": 650.0,
                "step_elapsed_seconds": 650.0,
                "step_times": step_times,
                "observed_at": t0,
            },
        }
        eta_ats = []
        texts = []
        for dt in range(15):
            eta = colab_eta.compute_eta(job_dir, plan, state, now=t0 + dt, save_fn=controller.save)
            eta_ats.append(eta["segment_eta_at"])
            texts.append(eta["segment_remaining_text"])

        # Predicted wall-clock finish timestamp must NOT move a single tenth of a second across 15 polls!
        self.assertEqual(len(set(eta_ats)), 1, f"ETA clock flickered during 15s polling: {eta_ats}")
        # Display text must change at most once (if crossing a 60s bucket boundary), never every second.
        self.assertLessEqual(len(set(texts)), 2)

    # ------------------------------------------------------------------
    # 2. Real 47-minute Colab run replay: high accuracy + bounded jumps
    # ------------------------------------------------------------------
    def test_real_47min_run_replay_converges_accurately_and_smoothly(self):
        # Empirical curve from real run h3-70da87df22f74e5da453a797:
        # s1 = 272s, true steady rate = 133.4s/step, decode = 58s -> true finish = 272 + 19*133.4 + 58 = 2864.6s
        job_dir = self.root / "job_replay"
        job_dir.mkdir()
        # Use a deliberately imperfect initial prior (e.g. hardware baseline with different rate) by testing A100 full-bf16
        # running slower than baseline (133.4 vs 100.0) to verify convergence + smooth slew limiting!
        plan = self._base_plan(segs=1, gpu="A100", variant="full-bf16")
        start_epoch = 1_700_000_000.0
        true_finish_elapsed = 272.0 + 19 * 133.4 + 58.0
        true_finish_epoch = start_epoch + true_finish_elapsed

        step_times = []
        published_finishes = []
        errors_after_s4 = []
        for step in range(1, 20):
            elapsed = 272.0 + (step - 1) * 133.4
            step_times.append([step, round(elapsed, 2)])
            now = start_epoch + elapsed
            state = {
                "phase": "sampling",
                "gpu": "A100",
                "variant": "full-bf16",
                "updated_at": now,
                "sampling_progress": {
                    "step": step,
                    "max_steps": 20,
                    "elapsed_seconds": elapsed,
                    "step_elapsed_seconds": elapsed,
                    "step_times": list(step_times),
                    "observed_at": now,
                },
            }
            eta = colab_eta.compute_eta(job_dir, plan, state, now=now, save_fn=controller.save)
            published_finishes.append(eta["segment_eta_at"])
            if step >= 5:
                rel_err = abs(eta["segment_eta_at"] - true_finish_epoch) / true_finish_elapsed
                errors_after_s4.append(rel_err)

        # Single-step jumps stay tightly bounded (no wild multi-minute swings!)
        jumps = [abs(b - a) for a, b in zip(published_finishes, published_finishes[1:])]
        self.assertLess(max(jumps), 260.0, f"Excessive single-step ETA jump: {jumps}")
        # Converged accuracy after step 5 is well within 5% of true 47.7-minute finish!
        self.assertLess(sum(errors_after_s4) / len(errors_after_s4), 0.05, f"Errors: {errors_after_s4}")
        # By step 12, error is under 2.5%!
        self.assertLess(abs(published_finishes[11] - true_finish_epoch) / true_finish_elapsed, 0.025)

    # ------------------------------------------------------------------
    # 3. Single slow outlier step is clamped (Huber + slew-rate limiter)
    # ------------------------------------------------------------------
    def test_single_outlier_step_does_not_spike_eta(self):
        job_dir = self.root / "job_outlier"
        job_dir.mkdir()
        plan = self._base_plan(segs=1, gpu="A100", variant="full-bf16")
        start = 1_700_000_000.0
        # 5 steady 100s steps
        pts = [[1, 200.0], [2, 300.0], [3, 400.0], [4, 500.0], [5, 600.0]]
        for i in range(len(pts)):
            s, el = pts[i]
            state = {
                "phase": "sampling", "gpu": "A100", "variant": "full-bf16", "updated_at": start + el,
                "sampling_progress": {
                    "step": s, "max_steps": 20, "elapsed_seconds": el,
                    "step_elapsed_seconds": el, "step_times": pts[:i + 1], "observed_at": start + el,
                },
            }
            eta_before = colab_eta.compute_eta(job_dir, plan, state, now=start + el, save_fn=controller.save)

        # Inject a wild 280s GC stall on step 6 (2.8x normal)
        pts_outlier = [*pts, [6, 880.0]]
        state_out = {
            "phase": "sampling", "gpu": "A100", "variant": "full-bf16", "updated_at": start + 880.0,
            "sampling_progress": {
                "step": 6, "max_steps": 20, "elapsed_seconds": 880.0,
                "step_elapsed_seconds": 880.0, "step_times": pts_outlier, "observed_at": start + 880.0,
            },
        }
        eta_after = colab_eta.compute_eta(job_dir, plan, state_out, now=start + 880.0, save_fn=controller.save)
        # Naive estimator would jump +180s * 14 = +2520s (+42 min); our estimator clamps smoothly!
        self.assertLess(abs(eta_after["segment_eta_at"] - eta_before["segment_eta_at"]), 260.0)
        self.assertLess(eta_after["seconds_per_step"], 120.0)

    # ------------------------------------------------------------------
    # 4. Multi-segment speed inheritance, AV-overlap scaling & timeout risk
    # ------------------------------------------------------------------
    def test_multi_segment_inherits_speed_scales_av_overlap_and_flags_timeout_risk(self):
        job_dir = self.root / "job_multi"
        job_dir.mkdir()
        plan = self._base_plan(segs=4, gpu="A100", variant="pruned-bf16", timeout=7200)
        start = 1_700_000_000.0
        # Seg 1 running at 125s/step across 6 steps
        pts1 = [[i, 200.0 + (i - 1) * 125.0] for i in range(1, 7)]
        st1 = {
            "phase": "sampling", "gpu": "A100", "variant": "pruned-bf16", "updated_at": start + pts1[-1][1],
            "sampling_progress": {
                "segment_id": "seg1", "step": 6, "max_steps": 20,
                "elapsed_seconds": pts1[-1][1], "step_elapsed_seconds": pts1[-1][1],
                "step_times": pts1, "observed_at": start + pts1[-1][1],
            },
        }
        eta1 = colab_eta.compute_eta(
            job_dir, plan, st1, now=start + pts1[-1][1],
            effective_deadline=start + 7200, save_fn=controller.save,
        )
        self.assertEqual((eta1["segment_index"], eta1["segment_total"]), (1, 4))
        self.assertEqual(eta1["confidence"], "high")
        # 4 segments at ~45 min each clearly exceed 7200s (2h) deadline -> timeout risk flagged!
        self.assertTrue(eta1["will_exceed_timeout"])
        self.assertGreaterEqual(eta1["suggested_extend_seconds"], 3600)

        # Transition to seg2 (396 frames vs seg1's 362 frames) at step=0
        t_seg2 = start + 2900.0
        st2 = {
            "phase": "sampling", "gpu": "A100", "variant": "pruned-bf16", "updated_at": t_seg2,
            "segment_outputs": [{"id": "seg1"}],
            "sampling_progress": {
                "segment_id": "seg2", "step": 0, "max_steps": 20,
                "elapsed_seconds": 5.0, "observed_at": t_seg2,
            },
        }
        eta2 = colab_eta.compute_eta(
            job_dir, plan, st2, now=t_seg2,
            effective_deadline=start + 21600, save_fn=controller.save,
        )
        self.assertEqual((eta2["segment_index"], eta2["segment_total"]), (2, 4))
        self.assertEqual(eta2["source"], "same_job_segment")
        self.assertEqual(eta2["confidence"], "high")
        # Seg2 (396f) scaled by (396/362)^1.15 (~1.109x) relative to seg1's ~128s/step
        self.assertGreater(eta2["seconds_per_step"], eta1["seconds_per_step"])
        # With extended 6h deadline (21600s), no longer exceeds timeout!
        self.assertFalse(eta2["will_exceed_timeout"])
        self.assertNotIn("suggested_extend_seconds", eta2)

    # ------------------------------------------------------------------
    # 5. Controller status(job_id) auto-attaches ETA for active jobs only
    # ------------------------------------------------------------------
    def test_controller_status_attaches_eta_on_active_and_omits_on_completed(self):
        job_id = "h3-" + "c" * 24
        job_dir = controller.directory(job_id)
        plan = self._base_plan(segs=2, timeout=16200) | {"job_id": job_id}
        controller.save(job_dir / "plan.json", plan)
        (job_dir / "started").write_text("dummy", encoding="utf-8")
        now = time.time()
        controller.save(job_dir / "status.json", {
            "job_id": job_id,
            "phase": "sampling",
            "gpu": "A100",
            "variant": "pruned-bf16",
            "segments": plan["segments"],
            "updated_at": now,
            "sampling_progress": {
                "segment_id": "seg1",
                "step": 3,
                "max_steps": 20,
                "elapsed_seconds": 520.0,
                "step_elapsed_seconds": 518.0,
                "step_times": [[1, 250.0], [2, 384.0], [3, 518.0]],
                "observed_at": now,
            },
        })
        st_active = controller.status(job_id)
        self.assertIn("eta", st_active)
        self.assertEqual(st_active["eta"]["segment_id"], "seg1")
        self.assertGreater(st_active["eta"]["segment_remaining_seconds"], 1500)
        self.assertGreater(st_active["eta"]["job_remaining_seconds"], st_active["eta"]["segment_remaining_seconds"])
        self.assertTrue((job_dir / "eta-state.json").is_file())

        # Immediate second read stays locked on the same finish timestamp
        st_again = controller.status(job_id)
        self.assertEqual(st_again["eta"]["segment_eta_at"], st_active["eta"]["segment_eta_at"])

        # Completed jobs omit eta
        controller.update(job_dir, "completed", runtime_released=True)
        st_done = controller.status(job_id)
        self.assertNotIn("eta", st_done)

    # ------------------------------------------------------------------
    # 6. Pre-sampling stages (allocating, asset_progress bytes, finishing)
    # ------------------------------------------------------------------
    def test_pre_sampling_and_finishing_stages_produce_clean_bounded_eta(self):
        job_dir = self.root / "job_stages"
        job_dir.mkdir()
        plan = self._base_plan(segs=1, gpu="H100", variant="full-bf16", timeout=7200)
        t0 = 1_700_000_000.0

        # Allocating stage
        e_alloc = colab_eta.compute_eta(
            job_dir, plan, {"phase": "allocating", "updated_at": t0}, now=t0 + 20, save_fn=controller.save,
        )
        self.assertEqual(e_alloc["stage"], "allocating")
        self.assertEqual(e_alloc["confidence"], "low")
        self.assertGreater(e_alloc["segment_remaining_seconds"], 600)

        # Asset download byte-rate stage (10 GB / 40 GB downloaded in 50s -> ~200 MB/s -> ~150s left)
        e_dl = colab_eta.compute_eta(
            job_dir, plan,
            {
                "phase": "asset_progress", "gpu": "H100", "variant": "full-bf16", "updated_at": t0 + 50,
                "remote_marker": {"downloaded_bytes": 10_000_000_000, "total_bytes": 40_000_000_000},
            },
            now=t0 + 100, save_fn=controller.save,
        )
        self.assertEqual(e_dl["stage"], "setup")
        self.assertGreater(e_dl["segment_remaining_seconds"], 600)

        # Finishing / downloading output stage
        e_fin = colab_eta.compute_eta(
            job_dir, plan,
            {"phase": "downloading", "gpu": "H100", "variant": "full-bf16", "updated_at": t0 + 1500},
            now=t0 + 1502, save_fn=controller.save,
        )
        self.assertEqual(e_fin["stage"], "finishing")
        self.assertEqual(e_fin["confidence"], "high")
        self.assertLessEqual(e_fin["segment_remaining_seconds"], 30)



if __name__ == "__main__":
    unittest.main()
