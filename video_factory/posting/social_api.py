"""Прямая загрузка в VK Клипы и Rutube через официальные API (БЕЗ прокси).

Каждая функция обёрнута в try/except и возвращает словарь результата, поэтому
ошибка на одной площадке не прерывает общий цикл публикации.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import random

import requests

from core import load_config, logger
from posting import split_caption


def _direct_session(timeout: int) -> requests.Session:
    """Сессия requests, игнорирующая системные прокси (HTTP_PROXY и т.п.)."""
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": "AutoBanner/1.0"})
    return session


def _raise_for_status(resp: requests.Response, context: str) -> None:
    if resp.status_code >= 400:
        raise RuntimeError(f"{context}: HTTP {resp.status_code} — {resp.text[:500]}")


def leave_vk_auto_comment(
    vk_token: str,
    owner_id: int | str | None,
    video_id: int | str | None,
    variants: list[str],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Оставить случайный комментарий под роликом VK через video.createComment.

    Не бросает исключений: комментарий не должен отменять уже сделанную публикацию.
    """
    texts = [str(v).strip() for v in variants if str(v).strip()]
    if not texts:
        return {"skipped": True, "reason": "auto_comment пуст"}
    if owner_id in (None, "") or video_id in (None, ""):
        return {"ok": False, "error": "VK не вернул owner_id/video_id для комментария"}
    cfg = config or load_config()
    vk_cfg = cfg.get("vk", {})
    api_base = str(vk_cfg.get("api_base", "https://api.vk.com/method")).rstrip("/")
    timeout = int(vk_cfg.get("timeout", 120))
    text = random.choice(texts)
    session = _direct_session(timeout)
    try:
        resp = session.post(
            f"{api_base}/video.createComment",
            data={
                "access_token": vk_token,
                "v": vk_cfg.get("api_version", "5.199"),
                "owner_id": int(owner_id),
                "video_id": int(video_id),
                "message": text,
            },
            timeout=timeout,
        )
        _raise_for_status(resp, "VK video.createComment")
        payload = resp.json()
        if "error" in payload:
            err = payload["error"]
            raise RuntimeError(f"VK API error {err.get('error_code')}: {err.get('error_msg')}")
        logger.info("VK: автокомментарий оставлен под видео %s_%s", owner_id, video_id)
        return {"ok": True, "text": text, "comment_id": (payload.get("response") or {}).get("comment_id")}
    except Exception as exc:  # noqa: BLE001
        logger.warning("VK: автокомментарий не оставлен: %s", exc)
        return {"ok": False, "text": text, "error": str(exc)}
    finally:
        session.close()


def upload_to_vk_clips(
    vk_token: str | None,
    vk_group_id: int | str | None,
    video_path: str | Path,
    caption: str,
    config: dict[str, Any] | None = None,
    *,
    auto_comments: list[str] | None = None,
) -> dict[str, Any]:
    """Загрузить вертикальное видео в VK Клипы через video.save (is_short=1, wallpost=1).

    Если передан ``auto_comments`` — после успешной загрузки оставляется случайный комментарий.
    """
    result: dict[str, Any] = {"ok": False, "platform": "vk"}
    if not vk_token:
        return {**result, "skipped": True, "reason": "не указан vk_token"}
    video = Path(video_path)
    if not video.is_file():
        return {**result, "error": f"Видео не найдено: {video}"}

    cfg = config or load_config()
    vk_cfg = cfg.get("vk", {})
    api_base = str(vk_cfg.get("api_base", "https://api.vk.com/method")).rstrip("/")
    timeout = int(vk_cfg.get("timeout", 120))
    title, description = split_caption(caption)

    session = _direct_session(timeout)
    try:
        params: dict[str, Any] = {
            "access_token": vk_token,
            "v": vk_cfg.get("api_version", "5.199"),
            "is_short": 1,
            "wallpost": 1,
            "name": title or video.stem,
            "description": description,
        }
        if vk_group_id not in (None, ""):
            params["group_id"] = int(vk_group_id)

        resp = session.post(f"{api_base}/video.save", data=params, timeout=timeout)
        _raise_for_status(resp, "VK video.save")
        payload = resp.json()
        if "error" in payload:
            err = payload["error"]
            raise RuntimeError(f"VK API error {err.get('error_code')}: {err.get('error_msg')}")
        data = payload.get("response") or {}
        upload_url = data.get("upload_url")
        if not upload_url:
            raise RuntimeError(f"VK video.save не вернул upload_url: {str(payload)[:400]}")

        last_err: Exception | None = None
        # VK в разных версиях принимает поле video_file или file
        for field in ("video_file", "file"):
            try:
                with video.open("rb") as fh:
                    up = session.post(
                        upload_url,
                        files={field: (video.name, fh, "video/mp4")},
                        timeout=timeout,
                    )
                _raise_for_status(up, "VK upload")
                uploaded = up.json()
                if isinstance(uploaded, dict) and not uploaded.get("error"):
                    inner = uploaded.get("response") if isinstance(uploaded.get("response"), dict) else uploaded
                    logger.info("Загружено в VK Клипы: %s (video_id=%s)", video.name, inner.get("video_id"))
                    out: dict[str, Any] = {
                        "ok": True,
                        "platform": "vk",
                        "video": str(video),
                        "video_id": inner.get("video_id") or data.get("video_id"),
                        "owner_id": inner.get("owner_id") or data.get("owner_id"),
                    }
                    if auto_comments:
                        out["comment"] = leave_vk_auto_comment(
                            vk_token, out["owner_id"], out["video_id"], auto_comments, cfg,
                        )
                    return out
                last_err = RuntimeError(f"VK upload вернул ошибку: {str(uploaded)[:400]}")
            except (ValueError, RuntimeError, requests.RequestException) as exc:
                last_err = exc
        raise last_err or RuntimeError("Не удалось загрузить файл в VK")
    except Exception as exc:  # noqa: BLE001
        logger.error("Ошибка загрузки в VK Клипы: %s", exc)
        return {**result, "error": str(exc)}
    finally:
        session.close()


def upload_to_rutube(
    rutube_token: str | None,
    video_path: str | Path,
    caption: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Публикация в Rutube через официальный PartnerAPI.

    PartnerAPI НЕ принимает multipart-загрузку локального файла: нужен абсолютный URL
    файла на внешнем хранилище, доступном Rutube. Поэтому:
    ``rutube.public_base_url`` + имя файла → ``POST {api_base}/api/video/`` с ``url``,
    ``title`` и ``description`` из caption; авторизация — Bearer JWT.
    """
    from urllib.parse import quote

    result: dict[str, Any] = {"ok": False, "platform": "rutube"}
    if not rutube_token:
        return {**result, "skipped": True, "reason": "не указан rutube_token"}
    video = Path(video_path)
    if not video.is_file():
        return {**result, "error": f"Видео не найдено: {video}"}

    cfg = config or load_config()
    rt_cfg = cfg.get("rutube", {})
    public_base = str(rt_cfg.get("public_base_url", "") or "").strip().rstrip("/")
    if not public_base.startswith(("http://", "https://")):
        return {**result, "error": (
            "Не задан config.json → rutube.public_base_url: PartnerAPI Rutube принимает "
            "только URL файла на внешнем хранилище. Разместите ролики по этому адресу."
        )}
    api_base = str(rt_cfg.get("api_base", "https://rutube.ru")).rstrip("/")
    create_path = str(rt_cfg.get("create_path", "/api/video/"))
    timeout = int(rt_cfg.get("timeout", 300))
    title, description = split_caption(caption)
    file_url = f"{public_base}/{quote(video.name)}"

    session = _direct_session(timeout)
    session.headers.update({"Authorization": f"Bearer {rutube_token}"})
    try:
        resp = session.post(
            f"{api_base}/{create_path.lstrip('/')}",
            json={
                "url": file_url,
                "title": (title or video.stem)[:100],
                "description": description[:5000],
            },
            timeout=timeout,
        )
        _raise_for_status(resp, "Rutube PartnerAPI")
        payload = resp.json() if resp.content else {}
        logger.info("Rutube принял задачу загрузки: %s", file_url)
        return {
            "ok": True,
            "platform": "rutube",
            "video": str(video),
            "url": file_url,
            "video_id": payload.get("id") if isinstance(payload, dict) else None,
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("Ошибка загрузки в Rutube: %s", exc)
        return {**result, "error": str(exc)}
    finally:
        session.close()


__all__ = ["leave_vk_auto_comment", "upload_to_rutube", "upload_to_vk_clips"]
