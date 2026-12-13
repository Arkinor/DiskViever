"""Низкоуровневые файловые утилиты для сканера очистки."""

from __future__ import annotations

import hashlib
import os
import stat
import threading
import time


def is_link(target: str | os.DirEntry) -> bool:
    """Пропускаем ссылки, junction и недоступные для проверки пути."""
    try:
        info = (target.stat(follow_symlinks=False) if isinstance(target, os.DirEntry)
                else os.lstat(target))
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def trace_snapshot(path: str, cancel_event=None):
    """Сверяем имена и метаданные дерева без чтения содержимого файлов."""
    digest = hashlib.sha256()
    size = 0
    executable = False
    stack = [path]
    while stack:
        if cancel_event and cancel_event.is_set():
            return None
        current = stack.pop()
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError("Внутри обнаружена ссылка или точка повторной обработки.")
        digest.update(os.fsencode(current))
        digest.update(str((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)).encode())
        if stat.S_ISDIR(info.st_mode):
            stack.extend(os.path.join(current, name) for name in sorted(os.listdir(current)))
        else:
            size += info.st_size
            if os.path.splitext(current)[1].casefold() in {".exe", ".dll", ".sys", ".msi"}:
                executable = True
    return size, executable, digest.digest()


def measure_path(path: str, cancel_event: threading.Event | None = None) -> int:
    """Считает суммарный размер файла или каталога (без разыменования ссылок)."""
    if not path or is_link(path):
        return 0
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
    except OSError:
        return 0

    total = 0
    stack = [path]
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            return total
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    if cancel_event is not None and cancel_event.is_set():
                        return total
                    try:
                        if is_link(entry):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def age_days(path: str) -> float:
    """Возраст элемента в днях по времени последнего изменения."""
    try:
        return (time.time() - os.path.getmtime(path)) / 86400.0
    except OSError:
        return 0.0


def is_empty_dir(path: str) -> bool:
    """Проверяет, что каталог пуст (без учёта скрытых системных файлов)."""
    try:
        with os.scandir(path) as iterator:
            for _ in iterator:
                return False
        return True
    except OSError:
        return False


def _windows_recycle(path: str) -> bool:
    """Перемещает объект в корзину через WinAPI (без send2trash)."""
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return False

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_ALLOWUNDO = 0x0040
    FOF_NOCONFIRMATION = 0x0010
    FOF_SILENT = 0x0004
    FOF_NOERRORUI = 0x0400

    operation = SHFILEOPSTRUCTW()
    operation.hwnd = None
    operation.wFunc = FO_DELETE
    operation.pFrom = os.path.abspath(path) + "\0\0"
    operation.pTo = None
    operation.fFlags = (
        FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    )
    try:
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    except Exception:
        return False
    return result == 0 and not operation.fAnyOperationsAborted


def _try_recycle_bin(path: str) -> bool:
    try:
        from send2trash import send2trash
    except ImportError:
        send2trash = None

    if send2trash is not None:
        try:
            send2trash(path)
            return True
        except Exception:
            return False

    if os.name == "nt":
        return _windows_recycle(path)
    return False


def remove_path(path: str, use_recycle_bin: bool = True) -> None:
    """Удаляет файл/каталог.

    Если запрошена корзина, но переместить туда не удалось — выбрасывает
    исключение, а не удаляет безвозвратно (безопасность важнее).
    """
    if use_recycle_bin:
        if _try_recycle_bin(path):
            return
        raise OSError(
            "Не удалось переместить в корзину. Установите send2trash "
            "или снимите галочку «В корзину» для безвозвратного удаления."
        )

    import shutil

    def on_error(function, target, _exc_info):
        try:
            os.chmod(target, 0o700)
            function(target)
        except OSError:
            raise

    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, onerror=on_error)
    else:
        try:
            os.remove(path)
        except PermissionError:
            os.chmod(path, 0o700)
            os.remove(path)
