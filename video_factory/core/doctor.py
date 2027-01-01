"""Проверка окружения: Python, пакеты, FFmpeg/NVENC, Ollama, браузер, диск, конфиг.

Используется и из install.* / doctor.py (консоль), и кнопкой в панели (/api/doctor).
Каждая проверка возвращает уровень: ok | warn | fail. Warn — работает, но без функции;
fail — конвейер не запустится.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from core import BASE_DIR, binary, load_config, resolve_path

REQUIRED_PACKAGES = {
    "fastapi": "веб-панель",
    "uvicorn": "веб-сервер",
    "multipart": "загрузка файлов (python-multipart)",
    "yt_dlp": "скачивание по ссылке",
    "apscheduler": "расписание публикаций",
    "requests": "API VK/Rutube",
    "PIL": "баннеры (Pillow)",
    "numpy": "расчёты",
}
OPTIONAL_PACKAGES = {
    "faster_whisper": "распознавание речи (субтитры, привязка к паузам)",
    "easyocr": "поиск рекламы по тексту кадров (ad_cleaner)",
    "playwright": "публикация в TikTok",
}


def _result(level: str, name: str, detail: str) -> dict[str, str]:
    return {"level": level, "name": name, "detail": detail}


def _check_python() -> dict[str, str]:
    v = sys.version_info
    if v < (3, 10):
        return _result("fail", "Python", f"{v.major}.{v.minor}: нужен 3.10+")
    return _result("ok", "Python", f"{v.major}.{v.minor}.{v.micro}")


def _check_packages() -> list[dict[str, str]]:
    out = []
    for mod, purpose in REQUIRED_PACKAGES.items():
        if importlib.util.find_spec(mod) is None:
            out.append(_result("fail", f"пакет {mod}", f"не установлен — {purpose}. Запустите install"))
        else:
            out.append(_result("ok", f"пакет {mod}", purpose))
    for mod, purpose in OPTIONAL_PACKAGES.items():
        if importlib.util.find_spec(mod) is None:
            out.append(_result("warn", f"пакет {mod}", f"не установлен (необязательно) — {purpose}"))
        else:
            out.append(_result("ok", f"пакет {mod}", purpose))
    return out


def _run_quiet(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)


def _check_ffmpeg(cfg: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    ff_cfg = cfg.get("ffmpeg", {})
    for key, default in (("binary", "ffmpeg"), ("ffprobe", "ffprobe")):
        path = binary(ff_cfg.get(key, default), cfg)
        if shutil.which(path) is None and not Path(path).is_file():
            out.append(_result("fail", key, f"не найден: {path}. Установите FFmpeg или укажите путь в config.json"))
            continue
        code, text = _run_quiet([path, "-version"])
        first = text.splitlines()[0] if text else ""
        out.append(_result("ok" if code == 0 else "fail", key, first[:90] or f"код {code}"))
    # Наличие h264_nvenc в списке ещё не значит, что видеокарта работает: это проверит первый рендер
    if ff_cfg.get("use_gpu"):
        _, text = _run_quiet([binary(ff_cfg.get("binary", "ffmpeg"), cfg), "-hide_banner", "-encoders"])
        if "h264_nvenc" in text:
            out.append(_result("ok", "NVENC", "кодировщик есть в сборке; при ошибке рендер откатится на CPU"))
        else:
            out.append(_result("warn", "NVENC", "use_gpu=true, но h264_nvenc не найден — будет libx264"))
    return out


def _check_ollama(cfg: dict[str, Any]) -> dict[str, str]:
    from core.local_ai import ollama_available

    if not cfg.get("ollama", {}).get("enabled", True):
        return _result("warn", "Ollama", "выключена в config.json — хуки, подписи и ИИ-Режиссер на запасных правилах")
    if ollama_available(cfg, timeout=2.0):
        return _result("ok", "Ollama", f"доступна, модель {cfg.get('ollama', {}).get('model', '?')}")
    return _result("warn", "Ollama", "не отвечает — хуки, подписи и ИИ-Режиссер работают на запасных правилах")


def _check_playwright() -> dict[str, str]:
    if importlib.util.find_spec("playwright") is None:
        return _result("warn", "браузер Chromium", "playwright не установлен — публикация в TikTok недоступна")
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = Path(p.chromium.executable_path)
        if exe.is_file():
            return _result("ok", "браузер Chromium", "установлен")
        return _result("warn", "браузер Chromium", "не установлен — запустите: python -m playwright install chromium")
    except Exception as exc:  # noqa: BLE001
        return _result("warn", "браузер Chromium", f"проверка не удалась: {str(exc)[:120]}")


def _check_config(cfg: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    profiles = cfg.get("profiles", [])
    out.append(_result("ok" if profiles else "fail", "профили", f"{len(profiles)} шт." if profiles else "в config.json нет profiles"))
    for prof in profiles:
        pid = prof.get("id", "?")
        bg = resolve_path(prof.get("background_dir") or f"assets/backgrounds/{pid}")
        has_files = bg.is_dir() and any(bg.glob("*"))
        if not has_files:
            out.append(_result("warn", f"фон {pid}", f"нет файлов в {bg.name}/ — будет чёрный фон"))
    music = resolve_path(cfg.get("audio", {}).get("music_dir", "assets/music"))
    if not (music.is_dir() and any(music.glob("*"))):
        out.append(_result("warn", "музыка", "папка assets/music пуста — ролики без подложки"))
    return out


def _check_disk(cfg: dict[str, Any]) -> dict[str, str]:
    free_gb = shutil.disk_usage(BASE_DIR).free / 1_073_741_824
    if free_gb < 5:
        return _result("warn", "место на диске", f"свободно {free_gb:.1f} ГБ — для нарезки рекомендуется 5+ ГБ")
    return _result("ok", "место на диске", f"свободно {free_gb:.0f} ГБ")


def run_checks(config: dict[str, Any] | None = None, *, include_slow: bool = True) -> dict[str, Any]:
    """Все проверки. include_slow=False пропускает запуск браузера и сетевые вызовы Ollama."""
    cfg = config or load_config()
    checks: list[dict[str, str]] = [_check_python()]
    checks += _check_packages()
    checks += _check_ffmpeg(cfg)
    checks += _check_config(cfg)
    checks.append(_check_disk(cfg))
    if include_slow:
        checks.append(_check_ollama(cfg))
        checks.append(_check_playwright())
    counts = {lvl: sum(1 for c in checks if c["level"] == lvl) for lvl in ("ok", "warn", "fail")}
    return {"ok": counts["fail"] == 0, "counts": counts, "checks": checks}


__all__ = ["run_checks"]
