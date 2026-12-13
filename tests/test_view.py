import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from disk_view import OTHER, DiskView, chart_rows, percent
from main import DiskVisualizer


class ViewTests(unittest.TestCase):
    def test_grouping_keeps_total_and_indices(self):
        data = [("steamapps", 298700, 300)] + [(str(i), 19, i) for i in range(100)]
        rows = chart_rows(data, 300600, 10)
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0][2], 300)
        self.assertEqual(rows[-1][2], OTHER)
        self.assertEqual(sum(r[1] for r in rows), 300600)
        self.assertEqual(percent(rows[0][1], 300600), "99,4 %")
        self.assertEqual(percent(rows[1][1], 300600), "<0,1 %")

    def test_empty_items_are_preserved(self):
        items = [("empty", 0, 0)]
        self.assertEqual(chart_rows(items, 0, 10), items)
        self.assertEqual(percent(0, 0), "0,0 %")

    def test_hit_uses_real_angles(self):
        view = SimpleNamespace(left=400, right=900, cx=200, cy=200, radius=100,
                               top=100, step=42, chart=True, spans=(358, 2),
                               rows=[("main", 179, 7), ("other", 1, OTHER)])
        self.assertEqual(DiskView.hit(view, 199, 110), OTHER)
        self.assertEqual(DiskView.hit(view, 195, 110), 7)
        self.assertEqual(DiskView.hit(view, 450, 155), OTHER)
        self.assertIsNone(DiskView.hit(view, 200, 200))

    def test_other_is_never_used_as_negative_index(self):
        data = [("a", 2), ("b", 1), ("last", 0)]
        app = Mock(filtered_items=data, view=SimpleNamespace(items=data, rows=data[:2]))
        DiskVisualizer._activate(app, OTHER)
        app.navigate_to_item.assert_not_called()
        app.render_view.assert_called_once_with(offset=1)
        self.assertEqual(app.display_mode, "explorer")
