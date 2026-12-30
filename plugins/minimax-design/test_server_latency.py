"""Check that local progress reads can pass a pending cloud operation."""

import io
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import server
import controller
import tool_registry


class LocalReadTests(unittest.TestCase):
    def test_status_responds_while_cloud_operation_is_blocked(self):
        started = threading.Event()
        release = threading.Event()
        requests = [
            {"id": 1, "method": "tools/call", "params": {"name": "review_runtime"}},
            {"id": 2, "method": "tools/call", "params": {"name": "video_status"}},
        ]

        def dispatch(packet):
            if packet["id"] == 1:
                started.set()
                if not release.wait(2):
                    raise ValueError("Local status was blocked behind the cloud request")
            else:
                self.assertTrue(started.wait(2))
            return {"test_id": packet["id"]}

        class Output(io.BytesIO):
            def write(self, data):
                count = super().write(data)
                if json.loads(data)["id"] == 2:
                    release.set()
                return count

        inp = io.BytesIO(b"".join(json.dumps(x).encode() + b"\n" for x in requests))
        out = Output()
        with (patch.object(server, "dispatch", side_effect=dispatch),
              patch.object(controller, "check_cli_update_on_startup"),
              patch.object(server.sys, "stdin", SimpleNamespace(buffer=inp)),
              patch.object(server.sys, "stdout", SimpleNamespace(buffer=out))):
            server.main()
        self.assertEqual([json.loads(line)["id"] for line in out.getvalue().splitlines()], [2, 1])

class BatchTests(unittest.TestCase):
    def call(self, operations, **kwargs):
        args = {"operations": operations, **kwargs}
        response = server.dispatch({"method": "tools/call", "params": {"name": "read_batch", "arguments": args}})
        return response

    def test_parallel_reads_overlap_and_return_in_request_order(self):
        rendezvous = threading.Barrier(3)
        def status(job_id):
            rendezvous.wait(timeout=3)
            return job_id
        entry = (status, tool_registry.TOOLS["video_status"][1])
        with patch.dict(tool_registry.TOOLS, {"video_status": entry}):
            ops = [{"tool": "video_status", "arguments": {"job_id": str(i)}} for i in range(3)]
            result = self.call(ops)["structuredContent"]
        self.assertEqual([entry["result"] for entry in result["results"]], ["0", "1", "2"])
        self.assertEqual(result["requested"], result["count"])

    def test_fail_fast_does_not_execute_following_read(self):
        called = []
        entry = (lambda: called.append(True), tool_registry.TOOLS["list_cards"][1])
        with patch.dict(tool_registry.TOOLS, {"list_cards": entry}):
            result = self.call([{"tool": "cancel_video"}, {"tool": "list_cards"}], stop_on_error=True)
        self.assertEqual(called, [])
        self.assertEqual(result["structuredContent"]["count"], 1)
        self.assertFalse(result["structuredContent"]["results"][0]["ok"])

    def test_rejects_bad_size_and_returns_per_item_errors(self):
        self.assertTrue(self.call([])["isError"])
        self.assertTrue(self.call([{}] * 21)["isError"])
        operations = [None, {"tool": []}, {"tool": "video_status"}, {"tool": "list_cards", "arguments": None},
                      {"tool": "list_cards", "unknown": 1}, {"tool": "list_cards"}]
        results = self.call(operations)["structuredContent"]["results"]
        self.assertEqual([r["ok"] for r in results], [False] * 5 + [True])
