"""Exercise exact source selection, offline reuse and corrupt-download handling."""
from hashlib import sha256
import importlib.util
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


MODULE_PATH = (Path(__file__).parent / "plugins/minimax-design/skills/higgsfield-fight-scene"
               / "references/originals.py")
spec = importlib.util.spec_from_file_location("higgsfield_originals", MODULE_PATH)
originals = importlib.util.module_from_spec(spec)
spec.loader.exec_module(originals)


class OriginalLibraryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.storage = Path(temporary.name)
        self.kept = b"# Scene\r\n\r\nHold the frame.\r\n"
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("higgsfield-fight-scene/SKILL.md",
                             b"# Scene\r\n\r\nUnselected line.\r\nHold the frame.\r\n")
        self.payload = stream.getvalue()
        self.edition = {
            "version": "2.4", "url": "https://example.test/edition", "archive_sha256": sha256(self.payload).hexdigest(),
            "documents": {"SKILL.md": {"topic": "导读", "lines": [[1, 2], [4, 4]],
                                       "sha256": sha256(self.kept).hexdigest()}},
        }

    def test_restore_original_bytes_and_reuse_offline_across_hosts(self):
        with patch.object(originals, "fetch_archive", return_value=self.payload) as fetch:
            root = originals.open_library(self.edition, self.storage)
            self.assertEqual((root / "SKILL.md").read_bytes(), self.kept)
            (root / "目录.md").unlink()
            self.assertEqual(originals.open_library(self.edition, self.storage), root)
            self.assertIn("[导读](SKILL.md)", (root / "目录.md").read_text(encoding="utf-8"))
            fetch.assert_called_once_with(self.edition["url"])
            (root / "SKILL.md").write_bytes(b"partial")
            originals.open_library(self.edition, self.storage)
            self.assertEqual((root / "SKILL.md").read_bytes(), self.kept)
            self.assertEqual(fetch.call_count, 2)

    def test_verification_failure_publishes_no_documents(self):
        with patch.object(originals, "fetch_archive", return_value=b"wrong edition"):
            with self.assertRaisesRegex(ValueError, "archive differs"):
                originals.open_library(self.edition, self.storage)
        self.edition["documents"]["SKILL.md"]["lines"] = [[1, 4]]
        with patch.object(originals, "fetch_archive", return_value=self.payload):
            with self.assertRaisesRegex(ValueError, "Passage checksum"):
                originals.open_library(self.edition, self.storage)
        self.assertEqual(list(self.storage.iterdir()), [])
