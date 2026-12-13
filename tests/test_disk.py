import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from main import DiskVisualizer, get_directory_size
from smartclean import actions, fsutil
from smartclean.models import CleanableItem, Risk


class DiskTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ("a", "b"):
            (self.root / name).write_bytes(b"abc")
        self.item = CleanableItem("test", "cache", str(self.root), 6,
                                  Risk.SAFE, "test", "", contents_only=True)
        self.log = self.enterContext(patch.object(actions, "_write_log"))

    def test_sizes(self):
        self.assertEqual(get_directory_size(str(self.root), {}), 6)
        self.assertEqual(fsutil.measure_path(str(self.root)), 6)

    def test_cancel_does_not_cache(self):
        cache = {}
        event = threading.Event()
        event.set()
        self.assertIsNone(get_directory_size(str(self.root), cache, cancel_event=event))
        self.assertEqual(cache, {})

    def test_cache_boundary(self):
        folder = str(self.root / "app")
        cache = {folder: 1, os.path.join(folder, "child"): 2, folder + "s": 3}
        DiskVisualizer.invalidate_cache(SimpleNamespace(size_cache=cache), folder)
        self.assertEqual(cache, {folder + "s": 3})

    def test_missing_folder(self):
        self.assertIsNone(DiskVisualizer.scan_directory(None, self.root / "missing"))

    def test_partial_cancel(self):
        event = threading.Event()
        with patch.object(fsutil, "remove_path", side_effect=lambda *a, **kw: event.set()):
            result = actions.delete_items([self.item], cancel_event=event)
        self.assertEqual((result.deleted, result.partial, result.freed), (0, 1, 3))
        self.assertTrue(self.log.call_args.args[0][0]["partial"])

    def test_recycle_failure_preserves_files(self):
        with patch.object(fsutil, "_try_recycle_bin", return_value=False):
            result = actions.delete_items([self.item])
        self.assertEqual(len(result.failed), 2)
        self.assertEqual(fsutil.measure_path(str(self.root)), 6)

    def test_guarded_targets(self):
        with patch.object(fsutil, "remove_path") as remove:
            self.item.risk = Risk.DANGER
            actions.delete_items([self.item])
            self.item.risk = Risk.SAFE
            with patch.object(fsutil, "is_link", return_value=True):
                actions.delete_items([self.item])
            remove.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_roots(self):
        self.assertTrue(actions._is_protected("C:\\"))
        self.assertTrue(actions._is_protected(r"\\server\share"))
