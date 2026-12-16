import os
import tempfile
import unittest
from pathlib import Path

from mcp_hcl.path_safety import _junction_from_lstat, is_junction, linked


class PathSafetyTests(unittest.TestCase):
    def test_regular_and_missing_paths_are_not_linked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plain = root / "plain"
            plain.mkdir()
            self.assertFalse(is_junction(root))
            self.assertFalse(is_junction(plain))
            self.assertFalse(linked(plain))
            self.assertFalse(is_junction(root / "missing"))
            self.assertFalse(linked(root / "missing"))

    @unittest.skipUnless(os.name == "nt", "NTFS junctions are Windows-only")
    def test_junction_is_detected_by_public_check_and_python_311_fallback(self):
        from _winapi import CreateJunction

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            CreateJunction(str(target), str(link))
            try:
                self.assertTrue(is_junction(link))
                self.assertTrue(_junction_from_lstat(link))
                self.assertTrue(linked(link))
                self.assertFalse(is_junction(target))
                self.assertFalse(_junction_from_lstat(target))
            finally:
                os.rmdir(link)

    @unittest.skipUnless(os.name == "nt", "Windows symlink semantics are tested here")
    def test_symlink_is_linked_but_not_a_junction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.txt"
            target.write_text("x", encoding="utf-8")
            link = root / "link.txt"
            try:
                os.symlink(target, link)
            except OSError as exc:
                self.skipTest(f"symlink creation is not permitted: {exc}")
            try:
                self.assertTrue(link.is_symlink())
                self.assertTrue(linked(link))
                self.assertFalse(is_junction(link))
                self.assertFalse(_junction_from_lstat(link))
            finally:
                os.unlink(link)


if __name__ == "__main__":
    unittest.main()
