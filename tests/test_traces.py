import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from smartclean.actions import delete_items
from smartclean.models import Risk
from smartclean.traces import TraceQuery, TraceScanner


class TraceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.docs = self.root / "Documents"
        self.steam = self.root / "Steam"
        self.enterContext(patch("smartclean.traces.search_roots",
                                return_value=[(self.docs, "Документы", 3)]))
        self.enterContext(patch("smartclean.traces.steam_libraries",
                                return_value=[str(self.steam)]))
        self.enterContext(patch("smartclean.actions._write_log"))
        self.remove = self.enterContext(patch("smartclean.fsutil.remove_path"))

    def file(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        return path

    def scan(self, title="Example Game", **kwargs):
        result = TraceScanner(TraceQuery(title, **kwargs)).scan()
        self.assertEqual(result.errors, 0)
        return result.items

    def test_separate_saves_and_configs(self):
        save = self.file("Documents/My Games/ExampleGame/Saved/SaveGames/one.sav")
        config = self.file("Documents/My Games/ExampleGame/Saved/Config/input.ini")
        self.file("Documents/My Games/Other Game/save.sav")
        items = self.scan()
        self.assertEqual({i.category for i in items}, {"Сохранения", "Настройки и данные"})
        self.assertTrue(all(i.risk is Risk.CAUTION and not i.selected for i in items))
        self.assertEqual(sum(i.size for i in items), 8)
        chosen = next(i for i in items if i.category == "Настройки и данные")
        self.assertEqual(delete_items([chosen]).deleted, 1)
        self.remove.assert_called_once_with(str(config.parent), use_recycle_bin=True)
        self.assertTrue(save.exists())

    def test_whole_folder_and_changed_child(self):
        path = self.file("Documents/ExampleGame/subfolder/file.ini")
        items = self.scan(split=False)
        self.assertEqual(items[0].path, str(path.parent.parent))
        path.write_bytes(b"new contents")
        self.assertEqual(len(delete_items(items).failed), 1)
        self.remove.assert_not_called()

    def test_alias_and_empty_folder(self):
        folder = self.docs / "Publisher" / "ДругойПроект"
        folder.mkdir(parents=True)
        items = self.scan("Example; Другой проект", extra_folder=str(self.docs))
        self.assertEqual([i.path for i in items], [str(folder)])

    def test_steam_id_without_install(self):
        path = self.file("Steam/userdata/456/123/remote/one.sav")
        self.file("Steam/userdata/456/999/remote/one.sav")
        self.assertEqual([i.path for i in self.scan("", steam_id="123")], [str(path.parent)])

    def test_steam_manifest(self):
        self.file("Steam/steamapps/appmanifest_123.acf").write_text('"name" "Example Game"')
        path = self.file("Steam/steamapps/shadercache/123/data.bin")
        self.assertEqual(self.scan()[0].path, str(path))

    def test_steam_id_resolves_install_name(self):
        self.file("Steam/steamapps/appmanifest_123.acf").write_text(
            '"name" "Example Game" "installdir" "ProjectX"')
        path = self.file("Documents/ProjectX/config.ini")
        self.assertEqual(self.scan("", steam_id="123")[0].path, str(path))

    def test_protect_program_folder(self):
        self.file("Documents/ExampleGame/bin/game.exe")
        items = self.scan(split=False)
        self.assertFalse(items[0].can_delete)
        delete_items(items)
        self.remove.assert_not_called()

    def test_reject_invalid_queries(self):
        for title, app_id in [("", ""), ("*", ""), ("Game", "../999")]:
            with self.assertRaises(ValueError):
                TraceQuery(title, app_id)

    def test_inaccessible_root(self):
        save = self.file("Documents/ExampleGame/one.sav")
        blocked = self.root / "blocked"
        original = Path.is_dir

        def check(path):
            if path == blocked:
                raise PermissionError
            return original(path)

        roots = [(blocked, "blocked", 1), (self.docs, "docs", 2)]
        with patch("smartclean.traces.search_roots", return_value=roots), patch.object(Path, "is_dir", check):
            result = TraceScanner(TraceQuery("Example Game")).scan()
        self.assertEqual(result.errors, 1)
        self.assertEqual(result.items[0].path, str(save))

    def test_cancel(self):
        event = threading.Event()
        event.set()
        self.file("Documents/ExampleGame/save.sav")
        self.assertFalse(TraceScanner(TraceQuery("Example Game")).scan(cancel_event=event).items)
