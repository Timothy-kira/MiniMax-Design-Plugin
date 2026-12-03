"""Search through the public tools, including explicit project selection and inventory refresh."""
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
import tempfile
import sqlite3
import io
import json
import threading
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import controller
import design_bridge
import local_assets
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
            (folder / "other" / "海洋馆").mkdir(parents=True)
            (folder / ".hilo").mkdir()
            for name in ("11%_A.mp4", "11%_B.PNG", "other/11%_B.PNG", "other/海洋馆/11%_B.PNG", "11xx.mkv",
                         ".hilo/11%_C.png", "ignore.bin"):
                (folder / name).write_bytes(b"123")

            def query(**args):
                return tool("find_local_assets", root=str(folder), prefix="11%_", limit=2, **args)

            first = query()
            second = query(cursor=first["nextCursor"])
            self.assertEqual([Path(i["path"]).relative_to(folder).as_posix() for i in first["items"] + second["items"]],
                             ["11%_A.mp4", "11%_B.PNG", "other/11%_B.PNG", "other/海洋馆/11%_B.PNG"])
            self.assertIsNone(second["nextCursor"])
            (folder / "11%_A.mp4").unlink()
            (folder / "11%_New.jpg").write_bytes(b"123456")
            self.assertEqual(query(), first)
            self.assertNotEqual(query(refresh=True)["items"], first["items"])
            with self.assertRaisesRegex(ValueError, "start again"):
                query(cursor=first["nextCursor"])

    def test_budget_and_timeout_preserve_existing_snapshot_and_cursor(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(controller, "ROOT", Path(tmp) / "state"):
            root = Path(tmp) / "clips"
            root.mkdir()
            for i in range(4):
                (root / f"{i}.mp4").touch()
            args = dict(root=str(root), limit=2)
            first = tool("find_local_assets", **args)
            self.assertFalse(first["refresh_recommended"])
            self.assertIsNotNone(first["scanned_at"])
            (root / "4.mp4").touch()
            with self.assertRaisesRegex(ValueError, "max_entries"):
                tool("find_local_assets", **args, refresh=True, max_entries=2)
            with patch.object(local_assets.time, "monotonic", side_effect=[0, 2]):
                with self.assertRaisesRegex(ValueError, "scan_timeout_seconds"):
                    tool("find_local_assets", **args, refresh=True, scan_timeout_seconds=1)
            second = tool("find_local_assets", **args, cursor=first["nextCursor"])
            self.assertEqual([Path(item["path"]).name for item in second["items"]], ["2.mp4", "3.mp4"])
            self.assertIsNone(second["nextCursor"])
            self.assertEqual(first, tool("find_local_assets", **args))
            self.assertEqual(len(tool("find_local_assets", root=str(root), refresh=True, max_entries=5)["items"]), 5)

    def test_old_cursor_still_reads_and_clear_reclaims_only_the_selected_root(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(controller, "ROOT", Path(tmp) / "state"):
            root = Path(tmp) / "assets"
            root.mkdir()
            other = Path(tmp) / "other"
            other.mkdir()
            for i in range(180):
                (root / f"{i:04d}-sample.png").touch()
            asset = other / "unique.mp4"
            asset.touch()
            args = dict(root=str(root), limit=1)
            old = tool("find_local_assets", **args)
            _, index = local_assets.index_location(str(root))
            # A v0.1.39 database has the same snapshot and cursor, without a scan date.
            with closing(sqlite3.connect(index)) as db, db:
                db.execute("DROP TABLE scan_info")
            legacy_page = tool("find_local_assets", **args, cursor=old["nextCursor"])
            self.assertTrue(legacy_page["refresh_recommended"])
            self.assertIsNone(legacy_page["scanned_at"])
            first = tool("find_local_assets", root=str(other))
            with patch.object(local_assets.time, "time", return_value=time.time() + 86401):
                self.assertTrue(tool("find_local_assets", root=str(other))["refresh_recommended"])
            result = tool("clear_local_asset_index", root=str(root))
            self.assertTrue(result["cleared"])
            self.assertGreater(result["reclaimed_bytes"], 0)
            self.assertEqual(len(list(root.glob("*.png"))), 180)
            self.assertEqual(tool("find_local_assets", root=str(other)), first)
            with self.assertRaisesRegex(ValueError, "start again"):
                tool("find_local_assets", **args, cursor=old["nextCursor"])
            self.assertEqual(tool("find_local_assets", **args)["items"], old["items"])

    def test_status_uses_its_own_queue_during_two_inventory_requests(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(controller, "ROOT", Path(tmp) / "state"):
            root = Path(tmp) / "clips"
            root.mkdir()
            (root / "example.mp4").touch()
            job = controller.ROOT / "jobs" / ("h3-" + "9" * 24)
            controller.save(job / "status.json", {"phase": "running"})
            started, status_answered = threading.Event(), threading.Event()
            original_records = local_assets.records

            def slow_records(*args):
                started.set()
                if not status_answered.wait(3):
                    raise RuntimeError("Independent status queue was blocked")
                yield from original_records(*args)

            def messages():
                for i, (name, args) in enumerate([
                    ("find_local_assets", {"root": str(root), "refresh": True}),
                    ("find_local_assets", {"root": str(root), "refresh": True}),
                    ("video_status", {"job_id": job.name}),
                ]):
                    if i == 2:
                        self.assertTrue(started.wait(3))
                    yield json.dumps({"id": i, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}}).encode() + b"\n"

            class Output(io.BytesIO):
                def write(self, data):
                    if json.loads(data)["id"] == 2:
                        status_answered.set()
                    return super().write(data)

            output = Output()
            with (patch.object(local_assets, "records", slow_records),
                  patch.object(controller, "check_cli_update_on_startup"),
                  patch.object(server.sys, "stdin", SimpleNamespace(buffer=messages())),
                  patch.object(server.sys, "stdout", SimpleNamespace(buffer=output))):
                server.main()
            replies = list(map(json.loads, output.getvalue().splitlines()))
            self.assertEqual(replies[0]["id"], 2)
            self.assertTrue(all("structuredContent" in r["result"] for r in replies))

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
