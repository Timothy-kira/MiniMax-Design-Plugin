"""Search through the public tools, including explicit project selection and inventory refresh."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import controller
import design_bridge
import server


def tool(tool_name, **arguments):
    result = server.dispatch({"method": "tools/call", "params": {"name": tool_name, "arguments": arguments}})
    if result.get("isError"):
        raise ValueError(result["content"][0]["text"])
    return result["structuredContent"]


class AssetSearchTests(unittest.TestCase):
    def test_local_inventory_pages_are_stable_until_refresh(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(controller, "ROOT", Path(tmp) / "state"):
            folder = Path(tmp) / "assets"
            (folder / "other").mkdir(parents=True)
            (folder / ".hilo").mkdir()
            for name in ("11%_A.mp4", "11%_B.PNG", "other/11%_B.PNG", "11xx.mkv",
                         ".hilo/11%_C.png", "ignore.bin"):
                (folder / name).write_bytes(b"123")

            def query(**args):
                return tool("find_local_assets", root=str(folder), prefix="11%_", limit=2, **args)

            first = query()
            second = query(cursor=first["nextCursor"])
            self.assertEqual([Path(i["path"]).relative_to(folder).as_posix() for i in first["items"] + second["items"]],
                             ["11%_A.mp4", "11%_B.PNG", "other/11%_B.PNG"])
            self.assertIsNone(second["nextCursor"])
            (folder / "11%_A.mp4").unlink()
            (folder / "11%_New.jpg").write_bytes(b"123456")
            self.assertEqual(query(), first)
            self.assertNotEqual(query(refresh=True)["items"], first["items"])
            with self.assertRaisesRegex(ValueError, "start again"):
                query(cursor=first["nextCursor"])

    def test_design_read_session_recovers_and_reopens_correct_project(self):
        calls = []
        connections = []
        fail_once = [True]

        @contextmanager
        def connect():
            number = len(connections)
            connections.append(number)
            def call(name, **args):
                calls.append((number, name, args))
                if name == "composition_search" and fail_once:
                    fail_once.pop()
                    raise ConnectionResetError("app restarted")
                if name == "open_project" and args["projectId"] == "closed":
                    raise RuntimeError("PROJECT_NOT_OPEN")
                return {"items": [], "nextCursor": None}
            yield call

        reads = design_bridge.ReadSession()
        with patch.object(design_bridge, "connect", connect), patch.object(design_bridge, "READS", reads):
            self.addCleanup(reads.close)
            tool("design_asset_search", project_id="first", text="鲸鲨", cursor="abc")
            tool("design_asset_search", project_id="first", type="character")
            tool("find_design_tasks", project_id="second", limit=2, cursor="xyz", status=["completed"],
                 operation=["generate_video"], resource_id="r", composition_id="c")
            with self.assertRaisesRegex(ValueError, "PROJECT_NOT_OPEN"):
                tool("design_asset_search", project_id="closed")
            tool("design_asset_search", project_id="second")
            with self.assertRaisesRegex(ValueError, "project ID"):
                tool("design_asset_search", project_id=None)
        self.assertEqual([args["projectId"] for _, n, args in calls if n == "open_project"],
                         ["first", "first", "second", "closed", "second"])
        self.assertEqual([i for i, n, args in calls if n == "composition_search" and args.get("cursor") == "abc"], [0, 1])
        self.assertEqual(next(args["query"] for _, n, args in calls if n == "task_query"),
                         {"limit": 2, "status": ["completed"], "operation": ["generate_video"],
                          "resourceId": "r", "compositionId": "c", "cursor": "xyz"})

    def test_large_delivery_reports_local_file_before_opening_design(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(controller, "ROOT", Path(tmp)):
            jid = "h3-" + "a" * 24
            job = Path(tmp) / "jobs" / jid
            job.mkdir(parents=True)
            path = job / "video.mp4"
            with path.open("wb") as file:
                file.truncate(50 * 1024 * 1024 + 1)
            controller.save(job / "artifact.json", {"size_bytes": path.stat().st_size, "sha256": sha256().hexdigest()})
            with patch.object(design_bridge, "connect", side_effect=AssertionError("delivery attempted")):
                with self.assertRaisesRegex(ValueError, "50 MiB") as raised:
                    tool("deliver_video_to_design", job_id=jid, project_id="p", composition_id="c", name="final")
            self.assertIn(str(path), str(raised.exception))
