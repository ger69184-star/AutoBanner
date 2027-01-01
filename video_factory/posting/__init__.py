"""Автопостинг: Playwright (TikTok), прямые API (VK/Rutube), планировщик."""
from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any

from core import load_config, resolve_path

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
]

ANTIDETECT_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['ru-RU', 'ru', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}};
Object.defineProperty(navigator, 'maxTouchPoints', {get: () => 1});
"""


def get_profile(profile_id: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = config if config is not None else load_config()
    for prof in cfg.get("profiles", []):
        if prof.get("id") == profile_id:
            return prof
    raise KeyError(f"Профиль не найден в config.json: {profile_id}")


def session_path(profile_id: str, config: dict[str, Any] | None = None) -> Path:
    cfg = config if config is not None else load_config()
    prof = get_profile(profile_id, cfg)
    return resolve_path(prof.get("session_file") or f"sessions/{profile_id}.json")


def queue_dir(profile_id: str, config: dict[str, Any] | None = None) -> Path:
    cfg = config if config is not None else load_config()
    prof = get_profile(profile_id, cfg)
    path = resolve_path(prof.get("queue_dir") or f"queue/{profile_id}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def uploaded_dir(profile_id: str, config: dict[str, Any] | None = None) -> Path:
    path = resolve_path(f"uploaded/{profile_id}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def human_delay(config: dict[str, Any] | None = None, *, minimum: float | None = None,
                maximum: float | None = None) -> float:
    """Случайная задержка 1–4 сек между действиями (имитация человека)."""
    p = (config if config is not None else load_config()).get("posting", {})
    lo = float(minimum if minimum is not None else p.get("human_delay_min", 1.0))
    hi = float(maximum if maximum is not None else p.get("human_delay_max", 4.0))
    delay = random.uniform(min(lo, hi), max(lo, hi))
    time.sleep(delay)
    return delay


def split_caption(caption: str, max_title: int = 100) -> tuple[str, str]:
    """Разделить описание из .txt на (заголовок, полное описание)."""
    text = (caption or "").strip()
    title = text.splitlines()[0].strip() if text else ""
    return title[:max_title], text


__all__ = [
    "ANTIDETECT_JS",
    "USER_AGENTS",
    "get_profile",
    "human_delay",
    "queue_dir",
    "session_path",
    "split_caption",
    "uploaded_dir",
]
