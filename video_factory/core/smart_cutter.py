"""ИИ-Режиссер: поиск самых сильных моментов фильма (Smart Viral Highlighter).

Схема:
1. Весь фильм → faster-whisper с таймкодами слов (кэш, см. ``core.speech``).
2. Речь режется на смысловые блоки (по ~3 мин, с перехлёстом 30 сек).
3. Каждый блок уходит в Ollama (qwen2.5:3b) с просьбой найти эмоциональные,
   смешные, конфликтные или напряженные диалоги длиной 45–65 сек.
4. Ответ проверяется (JSON, границы блока, длина 45–60 сек), границы
   привязываются к паузам, дубликаты и перекрытия отбрасываются.

Если Ollama недоступна или не вернула моментов — запасной режим: самые
плотные по речи окна фильма. В логе и в результате помечено как ``heuristic``.
"""
from __future__ import annotations

from typing import Any

from core import load_config, logger, probe_media
from core.local_ai import ask_json
from core.speech import get_transcript_words, snap_clip_bounds

SYSTEM_PROMPT = (
    "Ты — монтажёр вирусных коротких видео (TikTok, Shorts, VK Клипы). "
    "Отвечаешь ТОЛЬКО валидным JSON без пояснений и без других слов."
)

# Просьба из ТЗ дословно, плюс формат ответа с таймкодами.
TASK_PROMPT = (
    "Найди в этом тексте самые эмоциональные, смешные, конфликтные или напряженные диалоги "
    "длиной 45-65 секунд с законченным смыслом. Верни только JSON со списком таймкодов start и end, "
    "и короткой причиной почему момент зайдет в TikTok.\n\n"
    'Формат ответа: {"moments": [{"start": 123.4, "end": 170.2, "reason": "короткая причина"}]}\n'
    "start и end — секунды от начала фильма, как в строках вида [начало-конец]. "
    "Если подходящих моментов нет, верни {\"moments\": []}.\n\n"
    "Текст:\n"
)


def _cfg(config: dict[str, Any] | None) -> dict[str, Any]:
    cfg = config if config is not None else load_config()
    return {
        "min_sec": 45.0,
        "max_sec": 60.0,
        "block_minutes": 3.0,
        "overlap_sec": 30.0,
        "max_moments": 10,
        "llm_timeout": 240,
        "num_ctx": 8192,
        "sentence_gap_sec": 0.8,
        **(cfg.get("smart_cutter", {}) or {}),
    }


def build_blocks(words: list[dict[str, Any]], config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Смысловые блоки с таймкодами строк: [{start, end, text}]."""
    scfg = _cfg(config)
    if not words:
        return []
    gap = float(scfg["sentence_gap_sec"])
    lines: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    for word in words:
        if current and float(word["start"]) - float(current[-1]["end"]) > gap:
            lines.append(_line(current))
            current = []
        current.append(word)
    if current:
        lines.append(_line(current))

    block_len = float(scfg["block_minutes"]) * 60
    overlap = float(scfg["overlap_sec"])
    blocks: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        block_start = lines[i]["start"]
        j = i
        while j < len(lines) and lines[j]["end"] - block_start <= block_len:
            j += 1
        j = max(j, i + 1)
        chunk = lines[i:j]
        blocks.append({
            "start": chunk[0]["start"],
            "end": chunk[-1]["end"],
            "text": "\n".join(f"[{c['start']:.1f}-{c['end']:.1f}] {c['text']}" for c in chunk),
        })
        if j >= len(lines):
            break
        # Следующий блок начинается немного раньше конца текущего — моменты на стыке не теряются.
        restart = chunk[-1]["end"] - overlap
        i = next((k for k in range(i + 1, j) if lines[k]["start"] >= restart), j)
    return blocks


def _line(words: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "start": float(words[0]["start"]),
        "end": float(words[-1]["end"]),
        "text": " ".join(str(w["text"]) for w in words),
    }


def _validate(moment: dict[str, Any], block: dict[str, Any], scfg: dict[str, Any]) -> tuple[float, float, str] | None:
    try:
        start, end = float(moment["start"]), float(moment["end"])
    except (KeyError, TypeError, ValueError):
        return None
    reason = str(moment.get("reason") or "").strip()
    if not reason or end <= start:
        return None
    # Момент обязан лежать внутри блока (с допуском 5 сек). Обрезка до границ блока
    # превращала бы выдуманные моделью таймкоды в фальшивые моменты.
    tol = 5.0
    if start < block["start"] - tol or end > block["end"] + tol:
        return None
    start = max(start, block["start"])
    end = min(end, block["end"])
    min_sec, max_sec = float(scfg["min_sec"]), float(scfg["max_sec"])
    if end - start < min_sec:
        end = start + min_sec
        if end > block["end"]:
            return None
    if end - start > max_sec:
        end = start + max_sec
    return round(start, 2), round(end, 2), reason


def _overlaps(start: float, end: float, chosen: list[dict[str, Any]]) -> bool:
    return any(min(end, c["end"]) - max(start, c["start"]) > 5.0 for c in chosen)


def _heuristic(words: list[dict[str, Any]], total: float, scfg: dict[str, Any], limit: int, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Запасной режим без ИИ: окна с самой плотной речью."""
    length = float(scfg["max_sec"])
    step = 10.0
    scored: list[tuple[float, float]] = []
    t = 0.0
    while t + scfg["min_sec"] <= total:
        end = min(total, t + length)
        count = sum(1 for w in words if t <= float(w["start"]) < end)
        scored.append((count / max(end - t, 1.0), t))
        t += step
    chosen: list[dict[str, Any]] = []
    for density, t in sorted(scored, reverse=True):
        if limit and len(chosen) >= limit:
            break
        s, e = snap_clip_bounds(words, t, length, total, cfg)
        if e - s < scfg["min_sec"] or _overlaps(s, e, chosen):
            continue
        chosen.append({"start": s, "end": e, "reason": "самая плотная речь (ИИ недоступен)",
                       "source": "heuristic", "density": round(density, 2)})
    return chosen


def find_viral_moments(
    source: str,
    config: dict[str, Any] | None = None,
    *,
    words: list[dict[str, Any]] | None = None,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """Список лучших моментов фильма: [{start, end, reason, source}] (уже привязан к паузам)."""
    cfg = config if config is not None else load_config()
    scfg = _cfg(cfg)
    max_moments = int(limit) or int(scfg["max_moments"])
    if words is None:
        words = get_transcript_words(source, cfg)
    total = float(probe_media(source, cfg)["duration"])
    if not words or total <= 0:
        logger.warning("ИИ-Режиссер: речи не найдено — моментов нет")
        return []

    blocks = build_blocks(words, cfg)
    logger.info("ИИ-Режиссер: %d блоков, запрос к Ollama…", len(blocks))
    chosen: list[dict[str, Any]] = []
    llm_answered = False
    for n, block in enumerate(blocks, 1):
        if len(chosen) >= max_moments:
            break
        data = ask_json(
            TASK_PROMPT + block["text"],
            SYSTEM_PROMPT,
            cfg,
            timeout=float(scfg["llm_timeout"]),
            num_ctx=int(scfg["num_ctx"]),
        )
        if data is None:
            continue
        llm_answered = True
        raw_moments = data.get("moments", []) if isinstance(data, dict) else data if isinstance(data, list) else []
        for moment in raw_moments if isinstance(raw_moments, list) else []:
            if not isinstance(moment, dict):
                continue
            ok = _validate(moment, block, scfg)
            if ok is None:
                continue
            raw_start, raw_end, reason = ok
            s, e = snap_clip_bounds(words, raw_start, raw_end - raw_start, total, cfg)
            if e - s < scfg["min_sec"] or _overlaps(s, e, chosen):
                continue
            chosen.append({"start": s, "end": e, "reason": reason, "source": "llm"})
            logger.info("Блок %d: момент %.0f–%.0f сек — %s", n, s, e, reason)
            if len(chosen) >= max_moments:
                break

    if not chosen:
        if llm_answered:
            logger.warning("ИИ-Режиссер не нашёл подходящих моментов — запасной режим")
        else:
            logger.warning("Ollama не ответила — ИИ-Режиссер работает в запасном режиме")
        chosen = _heuristic(words, total, scfg, max_moments, cfg)
    logger.info("ИИ-Режиссер выбрал %d моментов", len(chosen))
    return chosen


__all__ = ["build_blocks", "find_viral_moments"]
