"""Безопасное удаление найденного мусора."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field

from . import fsutil
from .models import CleanableItem, Risk


@dataclass
class DeleteOutcome:
    deleted: int = 0
    partial: int = 0
    freed: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    skipped: int = 0


_PROTECTED_CACHE: set[str] | None = None


def _protected_paths() -> set[str]:
    """Точные пути, которые нельзя удалять целиком ни при каких условиях."""
    global _PROTECTED_CACHE
    if _PROTECTED_CACHE is not None:
        return _PROTECTED_CACHE

    env = os.environ
    system_drive = env.get("SystemDrive", "C:") + os.sep
    profile = env.get("USERPROFILE", "")
    programdata = env.get("PROGRAMDATA", "")
    windir = env.get("SystemRoot", r"C:\Windows")

    paths = {
        getattr(sys, "_MEIPASS", ""),
        windir,
        os.path.join(windir, "System32"),
        os.path.join(windir, "SysWOW64"),
        os.path.join(windir, "WinSxS"),
        os.path.join(system_drive, "Program Files"),
        os.path.join(system_drive, "Program Files (x86)"),
        os.path.join(system_drive, "Users"),
        programdata,
    }
    if profile:
        paths.update({
            profile,
            os.path.join(profile, "AppData"),
            os.path.join(profile, "Documents"),
            os.path.join(profile, "Desktop"),
            os.path.join(profile, "Downloads"),
        })

    protected: set[str] = set()
    for path in paths:
        if not path:
            continue
        try:
            protected.add(
                os.path.normcase(os.path.abspath(path)).rstrip("\\/")
            )
        except OSError:
            continue
    _PROTECTED_CACHE = protected
    return protected


def _is_protected(path: str) -> bool:
    """Защита от удаления корней дисков и критичных каталогов."""
    if not path:
        return True
    normalized = os.path.normcase(os.path.abspath(path)).rstrip("\\/")
    # Корень диска: "c:", "d:" и т.п.
    if not os.path.splitdrive(normalized)[1] or len(normalized) <= 2:
        return True
    return normalized in _protected_paths()


def _log_path() -> str:
    base = os.path.join(os.path.expanduser("~"), ".diskvieuver")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        return ""
    return os.path.join(base, "cleanup_log.jsonl")


def _write_log(records: list[dict]) -> None:
    path = _log_path()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as file:
            for record in records:
                file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def delete_items(
    items: list[CleanableItem],
    use_recycle_bin: bool = True,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
) -> DeleteOutcome:
    """Удаляет выбранные элементы. По умолчанию — в корзину."""
    outcome = DeleteOutcome()
    log_records: list[dict] = []
    total = len(items)

    for index, item in enumerate(items, start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        if progress_cb is not None:
            try:
                progress_cb(index, total, item.name)
            except Exception:
                pass

        if not item.can_delete or item.extra.get("report_only"):
            outcome.skipped += 1
            continue
        # Элементы с уровнем «опасно» не удаляем даже при ошибочном флаге.
        if item.risk is Risk.DANGER:
            outcome.skipped += 1
            continue
        if _is_protected(item.path):
            outcome.skipped += 1
            continue
        if fsutil.is_link(item.path) or (item.contents_only and not os.path.isdir(item.path)):
            outcome.skipped += 1
            continue

        freed = 0
        removed = 0
        complete = True
        try:
            targets = os.listdir(item.path) if item.contents_only else [item.path]
        except OSError as error:
            outcome.failed.append((item.path, str(error)))
            continue

        for name in targets:
            if cancel_event is not None and cancel_event.is_set():
                complete = False
                break
            target = os.path.join(item.path, name) if item.contents_only else name
            if _is_protected(target) or fsutil.is_link(target):
                outcome.skipped += 1
                complete = False
                continue
            try:
                if item.rule_id == "app_trace":
                    snapshot = fsutil.trace_snapshot(target, cancel_event)
                    if snapshot is None:
                        complete = False
                        break
                    size, executable, fingerprint = snapshot
                    if (executable or fingerprint != item.extra.get("trace_fingerprint")
                            or os.path.realpath(target) != item.extra.get("trace_realpath")):
                        raise OSError("Данные изменились. Повторите поиск.")
                else:
                    size = fsutil.measure_path(target, cancel_event)
                if cancel_event is not None and cancel_event.is_set():
                    complete = False
                    break
                fsutil.remove_path(target, use_recycle_bin=use_recycle_bin)
            except Exception as error:
                outcome.failed.append((target, str(error)))
                complete = False
                continue
            freed += size
            removed += 1

        if removed:
            outcome.freed += freed
            if complete:
                outcome.deleted += 1
            else:
                outcome.partial += 1
            log_records.append({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "path": item.path,
                "size": freed,
                "partial": not complete,
                "rule": item.rule_id,
                "recycle_bin": use_recycle_bin,
            })

    _write_log(log_records)
    return outcome
