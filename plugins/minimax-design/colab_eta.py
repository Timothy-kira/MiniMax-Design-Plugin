"""Smoothed, physics-informed real-time ETA estimator for Colab MiniMax H3 video jobs.

Key design goals:
1. Accurate across every stage (allocation -> setup -> init -> DiT sampling -> VAE decode -> download -> next segments)
   using a 4-stage physical model + hierarchical Empirical Bayes prior (same-job segments > local history > calibrated GPU baseline).
2. Exact sub-second step timing when available (eliminating 30s heartbeat aliasing jitter), with robust Huber-clamped
   step-rate estimation and clean fallback for legacy 30s-heartbeat logs.
3. Rock-steady output (no 1-second flicker, no wild swings):
   - Persistent wall-clock target (`eta-state.json`) with a 20s recompute freeze window between polls.
   - Deadband filter (ignores shifts < max(15s, 3% of remaining)).
   - Damped slew-rate clamp (limits single-update drift to <= max(20s, 12% of remaining) within a stage).
   - Human-friendly display quantization (60s / 30s / 15s / 5s buckets by horizon).
4. Automatic timeout-budget risk detection with recommended `update_video_timeout` extension.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import time

# Reference H3 workload: 768p 16:9 (1344x768 = 1,032,192 px), 15s (362 frames), ref2va.
REF_PIXELS = 1344 * 768
REF_FRAMES = 362
REF_DECODE_SECONDS = 58.0
DEFAULT_DOWNLOAD_SECONDS = 18.0
DEFAULT_COLD_INIT_SECONDS = 155.0
DEFAULT_WARM_INIT_SECONDS = 55.0
DEFAULT_ALLOC_SECONDS = 120.0
DEFAULT_SETUP_COLD_SECONDS = 320.0
DEFAULT_SETUP_WARM_SECONDS = 30.0

# Empirically calibrated baseline seconds-per-step at REF_PIXELS x REF_FRAMES (ref2va).
# Derived from real Colab H3 runs (e.g. A100-40G pruned-bf16 = 133s/step, A100-80G full-bf16 = 100s/step).
GPU_BASE_SEC_PER_STEP = {
    ("H100", "full-bf16"): 44.0,
    ("H100", "pruned-bf16"): 34.0,
    ("H100", "full-int8"): 26.0,
    ("H100", "pruned-int8"): 22.0,
    ("G4", "full-bf16"): 56.0,
    ("G4", "pruned-bf16"): 44.0,
    ("G4", "full-int8"): 34.0,
    ("G4", "pruned-int8"): 28.0,
    ("A100", "full-bf16"): 100.0,
    ("A100", "pruned-bf16"): 133.0,
    ("A100", "full-int8"): 82.0,
    ("A100", "pruned-int8"): 68.0,
    ("L4", "full-bf16"): 210.0,
    ("L4", "pruned-bf16"): 175.0,
    ("L4", "full-int8"): 130.0,
    ("L4", "pruned-int8"): 112.0,
}

# Stability filter tuning constants.
MIN_RECOMPUTE_INTERVAL = 20.0
DEADBAND_MIN_SECONDS = 15.0
DEADBAND_RATIO = 0.03
MAX_SLEW_MIN_SECONDS = 20.0
MAX_SLEW_RATIO = 0.12

ACTIVE_PHASES = frozenset({
    "queued", "allocating", "preflight", "environment_setup_started", "environment_ready",
    "asset_progress", "assets_ready", "generating", "sampling", "output_ready",
    "downloading", "resume_accepted", "review_resuming",
})


def _median(values):
    if not values:
        return None
    s = sorted(values)
    m = len(s) // 2
    return float(s[m]) if len(s) % 2 else (float(s[m - 1]) + float(s[m])) / 2.0


def _parse_resolution(res_text):
    if not isinstance(res_text, str) or "x" not in res_text:
        return None
    left, _, right = res_text.partition("x")
    if left.isdigit() and right.isdigit():
        return int(left) * int(right)
    return None


def _workload_scale(pixels, frames, *, card_id="", ref_image_size="match"):
    px_ratio = max(0.15, float(pixels) / REF_PIXELS)
    fr_ratio = max(0.15, float(frames) / REF_FRAMES)
    # Spatial attention scales slightly super-linearly; temporal attention scales ~frames^1.15.
    scale = (px_ratio ** 1.05) * (fr_ratio ** 1.15)
    if card_id in ("h3-t2v", "h3-i2v"):
        scale *= 0.85
    if ref_image_size == "max":
        scale *= 1.18
    return scale


def _hardware_baseline_step_sec(gpu, variant, pixels, frames, *, card_id="", ref_image_size="match"):
    gpu_key = str(gpu or "A100")
    var_key = str(variant or "pruned-bf16")
    base = GPU_BASE_SEC_PER_STEP.get((gpu_key, var_key))
    if base is None:
        if "int8" in var_key or "fp8" in var_key:
            base = GPU_BASE_SEC_PER_STEP.get((gpu_key, "pruned-int8"), 80.0)
        elif "full" in var_key:
            base = GPU_BASE_SEC_PER_STEP.get((gpu_key, "full-bf16"), 105.0)
        else:
            base = GPU_BASE_SEC_PER_STEP.get((gpu_key, "pruned-bf16"), 120.0)
    return max(2.0, base * _workload_scale(pixels, frames, card_id=card_id, ref_image_size=ref_image_size))


def _decode_estimate(pixels, frames, observed_decode=None):
    if isinstance(observed_decode, (int, float)) and 5.0 <= observed_decode <= 600.0:
        return float(observed_decode)
    px_ratio = max(0.15, float(pixels) / REF_PIXELS)
    fr_ratio = max(0.15, float(frames) / REF_FRAMES)
    return max(12.0, min(180.0, REF_DECODE_SECONDS * px_ratio * fr_ratio))


def quantize_remaining(seconds):
    """Snap displayed remaining seconds to calm human-friendly buckets so ETA never flickers second-by-second."""
    val = max(0.0, float(seconds))
    if val < 10.0:
        return 0
    if val < 60.0:
        return int(round(val / 5.0) * 5)
    if val < 300.0:
        return int(round(val / 15.0) * 15)
    if val < 1800.0:
        return int(round(val / 30.0) * 30)
    return int(round(val / 60.0) * 60)


def format_duration_zh(seconds):
    """Format quantized remaining seconds into concise, steady Chinese text."""
    q = quantize_remaining(seconds)
    if q <= 0:
        return "即将完成"
    if q < 60:
        return f"约 {q} 秒"
    mins, secs = divmod(q, 60)
    if mins < 60:
        return f"约 {mins} 分钟" if secs == 0 else f"约 {mins} 分 {secs} 秒"
    hours, rem_mins = divmod(mins, 60)
    return f"约 {hours} 小时" if rem_mins == 0 else f"约 {hours} 小时 {rem_mins} 分钟"


def _extract_step_observations(state, job_dir, current_seg_id, mark="H3COLAB "):
    """Gather monotonic (step, elapsed_s) points for the current segment, preferring exact WebSocket timestamps."""
    points = {}
    exact = False
    sp = state.get("sampling_progress") or {}
    if sp.get("segment_id") == current_seg_id or current_seg_id is None:
        raw_times = sp.get("step_times")
        if isinstance(raw_times, list):
            for pair in raw_times:
                if (isinstance(pair, (list, tuple)) and len(pair) == 2
                        and isinstance(pair[0], int) and isinstance(pair[1], (int, float))):
                    points[pair[0]] = float(pair[1])
            if points:
                exact = True
        elif (isinstance(sp.get("step"), int) and isinstance(sp.get("step_elapsed_seconds"), (int, float))):
            points[sp["step"]] = float(sp["step_elapsed_seconds"])
            exact = True

    # Supplement from run.log tail if we need earlier steps (e.g. legacy 30s heartbeats or after monitor restart).
    if len(points) < 2 and job_dir is not None:
        log_path = Path(job_dir) / "run.log"
        if log_path.is_file():
            try:
                size = log_path.stat().st_size
                with log_path.open("rb") as fh:
                    if size > 262144:
                        fh.seek(size - 262144)
                    text = fh.read().decode("utf-8", errors="replace")
                log_pts = {}
                log_exact = False
                for line in text.splitlines():
                    idx = line.find(mark)
                    if idx < 0:
                        continue
                    try:
                        m = json.loads(line[idx + len(mark):])
                    except ValueError:
                        continue
                    if m.get("phase") != "sampling_heartbeat":
                        continue
                    seg = m.get("segment_id")
                    if current_seg_id is not None and seg != current_seg_id:
                        continue
                    if isinstance(m.get("step_times"), list):
                        for pair in m["step_times"]:
                            if (isinstance(pair, (list, tuple)) and len(pair) == 2
                                    and isinstance(pair[0], int) and isinstance(pair[1], (int, float))):
                                log_pts[pair[0]] = float(pair[1])
                                log_exact = True
                    elif isinstance(m.get("step"), int):
                        if isinstance(m.get("step_elapsed_seconds"), (int, float)):
                            log_pts.setdefault(m["step"], float(m["step_elapsed_seconds"]))
                            log_exact = True
                        elif isinstance(m.get("elapsed_seconds"), (int, float)):
                            log_pts.setdefault(m["step"], float(m["elapsed_seconds"]))
                for k, v in log_pts.items():
                    points.setdefault(k, v)
                if log_exact:
                    exact = True
            except OSError:
                pass

    ordered = sorted((s, t) for s, t in points.items() if s >= 1 and t >= 0.0)
    return ordered, exact


def _robust_step_rate(ordered_points, exact):
    """Compute a Huber-clamped, recency-weighted steady-state seconds/step from (step >= 1, elapsed_s) pairs."""
    if len(ordered_points) < 2:
        return None, 0
    # Total span automatically cancels quantization aliasing for non-exact 30s heartbeats.
    s0, t0 = ordered_points[0]
    s_last, t_last = ordered_points[-1]
    span_steps = s_last - s0
    if span_steps <= 0 or t_last <= t0:
        return None, 0
    span_rate = (t_last - t0) / span_steps
    if not exact or len(ordered_points) < 3:
        return span_rate, span_steps

    # With exact sub-second step timestamps, compute per-step deltas with Huber outlier clamping + gentle EWMA.
    raw_deltas = []
    for (sa, ta), (sb, tb) in zip(ordered_points, ordered_points[1:]):
        ds = sb - sa
        dt = tb - ta
        if ds > 0 and dt > 0:
            raw_deltas.append((ds, dt / ds))
    if not raw_deltas:
        return span_rate, span_steps
    med = _median([r for _, r in raw_deltas]) or span_rate
    lo, hi = 0.55 * med, 1.75 * med
    clamped = [(ds, max(lo, min(hi, r))) for ds, r in raw_deltas]

    # Exponential recency decay (0.85 per step back) blended with Huber-clamped overall mean for stability.
    weighted_sum = 0.0
    weight_total = 0.0
    for idx, (ds, r) in enumerate(reversed(clamped)):
        w = (0.85 ** idx) * ds
        weighted_sum += w * r
        weight_total += w
    ewma_rate = weighted_sum / weight_total if weight_total > 0 else span_rate
    total_ds = sum(ds for ds, _ in clamped)
    clamped_mean = sum(ds * r for ds, r in clamped) / total_ds if total_ds > 0 else span_rate
    # Blend 60% recency-weighted EWMA + 40% Huber-clamped uniform mean so drift is tracked without outlier spikes.
    return (0.60 * ewma_rate + 0.40 * clamped_mean), span_steps


def _select_prior(plan, state, history, completed_timings, cur_frames):
    """Hierarchical Empirical Bayes prior for seconds-per-step + virtual sample weight k0."""
    width = int(plan.get("width") or 1344)
    height = int(plan.get("height") or 768)
    pixels = width * height
    card_id = plan.get("card", "")
    ref_img_size = (plan.get("sampling") or {}).get("ref_image_size", "match")
    gpu = state.get("gpu") or ((plan.get("candidates") or [{}])[0].get("gpu")) or "A100"
    variant = state.get("variant") or ((plan.get("candidates") or [{}])[0].get("variant")) or "pruned-bf16"
    res_key = f"{width}x{height}"

    # Tier 1: Completed segment(s) in THIS SAME JOB on THIS SAME VM!
    valid_same = [t for t in (completed_timings or []) if isinstance(t.get("sec_per_step"), (int, float)) and t["sec_per_step"] > 0]
    if valid_same:
        scaled = []
        for t in valid_same:
            prev_f = max(5, int(t.get("frames") or cur_frames))
            ratio = (max(5, cur_frames) / prev_f) ** 1.15
            scaled.append(float(t["sec_per_step"]) * ratio)
        return _median(scaled), 3.0, "same_job_segment"

    # Tier 2: Exact local history match (card + gpu + variant + resolution).
    profiles = (history or {}).get("profiles") or []
    exact_rates = [
        float(p["median_seconds_per_step"])
        for p in profiles
        if p.get("card") == card_id and p.get("gpu") == gpu and p.get("variant") == variant
        and p.get("resolution") == res_key and isinstance(p.get("median_seconds_per_step"), (int, float))
        and p["median_seconds_per_step"] > 0
    ]
    if exact_rates:
        fr_scale = (max(5, cur_frames) / REF_FRAMES) ** 1.15
        return _median(exact_rates) * fr_scale, 2.5, "history_exact"

    # Tier 3: Same GPU + same precision tier in local history, scaled by pixel & frame ratio.
    want_int8 = "int8" in str(variant) or "fp8" in str(variant)
    gpu_scaled = []
    for p in profiles:
        if p.get("gpu") != gpu or not isinstance(p.get("median_seconds_per_step"), (int, float)):
            continue
        p_int8 = "int8" in str(p.get("variant", "")) or "fp8" in str(p.get("variant", ""))
        if p_int8 != want_int8:
            continue
        p_px = _parse_resolution(p.get("resolution"))
        if not p_px or p["median_seconds_per_step"] <= 0:
            continue
        px_ratio = (pixels / p_px) ** 1.05
        fr_ratio = (max(5, cur_frames) / REF_FRAMES) ** 1.15
        gpu_scaled.append(float(p["median_seconds_per_step"]) * px_ratio * fr_ratio)
    if gpu_scaled:
        return _median(gpu_scaled), 1.5, "history_scaled"

    # Tier 4: Calibrated hardware baseline.
    return (
        _hardware_baseline_step_sec(gpu, variant, pixels, cur_frames, card_id=card_id, ref_image_size=ref_img_size),
        1.5,
        "hardware_baseline",
    )


def _segment_specs(plan):
    """Normalize single-shot and multi-segment plans into a uniform list of segment specs."""
    segs = plan.get("segments")
    default_steps = 20
    cands = plan.get("candidates") or []
    if cands:
        sample_graph = None
        if "segments" in cands[0] and cands[0]["segments"]:
            sample_graph = cands[0]["segments"][0].get("graph")
        elif "graph" in cands[0]:
            sample_graph = cands[0].get("graph")
        if isinstance(sample_graph, dict):
            for node in sample_graph.values():
                if isinstance(node, dict) and node.get("class_type") == "BasicScheduler":
                    st = (node.get("inputs") or {}).get("steps")
                    if isinstance(st, int) and st > 0:
                        default_steps = st
                        break
    if isinstance(segs, list) and segs:
        return [
            {
                "id": item.get("id") or f"seg{i + 1}",
                "frames": int(item.get("frames") or REF_FRAMES),
                "max_steps": default_steps,
            }
            for i, item in enumerate(segs)
        ]
    return [{
        "id": None,
        "frames": int(plan.get("frames") or REF_FRAMES),
        "max_steps": default_steps,
    }]


def _smooth_finish_epoch(prev_epoch, raw_epoch, now, *, anchor_changed, n_obs, freeze_active):
    """Apply freeze-window, deadband, and damped slew-rate clamping to a predicted finish epoch."""
    if prev_epoch is None or anchor_changed:
        return raw_epoch, True
    if freeze_active and now < prev_epoch - 15.0:
        return prev_epoch, False

    current_rem = max(0.0, prev_epoch - now)
    delta = raw_epoch - prev_epoch
    deadband = max(DEADBAND_MIN_SECONDS, DEADBAND_RATIO * current_rem)
    if abs(delta) < deadband and now < prev_epoch - 15.0:
        return prev_epoch, False

    alpha = 0.35 if n_obs < 3 else 0.50
    proposed = alpha * delta
    max_shift = max(MAX_SLEW_MIN_SECONDS, MAX_SLEW_RATIO * max(current_rem, 60.0))
    applied = max(-max_shift, min(max_shift, proposed))
    # Never let published finish fall behind `now + 5` while work is still actively running.
    updated = max(now + 5.0, prev_epoch + applied)
    return updated, True


def compute_eta(job_dir, plan, state, *, history=None, now=None, effective_deadline=None,
                read_json_fn=None, save_fn=None, mark="H3COLAB "):
    """Compute a smoothed, stable, real-time segment & batch ETA dictionary for an active Colab job."""
    phase = state.get("phase", "")
    if phase not in ACTIVE_PHASES or plan.get("preflight_only"):
        return None
    now = float(time.time() if now is None else now)
    job_path = Path(job_dir)
    eta_path = job_path / "eta-state.json"

    if read_json_fn is None:
        read_json_fn = lambda p: json.loads(Path(p).read_text(encoding="utf-8"))

    prev = {}
    if eta_path.is_file():
        try:
            loaded = read_json_fn(eta_path)
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, ValueError):
            prev = {}

    specs = _segment_specs(plan)
    total_segs = len(specs)
    completed_ids = {item.get("id") for item in (state.get("segment_outputs") or []) if isinstance(item, dict) and item.get("id")}
    sp = state.get("sampling_progress") or {}
    rm = state.get("remote_marker") or {}

    # Identify active segment index & ID.
    active_seg_id = sp.get("segment_id") or rm.get("segment_id")
    seg_idx = 0
    if total_segs > 1:
        if active_seg_id:
            for i, spec in enumerate(specs):
                if spec["id"] == active_seg_id:
                    seg_idx = i
                    break
        else:
            for i, spec in enumerate(specs):
                if spec["id"] not in completed_ids:
                    seg_idx = i
                    break
            else:
                seg_idx = total_segs - 1
        active_seg_id = specs[seg_idx]["id"]
    else:
        active_seg_id = None

    cur_spec = specs[seg_idx]
    cur_frames = cur_spec["frames"]
    max_steps = int(sp.get("max_steps") or cur_spec["max_steps"] or 20)
    cur_step = int(sp.get("step") or 0) if phase in ("sampling", "output_ready", "downloading") else 0
    if phase in ("output_ready", "downloading"):
        cur_step = max_steps

    width = int(plan.get("width") or 1344)
    height = int(plan.get("height") or 768)
    pixels = width * height
    completed_timings = list(prev.get("completed_segments") or [])

    # Track when current segment / stage started (persisted in eta-state.json).
    prev_seg_key = prev.get("active_segment_key")
    cur_seg_key = f"{seg_idx}:{active_seg_id or 'single'}"
    seg_changed = prev_seg_key is not None and prev_seg_key != cur_seg_key
    prev_stage = prev.get("stage")
    major_stage = (
        "allocating" if phase in ("queued", "allocating") else
        "setup" if phase in ("preflight", "environment_setup_started", "environment_ready", "asset_progress", "assets_ready", "generating", "resume_accepted", "review_resuming") else
        "sampling" if phase == "sampling" else
        "finishing"
    )
    # Record just-finished segment metrics BEFORE selecting prior so seg2+ inherits seg1 immediately!
    if seg_changed and prev.get("active_segment_id") and prev.get("last_rate"):
        prev_sid = prev["active_segment_id"]
        if not any(t.get("segment_id") == prev_sid for t in completed_timings):
            prev_decode = _decode_estimate(pixels, prev.get("active_segment_frames") or cur_frames)
            completed_timings.append({
                "segment_id": prev_sid,
                "frames": prev.get("active_segment_frames") or cur_frames,
                "sec_per_step": round(float(prev["last_rate"]), 2),
                "decode_seconds": round(float(prev_decode), 1),
            })

    observed_decode = _median([t["decode_seconds"] for t in completed_timings if isinstance(t.get("decode_seconds"), (int, float))])
    decode_sec = _decode_estimate(pixels, cur_frames, observed_decode=observed_decode)
    prior_rate, prior_k0, prior_source = _select_prior(plan, state, history, completed_timings, cur_frames)
    anchor_changed = (
        seg_changed
        or (prev_stage is not None and prev_stage != major_stage)
        or (prev.get("variant") is not None and state.get("variant") is not None and prev.get("variant") != state.get("variant"))
        or (prev.get("gpu") is not None and state.get("gpu") is not None and prev.get("gpu") != state.get("gpu"))
    )

    stage_started_at = float(prev.get("stage_started_at") or state.get("updated_at") or now)
    if prev_stage != major_stage or seg_changed or prev_stage is None:
        stage_started_at = float(state.get("updated_at") or now)
    if phase in ("queued", "allocating") and (job_path / "started").is_file():
        try:
            stage_started_at = min(stage_started_at, (job_path / "started").stat().st_mtime)
        except OSError:
            pass

    # Extract step observations during sampling.
    ordered_pts, exact_ts = _extract_step_observations(state, job_path, active_seg_id, mark=mark)
    obs_rate, n_obs = _robust_step_rate(ordered_pts, exact_ts)

    # Empirical Bayes posterior seconds-per-step!
    if obs_rate is not None and n_obs > 0:
        eff_rate = (prior_k0 * prior_rate + n_obs * obs_rate) / (prior_k0 + n_obs)
        source = f"live_steps_plus_{prior_source}"
    else:
        eff_rate = prior_rate
        source = prior_source

    init_prior = DEFAULT_COLD_INIT_SECONDS if seg_idx == 0 and not completed_timings else DEFAULT_WARM_INIT_SECONDS

    # Compute raw segment remaining seconds & progress percentage per stage.
    if major_stage == "sampling":
        # Reconstruct elapsed time inside this segment cleanly.
        obs_at = float(sp.get("observed_at") or state.get("updated_at") or now)
        base_elapsed = sp.get("elapsed_seconds")
        if not isinstance(base_elapsed, (int, float)):
            base_elapsed = rm.get("elapsed_seconds")
        if isinstance(base_elapsed, (int, float)):
            seg_elapsed = max(0.0, float(base_elapsed) + max(0.0, now - obs_at))
        else:
            seg_elapsed = max(0.0, now - stage_started_at)

        if cur_step <= 0:
            # Still encoding prompt/refs + running step 1.
            expected_to_s1 = init_prior + eff_rate
            if seg_elapsed <= expected_to_s1:
                rem_to_s1 = max(0.20 * eff_rate, expected_to_s1 - seg_elapsed)
            else:
                # Gently adapt if step 1 is taking longer than expected.
                overrun = seg_elapsed - expected_to_s1
                rem_to_s1 = 0.25 * eff_rate + 0.25 * min(overrun, eff_rate)
            seg_rem_raw = rem_to_s1 + max(0, max_steps - 1) * eff_rate + decode_sec
            seg_total_est = expected_to_s1 + max(0, max_steps - 1) * eff_rate + decode_sec
            progress_pct = min(4.0, (seg_elapsed / max(1.0, seg_total_est)) * 100.0)
        elif cur_step >= max_steps:
            # Finished denoising, now in VAE decode + MP4 encode!
            t_last = ordered_pts[-1][1] if ordered_pts else max(0.0, seg_elapsed - 10.0)
            decode_elapsed = max(0.0, seg_elapsed - t_last)
            seg_rem_raw = max(8.0, decode_sec - decode_elapsed) if decode_elapsed < decode_sec else max(10.0, 0.25 * decode_sec)
            seg_total_est = t_last + decode_sec
            progress_pct = min(99.0, 92.0 + 7.0 * min(1.0, decode_elapsed / max(1.0, decode_sec)))
        else:
            # Steady-state denoising steps 1 .. max_steps-1.
            t_s1 = ordered_pts[0][1] if ordered_pts and ordered_pts[0][0] == 1 else (init_prior + eff_rate)
            t_last = ordered_pts[-1][1] if ordered_pts else (t_s1 + max(0, cur_step - 1) * eff_rate)
            in_step_elapsed = max(0.0, seg_elapsed - t_last)
            # Credit up to 90% of the in-flight step so countdown stays smooth without sawtooth drops!
            if in_step_elapsed <= eff_rate:
                cur_step_rem = max(0.10 * eff_rate, eff_rate - in_step_elapsed)
            else:
                cur_step_rem = max(0.15 * eff_rate, 0.25 * eff_rate)
            rem_full_steps = max(0, max_steps - cur_step - 1)
            seg_rem_raw = cur_step_rem + rem_full_steps * eff_rate + decode_sec
            seg_total_est = t_last + max(0, max_steps - cur_step) * eff_rate + decode_sec
            eff_done_steps = cur_step + min(0.90, in_step_elapsed / max(1.0, eff_rate))
            progress_pct = min(94.0, max(3.0, (eff_done_steps / max(1.0, max_steps + 0.6)) * 95.0))
        setup_rem = 0.0
    elif major_stage == "finishing":
        # output_ready or downloading
        stage_el = max(0.0, now - stage_started_at)
        seg_rem_raw = max(5.0, DEFAULT_DOWNLOAD_SECONDS - stage_el)
        seg_total_est = init_prior + max_steps * eff_rate + decode_sec
        progress_pct = 98.0
        setup_rem = 0.0
    elif major_stage == "setup":
        stage_el = max(0.0, now - stage_started_at)
        is_cached = bool(plan.get("drive_cache_relative") or (plan.get("runtime_options") or {}).get("cache_dir"))
        # Use real asset download byte progress when available!
        dl_bytes = rm.get("downloaded_bytes") if phase == "asset_progress" else None
        tot_bytes = rm.get("total_bytes") if phase == "asset_progress" else None
        if isinstance(dl_bytes, (int, float)) and isinstance(tot_bytes, (int, float)) and tot_bytes > 0 and dl_bytes > 0:
            bytes_left = max(0.0, float(tot_bytes) - float(dl_bytes))
            est_bw = max(40e6, min(500e6, float(dl_bytes) / max(5.0, stage_el)))
            setup_rem = max(15.0, bytes_left / est_bw + 25.0)
        elif phase in ("assets_ready", "generating", "resume_accepted"):
            setup_rem = max(10.0, 35.0 - stage_el)
        else:
            base_setup = DEFAULT_SETUP_WARM_SECONDS if is_cached else DEFAULT_SETUP_COLD_SECONDS
            setup_rem = max(20.0, base_setup - stage_el) if stage_el < base_setup else max(30.0, 0.25 * base_setup)
        seg_total_est = init_prior + max_steps * eff_rate + decode_sec
        seg_rem_raw = setup_rem + seg_total_est
        progress_pct = 0.0
    else:
        # queued / allocating
        stage_el = max(0.0, now - stage_started_at)
        alloc_prior = DEFAULT_ALLOC_SECONDS
        profiles = (history or {}).get("profiles") or []
        hist_allocs = [p["median_alloc_seconds"] for p in profiles if isinstance(p.get("median_alloc_seconds"), (int, float)) and p["median_alloc_seconds"] > 0]
        if hist_allocs:
            alloc_prior = max(30.0, min(900.0, float(_median(hist_allocs))))
        alloc_rem = max(20.0, alloc_prior - stage_el) if stage_el < alloc_prior else max(45.0, 0.35 * alloc_prior)
        is_cached = bool(plan.get("drive_cache_relative") or (plan.get("runtime_options") or {}).get("cache_dir"))
        setup_rem = alloc_rem + (DEFAULT_SETUP_WARM_SECONDS if is_cached else DEFAULT_SETUP_COLD_SECONDS)
        seg_total_est = init_prior + max_steps * eff_rate + decode_sec
        seg_rem_raw = setup_rem + seg_total_est
        progress_pct = 0.0

    # Estimate remaining future segments (seg_idx + 1 .. total_segs - 1).
    future_rem = 0.0
    for j in range(seg_idx + 1, total_segs):
        f_spec = specs[j]
        f_ratio = (max(5, f_spec["frames"]) / max(5, cur_frames)) ** 1.15
        f_rate = eff_rate * f_ratio
        f_decode = _decode_estimate(pixels, f_spec["frames"], observed_decode=observed_decode)
        future_rem += DEFAULT_WARM_INIT_SECONDS + f_spec["max_steps"] * f_rate + f_decode + DEFAULT_DOWNLOAD_SECONDS

    # Current segment download tail included in job_rem when still sampling.
    cur_dl_tail = DEFAULT_DOWNLOAD_SECONDS if major_stage != "finishing" else 0.0
    raw_seg_finish = now + seg_rem_raw
    raw_job_finish = now + seg_rem_raw + cur_dl_tail + future_rem

    # Apply stability filter (freeze window + deadband + slew-rate limiter).
    last_recompute = float(prev.get("last_recompute_at") or 0.0)
    step_advanced = isinstance(prev.get("last_step"), int) and cur_step > prev["last_step"]
    freeze_active = (now - last_recompute) < MIN_RECOMPUTE_INTERVAL and not (step_advanced and (now - last_recompute) >= 10.0)

    pub_seg_finish, seg_updated = _smooth_finish_epoch(
        prev.get("published_seg_finish"), raw_seg_finish, now,
        anchor_changed=anchor_changed, n_obs=n_obs, freeze_active=freeze_active,
    )
    pub_job_finish, job_updated = _smooth_finish_epoch(
        prev.get("published_job_finish"), raw_job_finish, now,
        anchor_changed=anchor_changed, n_obs=n_obs, freeze_active=freeze_active,
    )
    # Keep job finish >= segment finish at all times.
    if pub_job_finish < pub_seg_finish:
        pub_job_finish = pub_seg_finish

    seg_rem_pub = max(0.0, pub_seg_finish - now)
    job_rem_pub = max(0.0, pub_job_finish - now)
    seg_rem_q = quantize_remaining(seg_rem_pub)
    job_rem_q = quantize_remaining(job_rem_pub)

    # Confidence & calibrated uncertainty interval.
    if major_stage == "sampling" and (n_obs >= 3 or prior_source == "same_job_segment"):
        confidence, spread = "high", 0.07
    elif major_stage == "sampling" and (n_obs >= 1 or prior_source == "history_exact"):
        confidence, spread = "medium", 0.14
    elif major_stage == "finishing":
        confidence, spread = "high", 0.15
    else:
        confidence, spread = "low", 0.28

    seg_lo = quantize_remaining(seg_rem_pub * (1.0 - spread))
    seg_hi = quantize_remaining(seg_rem_pub * (1.0 + spread))

    # Persist lightweight smoothed filter state so repeated reads never flicker!
    new_state = {
        "stage": major_stage,
        "stage_started_at": stage_started_at,
        "active_segment_key": cur_seg_key,
        "active_segment_id": active_seg_id,
        "active_segment_frames": cur_frames,
        "gpu": state.get("gpu"),
        "variant": state.get("variant"),
        "last_step": cur_step,
        "last_rate": round(eff_rate, 3),
        "published_seg_finish": round(pub_seg_finish, 2),
        "published_job_finish": round(pub_job_finish, 2),
        "last_recompute_at": now if (seg_updated or job_updated or not prev) else last_recompute,
        "revisions": int(prev.get("revisions") or 0) + (1 if (seg_updated or job_updated) else 0),
        "completed_segments": completed_timings[-16:],
    }
    if save_fn is not None and (seg_updated or job_updated or not prev or seg_changed):
        try:
            save_fn(eta_path, new_state)
        except OSError:
            pass

    eta_out = {
        "stage": major_stage,
        "segment_id": active_seg_id,
        "segment_index": seg_idx + 1,
        "segment_total": total_segs,
        "progress_percent": round(progress_pct, 1),
        "segment_remaining_seconds": seg_rem_q,
        "segment_remaining_text": format_duration_zh(seg_rem_pub),
        "segment_total_estimated_seconds": quantize_remaining(seg_total_est),
        "segment_eta_at": round(pub_seg_finish, 1),
        "segment_range_seconds": [seg_lo, seg_hi],
        "job_remaining_seconds": job_rem_q,
        "job_remaining_text": format_duration_zh(job_rem_pub),
        "job_eta_at": round(pub_job_finish, 1),
        "seconds_per_step": round(eff_rate, 2),
        "confidence": confidence,
        "source": source,
    }
    if isinstance(effective_deadline, (int, float)) and effective_deadline > 0:
        timeout_rem = max(0, int(round(effective_deadline - now)))
        eta_out["timeout_remaining_seconds"] = timeout_rem
        exceeds = job_rem_pub > max(0.0, timeout_rem - 60.0)
        eta_out["will_exceed_timeout"] = exceeds
        if exceeds:
            shortfall = (job_rem_pub * 1.15) - timeout_rem + 300.0
            eta_out["suggested_extend_seconds"] = int(math.ceil(max(600.0, shortfall) / 600.0) * 600)
    return eta_out
