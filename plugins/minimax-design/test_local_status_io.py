"""Live status reads, independent MCP replies, and bounded remote log waits."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import controller
import design_bridge
import model_cards
import server


class LocalStatusIOTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(controller, "ROOT", self.root))

    def test_corrupt_status_and_handoff_do_not_hide_valid_records(self):
        valid = self.root / "jobs" / ("h3-" + "1" * 24) / "status.json"
        invalid = self.root / "jobs" / ("h3-" + "2" * 24) / "status.json"
        missing = self.root / "jobs" / ("h3-" + "3" * 24)
        controller.save(valid, {"phase": "completed"})
        invalid.parent.mkdir()
        invalid.write_text("{")
        missing.mkdir()
        controller.save(self.root / "design-task-handoffs" / "bad.json", [])
        items = design_bridge.list_handoffs()["items"]
        self.assertEqual(len(items), 3)
        self.assertEqual(len([row for row in items if "error" in row]), 2)
        self.assertIn({"provider": "colab", "task_id": valid.parent.name,
                       "status": "completed", "runtime_released": None}, items)
        with self.assertRaisesRegex(ValueError, invalid.parent.name):
            controller.status(invalid.parent.name)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_open_status_snapshot_survives_atomic_replacement(self):
        path = self.root / "status.json"
        controller.save(path, {"phase": "old"})
        with open(path, encoding="utf-8", opener=model_cards._open_reader) as old:
            controller.save(path, {"phase": "new"})
            self.assertEqual(json.load(old), {"phase": "old"})
            self.assertEqual(model_cards.read_json(path), {"phase": "new"})

    def test_startup_reuses_recent_successful_receipt_only(self):
        path = self.root / "cli-update.json"
        with patch.object(controller, "check_cli_update") as live:
            for receipt, should_check in (
                    ({"checked_at": time.time(), "latest": "1.2.3", "exit_code": 0}, False),
                    ({"checked_at": time.time() - 86401, "latest": "1.2.3", "exit_code": 0}, True),
                    ({"checked_at": time.time(), "latest": None, "exit_code": 0}, True),
                    ({"error": "offline"}, True)):
                controller.save(path, receipt)
                controller.check_cli_update_on_startup()
                self.assertEqual(live.called, should_check)
                live.reset_mock()

    def test_waiting_log_request_wakes_on_new_output(self):
        target = self.root / "remote.log"
        writer = threading.Timer(0.1, target.write_bytes, args=(b"new log\n",))
        writer.start()
        try:
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                exec(controller.detached_log_request(str(self.root), 0, 10), {})
            self.assertEqual(captured.getvalue(), "__H3_OFF__:8\nnew log\n")
        finally:
            writer.join()

    def test_ping_and_job_status_can_pass_a_slow_local_scan(self):
        release = threading.Event()
        rows = []
        methods = dict(server.TOOLS)

        def scan():
            if not release.wait(3):
                raise TimeoutError("ping and status were blocked by a scan")
            return {}

        methods["list_task_handoffs"] = scan, {"inputSchema": {"properties": {}, "required": []}}
        job = "h3-" + "f" * 24
        controller.save(controller.directory(job) / "status.json", {"phase": "completed"})
        requests = [{"id": 1, "method": "tools/call", "params": {"name": "list_task_handoffs"}},
                    {"id": 2, "method": "ping"},
                    {"id": 3, "method": "tools/call", "params": {"name": "video_status",
                                                                 "arguments": {"job_id": job}}}]

        class Output(io.BytesIO):
            def write(self, data):
                rows.append(json.loads(data))
                if {r["id"] for r in rows} >= {2, 3}:
                    release.set()
                return super().write(data)

        stream = io.BytesIO(b"".join(json.dumps(p).encode() + b"\n" for p in requests))
        with (patch.dict(server.TOOLS, methods), patch.object(controller, "check_cli_update_on_startup"),
              patch.object(server.sys, "stdin", SimpleNamespace(buffer=stream)),
              patch.object(server.sys, "stdout", SimpleNamespace(buffer=Output()))):
            server.main()
        self.assertEqual(rows[-1]["id"], 1)
        self.assertFalse(any(row["result"].get("isError") for row in rows))
