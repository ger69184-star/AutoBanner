"""Финансы: ввод поступлений и расходов текстом, хранение в stats.json, итоги за месяц.

Валюты не конвертируются: TON и рубли считаются отдельно, курса в конфиге нет.
"""
from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from core import logger, resolve_path

STATS_FILE = "stats.json"
_LOCK = threading.Lock()
_CURRENCY_MAP = {
    "ton": "TON", "тон": "TON",
    "руб": "RUB", "руб.": "RUB", "₽": "RUB", "rub": "RUB", "р": "RUB",
    "$": "USD", "usd": "USD", "долл": "USD",
}
_SOURCES = {"funpay": "FunPay", "реклама": "Реклама", "nft": "NFT", "ton": "TON",
            "tiktok": "TikTok", "vk": "VK", "rutube": "Rutube", "подарок": "Подарок"}
_EXPENSE_WORDS = ("покупка", "купил", "купила", "расход", "трата", "оплата", "списание", "вывод на")
_INCOME_WORDS = ("продажа", "продал", "поступление", "доход", "выплата", "вывод с")
_NUM_RE = re.compile(r"(?P<sign>[+-]?)\s*(?P<num>\d+(?:[.,]\d+)?)")


def parse_entry(text: str, today: str | None = None) -> dict[str, Any]:
    """Разбор строки вида '+15 TON', '+2500 руб FunPay', 'покупка NFT-подарка'.

    Сумма без знака: слова-расходы («покупка», «оплата») → минус, слова-доходы → плюс.
    Строка без суммы записывается с amount=0 (например, покупка NFT без цены) и
    на прибыль не влияет. Бросает ValueError, если строка пустая или сумма неясна.
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Пустая запись")
    low = raw.lower()
    currency = None
    for key, code in _CURRENCY_MAP.items():
        if re.search(rf"(?<![а-яa-z]){re.escape(key)}(?![а-яa-z])", low) or (key in ("$", "₽") and key in low):
            currency = code
            break
    match = _NUM_RE.search(raw)
    amount = 0.0
    sign = ""
    if match:
        sign = match.group("sign")
        amount = float(match.group("num").replace(",", "."))
    if any(w in low for w in _EXPENSE_WORDS):
        kind = "expense"
    elif any(w in low for w in _INCOME_WORDS):
        kind = "income"
    elif sign == "-":
        kind = "expense"
    elif sign == "+":
        kind = "income"
    else:
        kind = "income" if match else "expense"
    source = next((name for key, name in _SOURCES.items() if key in low), "прочее")
    return {
        "id": uuid.uuid4().hex[:8],
        "date": today or datetime.now().strftime("%Y-%m-%d"),
        "type": kind,
        "amount": round(amount, 4),
        "currency": currency or "RUB",
        "source": source,
        "note": raw,
        "no_amount": match is None,
    }


def _stats_path(config: dict[str, Any] | None = None) -> Path:
    return resolve_path((config or {}).get("finance", {}).get("stats_file", STATS_FILE))


def load_entries(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    path = _stats_path(config)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        logger.warning("stats.json повреждён — старые записи не загружены")
        return []


def _save(entries: list[dict[str, Any]], config: dict[str, Any] | None = None) -> None:
    path = _stats_path(config)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)  # атомарная замена, чтобы не сломать файл при падении


def add_entry(text: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    entry = parse_entry(text)
    with _LOCK:
        entries = load_entries(config)
        entries.append(entry)
        _save(entries, config)
    return entry


def delete_entry(entry_id: str, config: dict[str, Any] | None = None) -> bool:
    with _LOCK:
        entries = load_entries(config)
        kept = [e for e in entries if e.get("id") != entry_id]
        if len(kept) == len(entries):
            return False
        _save(kept, config)
    return True


def monthly_summary(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Итоги по месяцам и валютам: доход, расход, чистая прибыль."""
    buckets: dict[tuple[str, str], dict[str, float]] = {}
    for e in load_entries(config):
        month = str(e.get("date", ""))[:7]
        key = (month, e.get("currency", "RUB"))
        b = buckets.setdefault(key, {"income": 0.0, "expense": 0.0})
        b[e.get("type", "expense")] += float(e.get("amount", 0) or 0)
    rows = []
    for (month, cur), b in sorted(buckets.items(), reverse=True):
        rows.append({
            "month": month, "currency": cur,
            "income": round(b["income"], 2), "expense": round(b["expense"], 2),
            "net": round(b["income"] - b["expense"], 2),
        })
    return rows


__all__ = ["add_entry", "delete_entry", "load_entries", "monthly_summary", "parse_entry"]
