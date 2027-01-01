"""Очередь публикаций и автопостинг 3 раза в день в случайных минутах окон.

Использует APScheduler (BackgroundScheduler):
- ежедневно в 00:05 планирует 3 разовых задачи (DateTrigger) на каждый активный профиль;
- ``refresh_profile(pid)`` перепланирует один профиль (переключатель в веб-панели);
- ``get_next_runs()`` / ``get_today_runs()`` отдают точное время постов для веб-интерфейса.

Флаг ``profiles[].enabled`` — главный переключатель: профиль с ``enabled: false``
не рендерится и не публикуется.
"""
from __future__ import annotations

import random
import shutil
import threading
from collections import defaultdict
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from core import load_config, logger
from posting import get_profile, queue_dir, session_path, uploaded_dir

_LOCKS: dict[str, threading.Lock] = defaultdict(threading.Lock)
_LOCKS_GUARD = threading.Lock()


def _profile_lock(profile_id: str) -> threading.Lock:
    """Один пост за раз на профиль: ручная выгрузка и таймер не возьмут один файл."""
    with _LOCKS_GUARD:
        return _LOCKS[profile_id]


def _pick_in_window(window: str, tz: ZoneInfo, now: datetime) -> datetime | None:
    """Случайное время внутри окна 'HH:MM-HH:MM' на дату ``now`` (не в прошлом)."""
    try:
        start_str, end_str = window.split("-", 1)
        sh, sm = (int(x) for x in start_str.strip().split(":"))
        eh, em = (int(x) for x in end_str.strip().split(":"))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Некорректное окно публикации: {window!r}") from exc
    day = now.date()
    start = datetime.combine(day, dtime(sh, sm, 0), tzinfo=tz)
    end = datetime.combine(day, dtime(eh, em, 59), tzinfo=tz)
    if end <= now:
        return None
    start = max(start, now + timedelta(seconds=30))
    if start >= end:
        return None
    delta = (end - start).total_seconds()
    return start + timedelta(seconds=random.uniform(0, delta))


def _windows(config: dict[str, Any]) -> dict[str, str]:
    return (
        config.get("schedule_windows")
        or config.get("schedule", {}).get("windows")
        or {"morning": "08:00-10:00", "day": "13:00-15:00", "evening": "19:00-22:00"}
    )


def _move_to_uploaded(src: Path, dest_dir: Path) -> Path:
    """Перенести файл в uploaded/{profile_id}/ без перезаписи существующих."""
    dest = dest_dir / src.name
    if dest.exists():
        stamp = datetime.now().strftime("%H%M%S")
        dest = dest_dir / f"{src.stem}_{stamp}{src.suffix}"
    try:
        src.replace(dest)
    except OSError:  # разные файловые системы
        shutil.move(str(src), str(dest))
    return dest


def publish_next_for_profile(
    profile_id: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Опубликовать самый старый ролик из queue/{profile_id}/ на всех настроенных площадках.

    После хотя бы одной успешной загрузки .mp4 и парный .txt переносятся
    в uploaded/{profile_id}/. Ошибка одной площадки не ломает остальные.
    Конфиг читается заново, чтобы токены и сессии из config.json работали без перезапуска.
    """
    with _profile_lock(profile_id):
        return _publish_next_locked(profile_id, config)


def _publish_next_locked(profile_id: str, config: dict[str, Any] | None) -> dict[str, Any]:
    cfg = config or load_config()
    prof = get_profile(profile_id, cfg)
    qdir = queue_dir(profile_id, cfg)
    videos = sorted(qdir.glob("*.mp4"), key=lambda p: (p.stat().st_mtime, p.name))
    if not videos:
        logger.info("[%s] Очередь пуста — нечего публиковать", profile_id)
        return {"ok": False, "profile": profile_id, "reason": "очередь пуста", "results": {}}

    video = videos[0]
    txt = video.with_suffix(".txt")
    caption = txt.read_text(encoding="utf-8").strip() if txt.is_file() else ""
    platforms = set(prof.get("platforms") or ["tiktok", "vk", "rutube"])
    results: dict[str, Any] = {}

    # 1. TikTok — Playwright + индивидуальный прокси профиля (только при наличии сессии)
    if "tiktok" in platforms:
        state = session_path(profile_id, cfg)
        if state.is_file():
            try:
                from posting.tiktok_uploader import upload_to_tiktok

                results["tiktok"] = upload_to_tiktok(profile_id, video, caption, cfg)
            except Exception as exc:  # noqa: BLE001
                logger.error("[%s] TikTok: непредвиденная ошибка: %s", profile_id, exc)
                results["tiktok"] = {"ok": False, "platform": "tiktok", "error": str(exc)}
        else:
            results["tiktok"] = {"ok": False, "platform": "tiktok", "skipped": True,
                                 "reason": f"нет сессии {state.name}"}

    # 2. VK Клипы — прямой API без прокси
    if "vk" in platforms:
        vk_cfg = prof.get("vk") or {}
        if vk_cfg.get("access_token"):
            try:
                from posting.social_api import upload_to_vk_clips

                results["vk"] = upload_to_vk_clips(
                    vk_cfg["access_token"], vk_cfg.get("group_id"), video, caption, cfg,
                    auto_comments=prof.get("auto_comment") or None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("[%s] VK: непредвиденная ошибка: %s", profile_id, exc)
                results["vk"] = {"ok": False, "platform": "vk", "error": str(exc)}
        else:
            results["vk"] = {"ok": False, "platform": "vk", "skipped": True, "reason": "нет токена"}

    # 3. Rutube — прямой API без прокси
    if "rutube" in platforms:
        rt_cfg = prof.get("rutube") or {}
        if rt_cfg.get("access_token"):
            try:
                from posting.social_api import upload_to_rutube

                results["rutube"] = upload_to_rutube(rt_cfg["access_token"], video, caption, cfg)
            except Exception as exc:  # noqa: BLE001
                logger.error("[%s] Rutube: непредвиденная ошибка: %s", profile_id, exc)
                results["rutube"] = {"ok": False, "platform": "rutube", "error": str(exc)}
        else:
            results["rutube"] = {"ok": False, "platform": "rutube", "skipped": True,
                                 "reason": "нет токена"}

    any_ok = any(isinstance(r, dict) and r.get("ok") for r in results.values())
    if any_ok:
        dest_dir = uploaded_dir(profile_id, cfg)
        _move_to_uploaded(video, dest_dir)
        if txt.is_file():
            _move_to_uploaded(txt, dest_dir)
        poster = video.with_suffix(".jpg")
        if poster.is_file():
            _move_to_uploaded(poster, dest_dir)
        logger.info("[%s] Опубликовано и перенесено в uploaded/: %s", profile_id, video.name)
    else:
        logger.warning("[%s] Ни одна площадка не подтвердила публикацию — ролик остался в очереди",
                       profile_id)
    return {
        "ok": any_ok,
        "profile": profile_id,
        "video": str(video),
        "caption": caption,
        "results": results,
        "moved": any_ok,
    }


class PostScheduler:
    """Планировщик разовых публикаций по 3 раза в день на каждый включённый профиль."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or load_config()
        self.tz = ZoneInfo(self.config.get("schedule", {}).get("timezone", "Europe/Moscow"))
        self.scheduler = BackgroundScheduler(timezone=self.tz)
        self._runs: dict[str, list[datetime]] = defaultdict(list)
        self._lock = threading.RLock()

    @property
    def is_running(self) -> bool:
        return bool(self.scheduler.running)

    def start(self) -> None:
        """Запустить APScheduler и поставить задачи на сегодня и на ежедневный план."""
        with self._lock:
            if not self.scheduler.running:
                self.scheduler.start()
            plan_time = self.config.get("schedule", {}).get("daily_plan_time", "00:05")
            hh, mm = (int(x) for x in plan_time.split(":"))
            self.scheduler.add_job(
                self._plan_day,
                CronTrigger(hour=hh, minute=mm, timezone=self.tz),
                id="daily_plan",
                replace_existing=True,
            )
            self._plan_day()

    def stop(self) -> None:
        with self._lock:
            if self.scheduler.running:
                self.scheduler.shutdown(wait=False)

    def refresh_profile(self, profile_id: str) -> None:
        """Перепланировать один профиль после переключения enabled в веб-панели."""
        with self._lock:
            self.config = load_config()
            self._remove_profile_jobs(profile_id)
            self._runs.pop(profile_id, None)
            prof = next((p for p in self._active_profiles() if p["id"] == profile_id), None)
            if prof is None:
                logger.info("[%s] Автопостинг выключен — задачи сняты", profile_id)
                return
            self._plan_profiles([prof], datetime.now(self.tz))

    def _remove_profile_jobs(self, profile_id: str) -> None:
        for job in self.scheduler.get_jobs():
            if job.id.startswith(f"post_{profile_id}_"):
                try:
                    self.scheduler.remove_job(job.id)
                except JobLookupError:
                    pass

    def _active_profiles(self) -> list[dict[str, Any]]:
        return [p for p in self.config.get("profiles", []) if p.get("enabled", True)]

    def _plan_day(self, now: datetime | None = None) -> dict[str, list[datetime]]:
        """Ежедневное планирование: 3 случайных времени на каждый включённый профиль."""
        with self._lock:
            self.config = load_config()
            now = now or datetime.now(self.tz)
            if now.tzinfo is None:
                now = now.replace(tzinfo=self.tz)
            for pid in list(self._runs):
                self._runs[pid] = [dt for dt in self._runs[pid] if dt > now]
            return self._plan_profiles(self._active_profiles(), now)

    def _plan_profiles(self, profiles: list[dict[str, Any]], now: datetime) -> dict[str, list[datetime]]:
        windows = _windows(self.config)
        planned: dict[str, list[datetime]] = {}
        for prof in profiles:
            pid = prof["id"]
            self._remove_profile_jobs(pid)
            times: list[datetime] = []
            for name, window in windows.items():
                run_at = _pick_in_window(window, self.tz, now)
                if run_at is None:
                    continue
                self.scheduler.add_job(
                    publish_next_for_profile,
                    trigger=DateTrigger(run_date=run_at, timezone=self.tz),
                    args=[pid],
                    id=f"post_{pid}_{name}_{run_at.strftime('%Y%m%d')}",
                    name=f"{pid} · {name}",
                    replace_existing=True,
                )
                times.append(run_at)
            times.sort()
            self._runs[pid] = times
            planned[pid] = times
            logger.info("Запланировано для %s: %s", pid,
                        ", ".join(t.strftime("%H:%M") for t in times) or "окна уже прошли")
        return planned

    def get_next_runs(self) -> dict[str, str | None]:
        """Ближайшее время поста для каждого включённого профиля ('YYYY-MM-DD HH:MM')."""
        now = datetime.now(self.tz)
        result: dict[str, str | None] = {}
        with self._lock:
            for prof in self._active_profiles():
                pid = prof["id"]
                upcoming = [dt for dt in self._runs.get(pid, []) if dt > now]
                result[pid] = min(upcoming).strftime("%Y-%m-%d %H:%M") if upcoming else None
        return result

    def get_today_runs(self) -> dict[str, list[dict[str, Any]]]:
        """Времена постов на сегодня: [{'time': 'HH:MM', 'done': bool}] по профилям."""
        now = datetime.now(self.tz)
        out: dict[str, list[dict[str, Any]]] = {}
        with self._lock:
            for prof in self._active_profiles():
                pid = prof["id"]
                out[pid] = [
                    {"time": dt.strftime("%H:%M"), "done": dt <= now}
                    for dt in sorted(self._runs.get(pid, []))
                    if dt.date() == now.date()
                ]
        return out


__all__ = ["PostScheduler", "publish_next_for_profile"]
