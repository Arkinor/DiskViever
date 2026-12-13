"""Диаграмма и прокручиваемый список для вкладки дисков."""

import math
import os
import tkinter as tk
from tkinter import font, ttk

from PIL import Image, ImageDraw, ImageTk

import theme

COLORS = ("#55c9ee", "#887cf5", "#48d4ad", "#ffb563", "#ee779a",
          "#679eff", "#c998f7", "#b3d56c", "#e4d27c", "#81b8be")
OTHER = -1


def get_readable_size(num_bytes):
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ")
    value = float(num_bytes)
    for unit in units:
        if abs(value) < 1024.0:
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} ЭБ"


def percent(size, total):
    value = 100 * size / total if total else 0
    if 0 < value < 0.1:
        return "<0,1 %"
    if 99.95 <= value < 100:
        return ">99,9 %"
    return f"{value:.1f} %".replace(".", ",")


def chart_rows(ranked, total, limit):
    """Сохраняем исходные индексы. У сводной строки нет пути на диске."""
    if len(ranked) <= limit:
        return ranked
    rows = ranked[:limit - 1]
    rest = total - sum(size for _, size, _ in rows)
    rows.append((f"Остальные ({len(ranked) - len(rows):,})".replace(",", " "), rest, OTHER))
    return rows


def ring_image(radius, spans, colors):
    # Сглаживание только при смене данных или размера окна.
    edge = radius * 4
    image = Image.new("RGB", (edge, edge), theme.BACKGROUND_COLOR)
    draw = ImageDraw.Draw(image)
    box = (0, 0, edge - 1, edge - 1)
    draw.ellipse(box, fill=theme.BACKGROUND_PANEL_COLOR_3)
    start = -90
    for span, color in zip(spans, colors):
        if span > 0:
            draw.pieslice(box, start, start + span, fill=color)
        start += span
    gap = round(edge * 0.17)
    draw.ellipse((gap, gap, edge - 1 - gap, edge - 1 - gap), fill=theme.BACKGROUND_COLOR)
    return image.resize((radius * 2, radius * 2), Image.Resampling.LANCZOS)


class DiskView(tk.Frame):
    def __init__(self, parent, activate, context, toggle):
        super().__init__(parent, bg=theme.BACKGROUND_COLOR)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0,
                                bg=theme.BACKGROUND_COLOR, width=1, height=1)
        self.scroll = ttk.Scrollbar(self, command=self._scroll)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.normal = font.Font(self, font=("Segoe UI", 10))
        self.strong = font.Font(self, font=("Segoe UI", 10, "bold"))
        self.row_min = max(29, self.normal.metrics("linespace") + 10)
        self.items = None
        self.ranked = []
        self.rows = []
        self.total = self.offset = 0
        self.chart = True
        self.by_size = True
        self.hover = None
        self.pending = None
        self.image_key = None
        self.canvas.bind("<Configure>", lambda e: self._schedule())
        self.canvas.bind("<Motion>", lambda e: self.highlight(self.hit(e.x, e.y)))
        self.canvas.bind("<Leave>", lambda e: self.highlight(None))
        self.canvas.bind("<Button-1>", lambda e: activate(self.hit(e.x, e.y)))
        self.canvas.bind("<Button-2>", lambda e: toggle())
        self.canvas.bind("<Button-3>", lambda e: context(self.hit(e.x, e.y)))
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-4>", self._wheel)
        self.canvas.bind("<Button-5>", self._wheel)

    def display(self, items, chart, by_size, offset=0):
        if items is not self.items:
            self.items = items
            self.ranked = [(name, size, i) for i, (name, size) in enumerate(items)]
            self.total = sum(size for _, size in items)
            self.ranked.sort(key=lambda row: row[1], reverse=True)
            self.alphabetical = None
        self.chart, self.by_size = chart, by_size
        self.offset = offset
        if not chart and not by_size and self.alphabetical is None:
            self.alphabetical = sorted(self.ranked, key=lambda row: row[0].casefold())
        if chart:
            self.scroll.pack_forget()
        elif not self.scroll.winfo_manager():
            self.scroll.pack(side=tk.RIGHT, fill=tk.Y, before=self.canvas)
        self.draw()

    def _schedule(self):
        if self.pending is None:
            self.pending = self.after(16, self.draw)

    def _wheel(self, event):
        if self.chart:
            return
        delta = getattr(event, "delta", 0)
        ticks = max(1, abs(delta) // 120)
        up = delta > 0 or getattr(event, "num", None) == 4
        self._scroll("scroll", -3 * ticks if up else 3 * ticks, "units")

    def _scroll(self, action, amount, unit=None):
        if self.chart or not self.rows:
            return
        if action == "moveto":
            offset = round(float(amount) * len(self.ranked))
        else:
            offset = self.offset + int(amount) * (len(self.rows) if unit == "pages" else 1)
        offset = min(max(0, offset), len(self.ranked) - len(self.rows))
        if self.offset != offset:
            self.offset = offset
            self._schedule()

    def _text(self, x, y, text, color=theme.TEXT_COLOR_MAIN, anchor="w", style=None):
        return self.canvas.create_text(x, y, text=text, fill=color, anchor=anchor,
                                       font=style or self.normal)

    def _fit(self, name, width):
        if self.strong.measure(name) <= width:
            return name
        lo, hi = 0, len(name)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.strong.measure(name[:mid] + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return name[:lo] + "…"

    def draw(self):
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None
        c = self.canvas
        w, h = c.winfo_width(), c.winfo_height()
        c.delete("all")
        c.configure(cursor="")
        self.hover = None
        self.rows = []
        if w < 100 or h < 180:
            return
        if not self.ranked:
            self._text(w / 2, h / 2, "Нет элементов для отображения",
                       theme.TEXT_COLOR_DIM, "center", theme.FONT_TITLE)
            self.scroll.set(0, 1)
            return
        count = len(self.ranked)
        self.right = w - 34
        self.left = int(w * .44) if self.chart else 34
        if self.chart:
            limit = max(3, min(len(COLORS), (h - 110) // max(40, self.row_min + 8)))
            self.rows = chart_rows(self.ranked, self.total, limit)
            if not self.by_size:
                self.rows = sorted(self.rows, key=lambda r: (r[2] == OTHER, r[0].casefold()))
            self.step = min(58, (h - 100) // max(5, len(self.rows)))
            self.top = (h - len(self.rows) * self.step) // 2 + 5
            self.cx, self.cy = self.left // 2, h // 2
            self.radius = int(min(self.left * .40, h * .37))
            self.spans = tuple(360 * size / self.total if self.total else 0
                               for _, size, _ in self.rows)
            colors = [theme.TEXT_COLOR_DIM if i == OTHER else COLORS[n]
                      for n, (_, _, i) in enumerate(self.rows)]
            key = self.radius, self.spans, tuple(colors)
            if key != self.image_key:
                self.ring = ImageTk.PhotoImage(ring_image(*key), master=c)
                self.image_key = key
            c.create_image(self.cx, self.cy, image=self.ring)
            self.center_size = self._text(self.cx, self.cy - 10, get_readable_size(self.total),
                                          anchor="center", style=("Segoe UI", 18, "bold"))
            self.center_name = self._text(self.cx, self.cy + 20, f"Элементов: {count}",
                                          theme.TEXT_COLOR_DIM, "center")

        else:
            self.top, self.step = 48, self.row_min
            capacity = max(1, (h - self.top - 32) // self.step)
            self.offset = max(0, min(self.offset, count - capacity))
            ordered = self.ranked if self.by_size else self.alphabetical
            self.rows = ordered[self.offset:self.offset + capacity]
            end = self.offset + len(self.rows)
            self.scroll.set(self.offset / count, end / count)
            self.hint = f"{self.offset + 1}–{end} из {count}   ·   {get_readable_size(self.total)}"
            colors = [theme.ACCENT_COLOR] * len(self.rows)

        x, right = self.left, self.right
        size_x = right - max(95, self.strong.measure(">99,9 %") + 24)
        name_end = size_x - max(120, self.strong.measure("1023.9 ГБ") + 28)
        if not self.chart:
            name_end = min(name_end, w * .50)
        heading = "Крупнейшие элементы" if self.chart and len(self.rows) < count else "Имя"
        for xpos, title, anchor in ((x + 10, heading, "w"), (size_x, "Размер", "e"), (right, "Доля", "e")):
            self._text(xpos, self.top - 23, title, theme.TEXT_COLOR_DIM, anchor, theme.FONT_UI_BOLD)
        self.bands = {}
        for n, (name, size, index) in enumerate(self.rows):
            y = self.top + n * self.step
            mid = y + self.step // 2
            color = colors[n]
            bg = theme.BACKGROUND_COLOR if n % 2 == 0 else "#131b2b"
            band = c.create_rectangle(x, y, right + 12, y + self.step, fill=bg, outline="")
            self.bands[index] = (band, bg, n, color)
            c.create_rectangle(x + 10, mid - 6, x + 15, mid + 6, fill=color, outline="")
            label = self._fit(name, name_end - x - 34)
            self._text(x + 27, mid, label, color if index == OTHER else theme.TEXT_COLOR_MAIN,
                       style=self.strong if name.endswith(os.sep) or index == OTHER else self.normal)
            self._text(size_x, mid, get_readable_size(size), anchor="e")
            self._text(right, mid, percent(size, self.total), theme.TEXT_COLOR_DIM, "e")
            if not self.chart:
                bar_end = size_x - 135
                c.create_rectangle(name_end, mid - 3, bar_end, mid + 3,
                                   fill=theme.BACKGROUND_PANEL_COLOR_2, outline="")
                if self.total and size:
                    c.create_rectangle(name_end, mid - 3, name_end + (bar_end - name_end) * size / self.total,
                                       mid + 3, fill=color, outline="")
        if self.chart:
            self.hint = ("Нажмите «Остальные», чтобы открыть список" if self.rows[-1][2] == OTHER
                         else "Наведите на строку или сектор")
        self.detail = self._text(34, h - 17, self.hint, theme.TEXT_COLOR_DIM, style=theme.FONT_UI)

    def hit(self, x, y):
        if not self.rows:
            return None
        if self.left <= x <= self.right + 12:
            n = int((y - self.top) // self.step)
            if 0 <= n < len(self.rows):
                return self.rows[n][2]
        if self.chart:
            dx, dy = x - self.cx, y - self.cy
            if self.radius * .66 <= math.hypot(dx, dy) <= self.radius:
                angle = (math.degrees(math.atan2(dy, dx)) + 90) % 360
                for span, row in zip(self.spans, self.rows):
                    if angle < span:
                        return row[2]
                    angle -= span
        return None

    def highlight(self, index):
        if index == self.hover:
            return
        c = self.canvas
        if self.hover is not None:
            band, bg, _, _ = self.bands[self.hover]
            c.itemconfigure(band, fill=bg)
        self.hover = index
        c.configure(cursor="hand2" if index is not None else "")
        c.delete("outline")
        if index is not None:
            band, _, n, color = self.bands[index]
            c.itemconfigure(band, fill=theme.HOVER_BG_EXPLORER)
        detail = self.hint
        if index is not None and index != OTHER:
            detail = self._fit(self.rows[n][0], self.right - 34)
        c.itemconfigure(self.detail, text=detail)
        if not self.chart:
            return
        name, size = f"Элементов: {len(self.ranked)}", self.total
        if index is not None:
            name, size, _ = self.rows[n]
            name = self._fit(name, self.radius * 1.12)
            r = self.radius + 5
            if self.spans[n]:
                c.create_arc(self.cx - r, self.cy - r, self.cx + r, self.cy + r,
                             start=90 - sum(self.spans[:n]), extent=-min(359.99, self.spans[n]),
                             style=tk.ARC, outline=color, width=3, tags="outline")
        c.itemconfigure(self.center_size, text=get_readable_size(size))
        c.itemconfigure(self.center_name, text=name)
