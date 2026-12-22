# -*- coding: utf-8 -*-
"""End-to-end tests for studio_server.py STDIO MCP, stripped compute boundary, dual-process WAL & host configs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import server
import studio_server

PLUGIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLUGIN_DIR.parents[1]

REMOVED_LEGACY_TOOLS = {
    "ensure_design", "design_projects", "design_asset_search", "design_asset_members",
    "place_design_asset", "deliver_asset_to_design", "deliver_video_to_design",
    "find_design_tasks", "continue_design_task", "recover_design_task", "read_design_workflow",
    "scan_device_media", "import_device_media", "start_device_import", "device_import_status",
    "cancel_device_import", "resume_device_import", "remove_device_import_job",
    "preview_rough_cut", "confirm_rough_cut", "probe_edit_color",
}


class StudioServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_two_server_tool_boundaries_and_zero_legacy_tools(self):
        studio_init = studio_server.dispatch({"method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertEqual(studio_init["serverInfo"]["name"], "minimax-design")
        studio_names = {t["name"] for t in studio_server.dispatch({"method": "tools/list"})["tools"]}
        expected_studio = {
            "studio_project", "studio_script", "studio_entity", "studio_relation",
            "studio_asset", "studio_audio", "studio_collection", "studio_deliverable",
            "studio_search", "prompt_asset_bindings", "studio_read_batch",
        }
        self.assertEqual(studio_names, expected_studio)

        compute_names = {t["name"] for t in server.dispatch({"method": "tools/list"})["tools"]}
        self.assertFalse(compute_names & REMOVED_LEGACY_TOOLS,
                         f"Legacy stripped tools still exposed: {compute_names & REMOVED_LEGACY_TOOLS}")
        self.assertIn("plan_video", compute_names)
        self.assertIn("process_audio_bgm", compute_names)
        self.assertIn("render_edit_segment", compute_names)

    def test_host_mcp_configs_have_zero_18810_and_wire_studio_server(self):
        for fname in (".mcp.json", "mcp_config.json", "servers.mcp.json"):
            raw = (PLUGIN_DIR / fname).read_text(encoding="utf-8")
            self.assertNotIn("18810", raw)
            self.assertNotIn("doubao_design_server", raw)
            self.assertIn("studio_server.py", raw)
            self.assertIn("server.py", raw)
            cfg = json.loads(raw)
            self.assertEqual(len(cfg["mcpServers"]), 2)

    def test_dual_process_stdio_wal_concurrency_and_read_batch(self):
        env = {**os.environ, "MINIMAX_STUDIO_VAULT": str(self.root / "shared_vault"), "PYTHONIOENCODING": "utf-8"}
        p_studio = subprocess.Popen(
            [sys.executable, "-B", str(PLUGIN_DIR / "studio_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        p_compute = subprocess.Popen(
            [sys.executable, "-B", str(PLUGIN_DIR / "server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.addCleanup(lambda: (p_studio.kill(), p_studio.wait()))
        self.addCleanup(lambda: (p_compute.kill(), p_compute.wait()))

        def rpc(proc, req_id, method, params=None):
            pkt = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
            proc.stdin.write((json.dumps(pkt) + "\n").encode("utf-8"))
            proc.stdin.flush()
            line = proc.stdout.readline()
            return json.loads(line.decode("utf-8"))

        # Initialize both servers concurrently against the same SQLite WAL DB
        r1 = rpc(p_studio, 1, "initialize", {"protocolVersion": "2025-11-25"})
        r2 = rpc(p_compute, 1, "initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual(r1["result"]["serverInfo"]["name"], "minimax-design")
        self.assertEqual(r2["result"]["serverInfo"]["name"], "minimax-design-compute")

        # Write via studio_server
        created = rpc(p_studio, 2, "tools/call", {
            "name": "studio_project", "arguments": {"action": "create", "name": "并发测试宇宙", "kind": "universe"},
        })["result"]["structuredContent"]
        pid = created["project"]["id"]

        # Start a work session and record a candidate via studio_server
        wd = self.root / "edit_dir"
        wd.mkdir()
        cand = wd / "cand1.mp4"
        cand.write_bytes(b"mp4-bytes")
        ses = rpc(p_studio, 3, "tools/call", {
            "name": "studio_deliverable",
            "arguments": {"action": "start_session", "work_dir": str(wd), "project_id": pid, "title": "测试集"},
        })["result"]["structuredContent"]["session"]["id"]
        rpc(p_studio, 4, "tools/call", {
            "name": "studio_deliverable",
            "arguments": {"action": "record_commit", "session_id": ses, "message": "初剪", "output_path": str(cand)},
        })

        # Concurrent read via BOTH studio_server (studio_read_batch) AND server.py (colab_overview sees pending session!)
        batch = rpc(p_studio, 5, "tools/call", {
            "name": "studio_read_batch",
            "arguments": {"calls": [
                {"name": "studio_project", "arguments": {"action": "stats", "project_id": pid}},
                {"name": "studio_deliverable", "arguments": {"action": "pending"}},
            ]},
        })["result"]["structuredContent"]
        self.assertTrue(all(item["ok"] for item in batch["results"]))
        self.assertEqual(batch["results"][1]["result"]["pending_count"], 1)

        overview = rpc(p_compute, 2, "tools/call", {"name": "colab_overview", "arguments": {}})["result"]["structuredContent"]
        self.assertEqual(len(overview["pending_final_sessions"]), 1)
        self.assertEqual(overview["pending_final_sessions"][0]["session_id"], ses)

        p_studio.stdin.close()
        p_compute.stdin.close()
        self.assertEqual(p_studio.wait(timeout=10), 0)
        self.assertEqual(p_compute.wait(timeout=10), 0)

    def test_install_hosts_auto_migrates_legacy_18810_config(self):
        sys.path.insert(0, str(REPO_ROOT))
        import install_hosts

        release_mcp = (PLUGIN_DIR / ".mcp.json").read_bytes()
        legacy_local = json.dumps({
            "mcpServers": {
                "minimax-design": {"url": "http://127.0.0.1:18810/mcp"},
                "minimax-design-compute": {
                    "command": "C:/custom/uvw.exe",
                    "args": ["run", "--no-project", "--python", ">=3.11", "python", "-B", "${PLUGIN_ROOT}/server.py"],
                },
            }
        }).encode("utf-8")
        merged = json.loads(install_hosts.merge_host_file(".mcp.json", b"{}", release_mcp, legacy_local).decode("utf-8"))
        self.assertEqual(merged["mcpServers"]["minimax-design"]["command"], "C:/custom/uvw.exe")
        self.assertIn("${PLUGIN_ROOT}/studio_server.py", merged["mcpServers"]["minimax-design"]["args"])
        self.assertNotIn("url", merged["mcpServers"]["minimax-design"])


if __name__ == "__main__":
    unittest.main()
