"""Общие утилиты AutoBanner: конфиг, пути, запуск FFmpeg, метаданные, логи."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable

BASE_DIR = Path(__file__).resolve().parent.parent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("video_factory")


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Загрузить config.json из корня video_factory."""
    cfg_path = Path(path) if path else BASE_DIR / "config.json"
    with cfg_path.open(encoding="utf-8") as f:
        return json.load(f)


def save_config(config: dict[str, Any], path: str | Path | None = None) -> None:
    """Сохранить config.json (используется веб-панелью)."""
    cfg_path = Path(path) if path else BASE_DIR / "config.json"
    cfg_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_path(value: str | Path) -> Path:
    """Относительные пути из конфига считаются от корня video_factory."""
    p = Path(value)
    return p if p.is_absolute() else BASE_DIR / p


def ensure_dirs(config: dict[str, Any] | None = None) -> None:
    """Создать рабочие директории, если их ещё нет."""
    dirs = [
        BASE_DIR / "assets" / "banners",
        BASE_DIR / "sessions",
        BASE_DIR / "uploaded",
        resolve_path((config or {}).get("downloader", {}).get("work_dir", "work")),
    ]
    if config:
        for prof in config.get("profiles", []):
            for key in ("background_dir", "queue_dir"):
                if prof.get(key):
                    dirs.append(resolve_path(prof[key]))
            # session_file — это ФАЙЛ (sessions/acc_1.json): создаём только его папку
            if prof.get("session_file"):
                dirs.append(resolve_path(prof["session_file"]).parent)
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)


def run_command(
    cmd: Iterable[str],
    *,
    check: bool = True,
    capture: bool = True,
    timeout: int | None = None,
    cwd: str | Path | None = None,
    config: dict[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Запуск внешней команды (ffmpeg / yt-dlp / ffprobe) через subprocess."""
    cmd_list = [str(c) for c in cmd]
    logger.debug("RUN: %s", " ".join(cmd_list))
    result = subprocess.run(
        cmd_list,
        capture_output=capture,
        text=True,
        timeout=timeout,
        cwd=cwd,
        check=False,
    )
    if check and result.returncode != 0:
        tail = (result.stderr or result.stdout or "")[-4000:]
        raise RuntimeError(
            f"Команда завершилась с кодом {result.returncode}: "
            f"{' '.join(cmd_list[:6])}...\n{tail}"
        )
    return result


def binary(name: str, config: dict[str, Any] | None = None) -> str:
    """Имя/путь бинарника из конфига с проверкой наличия."""
    ffmpeg_cfg = (config or {}).get("ffmpeg", {})
    key = "binary" if name == "ffmpeg" else name
    custom = ffmpeg_cfg.get(key) or ffmpeg_cfg.get(name) or name
    if Path(custom).is_file() or shutil.which(custom):
        return custom
    return custom


def probe_media(path: str | Path, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Метаданные медиафайла через ffprobe."""
    result = run_command(
        [binary("ffprobe", config), "-v", "error",
         "-show_format", "-show_streams", "-of", "json", str(path)],
        check=False,
    )
    if result.returncode != 0:
        return {"duration": 0.0, "width": 0, "height": 0, "has_audio": False, "streams": []}
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        return {"duration": 0.0, "width": 0, "height": 0, "has_audio": False, "streams": []}
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0.0)
    return {
        "duration": duration,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "has_audio": audio is not None,
        "streams": streams,
        "format": data.get("format", {}),
    }


def escape_filter_path(path: str | Path) -> str:
    """Экранирование пути для фильтров FFmpeg (ass, overlay и т.д.)."""
    text = str(path).replace("\\", "/")
    for char in ("\\", ":", "'", ",", "[", "]"):
        text = text.replace(char, f"\\{char}")
    return text


def format_ts(seconds: float) -> str:
    """Секунды → HH:MM:SS.mmm для таймкодов FFmpeg/ASS."""
    seconds = max(0.0, float(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def format_ass_time(seconds: float) -> str:
    """Секунды → H:MM:SS.cc для ASS."""
    seconds = max(0.0, float(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:05.2f}"
