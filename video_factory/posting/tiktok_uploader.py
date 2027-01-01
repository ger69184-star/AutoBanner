"""Загрузка в TikTok через синхронный Playwright с индивидуальным прокси профиля.

Прокси применяется ТОЛЬКО к запускаемому окну Chromium (browser.launch(proxy=...)),
не меняя сетевые настройки системы. Сессия хранится в sessions/{profile_id}.json.
"""
from __future__ import annotations

import os
import random
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from core import load_config, logger, resolve_path
from posting import (
    ANTIDETECT_JS,
    USER_AGENTS,
    get_profile,
    human_delay,
    session_path,
)
from posting.proxy_guard import ProxyLeakError, check_exit_ip

UPLOAD_BUTTONS = [
    '[data-e2e="upload-button"]',
    'button:has-text("Загрузить")',
    'a:has-text("Загрузить")',
    'button:has-text("Upload")',
    '[data-e2e="upload-tab"]',
]
FILE_INPUTS = [
    'input[type="file"][accept*="video"]',
    'input[type="file"]',
]
CAPTION_FIELDS = [
    '[data-e2e="post_video_description_textarea"]',
    'textarea[placeholder*="Опишите"]',
    'textarea[placeholder*="Description"]',
    'div[contenteditable="true"]',
]
PUBLISH_BUTTONS = [
    '[data-e2e="post_video_button"]',
    'button:has-text("Опубликовать")',
    'button:has-text("Post")',
]
COMMENT_INPUTS = [
    '[data-e2e="comment-input"] [contenteditable="true"]',
    'div[data-e2e="comment-input"]',
    'div[contenteditable="true"][role="textbox"]',
    'textarea[placeholder*="омментар"]',
    'textarea[placeholder*="omment"]',
]
COMMENT_POST_BUTTONS = [
    '[data-e2e="comment-post"]',
    'button:has-text("Опубликовать")',
    'button:has-text("Post")',
]
SUCCESS_MARKERS = [
    '[data-e2e="publish_success"]',
    'text=Ваше видео было отправлено на проверку',
    'text=Опубликовано',
    'text=Your video is now public',
    'text=Video posted',
]


def _proxy_config(profile: dict[str, Any]) -> dict[str, str] | None:
    """Преобразовать прокси из config.json в формат Playwright (без утечки пароля в лог)."""
    raw = str(profile.get("proxy") or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError(f"Некорректный формат прокси профиля {profile.get('id')}: {raw!r}")
    scheme = parsed.scheme.replace("socks5h", "socks5")
    server = f"{scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    result = {"server": server}
    if parsed.username:
        result["username"] = parsed.username
    if parsed.password:
        result["password"] = parsed.password
    logger.info("Профиль %s: прокси только для браузера → %s", profile.get("id"), server)
    return result


def _first_visible(page: Any, selectors: list[str], timeout_ms: int, label: str) -> Any:
    """Найти первый видимый элемент из списка селекторов (TikTok часто меняет DOM)."""
    per = max(1500, timeout_ms // max(1, len(selectors)))
    last_err: Exception | None = None
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=per)
            return loc
        except Exception as exc:  # noqa: BLE001 — пробуем следующий селектор
            last_err = exc
    raise RuntimeError(f"Не найден элемент «{label}» ({', '.join(selectors)}): {last_err}")


def _wait_any(page: Any, selectors: list[str], timeout_ms: int, label: str) -> Any:
    """Дождаться появления любого из маркеров."""
    per = max(1500, timeout_ms // max(1, len(selectors)))
    last_err: Exception | None = None
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=per)
            return loc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"Не дождались «{label}»: {last_err}")


def _open_browser(
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    headless: bool,
    storage_state: Path | None = None,
) -> tuple[Any, Any, Any]:
    """Запустить Chromium с прокси профиля, антидетектом и разрешением 1920×1080."""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        proxy = _proxy_config(profile)
        launch_kwargs: dict[str, Any] = {
            "headless": headless,
            "args": ["--disable-blink-features=AutomationControlled", "--window-size=1920,1080"],
        }
        if proxy:
            launch_kwargs["proxy"] = proxy
        browser = pw.chromium.launch(**launch_kwargs)
    except Exception:
        # Не оставляем запущенный драйвер Playwright, если браузер не стартовал (например, неверный прокси).
        pw.stop()
        raise
    context_kwargs: dict[str, Any] = {
        "viewport": {"width": 1920, "height": 1080},
        "user_agent": USER_AGENTS[sum(ord(c) for c in str(profile.get("id", ""))) % len(USER_AGENTS)],
        "locale": "ru-RU",
        "timezone_id": (config.get("schedule") or {}).get("timezone", "Europe/Moscow"),
    }
    if storage_state and storage_state.is_file():
        context_kwargs["storage_state"] = str(storage_state)
    context = browser.new_context(**context_kwargs)
    context.add_init_script(ANTIDETECT_JS)
    return pw, browser, context


def _close_browser(pw: Any, browser: Any, context: Any) -> None:
    for closeable in (context, browser):
        try:
            if closeable is not None:
                closeable.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        if pw is not None:
            pw.stop()
    except Exception:  # noqa: BLE001
        pass


def login_and_save_session(profile_id: str, config: dict[str, Any] | None = None) -> Path:
    """Видимый браузер с прокси профиля → ручной вход → сохранение storage_state.

    Ожидание завершается при появлении куки ``sessionid`` ИЛИ по нажатию Enter в консоли.
    """
    cfg = config or load_config()
    profile = get_profile(profile_id, cfg)
    post = cfg.get("posting", {})
    dest = session_path(profile_id, cfg)
    dest.parent.mkdir(parents=True, exist_ok=True)
    timeout_sec = float(post.get("login_wait_sec", 600))
    tiktok_url = str(post.get("tiktok_url", "https://www.tiktok.com"))

    logger.info("Вход в TikTok для %s: откройте браузер и войдите вручную...", profile_id)
    pw, browser, context = _open_browser(profile, cfg, headless=False)
    enter_pressed = threading.Event()

    def _wait_enter() -> None:
        try:
            input(f"[{profile_id}] После входа нажмите Enter (или дождитесь куки sessionid): ")
        except (EOFError, OSError):
            return
        enter_pressed.set()

    threading.Thread(target=_wait_enter, daemon=True).start()
    try:
        page = context.new_page()
        page.goto(tiktok_url, wait_until="domcontentloaded",
                  timeout=int(post.get("page_timeout_ms", 30000)))
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if enter_pressed.is_set():
                logger.info("[%s] Получен Enter от пользователя", profile_id)
                break
            cookies = context.cookies()
            if any(c.get("name") == "sessionid" for c in cookies):
                logger.info("[%s] Обнаружена куки sessionid", profile_id)
                break
            time.sleep(2.0)
        else:
            raise TimeoutError(f"Не дождались входа в TikTok для {profile_id} за {timeout_sec:.0f} сек")

        context.storage_state(path=str(dest))
        os.chmod(dest, 0o600)
        logger.info("Сессия сохранена: %s", dest)
        return dest
    finally:
        _close_browser(pw, browser, context)


def leave_auto_comment(
    page: Any,
    profile: dict[str, Any],
    cfg: dict[str, Any],
    *,
    page_timeout: int,
) -> dict[str, Any]:
    """Оставить случайный комментарий из profile['auto_comment'] под только что опубликованным роликом.

    Если адрес ролика не известен по странице публикации, берётся первый ролик из профиля
    (TikTok открывает свой профиль по адресу /profile). Функция не бросает исключений.
    """
    pid = profile.get("id", "?")
    variants = [str(v).strip() for v in (profile.get("auto_comment") or []) if str(v).strip()]
    if not variants:
        return {"skipped": True, "reason": "auto_comment пуст"}
    text = random.choice(variants)
    tiktok_url = str((cfg.get("posting") or {}).get("tiktok_url", "https://www.tiktok.com"))
    try:
        if "/video/" not in page.url:
            page.goto(urljoin(tiktok_url.rstrip("/") + "/", "profile"),
                      wait_until="domcontentloaded", timeout=page_timeout)
            human_delay(cfg)
            link = _first_visible(page, ['a[href*="/video/"]'], page_timeout, "свой ролик в профиле")
            href = str(link.get_attribute("href") or "")
            if not href:
                raise RuntimeError("у ссылки на ролик нет адреса")
            page.goto(urljoin(tiktok_url, href), wait_until="domcontentloaded", timeout=page_timeout)
        human_delay(cfg)
        box = _first_visible(page, COMMENT_INPUTS, page_timeout, "поле комментария")
        box.click()
        box.fill(text)
        human_delay(cfg)
        _first_visible(page, COMMENT_POST_BUTTONS, page_timeout, "кнопка отправки комментария").click()
        time.sleep(2.0)
        logger.info("[%s] Автокомментарий оставлен: %s", pid, text)
        return {"ok": True, "text": text, "url": page.url}
    except Exception as exc:  # noqa: BLE001 — комментарий не должен портить публикацию
        logger.warning("[%s] Автокомментарий не оставлен: %s", pid, exc)
        return {"ok": False, "text": text, "error": str(exc)}


def upload_to_tiktok(
    profile_id: str,
    video_path: str | Path,
    caption: str,
    config: dict[str, Any] | None = None,
    *,
    headless: bool | None = None,
) -> dict[str, Any]:
    """Опубликовать видео в TikTok от имени профиля с его прокси и storage_state."""
    cfg = config or load_config()
    profile = get_profile(profile_id, cfg)
    post = cfg.get("posting", {})
    video = Path(video_path)
    if not video.is_file():
        raise FileNotFoundError(f"Видео не найдено: {video}")
    state = session_path(profile_id, cfg)
    if not state.is_file():
        raise FileNotFoundError(
            f"Нет сессии {state} — сначала выполните login_and_save_session('{profile_id}')"
        )
    if headless is None:
        headless = bool(post.get("headless", False))
    timeout_ms = int(float(post.get("upload_timeout_sec", 300)) * 1000)
    page_timeout = int(post.get("page_timeout_ms", 30000))
    tiktok_url = str(post.get("tiktok_url", "https://www.tiktok.com"))

    pw, browser, context = _open_browser(profile, cfg, headless=headless, storage_state=state)
    try:
        # Kill-switch: до любого перехода на TikTok проверяем выходной IP прокси.
        check_exit_ip(context, profile, cfg)
        page = context.new_page()
        page.set_default_timeout(timeout_ms)
        page.goto(tiktok_url, wait_until="domcontentloaded", timeout=page_timeout)
        human_delay(cfg)

        # 1. Открыть форму загрузки
        _first_visible(page, UPLOAD_BUTTONS, page_timeout, "кнопка загрузки").click()
        human_delay(cfg)

        # 2. Выбрать видеофайл
        file_input = _first_visible(page, FILE_INPUTS, page_timeout, "поле выбора файла")
        file_input.set_input_files(str(video.resolve()))
        logger.info("[%s] Файл отправлен в TikTok: %s", profile_id, video.name)

        # 3. Дождаться окончания загрузки видео
        try:
            _wait_any(page, ["text=Загрузка завершена", "text=Upload complete",
                             '[data-e2e="upload-status"]'], min(timeout_ms, 180000),
                      "завершение загрузки")
        except RuntimeError:
            logger.warning("[%s] Маркер завершения не найден — проверяем кнопку публикации", profile_id)
        publish_btn = _first_visible(page, PUBLISH_BUTTONS, timeout_ms, "кнопка публикации")
        publish_btn.wait_for(state="visible", timeout=timeout_ms)

        # 4. Вставить описание
        if caption:
            caption_field = _first_visible(page, CAPTION_FIELDS, page_timeout, "поле описания")
            caption_field.fill(caption)
            human_delay(cfg)

        # 5. Нажать «Опубликовать» и дождаться подтверждения
        _first_visible(page, PUBLISH_BUTTONS, page_timeout, "кнопка «Опубликовать»").click()
        confirmed = False
        try:
            _wait_any(page, SUCCESS_MARKERS, min(timeout_ms, 120000), "подтверждение публикации")
            confirmed = True
        except RuntimeError:
            try:
                page.wait_for_url("**/video/**", timeout=min(timeout_ms, 60000))
                confirmed = True
            except Exception:  # noqa: BLE001
                pass
        if not confirmed:
            raise RuntimeError("Не удалось подтвердить публикацию в TikTok")

        logger.info("[%s] Опубликовано в TikTok: %s", profile_id, video.name)
        # Автокомментарий не влияет на результат публикации: ошибки только логируются.
        comment = leave_auto_comment(page, profile, cfg, page_timeout=page_timeout)
        return {"ok": True, "platform": "tiktok", "profile": profile_id,
                "video": str(video), "caption": caption, "comment": comment}
    except ProxyLeakError as exc:
        logger.error("[%s] Публикация прервана (защита IP): %s", profile_id, exc)
        return {"ok": False, "platform": "tiktok", "profile": profile_id, "error": str(exc),
                "blocked_by": "proxy_guard"}
    except Exception as exc:  # noqa: BLE001 — ошибка одной площадки не ломает цикл
        logger.error("[%s] Ошибка загрузки в TikTok: %s", profile_id, exc)
        if post.get("save_debug_screenshots"):
            try:
                shot = resolve_path("work/screenshots") / f"{profile_id}_tiktok_error.png"
                shot.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(shot), full_page=False)
                logger.info("Скриншот ошибки: %s", shot)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": False, "platform": "tiktok", "profile": profile_id, "error": str(exc)}
    finally:
        _close_browser(pw, browser, context)


__all__ = ["leave_auto_comment", "login_and_save_session", "upload_to_tiktok"]
