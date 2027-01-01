"""Умная гибридная вырезка вшитой рекламы из ИСХОДНОГО видео до нарезки на клипы.

Шаги:
a) FFmpeg ``volumedetect`` + ``astats``: находим отрезки 10–45 сек, где средняя
   громкость выше средней по видео на ``ad_volume_threshold_db`` из config.json.
b) Только внутри этих таймкодов: 1 кадр каждые 2 сек → easyocr (ru, en) → стоп-слова.
c) При стоп-словах или зашкаливающей громкости: аудио куска → faster-whisper →
   local_ai.is_ad_segment().
d) Подтверждённые интервалы вырезаются и склеиваются ``ffmpeg -c copy`` без
   перекодирования, с прогресс-баром tqdm.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tqdm import tqdm

from core import binary, load_config, logger, probe_media, resolve_path, run_command

_OCR_READER: Any = None
_OCR_LANGS: tuple[str, ...] = ()


@dataclass
class AdCleanResult:
    """Итог очистки исходного видео."""

    output: Path
    candidates: list[dict[str, Any]] = field(default_factory=list)
    ocr_hits: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    duration_before: float = 0.0
    duration_after: float = 0.0
    ollama_used: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.removed)


def _ad_cfg(config: dict[str, Any] | None) -> dict[str, Any]:
    return (config if config is not None else load_config()).get("ad_cleaner", {})


def _norm(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def _parse_db(lines: str, key: str) -> float | None:
    m = re.search(rf"{re.escape(key)}:\s*(-?\d+(?:\.\d+)?)\s*dB", lines)
    return float(m.group(1)) if m else None


def find_loud_segments(
    video_path: str | Path,
    config: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], float]:
    """Найти подозрительные отрезки 10–45 сек по превышению средней громкости.

    Возвращает ``(кандидаты [{'start','end','mean_db','peak_db'}], средняя_дБ)``.
    """
    cfg = config or load_config()
    ad = _ad_cfg(cfg)
    delta = float(ad.get("ad_volume_threshold_db", 5.0))
    min_len = float(ad.get("min_segment_sec", 10))
    max_len = float(ad.get("max_segment_sec", 45))
    window = max(0.2, float(ad.get("window_sec", 1.0)))
    sample_rate = 48000
    samples = max(1, round(window * sample_rate))

    # Средняя и пиковая громкость по всему файлу
    try:
        probe = run_command(
            [binary("ffmpeg", cfg), "-hide_banner", "-nostats", "-i", str(video_path),
             "-vn", "-af", "volumedetect", "-f", "null", "-"],
            config=cfg,
        )
    except RuntimeError as exc:  # например, в файле нет звуковой дорожки
        logger.warning("Поиск рекламы по громкости пропущен (%s): %s", video_path, str(exc)[:200])
        return [], -70.0
    combined = (probe.stderr or "") + (probe.stdout or "")
    mean_db = _parse_db(combined, "mean_volume")
    file_peak_db = _parse_db(combined, "max_volume")
    if mean_db is None:
        logger.warning("volumedetect не вернул mean_volume: %s", video_path)
        return [], -70.0
    threshold = mean_db + delta
    if file_peak_db is not None and file_peak_db < threshold:
        logger.info("Пик %.1f дБ ниже порога %.1f дБ — рекламных всплесков нет", file_peak_db, threshold)
        return [], mean_db

    # RMS по окнам через astats + ametadata=print
    work_dir = resolve_path(ad.get("work_dir", "work")) / "astats"
    work_dir.mkdir(parents=True, exist_ok=True)
    tag = hashlib.md5(str(Path(video_path).resolve()).encode()).hexdigest()[:8]
    stats_file = work_dir / f"{Path(video_path).stem}_{tag}_rms.txt"
    stats_file.unlink(missing_ok=True)
    af = (
        f"aformat=sample_rates={sample_rate},asetnsamples=n={samples}:p=0,"
        "astats=metadata=1:reset=1,"
        f"ametadata=print:key=lavfi.astats.Overall.RMS_level:file={stats_file}"
    )
    run_command(
        [binary("ffmpeg", cfg), "-hide_banner", "-nostats", "-i", str(video_path),
         "-vn", "-af", af, "-f", "null", "-"],
        config=cfg,
    )
    if not stats_file.is_file():
        logger.warning("astats не создал файл метрик")
        return [], mean_db

    pts_re = re.compile(r"pts_time:(-?\d+(?:\.\d+)?)")
    rms_re = re.compile(r"lavfi\.astats\.Overall\.RMS_level[=:](-?\d+(?:\.\d+)?|-inf|inf)")
    windows: list[tuple[float, float]] = []
    cur_pts: float | None = None
    for line in stats_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = pts_re.search(line)
        if m:
            cur_pts = float(m.group(1))
        m2 = rms_re.search(line)
        if m2 and cur_pts is not None:
            val = m2.group(1)
            if val not in ("-inf", "inf"):
                windows.append((max(0.0, cur_pts), float(val)))
                cur_pts = None
    stats_file.unlink(missing_ok=True)
    if not windows:
        return [], mean_db

    # Непрерывные всплески выше порога
    runs: list[dict[str, Any]] = []
    start: float | None = None
    end = 0.0
    peak_db = -120.0
    level_sum = 0.0
    count = 0
    for idx, (pts, level) in enumerate(windows):
        next_pts = windows[idx + 1][0] if idx + 1 < len(windows) else pts + window
        if level >= threshold:
            if start is None:
                start, peak_db, level_sum, count = pts, level, 0.0, 0
            end = max(end, next_pts)
            peak_db = max(peak_db, level)
            level_sum += level
            count += 1
        elif start is not None:
            runs.append({"start": start, "end": end, "peak_db": peak_db,
                         "mean_db": level_sum / max(1, count)})
            start, peak_db, level_sum, count = None, -120.0, 0.0, 0
    if start is not None:
        runs.append({"start": start, "end": end, "peak_db": peak_db,
                     "mean_db": level_sum / max(1, count)})

    # Длинные всплески режем на части <= max_len, короткие (< min_len) отбрасываем
    candidates: list[dict[str, Any]] = []
    for run in runs:
        cursor = run["start"]
        while cursor < run["end"]:
            stop = min(cursor + max_len, run["end"])
            if stop - cursor >= min_len:
                candidates.append({
                    "start": round(cursor, 3),
                    "end": round(stop, 3),
                    "peak_db": round(run["peak_db"], 2),
                    "mean_db": round(run["mean_db"], 2),
                })
            cursor = stop

    logger.info("Средняя громкость %.1f дБ, порог %.1f дБ, кандидатов 10–45с: %d",
                mean_db, threshold, len(candidates))
    return candidates, mean_db


def _get_reader(config: dict[str, Any]) -> Any:
    """Ленивая инициализация easyocr (ru, en) один раз на процесс."""
    global _OCR_READER, _OCR_LANGS
    langs = ("ru", "en")
    if _OCR_READER is None or langs != _OCR_LANGS:
        try:
            import easyocr
        except ImportError as exc:
            raise RuntimeError("Установите easyocr: pip install easyocr") from exc
        logger.info("Загрузка easyocr (%s, CPU)...", ", ".join(langs))
        _OCR_READER = easyocr.Reader(list(langs), gpu=False, verbose=False)
        _OCR_LANGS = langs
    return _OCR_READER


def _decode_frame(png_bytes: bytes) -> Any:
    """PNG-байты из image2pipe → BGR-массив numpy для easyocr."""
    import numpy as np

    try:
        import cv2
        return cv2.imdecode(np.frombuffer(png_bytes, np.uint8), cv2.IMREAD_COLOR)
    except ImportError:
        from PIL import Image
        import io
        return np.array(Image.open(io.BytesIO(png_bytes)).convert("RGB"))


def _grab_frame_bytes(video_path: Path, ts: float, config: dict[str, Any]) -> bytes | None:
    """Извлечь один PNG-кадр в момент ts."""
    cmd = [
        binary("ffmpeg", config), "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, ts):.3f}", "-i", str(video_path),
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)
    except OSError as exc:
        logger.warning("Не удалось извлечь кадр на %.2fс: %s", ts, exc)
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def _segment_transcript(
    video_path: Path,
    start: float,
    duration: float,
    config: dict[str, Any],
) -> str:
    """Прогнать аудио подозрительного куска через faster-whisper (один вызов)."""
    from core.subtitles import extract_audio, transcribe_audio

    wav = extract_audio(video_path, config, start=start, duration=duration)
    try:
        return transcribe_audio(wav, config).strip()
    finally:
        wav.unlink(missing_ok=True)


def ocr_candidates(
    video_path: str | Path,
    candidates: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Проверить КАДРЫ ТОЛЬКО внутри кандидатов: 1 кадр / 2 сек, easyocr (ru, en)."""
    if not candidates:
        return []
    cfg = config or load_config()
    ad = _ad_cfg(cfg)
    interval = max(0.5, float(ad.get("ocr_frame_interval_sec", 2.0)))
    min_conf = float(ad.get("min_confidence", 0.35))
    stop_words = [_norm(w) for w in ad.get("stop_words", []) if w]
    if not stop_words:
        return []

    try:
        reader = _get_reader(cfg)
    except RuntimeError as exc:
        logger.warning("OCR пропущен: %s. Реклама будет искаться только по громкости и Ollama.", exc)
        return []
    video_path = Path(video_path)
    timestamps: list[tuple[dict[str, Any], float]] = []
    for cand in candidates:
        ts = cand["start"]
        while ts < cand["end"]:
            timestamps.append((cand, ts))
            ts += interval

    hits: list[dict[str, Any]] = []
    for cand, ts in tqdm(timestamps, desc="OCR подозрительных кадров", unit="кадр", leave=False):
        frame = _grab_frame_bytes(video_path, ts, cfg)
        if not frame:
            continue
        try:
            detections = reader.readtext(_decode_frame(frame), detail=1, paragraph=False)
        except Exception as exc:  # noqa: BLE001 — битый кадр не должен ронять очистку
            logger.warning("OCR ошибка на %.2fс: %s", ts, exc)
            continue
        texts: list[str] = []
        found: set[str] = set()
        for _box, text, conf in detections:
            if conf < min_conf:
                continue
            norm = _norm(text)
            texts.append(text.strip())
            found.update(w for w in stop_words if w in norm)
        if found:
            hits.append({
                "start": cand["start"],
                "end": cand["end"],
                "frame_ts": round(ts, 3),
                "peak_db": cand["peak_db"],
                "mean_db": cand["mean_db"],
                "stop_words": sorted(found),
                "text": " | ".join(dict.fromkeys(texts))[:800],
            })
    # Один отрезок кандидата может дать несколько кадров со стоп-словами — объединяем
    merged: list[dict[str, Any]] = []
    for hit in hits:
        key = (hit["start"], hit["end"])
        if merged and (merged[-1]["start"], merged[-1]["end"]) == key:
            prev = merged[-1]
            prev["stop_words"] = sorted(set(prev["stop_words"]) | set(hit["stop_words"]))
            prev["text"] = (prev["text"] + " | " + hit["text"])[:800]
        else:
            merged.append(hit)
    for hit in merged:
        logger.info("Стоп-слова на %.1f–%.1fс: %s", hit["start"], hit["end"], ", ".join(hit["stop_words"]))
    return merged


def _is_loudness_overflow(cand: dict[str, Any], mean_db: float, config: dict[str, Any]) -> bool:
    """Громкость зашкаливает: всплеск заметно выше самого порога рекламы."""
    ad = _ad_cfg(config)
    delta = float(ad.get("ad_volume_threshold_db", 5.0))
    overflow = float(ad.get("loudness_overflow_db", 12.0))
    return float(cand.get("peak_db", -120.0)) >= mean_db + delta + overflow


def confirm_segments(
    video_path: str | Path,
    candidates: list[dict[str, Any]],
    ocr_hits: list[dict[str, Any]],
    mean_db: float,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Шаг (в):Whisper + local_ai.is_ad_segment() для стоп-слов и перегрева громкости."""
    cfg = config or load_config()
    from core.local_ai import is_ad_segment, ollama_available

    ai_ok = ollama_available(cfg, timeout=2.0)
    logger.info("Ollama %s", "доступна" if ai_ok else "недоступна — решение по OCR/громкости")
    hit_by_range = {(h["start"], h["end"]): h for h in ocr_hits}
    confirmed: list[dict[str, Any]] = []

    for cand in tqdm(candidates, desc="Проверка рекламы", unit="отрезок", leave=False):
        hit = hit_by_range.get((cand["start"], cand["end"]))
        overflow = _is_loudness_overflow(cand, mean_db, cfg)
        if not hit and not overflow:
            continue
        duration = cand["end"] - cand["start"]
        try:
            transcript = _segment_transcript(Path(video_path), cand["start"], duration, cfg)
        except RuntimeError as exc:  # нет faster-whisper: решает OCR, не отменяем вырезку целиком
            logger.warning("Транскрипция отрезка пропущена: %s", str(exc)[:160])
            transcript = ""
        if transcript:
            logger.info("Whisper %.1f–%.1fс: %s", cand["start"], cand["end"], transcript[:160])
        verdict = is_ad_segment(transcript, cfg) if ai_ok and transcript else False

        # При стоп-словах без иного вердикта опираемся на OCR
        if hit and (not ai_ok or not transcript or verdict):
            confirmed.append({
                "start": cand["start"],
                "end": cand["end"],
                "reason": "ocr+whisper" if ai_ok and transcript else "ocr",
                "stop_words": hit["stop_words"],
                "text": transcript or hit["text"],
            })
        elif overflow and verdict:
            confirmed.append({
                "start": cand["start"],
                "end": cand["end"],
                "reason": "loudness+whisper",
                "stop_words": [],
                "text": transcript,
            })
        else:
            logger.info("Отрезок %.1f–%.1fс признан сюжетом", cand["start"], cand["end"])

    return confirmed


def _merge_intervals(intervals: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    clean: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        start, end = max(0.0, start), min(duration, end)
        if end <= start:
            continue
        if clean and start <= clean[-1][1] + 0.05:
            clean[-1] = (clean[-1][0], max(clean[-1][1], end))
        else:
            clean.append((start, end))
    return clean


def _keyframe_times(video_path: Path, cfg: dict[str, Any]) -> list[float]:
    """Таймкоды ключевых кадров. Декодируются только I-кадры (-skip_frame nokey), поэтому быстро.

    ffprobe здесь не используем: в некоторых сборках его нет, а ffmpeg есть всегда.
    """
    res = run_command(
        [binary("ffmpeg", cfg), "-hide_banner", "-nostats", "-skip_frame", "nokey",
         "-i", str(video_path), "-an", "-vf", "showinfo", "-f", "null", "-"],
        config=cfg,
    )
    text = (res.stderr or "") + (res.stdout or "")
    return sorted({float(m) for m in re.findall(r"pts_time:(-?\d+(?:\.\d+)?)", text)})


def _snap_to_keyframes(
    intervals: list[tuple[float, float]], keyframes: list[float], duration: float,
) -> list[tuple[float, float]]:
    """Расширить рекламные интервалы до ключевых кадров наружу.

    С ``-c copy`` резать можно только по I-кадрам. Если начало рекламы попадает внутрь GOP,
    куски до следующего ключевого кадра остаются в ролике. Поэтому начало сдвигаем назад
    к ближайшему I-кадру, конец — вперёд. Цена: до одного GOP сюжета, зато реклама уходит целиком.
    """
    if not keyframes:
        return intervals
    snapped = []
    for start, end in intervals:
        before = [k for k in keyframes if k <= start]
        after = [k for k in keyframes if k >= end]
        snapped.append((before[-1] if before else 0.0, after[0] if after else duration))
    return snapped


def splice_video(
    video_path: str | Path,
    remove_intervals: list[tuple[float, float]],
    config: dict[str, Any] | None = None,
    out_path: str | Path | None = None,
    duration: float | None = None,
) -> Path:
    """Вырезать интервалы и склеить чистый файл ``ffmpeg -c copy`` + tqdm."""
    cfg = config or load_config()
    video_path = Path(video_path)
    total = float(duration or probe_media(video_path, cfg)["duration"])
    if total <= 0:
        raise ValueError(f"Не удалось определить длительность: {video_path}")
    cuts = _merge_intervals(remove_intervals, total)
    if cuts and _ad_cfg(cfg).get("keyframe_snap", True):
        keyframes = _keyframe_times(video_path, cfg)
        if keyframes:
            before_len = sum(e - s for s, e in cuts)
            cuts = _merge_intervals(_snap_to_keyframes(cuts, keyframes, total), total)
            logger.info("Границы рекламы сдвинуты к ключевым кадрам (%d шт.): +%.2f сек",
                        len(keyframes), sum(e - s for s, e in cuts) - before_len)
    dest = Path(out_path) if out_path else video_path.with_name(f"{video_path.stem}_clean.mp4")
    dest.parent.mkdir(parents=True, exist_ok=True)

    if not cuts:
        run_command(
            [binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error",
             "-i", str(video_path), "-map", "0:v:0", "-map", "0:a:0?",
             "-c", "copy", "-map_metadata", "-1", str(dest)],
            config=cfg,
        )
        return dest

    keep: list[tuple[float, float]] = []
    cursor = 0.0
    for cut_start, cut_end in cuts:
        if cut_start > cursor + 0.1:
            keep.append((cursor, cut_start))
        cursor = max(cursor, cut_end)
    if total - cursor > 0.1:
        keep.append((cursor, total))
    if not keep:
        raise RuntimeError("Реклама покрывает весь видеофайл — нечего склеивать")

    tag = hashlib.md5(str(video_path.resolve()).encode()).hexdigest()[:8]
    work_dir = resolve_path(_ad_cfg(cfg).get("work_dir", "work")) / "splice" / f"{video_path.stem}_{tag}"
    work_dir.mkdir(parents=True, exist_ok=True)
    for old in list(work_dir.glob("part_*.mp4")) + list(work_dir.glob("concat.txt")):
        old.unlink()

    parts: list[Path] = []
    for idx, (start, end) in tqdm(list(enumerate(keep)), desc="Склейка -c copy", unit="часть", leave=False):
        part = work_dir / f"part_{idx:03d}.mp4"
        run_command(
            [binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error",
             # -t короче на 60 мс: при -c copy таймкоды смещаются на ~23 мс (задержка B-кадров),
             # и первый кадр рекламы (pts = end) иначе попадает в кусок
             "-ss", f"{start:.3f}", "-t", f"{max(0.05, end - start - 0.06):.3f}", "-i", str(video_path),
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
             "-avoid_negative_ts", "make_zero", "-map_metadata", "-1", str(part)],
            config=cfg,
        )
        parts.append(part)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text(
        "".join(f"file '{p.as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n" for p in parts),
        encoding="utf-8",
    )
    run_command(
        [binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error",
         "-f", "concat", "-safe", "0", "-i", str(concat_list),
         "-c", "copy", "-map_metadata", "-1", str(dest)],
        config=cfg,
    )
    for part in parts:
        part.unlink(missing_ok=True)
    concat_list.unlink(missing_ok=True)
    return dest


def clean_ads(
    video_path: str | Path,
    config: dict[str, Any] | None = None,
    out_path: str | Path | None = None,
) -> AdCleanResult:
    """Полная очистка исходного видео до нарезки на клипы."""
    cfg = config or load_config()
    video_path = Path(video_path)
    if not video_path.is_file():
        raise FileNotFoundError(f"Видео не найдено: {video_path}")
    ad = _ad_cfg(cfg)
    before = probe_media(video_path, cfg)["duration"]
    result = AdCleanResult(output=video_path, duration_before=before, duration_after=before)

    if not ad.get("enabled", True):
        logger.info("ad_cleaner отключён в config.json")
        return result

    try:
        candidates, mean_db = find_loud_segments(video_path, cfg)
        result.candidates = candidates
        if not candidates:
            return result

        hits = ocr_candidates(video_path, candidates, cfg)
        result.ocr_hits = hits
        confirmed = confirm_segments(video_path, candidates, hits, mean_db, cfg)
    except Exception as exc:  # noqa: BLE001 — вырезка рекламы не должна останавливать нарезку
        logger.error("Вырезка рекламы пропущена, исходник без изменений: %s", exc)
        return result
    if not confirmed:
        logger.info("Рекламных интервалов не подтверждено")
        return result

    padding = float(ad.get("padding_sec", 0.4))
    result.removed = [
        {**seg, "start": max(0.0, seg["start"] - padding), "end": min(before, seg["end"] + padding)}
        for seg in confirmed
    ]
    result.ollama_used = any(s["reason"] == "ocr+whisper" or s["reason"] == "loudness+whisper"
                             for s in confirmed)
    result.output = splice_video(
        video_path, [(s["start"], s["end"]) for s in result.removed],
        cfg, out_path=out_path, duration=before,
    )
    result.duration_after = probe_media(result.output, cfg)["duration"]
    logger.info("Вырезано %d рекламных отрезков: %.1fс → %.1fс",
                len(result.removed), before, result.duration_after)
    return result


def clean_file(source: str | Path, config: dict[str, Any] | None = None) -> Path:
    """Удобная обёртка: вернуть путь к очищенному исходнику."""
    return clean_ads(source, config).output


__all__ = [
    "AdCleanResult",
    "clean_ads",
    "clean_file",
    "confirm_segments",
    "find_loud_segments",
    "ocr_candidates",
    "splice_video",
]
