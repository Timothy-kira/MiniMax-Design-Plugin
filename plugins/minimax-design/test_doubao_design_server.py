from contextlib import contextmanager
import unittest
from unittest.mock import patch

from doubao_design_server import DesignConnector


def tool_result(value=None):
    return {"result": {"structuredContent": value or {}, "content": []}}


class DoubaoDesignTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.closed = 0
        self.connector = DesignConnector()
        patched = patch("doubao_design_server.connect", side_effect=self.native_session)
        patched.start()
        self.addCleanup(patched.stop)
        self.addCleanup(self.connector.close)

    @contextmanager
    def native_session(self, **kwargs):
        self.assertTrue(kwargs["raw"])
        try:
            yield {"protocolVersion": "2025-03-26", "instructions": "Native guidance"}, self.forward
        finally:
            self.closed += 1

    def forward(self, method, params):
        self.calls.append((method, params))
        if method == "tools/list":
            return {"result": {"nextCursor": "cursor", "tools": [
                {"name": "list_projects", "inputSchema": {"type": "object"}},
                {"name": "resource_get", "description": "Native",
                 "inputSchema": {"type": "object", "properties": {"ids": {"type": "array"}},
                                 "required": ["ids"], "additionalProperties": False}},
            ]}}
        if params["name"] == "resource_get":
            return {"result": {"structuredContent": {"resources": ["α"]},
                               "content": [{"type": "image", "data": "YQ==", "mimeType": "image/png"}]}}
        if params["name"] == "execute":
            raise ConnectionError("response lost")
        if params["name"] == "task_wait":
            return {"error": {"code": -32014, "message": "native error", "data": {"taskId": "task"}}}
        return tool_result()

    def test_discovery_pins_project_without_losing_native_schema(self):
        init = self.connector.handle("initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertIn("Native guidance", init["instructions"])
        discovered = self.connector.handle("tools/list", {"cursor": "incoming"})["result"]
        self.assertEqual(self.calls, [("tools/list", {"cursor": "incoming"})])
        self.assertEqual(discovered["nextCursor"], "cursor")
        self.assertEqual(discovered["tools"][0]["inputSchema"], {"type": "object"})
        resource = discovered["tools"][1]
        self.assertEqual(resource["description"], "Native")
        self.assertEqual(resource["inputSchema"]["required"], ["ids", "projectId"])
        self.assertFalse(resource["inputSchema"]["additionalProperties"])

    def test_project_selection_and_rich_result(self):
        def resource(project):
            return self.connector.handle("tools/call", {"name": "resource_get",
                                                        "arguments": {"projectId": project, "ids": ["r"]}})

        expected = {"result": {"structuredContent": {"resources": ["α"]},
                               "content": [{"type": "image", "data": "YQ==", "mimeType": "image/png"}]}}
        self.assertEqual(resource("a"), expected)
        self.assertEqual(resource("b"), expected)
        self.assertEqual(resource("a"), expected)
        self.assertEqual(resource("a"), expected)
        self.assertEqual(self.calls, [
            ("tools/call", {"name": "list_projects", "arguments": {}}),
            ("tools/call", {"name": "open_project", "arguments": {"projectId": "a"}}),
            ("tools/call", {"name": "resource_get", "arguments": {"ids": ["r"]}}),
            ("tools/call", {"name": "open_project", "arguments": {"projectId": "b"}}),
            ("tools/call", {"name": "resource_get", "arguments": {"ids": ["r"]}}),
            ("tools/call", {"name": "open_project", "arguments": {"projectId": "a"}}),
            ("tools/call", {"name": "resource_get", "arguments": {"ids": ["r"]}}),
            ("tools/call", {"name": "resource_get", "arguments": {"ids": ["r"]}}),
        ])
        missing = self.connector.handle("tools/call", {"name": "resource_get"})
        self.assertEqual(missing["error"]["code"], -32602)
        self.assertEqual(len(self.calls), 8)

    def test_transport_failure_does_not_replay_and_native_error_is_retained(self):
        failed = self.connector.handle("tools/call", {"name": "execute",
                                                      "arguments": {"projectId": "a", "capabilityId": "cap"}})
        self.assertEqual(failed["error"]["code"], -32000)
        self.assertEqual(self.closed, 1)
        native = self.connector.handle("tools/call", {"name": "task_wait",
                                                      "arguments": {"projectId": "a", "taskId": "task"}})
        self.assertEqual(native, {"error": {"code": -32014, "message": "native error",
                                           "data": {"taskId": "task"}}})
        self.assertEqual([args["name"] for _, args in self.calls],
                         ["list_projects", "open_project", "execute",
                          "list_projects", "open_project", "task_wait"])

    def test_null_params_and_arguments_are_accepted(self):
        discovered = self.connector.handle("tools/list", None)
        self.assertEqual(len(discovered["result"]["tools"]), 2)
        listed = self.connector.handle("tools/call", {"name": "list_projects", "arguments": None})
        self.assertIn("result", listed)
        self.assertEqual(self.calls[-1], ("tools/call", {"name": "list_projects", "arguments": {}}))

    def test_reused_stale_session_reconnects_once_for_read_only_calls(self):
        self.assertIn("result", self.connector.handle("initialize", {"protocolVersion": "2025-06-18"}))
        failed_once = {"done": False}
        original_forward = self.forward

        def flaky_forward(method, params):
            if method == "tools/list" and not failed_once["done"]:
                failed_once["done"] = True
                raise ConnectionResetError("session expired after restart")
            return original_forward(method, params)

        self.connector.forward = flaky_forward
        recovered = self.connector.handle("tools/list", {})
        self.assertEqual(len(recovered["result"]["tools"]), 2)
        self.assertEqual(self.closed, 1)


if __name__ == "__main__":
    unittest.main()
