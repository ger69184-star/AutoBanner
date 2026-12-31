"""Локальный ИИ через Ollama API (по умолчанию http://localhost:11434, qwen2.5:3b).

Обе функции имеют жёсткую защиту от сбоев (try/except + таймаут 15 сек):
- ``is_ad_segment`` при любой ошибке возвращает False (опираемся только на OCR);
- ``generate_captions`` при любой ошибке возвращает случайные шаблоны
  из ``captions_fallback`` в config.json.
"""
from __future__ import annotations

import json
import random
import re
from typing import Any

import requests

from core import load_config, logger

DEFAULT_URL = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "qwen2.5:3b"
DEFAULT_TIMEOUT = 15

AD_SYSTEM_PROMPT = (
    "Ты — строгий классификатор видеоконтента. Твоя задача: отличить вшитую рекламную "
    "интеграцию от обычного диалога или сюжета ролика.\n"
    "Правила:\n"
    "1) Ответь ТОЛЬКО валидным JSON вида {\"answer\": \"YES\"} или {\"answer\": \"NO\"}, "
    "без пояснений и других слов.\n"
    "2) YES — если текст явно содержит рекламу: ставки, казино, букмекерская контора, "
    "промокод, бонус за регистрацию, спонсорство, рекламу товара/услуги, призыв перейти "
    "по ссылке, написать в Telegram, скачать приложение или купить.\n"
    "3) NO — если это часть сюжета, диалог, шутка, имя, подпись, субтитр или простое "
    "упоминание без призыва к действию.\n"
    "4) При сомнении выбирай NO, чтобы не вырезать живой кадр."
)

CAPTIONS_SYSTEM_PROMPT = (
    "Ты — сценарист коротких вертикальных видео (TikTok, Shorts, VK Клипы). "
    "Пиши на русском языке, коротко, плотно, без словесного мусора и повторов. "
    "Отвечай ТОЛЬКО валидным JSON без пояснений."
)


def _ollama_cfg(config: dict[str, Any] | None = None) -> dict[str, Any]:
    return (config if config is not None else load_config()).get("ollama", {})


def _extract_json(raw: str | None) -> Any:
    """Достать JSON из ответа модели (в том числе из markdown-обёртки)."""
    if not raw:
        return None
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                continue
    return None


def _post_generate(
    prompt: str,
    system: str,
    config: dict[str, Any] | None = None,
    *,
    temperature: float = 0.1,
    timeout: float | None = None,
    num_ctx: int | None = None,
) -> str | None:
    """Один запрос к /api/generate. Таймаут по умолчанию 15 сек; для длинных блоков — больше."""
    cfg = _ollama_cfg(config)
    if not cfg.get("enabled", True):
        return None
    options: dict[str, Any] = {"temperature": temperature}
    if num_ctx:
        options["num_ctx"] = int(num_ctx)  # иначе Ollama обрежет длинный блок текста
    payload = {
        "model": cfg.get("model", DEFAULT_MODEL),
        "system": system,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": options,
    }
    limit = timeout if timeout is not None else float(cfg.get("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
    try:
        resp = requests.post(str(cfg.get("url", DEFAULT_URL)), json=payload, timeout=limit)
        resp.raise_for_status()
        return str(resp.json().get("response", "")).strip()
    except (requests.RequestException, ValueError, KeyError) as exc:
        logger.warning("Ollama недоступна или ответила с ошибкой: %s", exc)
        return None


def ask_json(
    prompt: str,
    system: str,
    config: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
    num_ctx: int | None = None,
) -> Any:
    """Запрос к модели и разбор JSON из ответа. При любой ошибке — None."""
    raw = _post_generate(prompt, system, config, timeout=timeout, num_ctx=num_ctx)
    return _extract_json(raw)


def ollama_available(config: dict[str, Any] | None = None, timeout: float = 2.0) -> bool:
    """Быстрая проверка доступности Ollama для веб-панели."""
    cfg = _ollama_cfg(config)
    if not cfg.get("enabled", True):
        return False
    base = re.sub(r"/api/generate/?$", "", str(cfg.get("url", DEFAULT_URL)))
    try:
        return requests.get(f"{base}/api/tags", timeout=timeout).ok
    except requests.RequestException:
        return False


def is_ad_segment(text: str, config: dict[str, Any] | None = None) -> bool:
    """True — рекламная интеграция, False — диалог/сюжет либо сбой Ollama.

    Аргумент ``config`` необязателен: при вызове ``is_ad_segment(text)`` конфиг
    загружается из config.json автоматически.
    """
    clean = " ".join((text or "").split())[:1200]
    if not clean:
        return False
    try:
        raw = _post_generate(
            f"Распознанный текст фрагмента:\n{clean}",
            AD_SYSTEM_PROMPT,
            config,
            temperature=0.0,
        )
        data = _extract_json(raw)
        answer = ""
        if isinstance(data, dict):
            answer = str(data.get("answer", data.get("result", ""))).strip().upper()
        elif isinstance(data, str):
            answer = data.strip().upper()
        elif raw:
            answer = raw.strip().upper()
        if answer.startswith("YES"):
            return True
        if answer.startswith("NO"):
            return False
        # Если модель проигнорировала JSON, но явно сказала YES
        return bool(re.search(r"(?<!\w)YES(?!\w)", answer))
    except Exception as exc:  # noqa: BLE001 — гарантированно возвращаем bool
        logger.warning("is_ad_segment: сбой проверки Ollama (%s) → False", exc)
        return False


def _fallback_captions(config: dict[str, Any] | None, count: int) -> list[dict[str, Any]]:
    """Случайные шаблоны из captions_fallback при недоступности Ollama."""
    cfg = config if config is not None else load_config()
    fb = cfg.get("captions_fallback", {})
    titles: list[str] = list(fb.get("titles") or [])
    hashtags_pool: list[str] = list(fb.get("hashtags") or [])
    if not titles:
        titles = ["Вот момент, который нельзя пропустить... | часть {n}"]
    if not hashtags_pool:
        hashtags_pool = ["#шортс", "#видео", "#момент", "#рекомендую"]

    chosen: list[str] = []
    while len(chosen) < count:
        batch = random.sample(titles, k=min(count - len(chosen), len(titles)))
        for template in batch:
            candidate = template.format(n=len(chosen) + 1)
            if candidate not in chosen:
                chosen.append(candidate)
        if len(chosen) < count and len(titles) < count:
            chosen.append(f"{random.choice(titles).format(n=len(chosen) + 1)} #{len(chosen) + 1}")

    result: list[dict[str, Any]] = []
    for i, title in enumerate(chosen[:count]):
        tags = random.sample(hashtags_pool, k=min(4, len(hashtags_pool)))
        tags = [t if t.startswith("#") else f"#{t}" for t in tags]
        result.append({"title": title, "hashtags": tags, "source": "fallback"})
    return result


def generate_captions(
    transcript_text: str,
    count: int = 3,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Вернуть ``count`` разных коротких интригующих заголовков + по 4 хештега.

    Каждый элемент: ``{"title": str, "hashtags": list[str], "source": "ollama"|"fallback"}``.
    При сбое Ollama / пустом ответе — случайные шаблоны из config.json.
    """
    count = max(1, int(count))
    try:
        transcript = " ".join((transcript_text or "").split())[:2000]
        prompt = (
            f"По транскрибации клипа придумай ровно {count} АБСОЛЮТНО РАЗНЫХ коротких "
            "заголовков на русском (до 55 символов, без кавычек и хештегов внутри заголовка): "
            "каждый — клиффхэнгер или вопрос, цепляющий с первой секунды. "
            "Не повторяй слова в конце и не используй общие штампы. "
            "К каждому заголовку подбери 4 тематических хештега.\n"
            "Формат ответа: {\"captions\": [{\"title\": \"...\", "
            "\"hashtags\": [\"#тег1\", \"#тег2\", \"#тег3\", \"#тег4\"]}]}\n\n"
            f"Транскрибация:\n{transcript or 'Короткий неожиданный момент из видео'}"
        )
        raw = _post_generate(prompt, CAPTIONS_SYSTEM_PROMPT, config, temperature=0.85)
        data = _extract_json(raw)
        items = data.get("captions") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ValueError("Некорректная структура ответа")

        parsed: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "")).strip().strip('"\'')[:120]
            key = title.lower()
            if not title or key in seen:
                continue
            seen.add(key)
            tags = item.get("hashtags", [])
            if isinstance(tags, str):
                tags = re.findall(r"#\w+|[^\s,]+", tags)
            clean_tags: list[str] = []
            for tag in tags:
                t = str(tag).strip().lstrip("#")
                if t and f"#{t}" not in clean_tags:
                    clean_tags.append(f"#{t}")
            parsed.append({
                "title": title,
                "hashtags": clean_tags[:4],
                "source": "ollama",
            })
            if len(parsed) >= count:
                break
        if len(parsed) < count:
            raise ValueError(f"Ollama вернула только {len(parsed)} из {count} заголовков")
        return parsed
    except Exception as exc:  # noqa: BLE001 — сбой → fallback из config.json
        logger.warning("generate_captions: переход на fallback (%s)", exc)
        return _fallback_captions(config, count)


__all__ = ["generate_captions", "is_ad_segment", "ollama_available"]


HOOK_SYSTEM_PROMPT = (
    "Ты — копирайтер вирусных коротких видео на русском языке. "
    "Отвечаешь ТОЛЬКО валидным JSON без пояснений."
)


def generate_hooks(context: str, count: int, config: dict[str, Any] | None = None) -> list[str]:
    """Короткие хуки (до 6 слов, капсом) — по одному на аккаунт, все разные.

    Ollama не ответила или дала мало уникальных — недостающие берутся из ``hook.fallback``.
    """
    from core.overlays import HOOK_FALLBACK, clean_hook_text

    cfg = config if config is not None else load_config()
    hook_cfg = cfg.get("hook", {}) or {}
    max_words = int(hook_cfg.get("max_words", 6))
    fallback = list(hook_cfg.get("fallback") or HOOK_FALLBACK)
    context_text = (context or "").strip()[:1500] or "(речи нет — придумай универсальный хук-интригу)"

    prompt = (
        f"Придумай {count} РАЗНЫХ цепляющих хука — текст поверх первых 3 секунд видео, "
        f"чтобы зритель не листнул. Каждый хук до {max_words} слов, ЗАГЛАВНЫМИ буквами, "
        "без эмодзи, без кавычек, с интригой или сильной эмоцией. "
        'Ответ строго JSON: {"hooks": ["...", "..."]}.\n\n'
        f"Содержание видео:\n{context_text}"
    )
    data = ask_json(prompt, HOOK_SYSTEM_PROMPT, cfg)
    raw = data.get("hooks", []) if isinstance(data, dict) else []
    hooks: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        text = clean_hook_text(item, max_words)
        if text and text not in hooks:
            hooks.append(text)
    if len(hooks) < count:
        logger.warning("Ollama дала %d хуков из %d — добираем из запасного списка", len(hooks), count)
        spare = [clean_hook_text(h, max_words) for h in fallback]
        random.shuffle(spare)
        for text in spare:
            if len(hooks) >= count:
                break
            if text and text not in hooks:
                hooks.append(text)
    return hooks[:count]
