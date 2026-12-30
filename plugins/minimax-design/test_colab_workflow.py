"""Verify local Colab workflow contracts and a real prepared Relax watch when installed."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import colab_workflow
import controller
import lora_evidence


JOB_ID = "h3-" + "1" * 24
USER_AUTHORIZATION = "同意在当前会话通知我，生成完成后再提醒。"


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "ROOT", tmp_path)
    folder = controller.directory(JOB_ID)
    controller.save(folder / "status.json", {"job_id": JOB_ID, "phase": "generating"})
    return folder


def test_authorize_watch_binds_exact_local_receipt_with_no_overwrite(job, monkeypatch):
    monkeypatch.setenv("RELAX_AGENT_HOST", "minimax")
    monkeypatch.setattr(controller, "load_relax_path", lambda: None)
    calls = []

    def prepare(watch_id, config):
        raw = Path(config["authorization_receipt"]).read_bytes()
        calls.append((watch_id, config, raw))
        return {"phase": "prepared", "model_message_sent": False}

    monkeypatch.setitem(sys.modules, "stage_watch", SimpleNamespace(prepare=prepare))
    arguments = (JOB_ID, "watch-a", "mvs_my_exact_session", ["completed"], USER_AUTHORIZATION, "questionnaire")
    result = colab_workflow.authorize_video_watch(*arguments, workspace=str(job.parent))
    watch_id, config, raw = calls[0]
    receipt = Path(result["authorization_receipt"])
    value = json.loads(raw)
    assert watch_id == "watch-a"
    assert value == {
        "job_id": JOB_ID, "watch_id": "watch-a", "authorized": True,
        "thread_id": "mvs_my_exact_session", "allowed_thread_id": "mvs_my_exact_session",
        "user_request": USER_AUTHORIZATION, "authorization_source": "questionnaire",
        "allowed_progress_files": [str(job / "status.json")], "delivery_host": "minimax",
        "phases": ["completed"], "workspace": str(job.parent),
    }
    assert config["identity"] == {"path": "job_id", "equals": JOB_ID}
    assert config["rules"] == [{"id": "completed", "path": "phase", "equals": "completed",
                                "event_kind": "complete", "terminal": True}]
    assert result["authorization_sha256"] == sha256(raw).hexdigest()
    assert result["model_message_sent"] is False
    with pytest.raises(ValueError, match="receipt already exists"):
        colab_workflow.authorize_video_watch(*arguments, workspace=str(job.parent))
    assert receipt.read_bytes() == raw
    assert len(calls) == 1


@pytest.mark.parametrize("user_request,origin,workspace", [
    (" ", "user_message", "/absolute"),
    (USER_AUTHORIZATION, "model_inference", "/absolute"),
    (USER_AUTHORIZATION, "user_message", None),
])
def test_authorize_watch_rejects_missing_user_authority_or_required_host_binding(job, monkeypatch,
                                                                                 user_request, origin, workspace):
    monkeypatch.setenv("RELAX_AGENT_HOST", "minimax")
    with pytest.raises(ValueError):
        colab_workflow.authorize_video_watch(
            JOB_ID, "watch-a", "mvs_sandbox", ["completed"], user_request, origin, workspace=workspace,
        )
    assert not (job / "watch-authorizations").exists()


def test_authorize_watch_actual_relax_preparer_without_a_live_dispatch(job):
    path = Path(os.environ.get("MINIMAX_TEST_RELAX_MCP") or
                (Path.home() / ".minimax/plugins/relax-agent/mcp"))
    if not (path / "stage_watch.py").is_file():
        pytest.skip("Relax stage watch package is not installed in this test environment")
    env = {**os.environ, "RELAX_AGENT_HOST": "minimax", "H3_COLAB_RELAX_MCP": str(path),
           "KAGGLE_AGENT_HOME": str(job.parent / "local-relax")}
    run = subprocess.run([
        sys.executable, "-B", "-X", "utf8", "-c", """
import json
from pathlib import Path
import sys
import colab_workflow
import controller
controller.ROOT = Path(sys.argv[1])
print(json.dumps(colab_workflow.authorize_video_watch(
    sys.argv[2], 'watch-a', 'mvs_test_session', ['completed'], sys.argv[3], 'user_message',
    workspace=sys.argv[1], interval_seconds=30, deadline_seconds=600,
)))
""", str(job.parent.parent), JOB_ID, USER_AUTHORIZATION,
    ], cwd=Path(__file__).parent, env=env, encoding="utf-8", capture_output=True, timeout=15)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["started"] is False and result["model_message_sent"] is False
    directory = Path(result["directory"])
    frozen = controller.read_json(directory / "config.frozen.json")
    state = controller.read_json(directory / "state.json")
    assert frozen["thread_id"] == "mvs_test_session"
    assert frozen["authorization_sha256"] == result["authorization_sha256"]
    assert frozen["progress_file"] == str(job / "status.json")
    assert frozen["rules"][0]["equals"] == "completed"
    assert state["phase"] == "prepared" and state["events"] == {}


@pytest.mark.parametrize("lease,session,state,verified", [
    ({"released": True, "release_evidence": "stop_ack"}, "vm", "confirmed_stopped", True),
    ({"released": True, "release_evidence": "no_active_server_sessions"}, "vm", "confirmed_absent", True),
    ({"released": True, "release_evidence": "absent_from_named_server_sessions"}, "vm", "confirmed_absent", True),
    ({"released": True, "release_evidence": "request_not_issued"}, "vm", "no_confirmed_allocation", False),
    ({"released": True, "release_evidence": "allocation_rejected"}, "vm", "no_confirmed_allocation", False),
    ({"released": False, "release_evidence": "stop_ack"}, "vm", "unconfirmed", False),
    ({"released": True}, "vm", "unconfirmed", False),
    (None, "vm", "unconfirmed", False),
    (None, None, "no_confirmed_allocation", False),
])
def test_job_report_uses_provider_receipt_instead_of_completed_status(job, lease, session, state, verified):
    controller.update(job, "completed", runtime_released=True, session=session)
    if lease is not None:
        controller.save(job / "lease.json", {**lease, "session": session})
    report = colab_workflow.job_report(JOB_ID)
    assert report["phase"] == "completed"
    assert report["release"]["state"] == state
    assert report["release"]["verified"] is verified
    assert report["log_path"] == str(job / "run.log")


def test_job_report_checks_legacy_download_before_and_after_a_same_size_change(job):
    source = job / "video.mp4"
    source.write_bytes(b"original")
    receipt = {"video_path": str(source), "sha256": sha256(source.read_bytes()).hexdigest(), "size_bytes": 8}
    controller.save(job / "artifact.json", receipt)

    cheap = colab_workflow.job_report(JOB_ID)["outputs"][0]
    assert cheap["present_with_recorded_size"] is True
    assert cheap["fresh_sha256_matches"] is None
    assert colab_workflow.job_report(JOB_ID, verify_outputs=True)["outputs"][0]["fresh_sha256_matches"] is True
    source.write_bytes(b"tampered")
    rechecked = colab_workflow.job_report(JOB_ID, verify_outputs=True)["outputs"][0]
    assert rechecked["present_with_recorded_size"] is True
    assert rechecked["fresh_sha256_matches"] is False


def test_colab_overview_never_calls_a_provider_or_returns_account_secrets(job, monkeypatch):
    private = {"name": "local-profile", "transport": "native", "verified_email": "hidden@example.test",
               "credential_file": "private-adc.json", "network_route_spec": "token=secret-test-token"}
    operations = []

    def local_accounts(command):
        operations.append(command)
        return {"accounts": [private]}

    def provider_forbidden(*_args, **_kwargs):
        pytest.fail("Overview contacted a provider")

    monkeypatch.setattr(colab_workflow.relax_dependency, "dependency_status", lambda: {"path": "local"})
    monkeypatch.setattr(controller, "backend", lambda: (
        SimpleNamespace(manage=local_accounts), SimpleNamespace(run_colab=provider_forbidden), None,
    ))
    controller.save(job.parent.parent / "settings.json", {"gpus": ["T4"], "private_credential": "config-secret"})
    report = colab_workflow.colab_overview(limit=1)
    assert operations == [{"action": "list"}]
    assert report["provider_checked"] is False
    assert report["accounts"] == {"status": "local_only", "items": [
        {"name": "local-profile", "transport": "native", "verified": True},
    ]}
    assert report["recent"][0]["task_id"] == JOB_ID
    assert report["settings"]["gpus"] == ["T4"]
    for secret in ("private-adc.json", "hidden@example.test", "secret-test-token", "config-secret"):
        assert secret not in json.dumps(report)


def test_lora_evidence_requires_active_graph_and_exact_asset_variant_pair(tmp_path):
    base, asset, output = "1" * 64, "2" * 64, "3" * 64
    registration = {"card_id": "h3-i2v", "lora_id": "seed", "active_variants": ["bf16"],
                    "asset": {"sha256": asset}, "unet_sha256": {"bf16": base}}
    bindings = {"variant": "bf16", "gpu": "T4"}
    plan = {"loras": {"seed": 0.5}, "card": "h3-i2v"}
    config = {
        "assets": [{"path": "diffusion_models/base.safetensors", "sha256": base},
                   {"path": "loras/seed.safetensors", "sha256": asset}],
        "segments": [{"id": "A", "graph": {
            "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "base.safetensors"}},
            "2": {"class_type": "LoraLoaderModelOnly", "inputs": {
                "lora_name": "seed.safetensors", "strength_model": 0,
            }},
        }}],
    }

    def record():
        lora_evidence.record_gpu_evidence(
            tmp_path, JOB_ID, plan, config, bindings, "A", {"sha256": output}, controller.save,
        )

    record()
    assert lora_evidence.with_gpu_evidence(tmp_path, registration)["gpu_load_verified"] is False
    config["segments"][0]["graph"]["2"]["inputs"]["strength_model"] = 0.5
    record()
    verified = lora_evidence.with_gpu_evidence(tmp_path, registration)
    assert verified["gpu_load_verified"] is True
    assert verified["gpu_load_evidence"][0]["output_sha256"] == output
    assert lora_evidence.with_gpu_evidence(
        tmp_path, {**registration, "unet_sha256": {"bf16": "4" * 64}},
    )["gpu_load_verified"] is False
