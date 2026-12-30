"""Exercise detached monitoring, interrupted batch recovery and cross-volume model staging."""
import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import controller
import runtime_remote
from test_remote import weights


def execute(source):
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        exec(source, {})
    return stdout.getvalue()


class ColabIOTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.job = Path(temp.name)

    def test_detached_log_pages_deliver_every_marker_before_exit(self):
        # The transport has a bounded stdout buffer. This burst exceeds that limit.
        lines = [f"H3COLAB {{\"phase\":\"sampling\",\"sequence\":{n}}}\n" for n in range(10000)]
        (self.job / "remote.log").write_bytes("".join(lines).encode())
        (self.job / "remote.exit").write_text("0")
        offset = 0
        received = []
        while True:
            page = execute(controller.detached_log_request(str(self.job), offset))
            self.assertLess(len(page), 262144)
            rows = page.splitlines(keepends=True)
            next_offset = int(rows[0].split(":")[1])
            self.assertGreater(next_offset, offset)
            offset = next_offset
            received.extend(line for line in rows if line.startswith("H3COLAB "))
            if "__H3_EXIT__:0\n" in rows:
                break
            self.assertIn("__H3_MORE__\n", rows)
        self.assertEqual(received, lines)

    def test_unfinished_line_and_unicode_survive_separate_polls(self):
        path = self.job / "remote.log"
        complete = "first line\n".encode()
        message = "H3COLAB 正在生成\n".encode()
        path.write_bytes(complete + message[:8])
        self.assertEqual(execute(controller.detached_log_request(str(self.job), 0)),
                         f"__H3_OFF__:{len(complete)}\nfirst line\n")
        with path.open("ab") as stream:
            stream.write(message[8:])
        self.assertIn(message.decode(), execute(controller.detached_log_request(str(self.job), len(complete))))
        path.write_bytes(b"last line")
        (self.job / "remote.exit").write_text("1")
        resumed = execute(controller.detached_log_request(str(self.job), len(complete) + len(message)))
        self.assertEqual(resumed, "__H3_OFF__:9\nlast line\n__H3_EXIT__:1\n")

    def test_recovery_reads_payloads_only_when_whole_batch_can_be_returned(self):
        def call(argv, timeout, *, stdin):
            return {"exit_code": 0, "stdout": execute(stdin)}
        first = self.job / "video-a.mp4"
        first.write_bytes(b"first")
        observed = []
        original_open = Path.open
        def track_open(path, *args, **kwargs):
            if path.suffix == ".mp4":
                observed.append(path)
            return original_open(path, *args, **kwargs)
        with patch.object(Path, "open", track_open):
            result = controller.probe_remote_preparation_or_outputs(call, "test", str(self.job), ["a", "b"])
        self.assertEqual(result, {"outputs": [], "can_resume": False})
        self.assertEqual(observed, [])
        second = self.job / "video-b.mp4"
        second.write_bytes(b"second")
        result = controller.probe_remote_preparation_or_outputs(call, "test", str(self.job), ["a", "b"])
        self.assertEqual(result["outputs"], [{"name": p.name, "size_bytes": p.stat().st_size,
                                              "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                                             for p in (first, second)])

    def test_cross_volume_upload_checks_copied_bytes_before_cache_promotion(self):
        shm = Path("/dev/shm")
        if not shm.is_dir() or shm.stat().st_dev == self.job.stat().st_dev:
            self.skipTest("requires a second local filesystem and POSIX model staging")
        with tempfile.TemporaryDirectory(dir=shm) as volume:
            cache = Path(volume)
            source = self.job / "input" / "model.safetensors"
            source.parent.mkdir()
            asset = weights(source) | {"path": "loras/model.safetensors", "upload_name": source.name}
            deadline = time.monotonic() + 15
            bad = asset | {"sha256": "0" * 64}
            with self.assertRaisesRegex(runtime_remote.RuntimeFailure, "SHA256"):
                runtime_remote.prepare_asset(bad, {}, cache, self.job, deadline)
            invalid_target = runtime_remote.asset_cache_path(cache, bad["sha256"])
            self.assertFalse(invalid_target.exists())
            self.assertFalse(invalid_target.with_suffix(".part").exists())
            runtime_remote.prepare_asset(asset, {}, cache, self.job, deadline)
            staged = self.job / "models" / asset["path"]
            self.assertEqual(staged.read_bytes(), source.read_bytes())
            self.assertEqual(staged.resolve(), runtime_remote.asset_cache_path(cache, asset["sha256"]))
