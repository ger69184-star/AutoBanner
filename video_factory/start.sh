#!/usr/bin/env bash
# Запуск панели AutoBanner (Linux/macOS). Сначала запустите ./install.sh
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "[X] Окружение не найдено. Запустите ./install.sh"
  exit 1
fi
echo "AutoBanner: http://127.0.0.1:8000   (остановка: Ctrl+C)"
exec .venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8000
