"""Check that the installer archives the complete bundled author edition."""
from pathlib import Path
import unittest

from install_hosts import PLUGIN, archive, read_package, unzip


class OriginalLibraryTests(unittest.TestCase):
    def test_archives_the_complete_higgsfield_v24_skill(self):
        root = Path(__file__).parent / PLUGIN
        directory = root / "skills/higgsfield-fight-scene"
        originals = {path.relative_to(root).as_posix(): path.read_bytes()
                     for path in directory.rglob("*.md")}
        self.assertEqual(len(originals), 56)
        release = unzip(archive(read_package(root)))
        self.assertEqual({name: release.get(name) for name in originals}, originals)


if __name__ == "__main__":
    unittest.main()
