import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from smartclean.models import CleanableItem, Risk
from smartclean.rules import CleanRule
from smartclean.scanner import Scanner
from smartclean.ui_tab import SmartCleanerTab, matches


class CleanerTests(unittest.TestCase):
    def setUp(self):
        self.cache = CleanableItem("chrome", "Cache", "profile/Cache", 10 << 20,
                                   Risk.SAFE, "browser", "", extra={"rule_name": "Chrome"})
        self.other = CleanableItem("other", "Other", "other", 100, Risk.SAFE, "apps", "")

    def test_filter(self):
        self.assertTrue(matches(self.cache, "chrome", "Безопасно", 10 << 20))
        self.assertFalse(matches(self.cache, "", "Безопасно", 100 << 20))
        self.assertFalse(matches(self.cache, "", "Выбранные", 0))
        self.cache.can_delete = False
        self.assertTrue(matches(self.cache, "", "Только отчёт", 0))
        self.assertFalse(matches(self.cache, "", "Безопасно", 0))

    def test_selection_respects_filter(self):
        tab = Mock(scanning=False, items=[self.cache, self.other],
                   item_by_iid={"visible": self.cache})
        SmartCleanerTab.select_safe(tab)
        self.assertTrue(self.cache.selected)
        self.assertFalse(self.other.selected)
        self.other.selected = True
        self.other.risk = Risk.CAUTION
        SmartCleanerTab.select_safe(tab)
        self.assertTrue(self.other.selected)
        SmartCleanerTab.clear_selection(tab)
        self.assertFalse(any(item.selected for item in tab.items))

    @patch("smartclean.scanner.collect_installed_programs")
    def test_skip_inventory(self, inventory):
        Scanner([]).scan(include_orphans=False)
        inventory.assert_not_called()

    def test_offline_cache_requires_review(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "CacheStorage"
            folder.mkdir()
            (folder / "test").write_bytes(b"test")
            rule = CleanRule("browser", "Browser", "", Risk.SAFE, "cache", (str(folder),))
            result = Scanner([rule]).scan(include_orphans=False)
            self.assertEqual(result.items[0].risk, Risk.CAUTION)
            self.assertEqual(result.safe_size, 0)
