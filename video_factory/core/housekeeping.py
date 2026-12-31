"""Автоочистка рабочих папок: загруженные исходники старше N дней удаляются при старте панели.

Не трогает очереди, архив, сессии и кэш транскрипций (work/transcripts) — только work/uploads.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from core import logger, resolve_path


def cleanup_uploads(config: dict[str, Any]) -> dict[str, int]:
    hk = config.get("housekeeping", {}) or {}
    if not hk.get("enabled", True):
        return {"removed": 0, "freed_mb": 0}
    keep_days = float(hk.get("uploads_keep_days", 7))
    folder: Path = resolve_path(Path("work") / "uploads")
    if not folder.is_dir():
        return {"removed": 0, "freed_mb": 0}
    cutoff = time.time() - keep_days * 86400
    removed, freed = 0, 0
    for item in folder.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                size = item.stat().st_size
                item.unlink()
                removed += 1
                freed += size
        except OSError as exc:  # файл занят другим процессом — пропускаем, не падаем
            logger.warning("Не удалось удалить %s: %s", item.name, exc)
    if removed:
        logger.info("Очистка work/uploads: удалено %d файлов, освобождено %.1f МБ", removed, freed / 1_048_576)
    return {"removed": removed, "freed_mb": round(freed / 1_048_576, 1)}
