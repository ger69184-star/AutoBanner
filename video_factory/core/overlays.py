"""Поверхностные слои поверх видео: вирусный хук-заголовок в первые секунды.

Хук выводится через временный ASS-слой (libass), а не drawtext: не нужно
экранировать пути к шрифтам с двоеточиями на Windows, и стилем управляет тот же
движок, что и субтитрами.
"""
from __future__ import annotations

import re
from typing import Any

from core import format_ass_time
from core.subtitles import _escape_ass, ass_color

HOOK_FALLBACK = [
    "ОНА НЕ ЗНАЛА, КТО ЗА ДВЕРЬЮ",
    "ЭТО ЗАШЛО СЛИШКОМ ДАЛЕКО",
    "ОН СКАЗАЛ ТО, ЧЕГО НЕЛЬЗЯ",
    "НИКТО НЕ ОЖИДАЛ ЭТОГО ФИНАЛА",
    "СМОТРИ ДО КОНЦА",
    "ВОТ ПОЧЕМУ ЕГО ВЫГНАЛИ",
]
_VARIATION = {"\uFE0F", "\u200D"}


def clean_hook_text(text: Any, max_words: int = 6) -> str:
    """Капс, до ``max_words`` слов, без эмодзи (libass не рисует их цветными)."""
    raw = str(text or "")
    # Эмодзи — за пределами BMP (>U+FFFF) и селекторы/склейки; их убираем
    kept = "".join(ch for ch in raw if ord(ch) <= 0xFFFF and ch not in _VARIATION)
    kept = re.sub(r"\s+", " ", kept).strip().strip("\"'«»„“”").upper()
    words = [w for w in kept.split(" ") if w]
    return " ".join(words[:max_words])


def build_hook_ass(text: str, hook_cfg: dict[str, Any], duration: float,
                   width: int = 1080, height: int = 1920) -> str:
    """ASS-файл с одним хуком: крупный текст на плашке, видим первые ``duration`` сек."""
    font = str(hook_cfg.get("font", "Arial"))
    size = int(hook_cfg.get("font_size", 78))
    text_color = ass_color(hook_cfg.get("text_color", "#FFFFFF"))
    box_color = ass_color(hook_cfg.get("box_color", "#E10600"))
    margin_v = int(hook_cfg.get("margin_v", 110))
    pad = int(hook_cfg.get("box_padding", 18))
    # BorderStyle=3 — непрозрачная плашка; цвет плашки = BackColour, отступ = Outline
    style = (
        f"Style: Hook,{font},{size},{text_color},&H000000FF&,{box_color},{box_color},"
        f"-1,0,0,0,100,100,0,0,3,{pad},0,8,60,60,{margin_v},1"
    )
    words = text.split(" ")
    if len(words) > 3:  # две строки, если хук длинный (перенос ставим после экранирования)
        mid = (len(words) + 1) // 2
        body = _escape_ass(" ".join(words[:mid])) + r"\N" + _escape_ass(" ".join(words[mid:]))
    else:
        body = _escape_ass(text)
    show = min(float(hook_cfg.get("duration_sec", 3.5)), max(0.5, duration))
    fade_in, fade_out = 120, 250
    return "\n".join([
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        style,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        f"Dialogue: 1,{format_ass_time(0)},{format_ass_time(show)},Hook,,0,0,0,,"
        f"{{\\fad({fade_in},{fade_out})}}{body}",
        "",
    ])


__all__ = ["HOOK_FALLBACK", "build_hook_ass", "clean_hook_text"]
