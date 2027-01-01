"""Защита от утечки IP: проверка выходного адреса прокси ДО публикации.

Если прокси профиля отвалился или вернул российский адрес, публикация в TikTok
прерывается, чтобы аккаунт не светился с домашнего IP (риск теневого бана).

Схема проверки (fail-closed — при любой ошибке публикация не начинается):
1. Запрос к сервису IP (по умолчанию api.ipify.org) через тот же прокси, что и браузер.
   Ошибка или таймаут → ошибка.
2. Сравнение с локальным IP без прокси: совпадение значит, что прокси не работает.
3. Геолокация выходного IP через ip-api.com: страна из block_countries → ошибка.

Запрос к ipify делается через ``context.request`` Playwright-контекста с прокси,
поэтому не требует отдельных библиотек. Прямой запрос без прокси (для шага 2)
использует ``requests`` с ``trust_env=False``, как и остальные прямые запросы проекта.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import requests

from core import logger

DEFAULT_GUARD: dict[str, Any] = {
    "enabled": True,
    "timeout_ms": 10000,
    "check_url": "https://api.ipify.org?format=json",
    "geo_url": "http://ip-api.com/json/{ip}?fields=status,countryCode,query",
    "block_countries": ["RU"],
}

# Кэш локального IP без прокси: один запрос на процесс, а не на каждую публикацию.
_local_ip_cache: dict[str, str | None] = {}


class ProxyLeakError(RuntimeError):
    """Выходной IP прокси не прошёл проверку — публикация прервана."""


def guard_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Настройки из config.json → proxy_guard, поверх значений по умолчанию."""
    merged = dict(DEFAULT_GUARD)
    merged.update((config or {}).get("proxy_guard", {}) or {})
    return merged


def profile_has_proxy(profile: dict[str, Any]) -> bool:
    return bool(str(profile.get("proxy") or "").strip())


def _local_ip(check_url: str, timeout_ms: int) -> str | None:
    """Внешний IP без прокси. None, если узнать не удалось (тогда шаг 2 пропускается)."""
    if check_url in _local_ip_cache:
        return _local_ip_cache[check_url]
    ip: str | None = None
    session = requests.Session()
    session.trust_env = False
    try:
        resp = session.get(check_url, timeout=timeout_ms / 1000)
        if resp.ok:
            ip = str(resp.json().get("ip") or "") or None
    except Exception as exc:  # noqa: BLE001 — вспомогательный запрос: сбой не должен ронять публикацию
        logger.warning("Не удалось узнать локальный IP без прокси: %s", exc)
    finally:
        session.close()
    if ip:  # неудачу не кэшируем: иначе сверка с домашним IP отключится до перезапуска
        _local_ip_cache[check_url] = ip
    return ip


def _get_json(context: Any, url: str, timeout_ms: int) -> dict[str, Any]:
    """GET через контекст Playwright (с прокси профиля)."""
    resp = context.request.get(url, timeout=timeout_ms)
    if not resp.ok:
        raise ProxyLeakError(f"HTTP {resp.status} от {urlparse(url).hostname}")
    data = resp.json()
    if not isinstance(data, dict):
        raise ProxyLeakError(f"Неожиданный ответ от {urlparse(url).hostname}")
    return data


def check_exit_ip(
    context: Any,
    profile: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Проверить выходной IP прокси. Возвращает сведения; при провале — ProxyLeakError.

    Профиль без прокси не проверяется (сетевой маршрут тогда не задан конфигом).
    """
    settings = guard_settings(config)
    pid = profile.get("id", "?")
    if not settings.get("enabled", True):
        return {"checked": False, "reason": "отключено в config.json"}
    if not profile_has_proxy(profile):
        return {"checked": False, "reason": "у профиля нет прокси"}

    timeout_ms = int(settings["timeout_ms"])
    try:
        exit_ip = str(_get_json(context, str(settings["check_url"]), timeout_ms).get("ip") or "")
    except Exception as exc:  # noqa: BLE001 — любой сбой = прокси недоступен
        raise ProxyLeakError(f"[{pid}] прокси не отвечает на проверку IP: {exc}") from exc
    if not exit_ip:
        raise ProxyLeakError(f"[{pid}] сервис IP не вернул адрес")

    local = _local_ip(str(settings["check_url"]), timeout_ms)
    if local and exit_ip == local:
        raise ProxyLeakError(f"[{pid}] выходной IP совпал с домашним ({exit_ip}): прокси не работает")

    try:
        geo_url = str(settings["geo_url"]).format(ip=exit_ip)
        geo = _get_json(context, geo_url, timeout_ms)
    except Exception as exc:  # noqa: BLE001 — без геолокации не публикуем (fail-closed)
        raise ProxyLeakError(f"[{pid}] не удалось определить страну IP {exit_ip}: {exc}") from exc
    country = str(geo.get("countryCode") or "").upper()
    blocked = {str(c).upper() for c in settings.get("block_countries", [])}
    if country and country in blocked:
        raise ProxyLeakError(f"[{pid}] выходной IP {exit_ip} в стране {country} — публикация запрещена")

    logger.info("[%s] Проверка прокси пройдена: IP %s, страна %s", pid, exit_ip, country or "?")
    return {"checked": True, "ip": exit_ip, "country": country, "local_ip": local}


__all__ = ["ProxyLeakError", "check_exit_ip", "guard_settings", "profile_has_proxy"]
