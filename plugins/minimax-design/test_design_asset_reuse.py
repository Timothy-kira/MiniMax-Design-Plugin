"""Exercise placement by reference through the compute tool's normal dispatcher."""

from contextlib import contextmanager
import unittest
from unittest.mock import patch

import design_bridge
import server


def place():
    return server.dispatch({"method": "tools/call", "params": {
        "name": "place_design_asset",
        "arguments": {"project_id": "project", "composition_id": "canvas",
                      "version_id": "ver_confirmed", "role": "参考图"},
    }})


class DesignAssetReuseTests(unittest.TestCase):
    def test_unknown_placement_retries_exactly_the_same_asset_without_import(self):
        requests = []

        @contextmanager
        def connect():
            def call(method, **arguments):
                if method == "open_project":
                    self.assertEqual(arguments, {"projectId": "project"})
                    return {"project": {}}
                if method == "resource_get":
                    self.assertEqual(arguments, {"versionId": "ver_confirmed"})
                    return {"resource": {"currentVersionId": "ver_confirmed"},
                            "version": {"id": "ver_confirmed"}}
                self.assertEqual(method, "deliver")
                requests.append(arguments)
                status = "unknown" if len(requests) == 1 else "completed"
                return {"delivery": {"status": status}}
            yield call

        with (patch.object(design_bridge, "connect", connect),
              patch.object(design_bridge, "DELIVERIES", design_bridge.DesignSession())):
            self.assertEqual(place()["structuredContent"]["delivery"]["status"], "unknown")
            self.assertEqual(place()["structuredContent"]["delivery"]["status"], "completed")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(requests[0]["sources"], [{"key": "asset", "versionId": "ver_confirmed"}])
        self.assertEqual(requests[0]["output"], {
            "resources": [{"key": "asset", "mode": "reuse"}],
            "composition": {"compositionId": "canvas", "placements": [{"key": "asset", "role": "参考图"}]},
        })

    def test_superseded_reference_is_never_placed(self):
        calls = []

        @contextmanager
        def connect():
            def call(method, **arguments):
                calls.append(method)
                if method == "open_project":
                    return {"project": {}}
                if method == "resource_get":
                    return {"resource": {"currentVersionId": "ver_newer"},
                            "version": {"id": "ver_confirmed"}}
                self.fail(f"Unexpected Design operation {method}")
            yield call

        with (patch.object(design_bridge, "connect", connect),
              patch.object(design_bridge, "DELIVERIES", design_bridge.DesignSession())):
            result = place()
        self.assertTrue(result["isError"])
        self.assertIn("no longer current", result["content"][0]["text"])
        self.assertEqual(calls, ["open_project", "resource_get"])


if __name__ == "__main__":
    unittest.main()
