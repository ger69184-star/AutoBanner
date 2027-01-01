"""Веб-панель AutoBanner: конвейер нарезки, статус Ollama/планировщика, управление профилями.

Запуск: ``uvicorn app:app --host 127.0.0.1 --port 8000`` (или ``start.bat``).
Фронтенд — один шаблон ``templates/index.html`` на чистом JS, без сборки.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from core import BASE_DIR, ensure_dirs, load_config, logger, probe_media, resolve_path, save_config
from core import finance
from posting import get_profile, queue_dir, session_path, uploaded_dir
from posting.scheduler import PostScheduler, publish_next_for_profile

TEMPLATE = BASE_DIR / "templates" / "index.html"
UPLOAD_DIR_NAME = "uploads"
ALLOWED_VIDEO = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"}

# ---------------------------------------------------------------- состояние задач и логи
LOG_BUFFER: deque[dict[str, str]] = deque(maxlen=400)
TASKS: dict[str, dict[str, Any]] = {}
_TASK_LOCK = threading.Lock()
_OLLAMA_CACHE = {"at": 0.0, "online": False}
scheduler: PostScheduler | None = None


class _BufferHandler(logging.Handler):
    """Складывает логи video_factory в кольцевой буфер для живой панели."""

    def emit(self, record: logging.LogRecord) -> None:
        LOG_BUFFER.append({
            "time": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
            "level": record.levelname,
            "msg": record.getMessage(),
        })


def _attach_log_handler() -> None:
    if not any(isinstance(h, _BufferHandler) for h in logger.handlers):
        logger.addHandler(_BufferHandler())


def _set_task(key: str, state: str, message: str) -> None:
    with _TASK_LOCK:
        entry = TASKS.setdefault(key, {"state": "idle", "message": "", "started": None, "finished": None})
        now = datetime.now().strftime("%H:%M:%S")
        entry["state"] = state
        entry["message"] = message
        if state == "queued":
            entry["started"], entry["finished"] = now, None
        elif state == "running" and entry["started"] is None:
            entry["started"] = now
        elif state in {"ok", "error"}:
            entry["finished"] = now


def _task_busy(key: str) -> bool:
    with _TASK_LOCK:
        return TASKS.get(key, {}).get("state") in {"queued", "running"}


def _try_start_task(key: str, message: str) -> bool:
    """Атомарно: если задача не занята — ставит её в очередь и возвращает True.

    Проверка и установка состояния под одной блокировкой, чтобы два быстрых клика
    не запустили два одинаковых конвейера.
    """
    with _TASK_LOCK:
        if TASKS.get(key, {}).get("state") in {"queued", "running"}:
            return False
    _set_task(key, "queued", message)
    return True


def _task_snapshot(key: str) -> dict[str, Any]:
    with _TASK_LOCK:
        return dict(TASKS.get(key, {"state": "idle", "message": "", "started": None, "finished": None}))


def ensure_app_dirs(cfg: dict[str, Any]) -> None:
    """Создать все рабочие папки, которых ещё нет (ассеты, сессии, очереди, архив)."""
    dirs = [
        BASE_DIR / "assets" / "banners",
        BASE_DIR / "assets" / "backgrounds",
        BASE_DIR / "sessions",
        BASE_DIR / "work" / UPLOAD_DIR_NAME,
    ]
    for prof in cfg.get("profiles", []):
        pid = prof["id"]
        dirs += [
            BASE_DIR / "assets" / "backgrounds" / pid,
            resolve_path(prof.get("background_dir") or f"assets/backgrounds/{pid}"),
            resolve_path(prof.get("queue_dir") or f"queue/{pid}"),
            BASE_DIR / "uploaded" / pid,
        ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
    ensure_dirs(cfg)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global scheduler
    cfg = load_config()
    ensure_app_dirs(cfg)
    from core.housekeeping import cleanup_uploads

    cleanup_uploads(cfg)
    _attach_log_handler()
    scheduler = PostScheduler(cfg)
    scheduler.start()
    logger.info("Панель запущена; планировщик активен: %s", scheduler.is_running)
    yield
    scheduler.stop()


app = FastAPI(title="AutoBanner", lifespan=lifespan)


# ---------------------------------------------------------------- конвейер нарезки
def _queue_videos(cfg: dict) -> set[Path]:
    """Все готовые mp4 в очередях всех профилей (для поиска новых после прогона)."""
    found: set[Path] = set()
    for prof in cfg.get("profiles", []):
        qdir = resolve_path(prof.get("queue_dir") or f"queue/{prof.get('id', '')}")
        if qdir.is_dir():
            found.update(p for p in qdir.glob("*.mp4") if not p.name.endswith(".ads.mp4"))
    return found


def _apply_ad_insert(before: set[Path], cfg: dict) -> int:
    """Вставляет рекламу в клипы, созданные этим прогоном. Возвращает число обработанных."""
    ad_cfg = cfg.get("ad_insert", {}) or {}
    if not ad_cfg.get("enabled"):
        return 0
    ad_video = Path(str(ad_cfg.get("ad_video", "")).strip())
    banner = Path(str(ad_cfg.get("banner_image", "")).strip())
    if not ad_video.is_file() or not banner.is_file():
        logger.warning("Вставка рекламы выключена: не найден ad_video или banner_image в config.json")
        return 0
    from core.ad_inserter import insert_ads

    done = 0
    for clip in sorted(_queue_videos(cfg) - before):
        tmp = clip.with_name(clip.stem + ".ads.mp4")
        try:
            _set_task("pipeline", "running", f"Вставка рекламы: {clip.name}")
            rep = insert_ads(clip, ad_video, banner, tmp, cfg)
            if rep.get("inserted", 0) > 0:
                os.replace(tmp, clip)
            else:
                tmp.unlink(missing_ok=True)
            done += 1
        except Exception as exc:  # noqa: BLE001 — один клип не должен ломать остальные
            logger.error("Вставка рекламы в %s не удалась: %s", clip.name, exc)
            tmp.unlink(missing_ok=True)
    return done


def _run_pipeline(source: str, clean: bool, clip_seconds: int, limit: int, mode: str = "sequential") -> None:
    """Фоновая задача: загрузка → (вырезка рекламы) → выбор моментов → рендер 3 вариантов на клип.

    mode="sequential" — подряд, клип за клипом (границы по паузам Whisper);
    mode="smart"      — ИИ-Режиссер: только самые сильные моменты фильма.
    """
    from core.ad_cleaner import clean_ads
    from core.downloader import ingest_source
    from core.multi_renderer import MultiRenderer, _shift_start_after_clean, cut_moment
    from core.speech import get_transcript_words, snap_clip_bounds

    cfg = load_config()
    label = "ИИ-Режиссер" if mode == "smart" else "Подряд"
    _set_task("pipeline", "running", f"[{label}] Загрузка исходника…")
    try:
        src = ingest_source(source, cfg)
        current = src
        base_start = float(cfg.get("clip", {}).get("start_sec", 0))
        if clean:
            _set_task("pipeline", "running", "Вырезка рекламы (ad_cleaner + Ollama)…")
            result = clean_ads(src, cfg)
            current = result.output
            base_start = _shift_start_after_clean(base_start, result.removed)
            logger.info("Реклама: вырезано %d интервалов, %.0f → %.0f сек",
                        len(result.removed), result.duration_before, result.duration_after)

        total = float(probe_media(current, cfg)["duration"])
        min_len = float(cfg.get("clip", {}).get("min_duration_sec", 45))
        renderer = MultiRenderer(cfg)
        queue_before = _queue_videos(cfg)
        profiles_count = len(renderer.profiles())
        stamp = datetime.now().strftime("%H%M%S")

        _set_task("pipeline", "running", "Распознавание речи (кэшируется)…")
        words = get_transcript_words(current, cfg)
        if not words:
            logger.warning("Речь не распознана — границы без привязки к паузам")

        if mode == "smart":
            from core.smart_cutter import find_viral_moments

            _set_task("pipeline", "running", "ИИ-Режиссер ищет лучшие моменты…")
            moments = find_viral_moments(str(current), cfg, words=words, limit=limit)
            if not moments:
                raise RuntimeError("ИИ-Режиссер не нашёл подходящих моментов")
            for n, m in enumerate(moments, 1):
                length = m["end"] - m["start"]
                _set_task("pipeline", "running", f"Момент {n}/{len(moments)}: {m['reason'][:80]}")
                moment = cut_moment(current, start_time=m["start"], duration=length, config=cfg)
                renderer.render_all(moment, start_time=0.0, duration=length, tag=f"{stamp}_{n:03d}")
                logger.info("Момент %d готов: %.1f–%.1f сек (%s)", n, m["start"], m["end"], m["source"])
            done = len(moments)
        else:
            expected = int((total - base_start) // clip_seconds) + (
                1 if (total - base_start) % clip_seconds >= min_len else 0
            )
            if limit:
                expected = min(expected, limit)
            logger.info("Исходник %.0f сек → ожидается до %d клипов × %d профилей",
                        total, max(expected, 0), profiles_count)
            start = base_start
            done = 0
            # Каждый следующий клип начинается ровно там, где закончился предыдущий:
            # фраза не рвётся и не дублируется.
            while start + min_len <= total + 0.01 and not (limit and done >= limit):
                s, e = snap_clip_bounds(words, start, float(clip_seconds), total, cfg)
                length = e - s
                if length < min_len:
                    break
                done += 1
                _set_task("pipeline", "running", f"Клип {done}/{expected or '?'}: {s:.0f}–{e:.0f} сек")
                moment = cut_moment(current, start_time=s, duration=length, config=cfg)
                renderer.render_all(moment, start_time=0.0, duration=length, tag=f"{stamp}_{done:03d}")
                logger.info("Клип %d готов: %.1f–%.1f сек", done, s, e)
                start = e

        if done == 0:
            raise RuntimeError("Исходник короче минимальной длины клипа — нарезать нечего")
        ads_done = _apply_ad_insert(queue_before, cfg)
        if ads_done:
            logger.info("Реклама вставлена в %d клипов", ads_done)
        _set_task("pipeline", "ok", f"[{label}] Готово: {done} нарезок × {profiles_count} профилей → queue/")
        logger.info("Конвейер завершён: %d клипов", done)
    except Exception as exc:  # noqa: BLE001 — ошибка не должна ронять сервер
        logger.error("Конвейер остановлен: %s", exc)
        _set_task("pipeline", "error", str(exc)[:500])


class PipelineRequest(BaseModel):
    source: str = Field(min_length=1, description="URL или путь к загруженному файлу")
    clean: bool = True
    clip_seconds: int = Field(default=55, ge=15, le=60)
    limit: int = Field(default=0, ge=0, le=500, description="0 = нарезать весь фильм")
    mode: str = Field(default="sequential", pattern="^(sequential|smart)$")


@app.post("/api/upload")
def upload_video(file: UploadFile = File(...)) -> dict[str, str]:
    """Сохранить выбранный в браузере видеофайл в work/uploads/ и вернуть путь."""
    name = Path(file.filename or "video.mp4").name
    suffix = Path(name).suffix.lower()
    if suffix not in ALLOWED_VIDEO:
        raise HTTPException(400, f"Неподдерживаемый формат: {suffix or '—'}")
    limit_bytes = int(load_config().get("upload", {}).get("max_mb", 4096)) * 1024 * 1024
    safe = re.sub(r"[^\w.\- ]", "_", name)
    dest_dir = resolve_path(Path("work") / UPLOAD_DIR_NAME)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{datetime.now():%Y%m%d_%H%M%S}_{safe}"
    written = 0
    with dest.open("wb") as out:
        while chunk := file.file.read(1024 * 1024):
            written += len(chunk)
            if written > limit_bytes:
                break
            out.write(chunk)
    if written > limit_bytes:
        dest.unlink(missing_ok=True)  # не оставляем обрезанный файл на диске
        raise HTTPException(413, f"Файл больше лимита {limit_bytes // 1024 // 1024} МБ (upload.max_mb)")
    logger.info("Загружен файл: %s (%.1f МБ)", dest.name, written / 1_048_576)
    return {"path": str(dest)}


@app.post("/api/pipeline", status_code=202)
def start_pipeline(req: PipelineRequest, background: BackgroundTasks) -> dict[str, str]:
    source = req.source.strip()
    is_url = source.startswith(("http://", "https://"))
    if not is_url and not (Path(source).is_file() and Path(source).suffix.lower() in ALLOWED_VIDEO):
        raise HTTPException(400, "Укажите ссылку (http/https) или видеофайл поддерживаемого формата")
    if not _try_start_task("pipeline", "В очереди…"):
        raise HTTPException(409, "Нарезка уже выполняется — дождитесь окончания")
    background.add_task(_run_pipeline, source, req.clean, req.clip_seconds, req.limit, req.mode)
    return {"state": "queued"}


# ---------------------------------------------------------------- профили и действия
def _run_login(pid: str) -> None:
    from posting.tiktok_uploader import login_and_save_session

    _set_task(f"login:{pid}", "running", "Откроется браузер — войдите в TikTok")
    try:
        path = login_and_save_session(pid)
        _set_task(f"login:{pid}", "ok", f"Сессия сохранена: {path.name}")
    except Exception as exc:  # noqa: BLE001
        logger.error("[%s] Вход в TikTok не выполнен: %s", pid, exc)
        _set_task(f"login:{pid}", "error", str(exc)[:300])


def _run_publish(pid: str) -> None:
    _set_task(f"publish:{pid}", "running", "Публикация…")
    try:
        res = publish_next_for_profile(pid)
        if res.get("ok"):
            _set_task(f"publish:{pid}", "ok", f"Опубликовано: {Path(res['video']).name}")
        else:
            parts = [
                f"{name}: {r.get('error') or r.get('reason') or 'не выполнено'}"
                for name, r in (res.get("results") or {}).items()
            ]
            _set_task(f"publish:{pid}", "error", res.get("reason") or "; ".join(parts) or "неизвестно")
    except Exception as exc:  # noqa: BLE001
        logger.error("[%s] Ручная выгрузка упала: %s", pid, exc)
        _set_task(f"publish:{pid}", "error", str(exc)[:300])


@app.post("/api/profiles/{pid}/login", status_code=202)
def login_profile(pid: str) -> dict[str, str]:
    _find_profile(pid)
    if not _try_start_task(f"login:{pid}", "Запуск браузера…"):
        raise HTTPException(409, "Вход уже выполняется")
    threading.Thread(target=_run_login, args=(pid,), daemon=True, name=f"login-{pid}").start()
    return {"state": "queued"}


@app.post("/api/profiles/{pid}/publish", status_code=202)
def publish_profile_now(pid: str) -> dict[str, str]:
    _find_profile(pid)
    if not _try_start_task(f"publish:{pid}", "В очереди…"):
        raise HTTPException(409, "Выгрузка уже идёт")
    threading.Thread(target=_run_publish, args=(pid,), daemon=True, name=f"publish-{pid}").start()
    return {"state": "queued"}


# ---------- Очередь: просмотр, текст, удаление ----------

_CLIP_NAME = re.compile(r"^[\w\-. ()\[\]]+\.mp4$", re.UNICODE)


def _queue_clip(pid: str, name: str) -> tuple[Path, Path]:
    """Путь к клипу внутри очереди профиля; чужие пути и «../» отсекаются."""
    _find_profile(pid)
    if not _CLIP_NAME.match(name) or "/" in name or "\\" in name:
        raise HTTPException(400, "Недопустимое имя файла")
    folder = queue_dir(pid, load_config()).resolve()
    video = (folder / name).resolve()
    if video.parent != folder or not video.is_file():
        raise HTTPException(404, "Клип не найден")
    return video, video.with_suffix(".txt")


@app.get("/api/profiles/{pid}/queue")
def list_queue(pid: str) -> dict[str, Any]:
    _find_profile(pid)
    folder = queue_dir(pid, load_config())
    items = []
    for video in sorted(folder.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True):
        txt = video.with_suffix(".txt")
        items.append({
            "name": video.name,
            "has_poster": video.with_suffix(".jpg").is_file(),
            "size_mb": round(video.stat().st_size / 1_048_576, 2),
            "created": datetime.fromtimestamp(video.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "text": txt.read_text(encoding="utf-8") if txt.exists() else "",
        })
    return {"profile": pid, "items": items}


@app.get("/api/profiles/{pid}/queue/{name}/video")
def queue_video(pid: str, name: str) -> FileResponse:
    video, _ = _queue_clip(pid, name)
    return FileResponse(video, media_type="video/mp4")


@app.get("/api/profiles/{pid}/queue/{name}/poster")
def queue_poster(pid: str, name: str) -> FileResponse:
    video, _ = _queue_clip(pid, name)
    poster = video.with_suffix(".jpg")
    if not poster.is_file():
        raise HTTPException(404, "Постер не создан")
    return FileResponse(poster, media_type="image/jpeg")


@app.delete("/api/profiles/{pid}/queue/{name}")
def delete_queue_clip(pid: str, name: str) -> dict[str, Any]:
    video, txt = _queue_clip(pid, name)
    video.unlink(missing_ok=True)
    txt.unlink(missing_ok=True)
    video.with_suffix(".jpg").unlink(missing_ok=True)
    logger.info("[%s] Клип удалён из очереди: %s", pid, name)
    return {"deleted": name}


# ---------- Финансы и статистика ----------

class StatsEntryRequest(BaseModel):
    text: str = Field(min_length=1, max_length=200, description="Например: +15 TON, +2500 руб FunPay, покупка NFT-подарка")


@app.get("/api/stats")
def get_stats() -> dict[str, Any]:
    cfg = load_config()
    entries = finance.load_entries(cfg)
    return {"entries": list(reversed(entries))[:200], "summary": finance.monthly_summary(cfg)}


@app.post("/api/stats", status_code=201)
def add_stats_entry(req: StatsEntryRequest) -> dict[str, Any]:
    try:
        return finance.add_entry(req.text, load_config())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/stats/{entry_id}")
def delete_stats_entry(entry_id: str) -> dict[str, Any]:
    if not finance.delete_entry(entry_id, load_config()):
        raise HTTPException(404, "Запись не найдена")
    return {"deleted": entry_id}


class AutopostRequest(BaseModel):
    enabled: bool


@app.post("/api/profiles/{pid}/autopost")
def set_autopost(pid: str, req: AutopostRequest) -> dict[str, Any]:
    """Менять profiles[].enabled в config.json и сразу перепланировать профиль."""
    cfg = load_config()
    prof = next((p for p in cfg.get("profiles", []) if p.get("id") == pid), None)
    if prof is None:
        raise HTTPException(404, f"Профиль не найден: {pid}")
    prof["enabled"] = req.enabled
    save_config(cfg)
    if scheduler is not None:
        scheduler.refresh_profile(pid)
    logger.info("[%s] Автопостинг %s", pid, "включён" if req.enabled else "выключен")
    return {"id": pid, "enabled": req.enabled}


def _find_profile(pid: str) -> dict[str, Any]:
    try:
        return get_profile(pid, load_config())
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


# ---------------------------------------------------------------- статус
def _ollama_online(cfg: dict[str, Any]) -> bool:
    """Пинг Ollama кэшируется на 5 сек, чтобы опрос раз в 2 сек не грузил сеть."""
    from core.local_ai import ollama_available

    now = time.monotonic()
    if now - _OLLAMA_CACHE["at"] > 5:
        _OLLAMA_CACHE["online"] = ollama_available(cfg, timeout=1.0)
        _OLLAMA_CACHE["at"] = now
    return bool(_OLLAMA_CACHE["online"])


def _count_files(folder: Path, pattern: str) -> int:
    return sum(1 for _ in folder.glob(pattern)) if folder.is_dir() else 0


def _profile_status(prof: dict[str, Any], cfg: dict[str, Any], next_runs: dict, today: dict) -> dict[str, Any]:
    pid = prof["id"]
    vk_token = (prof.get("vk") or {}).get("access_token")
    rt = prof.get("rutube") or {}
    rutube_base = str(cfg.get("rutube", {}).get("public_base_url") or "").strip()
    return {
        "id": pid,
        "name": prof.get("name", pid),
        "enabled": bool(prof.get("enabled", True)),
        "proxy": bool(prof.get("proxy")),
        "session": session_path(pid, cfg).is_file(),
        "vk": bool(vk_token),
        "rutube": bool(rt.get("access_token")),
        "rutube_url_set": bool(rutube_base),
        "queue": _count_files(queue_dir(pid, cfg), "*.mp4"),
        "uploaded": _count_files(uploaded_dir(pid, cfg), "*.mp4"),
        "next_run": next_runs.get(pid),
        "today": today.get(pid, []),
        "tasks": {
            "login": _task_snapshot(f"login:{pid}"),
            "publish": _task_snapshot(f"publish:{pid}"),
        },
    }


@app.get("/api/doctor")
def doctor(slow: bool = True) -> dict[str, Any]:
    """Проверка окружения (кнопка «Проверить окружение»). slow=false — без браузера и Ollama."""
    from core.doctor import run_checks

    return run_checks(load_config(), include_slow=slow)


@app.get("/api/status")
def status() -> dict[str, Any]:
    cfg = load_config()
    next_runs = scheduler.get_next_runs() if scheduler else {}
    today = scheduler.get_today_runs() if scheduler else {}
    jobs = len(scheduler.scheduler.get_jobs()) if scheduler and scheduler.is_running else 0
    return {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": cfg.get("schedule", {}).get("timezone", ""),
        "ollama": {"online": _ollama_online(cfg), "enabled": bool(cfg.get("ollama", {}).get("enabled", True))},
        "scheduler": {"running": bool(scheduler and scheduler.is_running), "jobs": jobs},
        "pipeline": _task_snapshot("pipeline"),
        "profiles": [_profile_status(p, cfg, next_runs, today) for p in cfg.get("profiles", [])],
        "logs": list(LOG_BUFFER)[-200:],
    }


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(TEMPLATE.read_text(encoding="utf-8"))
