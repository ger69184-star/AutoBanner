"""Консольная проверка окружения: python doctor.py. Код выхода 1, если есть критические ошибки."""
import sys

from core.doctor import run_checks

LABEL = {"ok": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]"}

if __name__ == "__main__":
    report = run_checks(include_slow="--quick" not in sys.argv)
    for item in report["checks"]:
        print(f"{LABEL[item['level']]} {item['name']}: {item['detail']}")
    c = report["counts"]
    print(f"\nИтог: ok={c['ok']}, предупреждений={c['warn']}, ошибок={c['fail']}")
    sys.exit(0 if report["ok"] else 1)
