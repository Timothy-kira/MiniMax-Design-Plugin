"""Exercise Design queries during slow requests and the verified-file import boundary."""

from contextlib import contextmanager
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import controller
import design_bridge
import server
import tool_registry


class DesignBridgeTests(unittest.TestCase):
    def test_project_list_and_ping_return_while_a_slow_operation_is_running(self):
        waiting = threading.Event()
        release = threading.Event()
        trace = []
        trace_lock = threading.Lock()
        requests = [
            {"id": 1, "method": "tools/call", "params": {"name": "review_runtime"}},
            {"id": 2, "method": "tools/call", "params": {"name": "design_projects"}},
            {"id": 3, "method": "ping"},
        ]

        def slow_tool():
            waiting.set()
            if not release.wait(3):
                raise TimeoutError("Project reads are blocked by the operation queue")
            return {}

        def list_tool():
            if not waiting.wait(3):
                raise TimeoutError("The slow operation did not start")
            return {"projects": ["first"]}

        class Output(io.BytesIO):
            def write(self, data):
                reply = json.loads(data)
                with trace_lock:
                    trace.append(reply)
                    if {x["id"] for x in trace} >= {2, 3}:
                        release.set()
                return super().write(data)

        methods = dict(tool_registry.TOOLS)
        for name, fn in (("review_runtime", slow_tool), ("design_projects", list_tool)):
            methods[name] = (fn, {"inputSchema": {"properties": {}, "required": []}})
        request_stream = io.BytesIO(b"".join(json.dumps(p).encode() + b"\n" for p in requests))
        with (patch.dict(tool_registry.TOOLS, methods), patch.object(controller, "check_cli_update"),
              patch.object(server.sys, "stdin", SimpleNamespace(buffer=request_stream)),
              patch.object(server.sys, "stdout", SimpleNamespace(buffer=Output()))):
            server.main()
        self.assertEqual(trace[-1]["id"], 1)
        self.assertFalse(any(r["result"].get("isError") for r in trace))
        self.assertEqual(next(x for x in trace if x["id"] == 2)["result"]["structuredContent"]["projects"],
                         ["first"])

    def test_delivery_recovers_an_expired_session_before_the_write_only(self):
        calls = []
        closed = []

        @contextmanager
        def connect():
            session = len(closed) + 1
            def call(name, **arguments):
                calls.append((session, name))
                if session == 1 or name == "deliver":
                    raise ConnectionResetError()
                return {"project": {"folderPath": "/tmp/test"}}
            try:
                yield call
            finally:
                closed.append(session)

        sessions = design_bridge.DesignSession()
        with patch.object(design_bridge, "connect", connect):
            with self.assertRaises(ConnectionResetError):
                with sessions.delivery("project-1") as (call, _):
                    call("deliver")
            with sessions.delivery("project-2"):
                pass
            sessions.close()
        self.assertEqual(calls, [(1, "open_project"), (2, "open_project"),
                                 (2, "deliver"), (3, "open_project")])
        self.assertEqual(closed, [1, 2, 3])

    def test_changed_download_is_never_delivered_or_accepted_as_completed(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            job_id = "h3-" + "1" * 24
            job = base / "jobs" / job_id
            job.mkdir(parents=True)
            project = base / "canvas"
            project.mkdir()
            source = job / "video.mp4"
            expected = b"downloaded content"
            source.write_bytes(b"x" * len(expected))
            controller.save(job / "artifact.json", {"size_bytes": len(expected), "sha256": sha256(expected).hexdigest()})
            delivered = []

            @contextmanager
            def connect():
                def call(name, **args):
                    if name == "open_project":
                        return {"project": {"folderPath": str(project)}}
                    self.assertEqual(name, "deliver")
                    self.assertEqual(Path(args["sources"][0]["path"]).read_bytes(), expected)
                    delivered.append(args["requestId"])
                    return {"delivery": {"status": "completed"}}
                yield call

            with (patch.object(controller, "ROOT", base), patch.object(design_bridge, "connect", connect),
                  patch.object(design_bridge, "DELIVERIES", design_bridge.DesignSession())):
                def deliver():
                    return design_bridge.deliver_video(job_id, "project", "canvas", "Final")
                with self.assertRaises(ValueError):
                    deliver()
                self.assertEqual(list(project.iterdir()), [])
                self.assertEqual(list(job.glob("design-*.json")), [])
                source.write_bytes(expected)
                self.assertEqual(deliver(), deliver())
                source.write_bytes(b"z" * len(expected))
                with self.assertRaises(ValueError):
                    deliver()
            self.assertEqual(len(delivered), 1)


class DeliveryStorageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(folder).resolve()
        self.job_id = "h3-" + "1" * 24
        self.job = self.base / "jobs" / self.job_id
        self.job.mkdir(parents=True)
        self.project = self.base / "canvas"
        self.project.mkdir()
        self.source = self.job / "video.mp4"
        self.source.write_bytes(b"verified original")
        controller.save(self.job / "artifact.json", {
            "size_bytes": self.source.stat().st_size, "sha256": sha256(self.source.read_bytes()).hexdigest()})
        self.enterContext(patch.object(controller, "ROOT", self.base))
        self.enterContext(patch.object(design_bridge, "DELIVERIES", design_bridge.DesignSession()))

    def deliver(self):
        return design_bridge.deliver_video(self.job_id, "project", "canvas", "Final")

    def completed(self, request):
        return {"delivery": {"status": "completed", "requestId": request,
                             "resources": [{"versionId": "ver_demo", "availability": "available"}]}}

    def test_unknown_reuses_exact_stage_and_completed_keeps_only_verified_copies(self):
        sent = []
        managed = self.project / "store" / "ver_demo.mp4"
        managed.parent.mkdir()

        @contextmanager
        def connect():
            def call(method, **kwargs):
                if method == "open_project":
                    return {"project": {"folderPath": str(self.project)}}
                if method == "deliver":
                    sent.append(kwargs)
                    if len(sent) == 1:
                        return {"delivery": {"status": "unknown"}}
                    managed.write_bytes(Path(kwargs["sources"][0]["path"]).read_bytes())
                    return self.completed(kwargs["requestId"])
                self.assertEqual(method, "get_output")
                saved = controller.read_json(next(self.job.glob("design-*.json")))
                self.assertEqual(saved["receipt"], self.completed(sent[-1]["requestId"]))
                return {"path": str(managed), "versionId": kwargs["versionId"]}
            yield call

        with patch.object(design_bridge, "connect", connect):
            self.assertEqual(self.deliver()["delivery"]["status"], "unknown")
            stage = Path(sent[0]["sources"][0]["path"])
            self.assertTrue(stage.exists())
            self.assertEqual(self.deliver(), self.deliver())
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(len(sent), 2)
        self.assertFalse(stage.exists())
        self.assertEqual(self.source.read_bytes(), managed.read_bytes())

    def test_unverified_and_preexisting_stages_are_not_reclaimed(self):
        def check(mode):
            staged = []
            def receipt(request):
                return ({"delivery": {"status": "blocked"}} if mode == "blocked" else self.completed(request))

            @contextmanager
            def connect():
                def call(method, **kwargs):
                    if method == "open_project":
                        return {"project": {"folderPath": str(self.project)}}
                    if method == "deliver":
                        staged.append(Path(kwargs["sources"][0]["path"]))
                        return receipt(kwargs["requestId"])
                    self.assertEqual(method, "get_output")
                    self.assertNotIn(mode, {"blocked", "legacy"})
                    if mode == "failed":
                        raise ConnectionResetError()
                    return {"path": str(staged[0]), "versionId": kwargs["versionId"]}
                yield call

            canvas = "canvas-" + mode
            if mode == "legacy":
                request_id = f"{self.job_id}-{sha256(f'project/{canvas}'.encode()).hexdigest()[:16]}"
                controller.save(self.job / f"design-{request_id}.json",
                                {"project_id": "project", "composition_id": canvas, "name": "Final"})
                (self.project / f"H3-Colab-{self.job_id}.mp4").write_bytes(self.source.read_bytes())
            with (patch.object(design_bridge, "connect", connect),
                  patch.object(design_bridge, "DELIVERIES", design_bridge.DesignSession())):
                result = design_bridge.deliver_video(self.job_id, "project", canvas, "Final")
            self.assertEqual(result, receipt(result["delivery"].get("requestId")))
            self.assertEqual(staged[0].read_bytes(), self.source.read_bytes())

        for mode in ("blocked", "legacy", "same-file", "failed"):
            with self.subTest(mode=mode):
                check(mode)


if __name__ == "__main__":
    unittest.main()
