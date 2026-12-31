#!/usr/bin/env bash
# Установка AutoBanner для Linux/macOS.
#   ./install.sh           — полная установка (с easyocr, распознаванием и браузером)
#   ./install.sh --light   — без easyocr (поиск рекламы по тексту кадров отключён)
#   ./install.sh --no-browser — пропустить Chromium для публикации в TikTok
set -uo pipefail
cd "$(dirname "$0")"

LIGHT=0; NO_BROWSER=0
for arg in "$@"; do
  case "$arg" in
    --light) LIGHT=1 ;;
    --no-browser) NO_BROWSER=1 ;;
    *) echo "Неизвестный параметр: $arg"; exit 2 ;;
  esac
done

say() { printf '\n== %s\n' "$*"; }
warn() { printf '[!] %s\n' "$*"; }

say "1/6 Проверка Python"
PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "[X] Не найден python3. Установите Python 3.10+ (apt install python3 python3-venv / brew install python)."
  exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "[X] Нужен Python 3.10+, а найден $("$PY" -V 2>&1)."
  exit 1
fi

say "2/6 Виртуальное окружение (.venv)"
if [ ! -x .venv/bin/python ]; then
  "$PY" -m venv .venv || { echo "[X] Не удалось создать .venv (на Debian/Ubuntu: apt install python3-venv)"; exit 1; }
fi
VENV_PY=".venv/bin/python"
"$VENV_PY" -m pip install --upgrade pip -q || warn "pip не обновился — продолжаем со старым"

say "3/6 Пакеты из requirements.txt"
REQ=requirements.txt
if [ "$LIGHT" = "1" ]; then
  REQ=.requirements-light.txt
  grep -v -i '^easyocr' requirements.txt > "$REQ"
  echo "Режим --light: easyocr пропущен"
fi
"$VENV_PY" -m pip install -r "$REQ" || { echo "[X] Не установились пакеты. Посмотрите ошибку выше."; exit 1; }
[ "$REQ" = ".requirements-light.txt" ] && rm -f "$REQ"

say "4/6 Браузер Chromium (для публикации в TikTok)"
if [ "$NO_BROWSER" = "1" ]; then
  echo "Пропущено (--no-browser)"
elif "$VENV_PY" -m playwright install chromium; then
  echo "Chromium установлен"
else
  warn "Chromium не установился. Публикация в TikTok будет недоступна; нарезка работает. Повторить: .venv/bin/python -m playwright install chromium"
fi

say "5/6 Папки проекта"
mkdir -p assets/banners assets/backgrounds/acc_1 assets/backgrounds/acc_2 assets/backgrounds/acc_3 \
  assets/music queue/acc_1 queue/acc_2 queue/acc_3 uploaded/acc_1 uploaded/acc_2 uploaded/acc_3 \
  sessions work
echo "Готово"

say "6/6 Проверка окружения"
if ! command -v ffmpeg >/dev/null 2>&1; then
  warn "FFmpeg не найден в PATH. Установите: apt install ffmpeg  |  brew install ffmpeg  — или укажите путь в config.json (ffmpeg.binary)."
fi
"$VENV_PY" doctor.py --quick || true

cat <<EOF

Установка завершена.
Запуск панели:  ./start.sh   (или: .venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8000)
Открыть:        http://127.0.0.1:8000
Проверка:       .venv/bin/python doctor.py
EOF
