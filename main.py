import csv
import heapq
import os
import platform
import queue
import subprocess
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

import psutil

from disk_view import DiskView, OTHER, get_readable_size
import theme
import ui_kit
from smartclean.fsutil import is_link
from smartclean.ui_tab import SmartCleanerTab

# ---------- Цвета (из theme.py) ----------

BACKGROUND_COLOR = theme.BACKGROUND_COLOR
BACKGROUND_PANEL_COLOR = theme.BACKGROUND_PANEL_COLOR
BACKGROUND_PANEL_COLOR_2 = theme.BACKGROUND_PANEL_COLOR_2
BACKGROUND_PANEL_COLOR_3 = theme.BACKGROUND_PANEL_COLOR_3
TEXT_COLOR_MAIN = theme.TEXT_COLOR_MAIN
TEXT_COLOR_DIM = theme.TEXT_COLOR_DIM
TEXT_COLOR_DIM_2 = theme.TEXT_COLOR_DIM_2
ACCENT_COLOR = theme.ACCENT_COLOR

TOP_FILES_COUNT = 100
AUTO_REFRESH_INTERVAL_MS = 4000
FOOTER_HEIGHT = 34
AUTO_REFRESH_MAX_ITEMS = 1500
SEARCH_RENDER_DELAY_MS = 120


def get_directory_size(path, cache, progress_cb=None, cancel_event=None):
    """Рекурсивно считает размер каталога с защитой от symlink-петель.

    progress_cb(current_dir, files_seen, bytes_seen) вызывается не чаще,
    чем раз в 0.2 с. При отмене возвращает None, чтобы не кэшировать
    частичный результат.
    """
    if path in cache:
        return cache[path]

    total_size = 0
    file_count = 0
    stack = [path]
    if is_link(path):
        return 0
    last_progress = 0.0

    while stack:
        if cancel_event is not None and cancel_event.is_set():
            return None
        current_item = stack.pop()
        if progress_cb is not None:
            now = time.monotonic()
            if now - last_progress >= 0.2:
                last_progress = now
                try:
                    progress_cb(current_item, file_count, total_size)
                except Exception:
                    progress_cb = None
        try:
            with os.scandir(current_item) as iterator:
                for entry in iterator:
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if is_link(entry):
                                continue
                            stack.append(entry.path)
                        else:
                            total_size += entry.stat(follow_symlinks=False).st_size
                            file_count += 1
                    except OSError:
                        continue
        except OSError:
            continue

    cache[path] = total_size
    return total_size


def get_all_mount_points():
    """
    Возвращает список точек монтирования всех физических дисков,
    которые видны через psutil.disk_partitions.
    """
    mounts = []
    seen = set()
    for partition in psutil.disk_partitions(all=False):
        mount = partition.mountpoint
        # Пропускаем дубликаты и псевдо-ФС
        if mount in seen:
            continue
        if platform.system() == "Windows":
            # На Windows оставляем только реальные диски
            if "cdrom" in partition.opts or partition.fstype == "":
                continue
        else:
            # На Linux/macOS пропускаем системные псевдо-ФС
            if partition.fstype in ("", "tmpfs", "devtmpfs", "squashfs", "overlay", "proc", "sysfs"):
                continue
        seen.add(mount)
        mounts.append(mount)
    return mounts


def reveal_in_os(filepath):
    """Открывает файловый менеджер ОС и выделяет указанный файл или папку."""
    try:
        filepath = os.path.normpath(os.path.abspath(filepath))
    except Exception:
        return
    system = platform.system()
    try:
        if system == "Windows":
            if os.path.isdir(filepath):
                subprocess.Popen(f'explorer "{filepath}"', shell=True)
            else:
                subprocess.Popen(f'explorer /select,"{filepath}"', shell=True)
        elif system == "Darwin":
            if os.path.exists(filepath):
                subprocess.Popen(['open', '-R', filepath])
            else:
                parent = os.path.dirname(filepath)
                while parent and not os.path.exists(parent):
                    parent = os.path.dirname(parent)
                if parent:
                    subprocess.Popen(['open', parent])
        else:
            # Linux / BSD
            target_dir = filepath if os.path.isdir(filepath) else os.path.dirname(filepath)
            if not target_dir:
                target_dir = filepath
            if os.path.isfile(filepath):
                # Пробуем выделить файл через DBus (Nautilus, Dolphin, Nemo)
                try:
                    subprocess.Popen([
                        'dbus-send', '--session',
                        '--dest=org.freedesktop.FileManager1',
                        '--type=method_call',
                        '/org/freedesktop/FileManager1',
                        'org.freedesktop.FileManager1.ShowItems',
                        f'array:string:file://{filepath}', 'string:',
                    ])
                    return
                except (FileNotFoundError, OSError):
                    pass
            subprocess.Popen(['xdg-open', target_dir])
    except Exception as error:
        print(f"reveal_in_os error: {error}")


class DiskVisualizer(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("DiskViever — Анализ дискового пространства")

        try:
            self.state("zoomed")
        except tk.TclError:
            try:
                self.attributes("-zoomed", True)
            except tk.TclError:
                self.attributes("-fullscreen", True)

        icon = Path(__file__).with_name("assets") / "disk.ico"
        if os.name == "nt" and icon.is_file():
            self.iconbitmap(default=str(icon))

        self.minsize(1000, 700)
        self.configure(bg=BACKGROUND_COLOR)

        # --- Состояние ---
        self.current_path = None
        self.current_items = []
        self.filtered_items = []
        self.history = []
        self.display_mode = "chart"
        self.sort_by_size = True
        self.size_cache = {}
        self.scan_token = 0
        self._scan_cancel = threading.Event()
        self._render_job = None

        # --- Индикатор занятости ---
        self.busy = False
        self.busy_text = ""
        self._status_queue = queue.Queue(maxsize=1)
        self._poll_job = None

        # --- Автообновление ---
        self.auto_refresh_var = tk.BooleanVar(value=True)
        self._auto_job = None
        self._current_dir_mtime = None

        # --- Контекстное меню ---
        self.context_menu = tk.Menu(
            self, tearoff=0, bg=BACKGROUND_PANEL_COLOR_2, fg=TEXT_COLOR_MAIN,
            activebackground=ACCENT_COLOR, activeforeground=BACKGROUND_COLOR,
            relief=tk.FLAT, font=("Segoe UI", 9),
        )

        self._configure_notebook_style()

        # --- Вкладки ---
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.viz_frame = tk.Frame(self.notebook, bg=BACKGROUND_COLOR)
        self.notebook.add(self.viz_frame, text="  Диски  ")

        self.cleaner_tab = SmartCleanerTab(self.notebook)
        self.notebook.add(self.cleaner_tab, text="  Очистка  ")

        self.create_ui()
        self.load_disks_async()

        self.bind("<Escape>", lambda e: self._shortcut(self.go_home))

        self._auto_job = self.after(AUTO_REFRESH_INTERVAL_MS, self._auto_refresh_tick)

    def _configure_notebook_style(self):
        ui_kit.apply_ttk_styles(self)

    # ==================== UI ====================

    def create_ui(self):
        # ---------- Верхняя панель: навигация и поиск ----------
        top_panel = tk.Frame(self.viz_frame, bg=BACKGROUND_PANEL_COLOR)
        top_panel.pack(fill=tk.X, side=tk.TOP)
        self.top_panel = top_panel

        nav_row = tk.Frame(top_panel, bg=BACKGROUND_PANEL_COLOR)
        nav_row.pack(fill=tk.X, padx=14, pady=(10, 4))

        self.back_btn = ui_kit.make_button(
            nav_row, "← Назад", self.go_back, "secondary",
        )
        self.back_btn.pack(side=tk.LEFT)

        self.home_btn = ui_kit.make_button(
            nav_row, "Домой", self.go_home, "secondary",
        )
        self.home_btn.pack(side=tk.LEFT, padx=(8, 0))

        search_frame = tk.Frame(
            nav_row, bg=BACKGROUND_PANEL_COLOR_2,
            highlightthickness=1, highlightbackground=theme.BORDER_COLOR_SOFT,
        )
        search_frame.pack(side=tk.RIGHT)

        tk.Label(
            search_frame, text="Поиск", bg=BACKGROUND_PANEL_COLOR_2,
            fg=TEXT_COLOR_DIM, font=theme.FONT_UI,
        ).pack(side=tk.LEFT, padx=(8, 2))

        self.search_entry = tk.Entry(
            search_frame, bg=BACKGROUND_PANEL_COLOR_2, fg=TEXT_COLOR_MAIN,
            insertbackground=TEXT_COLOR_MAIN, relief=tk.FLAT, width=22,
            bd=0, highlightthickness=0,
        )
        self.search_entry.pack(side=tk.LEFT, padx=(0, 4), pady=4)
        self.search_entry.bind("<KeyRelease>", self.on_search_change)
        self.search_entry.bind("<FocusIn>", self._on_search_focus_in)
        self.search_entry.bind("<FocusOut>", self._on_search_focus_out)

        self._search_placeholder = "Поиск по имени…"
        self.search_entry.insert(0, self._search_placeholder)
        self.search_entry.configure(fg=TEXT_COLOR_DIM_2)

        self.search_clear_label = tk.Label(
            search_frame, text="✕", bg=BACKGROUND_PANEL_COLOR_2,
            fg=TEXT_COLOR_DIM_2, cursor="hand2", font=theme.FONT_SMALL_BOLD,
        )
        self.search_clear_label.pack(side=tk.LEFT, padx=(0, 8))
        self.search_clear_label.bind(
            "<Button-1>", lambda event: self._clear_search()
        )
        self.search_clear_label.bind(
            "<Enter>",
            lambda event: self.search_clear_label.configure(fg=TEXT_COLOR_MAIN),
        )
        self.search_clear_label.bind(
            "<Leave>",
            lambda event: self.search_clear_label.configure(fg=TEXT_COLOR_DIM_2),
        )

        tk.Label(
            nav_row,
            text="ЛКМ — войти · ПКМ — меню · СКМ — вид · Esc — домой",
            bg=BACKGROUND_PANEL_COLOR, fg=TEXT_COLOR_DIM_2,
            font=theme.FONT_SMALL,
        ).pack(side=tk.RIGHT, padx=(0, 12))

        self.path_var = tk.StringVar(value="Мои диски")
        tk.Label(
            nav_row, textvariable=self.path_var,
            bg=BACKGROUND_PANEL_COLOR, fg=TEXT_COLOR_MAIN,
            font=("Consolas", 11, "bold"), anchor="w", width=1,
        ).pack(side=tk.LEFT, padx=(16, 12), fill=tk.X, expand=True)

        # ---------- Вторая строка: действия ----------
        actions_row = tk.Frame(top_panel, bg=BACKGROUND_PANEL_COLOR)
        actions_row.pack(fill=tk.X, padx=14, pady=(0, 10))

        right_actions = tk.Frame(actions_row, bg=BACKGROUND_PANEL_COLOR)
        right_actions.pack(side=tk.RIGHT)

        self.view_btn = ui_kit.make_button(
            right_actions, "Все элементы", self.toggle_view_mode, "secondary",
        )
        self.view_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.sort_btn = ui_kit.make_button(
            right_actions, "По размеру ↓", self.toggle_sort, "secondary",
        )
        self.sort_btn.pack(side=tk.LEFT, padx=(0, 8))

        ui_kit.make_button(
            right_actions, "Крупные файлы", self.show_top_files_window, "secondary",
        ).pack(side=tk.LEFT, padx=(0, 8))

        ui_kit.make_button(
            right_actions, "Проводник", self.reveal_current_in_os, "secondary",
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.refresh_btn = ui_kit.make_button(
            right_actions, "↻ Обновить", self.refresh_disks, "secondary",
        )
        self.refresh_btn.pack(side=tk.LEFT, padx=(0, 8))

        ui_kit.make_button(
            right_actions, "Экспорт CSV", self.export_to_csv, "primary",
        ).pack(side=tk.LEFT)

        # Привязка F5
        self.bind("<F5>", lambda e: self._shortcut(self.refresh_disks))
        self.bind("<Control-f>", lambda e: self._shortcut(self._focus_search))

        # ---------- Нижняя панель: статус ----------
        bottom_panel = tk.Frame(
            self.viz_frame, bg=BACKGROUND_PANEL_COLOR, height=FOOTER_HEIGHT,
        )
        bottom_panel.pack(fill=tk.X, side=tk.BOTTOM)
        bottom_panel.pack_propagate(False)
        bottom_panel.grid_propagate(False)
        self.bottom_panel = bottom_panel
        bottom_panel.grid_columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(value="Готово")
        self.status_label = tk.Label(
            bottom_panel, textvariable=self.status_var,
            bg=BACKGROUND_PANEL_COLOR, fg=TEXT_COLOR_DIM, font=theme.FONT_SMALL,
            anchor="w", width=1,
        )
        self.status_label.grid(row=0, column=0, sticky="we", padx=(14, 12))

        self.progress = ttk.Progressbar(
            bottom_panel, mode="indeterminate", length=180,
            style="Accent.Horizontal.TProgressbar",
        )
        self.progress.grid(row=0, column=1, padx=(0, 12), sticky="e")

        self.mode_var = tk.StringVar(value="● Диаграмма")
        self.mode_label = tk.Label(
            bottom_panel, textvariable=self.mode_var,
            bg=BACKGROUND_PANEL_COLOR, fg=ACCENT_COLOR,
            font=theme.FONT_SMALL_BOLD, width=14, anchor="e",
        )
        self.mode_label.grid(row=0, column=2, padx=(0, 12))

        ttk.Checkbutton(
            bottom_panel, text="Автообновление", variable=self.auto_refresh_var,
            style="TCheckbutton",
        ).grid(row=0, column=3, padx=(0, 14))

        self._update_nav_buttons()

        self.view = DiskView(self.viz_frame, self._activate, self.show_context_menu,
                             self.toggle_view_mode)
        self.view.pack(fill=tk.BOTH, expand=True)

    # ==================== Поиск и режим ====================

    def _shortcut(self, action):
        if self.notebook.select() == str(self.viz_frame):
            action()

    def _focus_search(self):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, tk.END)

    def _on_search_focus_in(self, _event=None):
        if self.search_entry.get() == self._search_placeholder:
            self.search_entry.delete(0, tk.END)
            self.search_entry.configure(fg=TEXT_COLOR_MAIN)

    def _on_search_focus_out(self, _event=None):
        if not self.search_entry.get().strip():
            self.search_entry.delete(0, tk.END)
            self.search_entry.insert(0, self._search_placeholder)
            self.search_entry.configure(fg=TEXT_COLOR_DIM_2)

    def _clear_search(self):
        self.search_entry.delete(0, tk.END)
        self.search_entry.configure(fg=TEXT_COLOR_MAIN)
        self.on_search_change(None)
        try:
            self.search_entry.focus_set()
        except tk.TclError:
            pass

    def _reset_search_placeholder(self):
        self.search_entry.delete(0, tk.END)
        self.search_entry.insert(0, self._search_placeholder)
        self.search_entry.configure(fg=TEXT_COLOR_DIM_2)

    def toggle_view_mode(self):
        """Переключает режим отображения «диаграмма» ↔ «проводник»."""
        self.display_mode = "explorer" if self.display_mode == "chart" else "chart"
        self.render_view()

    def _update_nav_buttons(self):
        try:
            self.back_btn.configure(
                state=tk.NORMAL if self.history else tk.DISABLED
            )
            self.home_btn.configure(
                state=tk.NORMAL if self.current_path is not None else tk.DISABLED
            )
        except tk.TclError:
            pass

    # ==================== Индикатор занятости ====================

    def start_busy(self, text):
        """Запускает единый прогресс-бар, не меняя разметку панели."""
        was_busy = self.busy
        self.busy_text = text
        self.busy = True
        if not was_busy:
            try:
                self.progress.start(15)
            except Exception:
                pass
        self.status_var.set(self._clip_status(text))
        if self._poll_job is None:
            try:
                self._poll_job = self.after(100, self._poll_scan_status)
            except tk.TclError:
                self._poll_job = None

    @staticmethod
    def _clip_status(text, limit=110):
        text = " ".join(str(text).split())
        if len(text) <= limit:
            return text
        return text[: limit - 1] + "…"

    def update_busy(self, text):
        if self.busy:
            self.busy_text = text
            self.status_var.set(self._clip_status(text))

    def _poll_scan_status(self):
        """Забирает из очереди последний текст прогресса и обновляет статус."""
        self._poll_job = None
        if not self.busy:
            return
        latest = None
        while True:
            try:
                latest = self._status_queue.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self.update_busy(latest)
        try:
            self._poll_job = self.after(100, self._poll_scan_status)
        except tk.TclError:
            self._poll_job = None

    def stop_busy(self, text=None):
        self.busy = False
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except Exception:
                pass
            self._poll_job = None
        while True:
            try:
                self._status_queue.get_nowait()
            except queue.Empty:
                break
        try:
            self.progress.stop()
            self.progress.configure(value=0)
        except Exception:
            pass
        if text is not None:
            self.status_var.set(self._clip_status(text))

    # ==================== Загрузка дисков ====================

    def load_disks_async(self):
        self._scan_cancel.set()
        self.scan_token += 1
        token = self.scan_token
        self.start_busy("Сканирование дисков…")

        def worker():
            disks = []
            for partition in psutil.disk_partitions(all=False):
                try:
                    usage = psutil.disk_usage(partition.mountpoint)
                    disks.append((partition.mountpoint, usage.used))
                except OSError:
                    continue
            self.after(0, lambda: self._on_disks_loaded(token, disks))

        threading.Thread(target=worker, daemon=True).start()

    def _auto_refresh_tick(self):
        """Раз в несколько секунд проверяет, изменился ли текущий каталог."""
        try:
            if (
                self.auto_refresh_var.get()
                and not self.busy
                and self.current_path
                and self._current_dir_mtime is not None
            ):
                try:
                    mtime = os.stat(self.current_path).st_mtime
                except OSError:
                    mtime = None
                if mtime is not None and mtime != self._current_dir_mtime:
                    self._current_dir_mtime = mtime
                    # Полное пересканирование большого среза ради автообновления
                    # подвешивает интерфейс сильнее, чем просроченные размеры.
                    if len(self.current_items) > AUTO_REFRESH_MAX_ITEMS:
                        return
                    self.invalidate_cache(self.current_path)
                    self._start_directory_scan(self.current_path, push_history=False)
        finally:
            self._auto_job = self.after(
                AUTO_REFRESH_INTERVAL_MS, self._auto_refresh_tick,
            )

    def refresh_disks(self):
        """Пересканировать текущее место с полной инвалидацией кэша."""
        self.size_cache.clear()
        if self.current_path is None:
            self.load_disks_async()
            return

        self._start_directory_scan(self.current_path, push_history=False)

    def invalidate_cache(self, prefix):
        """Удаляет из кэша размеры для указанного каталога и всех вложенных."""
        if not prefix:
            self.size_cache.clear()
            return
        norm_prefix = os.path.normcase(os.path.normpath(prefix))
        for key in list(self.size_cache.keys()):
            normalized = os.path.normcase(os.path.normpath(key))
            if normalized == norm_prefix or normalized.startswith(os.path.join(norm_prefix, "")):
                self.size_cache.pop(key, None)

    def _on_disks_loaded(self, token, disks):
        if token != self.scan_token:
            return
        self.stop_busy()
        if not disks:
            self.status_var.set("Диски не найдены.")
            return

        self.current_path = None
        self.history.clear()
        self.size_cache.clear()
        self._current_dir_mtime = None
        self.current_items = list(disks)
        self.apply_filter()
        self.path_var.set("Мои диски")
        self._update_nav_buttons()
        total_size = sum(size for _, size in disks)
        self.status_var.set(
            f"Найдено дисков: {len(disks)} | Всего занято: {get_readable_size(total_size)}"
        )
        self.render_view()

    # ==================== Рендер ====================

    def render_view(self, offset=0):
        chart = self.display_mode == "chart"
        self.view_btn.configure(text="Все элементы" if chart else "Диаграмма")
        self.sort_btn.configure(text="По размеру ↓" if self.sort_by_size else "По имени ↑")
        self.mode_var.set("● Диаграмма" if chart else "● Список")
        self.view.display(self.filtered_items, chart, self.sort_by_size, offset)

    def _activate(self, index):
        if index is None or self.view.items is not self.filtered_items:
            return
        if index == OTHER:
            self.sort_by_size = True
            self.display_mode = "explorer"
            self.render_view(offset=len(self.view.rows) - 1)
            return
        name, _ = self.filtered_items[index]
        self.navigate_to_item(name)

    def show_context_menu(self, index):
        if self.view.items is not self.filtered_items:
            return
        self.context_menu.delete(0, tk.END)
        if index == OTHER:
            self.context_menu.add_command(
                label="Показать остальные", command=lambda: self._activate(OTHER),
            )
            self.context_menu.add_separator()

        if index is not None and 0 <= index < len(self.filtered_items):
            item_name, _ = self.filtered_items[index]
            is_dir = item_name.endswith(os.sep)
            display_name = item_name.rstrip(os.sep)

            self.context_menu.add_command(
                label=f"{display_name[:40]}", state=tk.DISABLED,
            )
            self.context_menu.add_separator()

            if is_dir:
                self.context_menu.add_command(
                    label="Открыть каталог",
                    command=lambda n=item_name: self.navigate_to_item(n),
                )

            if self.current_path is None:
                full_path = item_name
            else:
                full_path = os.path.join(self.current_path, item_name.rstrip(os.sep))

            self.context_menu.add_command(
                label="Показать в проводнике",
                command=lambda p=full_path: reveal_in_os(p),
            )
            self.context_menu.add_command(
                label="Копировать путь",
                command=lambda p=full_path: self.clipboard_set(p),
            )
            self.context_menu.add_separator()

        self.context_menu.add_command(label="⬅ Назад", command=self.go_back)
        self.context_menu.add_command(label="Домой", command=self.go_home)

        x_root = self.winfo_pointerx()
        y_root = self.winfo_pointery()

        try:
            self.context_menu.tk_popup(x_root, y_root)
        finally:
            self.context_menu.grab_release()

    def clipboard_set(self, text):
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            self.status_var.set(f"Скопировано: {text}")
        except tk.TclError as error:
            self.status_var.set(f"Не удалось скопировать: {error}")

    # ==================== Навигация ====================

    def navigate_to_item(self, name):
        if self.current_path is None:
            target = name
        else:
            target = os.path.join(self.current_path, name.rstrip(os.sep))

        if not os.path.isdir(target):
            self.status_var.set(f"Не является каталогом: {target}")
            return

        # Данные могли измениться с прошлого визита — сбрасываем кэш для этой ветки
        self.invalidate_cache(target)
        self._start_directory_scan(target, push_history=True)

    def _start_directory_scan(self, path, push_history):
        self._scan_cancel.set()
        cancel_event = threading.Event()
        self._scan_cancel = cancel_event

        self.scan_token += 1
        token = self.scan_token
        self.start_busy(f"Сканирование {path}…")

        def on_progress(current_dir, files_seen, bytes_seen):
            name = os.path.basename(str(current_dir).rstrip("\\/")) or str(current_dir)
            text = (
                f"Сканирование: {name} · файлов: {files_seen:,} · "
                f"{get_readable_size(bytes_seen)}"
            ).replace(",", " ")
            try:
                self._status_queue.put_nowait(text)
            except queue.Full:
                try:
                    self._status_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._status_queue.put_nowait(text)
                except queue.Full:
                    pass

        def worker():
            items = self.scan_directory(
                path, progress_cb=on_progress, cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                return
            self.after(
                0,
                lambda: self._on_directory_scanned(token, path, items, push_history),
            )

        threading.Thread(target=worker, daemon=True).start()

    def scan_directory(self, path, progress_cb=None, cancel_event=None):
        results = []
        if cancel_event is not None and cancel_event.is_set():
            return results
        try:
            with os.scandir(path) as iterator:
                entries = list(iterator)
        except OSError:
            return None

        for entry in entries:
            if cancel_event is not None and cancel_event.is_set():
                return results
            try:
                if entry.is_dir(follow_symlinks=False):
                    if is_link(entry):
                        continue
                    size = get_directory_size(
                        entry.path, self.size_cache, progress_cb, cancel_event,
                    )
                    if size is None:
                        return results
                    results.append((entry.name + os.sep, size))
                else:
                    size = entry.stat(follow_symlinks=False).st_size
                    results.append((entry.name, size))
            except OSError:
                continue

        results.sort(key=lambda x: x[1], reverse=True)
        return results

    def _on_directory_scanned(self, token, path, items, push_history):
        if token != self.scan_token:
            return

        if items is None:
            self.stop_busy(f"Не удалось прочитать папку {path}. Проверьте путь и права доступа.")
            return
        if not push_history and self.history and self.history[-1] == path:
            self.history.pop()
        if push_history:
            self.history.append(self.current_path)
        if path != self.current_path:
            self._reset_search_placeholder()
        self.current_path = path
        try:
            self._current_dir_mtime = os.stat(path).st_mtime
        except OSError:
            self._current_dir_mtime = None
        self.current_items = items
        self.apply_filter()
        self.path_var.set(f"{path}")
        total_size = sum(s for _, s in items)
        self.stop_busy(
            f"Элементов: {len(items)} | Всего: {get_readable_size(total_size)}"
        )
        self._update_nav_buttons()
        self.render_view()

    def go_back(self):
        if not self.history:
            self.status_var.set("Это верхний уровень.")
            return
        prev = self.history[-1]
        if prev is None:
            self.load_disks_async()
            return

        self.invalidate_cache(prev)
        self._start_directory_scan(prev, push_history=False)

    def go_home(self):
        if self.current_path is None and not self.busy:
            self.status_var.set("Это верхний уровень.")
            return
        self.history.clear()
        self._reset_search_placeholder()
        self.load_disks_async()

    def on_search_change(self, event):
        if self._render_job is not None:
            self.after_cancel(self._render_job)
        self._render_job = self.after(SEARCH_RENDER_DELAY_MS, self._do_render)

    def toggle_sort(self):
        self.sort_by_size = not self.sort_by_size
        self.render_view()

    def _do_render(self):
        self._render_job = None
        self.apply_filter()
        self.render_view()

    def apply_filter(self):
        search_text = self.search_entry.get().strip().lower()
        if search_text == self._search_placeholder.lower():
            search_text = ""
        if not search_text:
            self.filtered_items = self.current_items
        else:
            self.filtered_items = [
                (name, size)
                for name, size in self.current_items
                if search_text in name.lower()
            ]

    def reveal_current_in_os(self):
        if self.current_path:
            reveal_in_os(self.current_path)
            self.status_var.set(f"Открыто в проводнике: {self.current_path}")
        else:
            self.status_var.set("Выберите каталог для открытия.")

    # ==================== Топ-100 файлов по всему ПК ====================

    def show_top_files_window(self):
        """Сканирует ВСЕ диски ПК и показывает топ-100 самых больших файлов."""
        mount_points = get_all_mount_points()
        if not mount_points:
            self.status_var.set("Не найдено ни одного диска для сканирования.")
            return

        top_n = TOP_FILES_COUNT
        self.status_var.set(f"Поиск топ-{top_n} файлов по всему ПК…")

        # --- Окно прогресса ---
        progress_win = tk.Toplevel(self)
        progress_win.title("Сканирование всего ПК…")
        progress_win.geometry("520x180")
        progress_win.configure(bg=BACKGROUND_PANEL_COLOR)
        progress_win.transient(self)
        progress_win.resizable(False, False)
        progress_win.protocol("WM_DELETE_WINDOW", lambda: on_cancel())

        progress_win.update_idletasks()
        px = self.winfo_rootx() + (self.winfo_width() - 520) // 2
        py = self.winfo_rooty() + (self.winfo_height() - 180) // 2
        progress_win.geometry(f"+{max(px, 0)}+{max(py, 0)}")

        tk.Label(
            progress_win,
            text=f"Поиск топ-{top_n} самых больших файлов на всём ПК",
            bg=BACKGROUND_PANEL_COLOR, fg=ACCENT_COLOR,
            font=("Segoe UI", 11, "bold"),
        ).pack(pady=(16, 6))

        tk.Label(
            progress_win,
            text="Сканируются диски: " + ", ".join(mount_points),
            bg=BACKGROUND_PANEL_COLOR, fg=TEXT_COLOR_DIM,
            font=("Segoe UI", 8),
        ).pack(pady=(0, 6))

        progress_label_var = tk.StringVar(value="0 файлов просканировано")
        tk.Label(
            progress_win, textvariable=progress_label_var,
            bg=BACKGROUND_PANEL_COLOR, fg=TEXT_COLOR_MAIN,
            font=("Segoe UI", 9),
        ).pack(pady=(0, 8))

        progress_bar = ttk.Progressbar(
            progress_win, mode="indeterminate", length=460,
        )
        progress_bar.pack(pady=(0, 10))
        progress_bar.start(15)

        cancel_flag = {"cancelled": False}

        def on_cancel():
            cancel_flag["cancelled"] = True
            try:
                progress_bar.stop()
                progress_win.destroy()
            except tk.TclError:
                pass
            self.status_var.set("Сканирование отменено.")

        tk.Button(
            progress_win, text="Отмена", command=on_cancel,
            bg=BACKGROUND_PANEL_COLOR_3, fg=TEXT_COLOR_MAIN,
            relief=tk.FLAT, cursor="hand2", padx=20,
        ).pack(pady=(0, 12))

        def worker():
            top_files = []          # список (size, filepath)
            scanned = 0
            last_update = [0]
            skipped_errors = 0

            def on_walk_error(error):
                nonlocal skipped_errors
                skipped_errors += 1
                # не падаем — пропускаем недоступные каталоги

            try:
                for mount in mount_points:
                    if cancel_flag["cancelled"]:
                        return

                    for dirpath, dirnames, filenames in os.walk(
                        mount, onerror=on_walk_error, followlinks=False
                    ):
                        if cancel_flag["cancelled"]:
                            return

                        # Пропускаем псевдо-ФС и мусорные каталоги на Linux
                        if platform.system() == "Linux":
                            base = os.path.basename(dirpath)
                            if base in ("proc", "sys", "dev", "run", "snap", "boot"):
                                dirnames[:] = []
                                continue

                        if os.name == "nt":
                            dirnames[:] = [name for name in dirnames
                                           if not is_link(os.path.join(dirpath, name))]
                        for filename in filenames:
                            if cancel_flag["cancelled"]:
                                return
                            filepath = os.path.join(dirpath, filename)
                            try:
                                size = os.path.getsize(filepath)
                            except OSError:
                                continue
                            if size <= 0:
                                continue

                            if len(top_files) < top_n:
                                heapq.heappush(top_files, (size, filepath))
                            elif size > top_files[0][0]:
                                heapq.heapreplace(top_files, (size, filepath))
                            scanned += 1

                            if scanned - last_update[0] >= 3000:
                                last_update[0] = scanned
                                try:
                                    self.after(
                                        0,
                                        lambda s=scanned: progress_label_var.set(
                                            f"{s} файлов просканировано…"
                                        ),
                                    )
                                except tk.TclError:
                                    return

                # Финальная сортировка
                top_files.sort(key=lambda x: x[0], reverse=True)

                def finish():
                    if cancel_flag["cancelled"]:
                        return
                    try:
                        progress_bar.stop()
                        progress_win.destroy()
                    except tk.TclError:
                        pass
                    self._display_top_files_ui(
                        top_files, "весь ПК", top_n, skipped_errors
                    )

                try:
                    self.after(0, finish)
                except tk.TclError:
                    pass

            except Exception as error:
                def show_error(err=error):
                    try:
                        progress_win.destroy()
                    except tk.TclError:
                        pass
                    self.status_var.set(f"Ошибка поиска: {err}")
                try:
                    self.after(0, show_error)
                except tk.TclError:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _display_top_files_ui(self, top_files, root_path, top_n=100, skipped_errors=0):
        if not top_files:
            self.status_var.set(f"Файлы не найдены ({root_path}).")
            return

        top_win = tk.Toplevel(self)
        top_win.title(f"Топ-{top_n} файлов: {root_path}")
        top_win.geometry("950x650")
        top_win.configure(bg=BACKGROUND_PANEL_COLOR)
        top_win.transient(self)

        # Заголовок
        header = tk.Frame(top_win, bg=BACKGROUND_PANEL_COLOR)
        header.pack(fill=tk.X, padx=12, pady=(12, 6))

        tk.Label(
            header, text=f"Топ-{top_n} самых больших файлов ({root_path})",
            bg=BACKGROUND_PANEL_COLOR, fg=ACCENT_COLOR,
            font=("Segoe UI", 12, "bold"),
        ).pack(side=tk.LEFT)

        total_found = sum(s for s, _ in top_files)
        tk.Label(
            header,
            text=f"Суммарно: {get_readable_size(total_found)}",
            bg=BACKGROUND_PANEL_COLOR, fg=TEXT_COLOR_DIM,
            font=("Segoe UI", 10),
        ).pack(side=tk.RIGHT)

        # Стиль Treeview
        style = ttk.Style(top_win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Treeview", background=BACKGROUND_PANEL_COLOR_2,
            foreground=TEXT_COLOR_MAIN, fieldbackground=BACKGROUND_PANEL_COLOR_2,
            borderwidth=0, rowheight=24,
        )
        style.configure(
            "Treeview.Heading", background=BACKGROUND_PANEL_COLOR_3,
            foreground=TEXT_COLOR_MAIN, font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Treeview",
            background=[("selected", ACCENT_COLOR)],
            foreground=[("selected", BACKGROUND_COLOR)],
        )

        container = tk.Frame(top_win, bg=BACKGROUND_PANEL_COLOR)
        container.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 12))

        columns = ("rank", "size", "path")
        tree = ttk.Treeview(
            container, columns=columns, show="headings", style="Treeview",
        )
        tree.heading("rank", text="#")
        tree.heading("size", text="Размер")
        tree.heading("path", text="Путь к файлу")
        tree.column("rank", width=50, anchor=tk.CENTER, stretch=False)
        tree.column("size", width=110, anchor=tk.E, stretch=False)
        tree.column("path", width=720, anchor=tk.W)

        scrollbar = ttk.Scrollbar(container, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscroll=scrollbar.set)

        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Цветовые теги для топ-3
        tree.tag_configure("gold", foreground="#ffd60a")
        tree.tag_configure("silver", foreground="#c0c0c0")
        tree.tag_configure("bronze", foreground="#cd7f32")

        for i, (size, filepath) in enumerate(top_files, start=1):
            if i == 1:
                tags = ("gold",)
            elif i == 2:
                tags = ("silver",)
            elif i == 3:
                tags = ("bronze",)
            else:
                tags = ()
            tree.insert(
                "", tk.END,
                values=(i, get_readable_size(size), filepath),
                tags=tags,
            )

        def on_double_click(event):
            item = tree.identify_row(event.y)
            if item:
                values = tree.item(item, "values")
                if len(values) >= 3:
                    filepath = values[2]
                    if os.path.exists(filepath):
                        reveal_in_os(filepath)

        tree.bind("<Double-1>", on_double_click)

        def on_tree_right_click(event):
            item = tree.identify_row(event.y)
            if item:
                tree.selection_set(item)
                values = tree.item(item, "values")
                if len(values) >= 3:
                    filepath = values[2]
                    menu = tk.Menu(
                        top_win, tearoff=0,
                        bg=BACKGROUND_PANEL_COLOR_2, fg=TEXT_COLOR_MAIN,
                        activebackground=ACCENT_COLOR,
                        activeforeground=BACKGROUND_COLOR,
                    )
                    menu.add_command(
                        label="Показать в проводнике",
                        command=lambda p=filepath: reveal_in_os(p),
                    )
                    menu.add_command(
                        label="Копировать путь",
                        command=lambda p=filepath: self.clipboard_set(p),
                    )
                    try:
                        menu.tk_popup(event.x_root, event.y_root)
                    finally:
                        menu.grab_release()

        tree.bind("<Button-3>", on_tree_right_click)

        status = (
            f"Найдено топ-{len(top_files)} файлов. "
            f"Суммарный размер: {get_readable_size(total_found)}"
        )
        if skipped_errors > 0:
            status += f" | Пропущено недоступных мест: {skipped_errors}"
        self.status_var.set(status)

    # ==================== Экспорт ====================

    def export_to_csv(self):
        if not self.filtered_items:
            self.status_var.set("Нет данных для экспорта.")
            return

        file_path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV файлы", "*.csv")],
            initialfile=f"disk_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
        )

        if not file_path:
            return

        try:
            with open(file_path, mode="w", encoding="utf-8-sig", newline="") as file:
                writer = csv.writer(file, delimiter=";")
                writer.writerow(["Имя", "Размер (байт)", "Размер (формат)", "Тип"])
                for name, size in self.filtered_items:
                    item_type = "Каталог" if name.endswith(os.sep) else "Файл"
                    writer.writerow([
                        name.rstrip(os.sep), size, get_readable_size(size), item_type,
                    ])
            self.status_var.set(f"Экспорт выполнен: {file_path}")
        except Exception as error:
            self.status_var.set(f"Ошибка экспорта: {error}")


def main():
    app = DiskVisualizer()
    app.mainloop()


if __name__ == "__main__":
    main()