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
import handoffs
import model_cards
import server
import tool_registry
from job_log import RunLog, LogCursor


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
        items = handoffs.list_handoffs()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(len([row for row in items if "error" in row]), 1)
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

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_status_retries_a_transient_external_exclusive_handle(self):
        import _winapi

        path = self.root / "status.json"
        controller.save(path, {"phase": "running"})
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            def release(_delay):
                nonlocal handle
                _winapi.CloseHandle(handle)
                handle = None

            with patch.object(model_cards.time, "sleep", side_effect=release) as retry:
                self.assertEqual(model_cards.read_json(path), {"phase": "running"})
                self.assertEqual(retry.call_count, 1)
        finally:
            if handle is not None:
                _winapi.CloseHandle(handle)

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

    def test_monitor_resumes_with_unread_bytes_after_log_rotation(self):
        path = self.root / "run.log"
        with LogCursor(path) as cursor, RunLog(path, limit=8) as log:
            log.write("1234567")
            self.assertEqual(cursor.read(limit=4), "1234")
            log.write("AB")
            self.assertEqual(cursor.read(limit=4), "567A")
            log.write("CDE")
            self.assertEqual(cursor.read(), "BCDE")
            log.write("01234567")
            self.assertEqual(cursor.read(), "01234567")
            self.assertEqual(cursor.read(), "")
            log.write("x" * 40)
        self.assertEqual(path.read_bytes(), b"x" * 8)
        self.assertEqual(path.with_suffix(".log.1").read_bytes(), b"x" * 8)
        with RunLog(path, limit=8) as log:
            log.write("海" * 8)
        self.assertEqual(path.read_text(encoding="utf-8"), "海海")
        self.assertEqual(path.with_suffix(".log.1").read_text(encoding="utf-8"), "海海")

    def test_monitor_decodes_a_character_split_across_reads(self):
        path = self.root / "run.log"
        path.write_bytes("A\u6d77B".encode("utf-8"))
        with LogCursor(path) as cursor:
            self.assertEqual(cursor.read(limit=2), "A")
            self.assertEqual(cursor.read(limit=2), "\u6d77")
            self.assertEqual(cursor.read(limit=2), "B")

    def test_monitor_finds_keyword_spanning_two_read_windows(self):
        job = controller.directory("h3-" + "d" * 24)
        job.mkdir(parents=True, exist_ok=True)
        (job / "run.log").write_bytes(b"x" * (1024 * 1024 - 3) + b"Traceback")
        polls = iter([None, None, 0])
        with (patch.object(controller, "background", return_value=SimpleNamespace(poll=lambda: next(polls))),
              patch.object(controller.time, "sleep"), patch.object(controller, "finish")):
            controller.monitor(job, {"timeout_seconds": 120})
        events = [json.loads(line) for line in (job / "events.jsonl").read_text().splitlines()]
        self.assertEqual([event["keyword"] for event in events if "keyword" in event], ["Traceback"])

    def test_cancelling_existing_job_during_unrelated_plan(self):
        job = "h3-" + "a" * 24
        directory = controller.directory(job)
        controller.save(directory / "status.json", {"phase": "generating"})
        (directory / "started").touch()
        release = threading.Event()
        rows = []
        methods = dict(tool_registry.TOOLS)

        def plan():
            if not release.wait(3):
                raise TimeoutError("Cancel was stuck behind another job's plan")
            return {}

        methods["plan_video"] = plan, {"inputSchema": {"properties": {}, "required": []}}
        requests = [{"id": 1, "method": "tools/call", "params": {"name": "plan_video"}},
                    {"id": 2, "method": "tools/call", "params": {
                        "name": "cancel_video", "arguments": {"job_id": job}}}]

        class Output(io.BytesIO):
            def write(self, data):
                rows.append(json.loads(data))
                if rows[-1]["id"] == 2:
                    release.set()
                return super().write(data)

        stream = io.BytesIO(b"".join(json.dumps(p).encode() + b"\n" for p in requests))
        with (patch.dict(tool_registry.TOOLS, methods), patch.object(controller, "check_cli_update_on_startup"),
              patch.object(server.sys, "stdin", SimpleNamespace(buffer=stream)),
              patch.object(server.sys, "stdout", SimpleNamespace(buffer=Output()))):
            server.main()
        self.assertEqual([row["id"] for row in rows], [2, 1])
        self.assertFalse(any(row["result"].get("isError") for row in rows))
        self.assertTrue((directory / "cancel").is_file())

    def test_ping_and_job_status_can_pass_a_slow_local_scan(self):
        release = threading.Event()
        rows = []
        methods = dict(tool_registry.TOOLS)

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
        with (patch.dict(tool_registry.TOOLS, methods), patch.object(controller, "check_cli_update_on_startup"),
              patch.object(server.sys, "stdin", SimpleNamespace(buffer=stream)),
              patch.object(server.sys, "stdout", SimpleNamespace(buffer=Output()))):
            server.main()
        self.assertEqual(rows[-1]["id"], 1)
        self.assertFalse(any(row["result"].get("isError") for row in rows))
