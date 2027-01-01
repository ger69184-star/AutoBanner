"""Речевая разметка исходника: кэш транскрипции и привязка границ клипа к паузам.

Зачем: нарезка по фиксированным секундам режет фразы на полуслове. Здесь границы
клипа переносятся в середину ближайшей паузы Whisper (тишина ≥ ``min_pause_sec``),
а конец клипа выбирается в окне [min_sec, max_sec] тоже по паузе.

Транскрипт всего фильма кэшируется в ``work/transcripts/<хеш>.json``, поэтому
повторный запуск на том же файле не гоняет faster-whisper заново.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from core import load_config, logger, resolve_path


def _speech_cfg(config: dict[str, Any] | None) -> dict[str, Any]:
    cfg = config if config is not None else load_config()
    return {
        "min_pause_sec": 0.35,
        "pause_search_sec": 4.0,
        **(cfg.get("smart_cutter", {}) or {}),
    }


def _cache_path(source: Path, config: dict[str, Any]) -> Path:
    stat = source.stat()
    key = hashlib.sha1(f"{source.resolve()}|{stat.st_size}|{int(stat.st_mtime)}".encode()).hexdigest()[:16]
    work = resolve_path(config.get("downloader", {}).get("work_dir", "work"))
    return work / "transcripts" / f"{source.stem[:40]}_{key}.json"


def get_transcript_words(source: str | Path, config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Слова всего исходника с абсолютными таймкодами (кэш на диске).

    При ошибке распознавания возвращает пустой список: тогда границы остаются фиксированными.
    """
    cfg = config if config is not None else load_config()
    src = Path(source).resolve()
    cache = _cache_path(src, cfg)
    if cache.is_file():
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            cache.unlink(missing_ok=True)
    try:
        from core.subtitles import transcribe_words

        logger.info("Распознавание речи всего исходника (кэш: %s)…", cache.name)
        words = transcribe_words(src, cfg)
    except Exception as exc:  # noqa: BLE001 — без речи нарезка всё равно работает
        logger.warning("Распознавание речи не удалось, границы без привязки к паузам: %s", exc)
        return []
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    return words


def find_pauses(words: list[dict[str, Any]], min_pause_sec: float = 0.35) -> list[float]:
    """Середины пауз между словами (безопасные точки разреза)."""
    mids: list[float] = []
    for prev, nxt in zip(words, words[1:], strict=False):
        gap = float(nxt["start"]) - float(prev["end"])
        if gap >= min_pause_sec:
            mids.append((float(prev["end"]) + float(nxt["start"])) / 2)
    return mids


def snap_clip_bounds(
    words: list[dict[str, Any]],
    start: float,
    length: float,
    total: float,
    config: dict[str, Any] | None = None,
) -> tuple[float, float]:
    """Вернуть (start, end) клипа, привязанные к паузам. Без слов — исходные значения.

    - Старт: ближайшая пауза в пределах ``pause_search_sec`` от запрошенного старта.
    - Конец: пауза в окне [min_sec, max_sec] от старта, ближайшая к ``start + length``.
      Если пауз нет — конец не попадает внутрь слова (сдвигается к его границе).
    """
    scfg = _speech_cfg(config)
    min_sec, max_sec = float(scfg.get("min_sec", 45)), float(scfg.get("max_sec", 60))
    search = float(scfg.get("pause_search_sec", 4.0))
    start = max(0.0, min(start, total))
    if not words:
        return start, min(total, start + length)

    pauses = find_pauses(words, float(scfg.get("min_pause_sec", 0.35)))
    near_start = [p for p in pauses if abs(p - start) <= search]
    if near_start:
        start = min(near_start, key=lambda p: abs(p - start))

    target = min(total, start + length)
    lo, hi = start + min_sec, min(total, start + max_sec)
    in_window = [p for p in pauses if lo <= p <= hi]
    if in_window:
        end = min(in_window, key=lambda p: abs(p - target))
    else:
        end = target
        for w in words:
            if float(w["start"]) < end < float(w["end"]):
                # Конец внутри слова: уходим к его концу, если это в допустимых пределах, иначе к началу.
                end = float(w["end"]) if float(w["end"]) <= hi else float(w["start"])
                break
    end = min(end, total)
    if end - start < min_sec:
        end = min(total, start + min_sec)
    return round(start, 3), round(end, 3)


__all__ = ["find_pauses", "get_transcript_words", "snap_clip_bounds"]
