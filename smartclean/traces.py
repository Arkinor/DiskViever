"""Поиск данных конкретной игры или программы по запросу пользователя."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from . import fsutil
from .installed import program_roots, steam_libraries
from .models import CleanableItem, Risk, ScanResult
from .orphans import CONTAINER_FOLDERS, candidate_roots

SHARED = CONTAINER_FOLDERS | {
    "windows", "users", "public", "program files", "program files (x86)",
    "programdata", "appdata", "local", "locallow", "roaming", "packages",
    "documents", "desktop", "downloads", "microsoft", "steam", "steamapps",
    "userdata", "common", "temp", "cache", "data", "config", "settings",
    "saved games", "savedgames", "my documents", "music", "videos", "pictures",
    "saves", "saved", "logs", "onedrive", "programs", "system32", "windowsapps",
}
SAVE_NAMES = {"saves", "savegames", "savedgames", "savegame", "save", "gamesaves"}
CONFIG_NAMES = {"config", "configs", "settings", "preferences", "options"}
SAVE_EXT = {".sav", ".save", ".ess", ".sl2", ".rpgsave", ".gamesave"}
CONFIG_EXT = {".cfg", ".ini", ".conf", ".config", ".prefs", ".xml", ".json"}


def key(text):
    return "".join(c for c in text.casefold() if c.isalnum())


@dataclass(frozen=True)
class TraceQuery:
    title: str
    steam_id: str = ""
    extra_folder: str = ""
    split: bool = True

    def __post_init__(self):
        if self.steam_id and not re.fullmatch(r"[1-9][0-9]{0,9}", self.steam_id):
            raise ValueError("Steam AppID должен состоять из цифр.")
        if not self.names and not self.steam_id:
            raise ValueError("Введите название (от двух букв или цифр) или Steam AppID.")
        if self.extra_folder and not self.names:
            raise ValueError("Для поиска в дополнительной папке укажите название.")
        if self.extra_folder and not os.path.isdir(self.extra_folder):
            raise ValueError("Дополнительная папка недоступна.")

    @property
    def names(self):
        return {key(part) for part in self.title.split(";") if len(key(part)) >= 2}


def search_roots():
    for path, label in candidate_roots():
        yield Path(path), label, 2
    for path in program_roots():
        yield Path(path), "Каталог установки", 1
    if profile := os.getenv("USERPROFILE"):
        yield Path(profile), "Профиль", 1
        yield Path(profile) / ".config", "Настройки профиля", 2
    for variable in ("USERPROFILE", "PUBLIC", "OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        if base := os.getenv(variable):
            yield Path(base) / "Documents", "Документы", 3
            yield Path(base) / "Saved Games", "Сохранённые игры", 3
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as reg:
                for name, label in (("Personal", "Документы"),
                                    ("{4C5C32FF-BB9D-43B0-B5B4-2D72E54EAAA4}", "Сохранённые игры")):
                    try:
                        value = winreg.QueryValueEx(reg, name)[0]
                        yield Path(os.path.expandvars(value)), label, 3
                    except OSError:
                        continue
        except OSError:
            pass


def matches_title(name, names):
    compact = key(name)
    words = re.findall(r"[^\W_]+", name.casefold())
    return any(alias == compact or (len(alias) >= 4 and alias in words)
               or (len(alias) >= 6 and (compact.startswith(alias) or compact.endswith(alias)))
               for alias in names)


def resolve_steam(query, libraries, stopped):
    names = query.names
    ids = {query.steam_id} if query.steam_id else set()
    for library in libraries:
        for manifest in (library / "steamapps").glob("appmanifest_*.acf"):
            if stopped():
                return names, ids
            try:
                content = manifest.read_text("utf8", errors="ignore")
            except OSError:
                continue
            aliases = {key(value) for value in re.findall(
                r'"(?:name|installdir)"\s+"([^"]+)"', content, flags=re.I
            ) if len(key(value)) >= 2}
            app_id = manifest.stem.removeprefix("appmanifest_")
            if app_id.isdecimal() and (app_id == query.steam_id or aliases & query.names):
                ids.add(app_id)
                names.update(aliases)
    return names, ids


def steam_targets(ids, libraries):
    for library in libraries:
        for app_id in sorted(ids):
            for folder in (library / "userdata").glob("*/" + app_id):
                if folder.parent.name.isdecimal():
                    yield folder, f"Steam userdata · AppID {app_id}"
            yield library / "steamapps" / "shadercache" / app_id, f"Кэш Steam · AppID {app_id}"


def category(path, label):
    name, ext = key(path.name), path.suffix.casefold()
    if name in SAVE_NAMES or ext in SAVE_EXT or (name == "remote" and "Steam" in label):
        return "Сохранения"
    if name in CONFIG_NAMES or ext in CONFIG_EXT:
        return "Настройки и данные"
    if name in {"cache", "shadercache", "logs", "crashes", "temp"} or ext in {".log", ".dmp"}:
        return "Кэш и журналы"
    if "Steam" in label:
        return label.split(" · ")[0]
    if label == "Сохранённые игры":
        return "Сохранения"
    return "Папки и файлы приложения"


class TraceScanner:
    def __init__(self, query: TraceQuery):
        self.query = query

    def scan(self, progress_cb=None, cancel_event=None):
        started = time.monotonic()
        result = ScanResult(items=[])
        found = {}
        visited = set()
        containers = set()
        system = Path(os.environ["SystemRoot"]).resolve() if os.getenv("SystemRoot") else None

        def stopped():
            return cancel_event is not None and cancel_event.is_set()

        def walk(root, label, depth):
            if stopped():
                return
            if (root, depth) in visited:
                return
            visited.add((root, depth))
            try:
                if not root.is_dir() or fsutil.is_link(str(root)):
                    return
                with os.scandir(root) as entries:
                    for entry in entries:
                        if stopped():
                            return
                        if fsutil.is_link(entry):
                            continue
                        folder = entry.is_dir(follow_symlinks=False)
                        path = Path(entry.path)
                        if folder and (entry.name.casefold() in SHARED or path in containers):
                            if entry.name.casefold() in {"windows", "system32", "windowsapps"}:
                                continue
                        elif matches_title(entry.name if folder else path.stem, names):
                            found.setdefault(path, label)
                            continue
                        if depth > 1 and folder:
                            walk(path, label, depth - 1)
            except FileNotFoundError:
                return
            except OSError:
                result.errors += 1

        if stopped():
            return result
        libraries = [Path(p) for p in steam_libraries()]
        names, ids = resolve_steam(self.query, libraries, stopped)
        if names:
            roots = list(search_roots())
            roots.extend((library / "steamapps" / "common", "Каталог установки", 1)
                         for library in libraries)
            if self.query.extra_folder:
                roots.insert(0, (Path(self.query.extra_folder).absolute(), "Дополнительная папка", 8))
            containers.update(root for root, _, _ in roots)
            containers.update(libraries)
            for root, label, depth in roots:
                if stopped():
                    break
                if system and Path(os.path.realpath(root)).is_relative_to(system):
                    continue
                if progress_cb:
                    progress_cb(f"Поиск · {root}")
                result.rules_checked += 1
                walk(root, label, depth)

        if not stopped():
            for path, label in steam_targets(ids, libraries):
                if os.path.isdir(path) and not fsutil.is_link(str(path)):
                    found[path] = label

        for path, label in found.items():
            if stopped():
                break
            if path in containers or any(parent in found for parent in path.parents):
                continue
            if progress_cb:
                progress_cb(f"Проверка · {path}")
            try:
                self._collect(path, label, path, result, cancel_event)
            except OSError:
                result.errors += 1

        result.items.sort(key=lambda i: -i.size)
        result.duration = time.monotonic() - started
        return result

    def _collect(self, path, label, match, result, cancel_event):
        if cancel_event and cancel_event.is_set():
            return
        if fsutil.is_link(str(path)):
            return
        folder = path.is_dir()
        nested_saved = path.parent == match and key(path.name) == "saved"
        if self.query.split and folder and (path == match or nested_saved):
            children = list(path.iterdir())
            if children and not any(c.suffix.casefold() == ".exe" for c in children):
                for child in children:
                    if cancel_event and cancel_event.is_set():
                        return
                    try:
                        self._collect(child, label, match, result, cancel_event)
                    except OSError:
                        result.errors += 1
                return
        snapshot = fsutil.trace_snapshot(str(path), cancel_event)
        if snapshot is None:
            return
        size, executable, fingerprint = snapshot
        result.items.append(CleanableItem(
            rule_id="app_trace",
            name=f"{match.name} / {path.relative_to(match)}" if path != match else path.name,
            path=str(path), size=size, risk=Risk.CAUTION, category=category(path, label),
            description=f"Место поиска: {label}. Совпадение: {match.name}. "
                        "Данные могут принадлежать установленной программе или другой игре.",
            can_delete=not executable, is_orphan=True,
            note="Обнаружены исполняемые файлы. Проверьте установку вручную." if executable else
                 "Проверьте содержимое. Удаление сохранений может синхронизироваться с облаком.",
            extra={"trace_fingerprint": fingerprint,
                   "trace_realpath": os.path.realpath(path)},
        ))
