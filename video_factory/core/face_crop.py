"""Умное кадрирование по лицам: лёгкий детектор OpenCV (Haar-каскад, без нейросетей).

Схема:
1. FFmpeg (subprocess) выгружает несколько кадров клипа в маленьком размере.
2. cv2.CascadeClassifier ищет лица во всех кадрах.
3. Медиана горизонтальных центров лиц даёт точку фокуса (доля ширины кадра 0..1).
4. Рендерер сдвигает окно кропа так, чтобы фокус оказался в центре.

Фокус считается один раз на клип (статичное окно на весь клип). Если лиц нет,
если cv2 не установлен или кадр уже нужной пропорции, возвращается None,
и рендер использует прежний центральный кроп. Ошибка детектора не ломает рендер.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from core import binary, logger, probe_media, run_command

CASCADE_NAME = "haarcascade_frontalface_default.xml"
DEFAULT_SETTINGS: dict[str, Any] = {
    "samples": 12,          # сколько кадров проверить по клипу
    "analysis_width": 960,  # ширина кадра для детектора: при 480 лица среднего плана не находились
    "min_face_px": 30,      # минимальный размер лица в анализируемом кадре (при 960 px)
}


def _load_cascade() -> Any | None:
    try:
        import cv2  # noqa: PLC0415 — опциональная зависимость
    except ImportError:
        logger.warning("opencv-python-headless не установлен — умный кроп отключён (центральный кроп)")
        return None
    path = Path(cv2.data.haarcascades) / CASCADE_NAME
    if not path.is_file():
        logger.warning("Нет файла каскада %s — умный кроп отключён", path)
        return None
    cascade = cv2.CascadeClassifier(str(path))
    return None if cascade.empty() else cascade


def focus_x(video: str | Path, config: dict[str, Any], *, target_ar: float) -> float | None:
    """Горизонтальный фокус (доля ширины 0..1) по лицам в клипе или None.

    ``target_ar`` — соотношение сторон окна кропа (ширина / высота), например 1080/960.
    None возвращается, если кроп по ширине не нужен (кадр уже уже целевого окна) или лиц не найдено.
    """
    settings = {**DEFAULT_SETTINGS, **((config.get("render") or {}).get("face_crop") or {})}
    info = probe_media(video, config)
    src_w, src_h, duration = info["width"], info["height"], info["duration"]
    if src_w <= 0 or src_h <= 0 or duration <= 0:
        return None
    if src_w / src_h <= target_ar + 1e-6:
        return None  # горизонтального кропа нет — смещать нечего

    cascade = _load_cascade()
    if cascade is None:
        return None
    import cv2  # noqa: PLC0415

    samples = max(1, int(settings["samples"]))
    width = int(settings["analysis_width"])
    min_px = int(settings["min_face_px"])
    centers: list[float] = []
    with tempfile.TemporaryDirectory(prefix="facecrop_") as tmp:
        pattern = str(Path(tmp) / "f_%03d.jpg")
        fps = samples / duration
        run_command(
            [binary("ffmpeg", config), "-y", "-hide_banner", "-loglevel", "error",
             "-i", str(video), "-vf", f"fps={fps:.6f},scale={width}:-2", "-q:v", "4", pattern],
            timeout=180,
        )
        for frame_path in sorted(Path(tmp).glob("f_*.jpg")):
            img = cv2.imread(str(frame_path), cv2.IMREAD_GRAYSCALE)
            if img is None:
                continue
            cv2.equalizeHist(img, img)
            faces = cascade.detectMultiScale(img, scaleFactor=1.1, minNeighbors=5,
                                             minSize=(min_px, min_px))
            fw = img.shape[1]
            for (x, _y, w, _h) in faces:
                centers.append((x + w / 2) / fw)

    if not centers:
        logger.info("Умный кроп: лица не найдены — центральный кроп")
        return None
    centers.sort()
    median = centers[len(centers) // 2]
    logger.info("Умный кроп: лиц %d в %d кадрах, фокус %.2f", len(centers), samples, median)
    return float(min(max(median, 0.0), 1.0))


def crop_filter(focus: float, target_ar: float) -> str:
    """Фильтр FFmpeg: окно нужной пропорции, центр которого смещён к фокусу.

    Окно не выходит за пределы кадра: ``x`` зажат через clip-подобное выражение.
    """
    return (
        f"crop=w='min(iw,ih*{target_ar:.5f})':h=ih:"
        f"x='max(0,min(iw-ow,{focus:.5f}*iw-ow/2))':y=0"
    )


__all__ = ["crop_filter", "focus_x"]
