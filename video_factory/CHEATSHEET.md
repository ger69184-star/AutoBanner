# Шпаргалка AutoBanner

## Запуск
- Windows: `install.bat` один раз, потом `start.bat`.
- Linux/macOS: `bash install.sh`, потом `bash start.sh`.
- Панель: http://127.0.0.1:8000 (слушает только localhost).
- Проверка окружения: `python doctor.py --quick` или кнопка «Проверка» в панели.

## Где что настроить (`config.json`)
| Что | Блок / ключ |
|---|---|
| Профили, прокси, токены VK/Rutube | `profiles[]` |
| Защита IP | `proxy_guard.enabled`, `block_countries` |
| Автокомментарии | `profiles[].auto_comment` |
| Умный кроп | `render.smart_crop` |
| Вставка рекламы | `ad_insert.enabled`, `ad_video`, `banner_image`, `count`, `duration_sec` |
| Вырезка рекламы | `ad_cleaner.enabled`, `keyframe_snap` |
| Хук-заголовок | `hook.enabled` |
| Музыка и громкость | `audio.music_volume`, папка `assets/music/` |
| Лимит загрузки | `upload.max_mb` |

## Частые операции
- Нарезка: панель → источник → режим «Подряд» или «Умный поиск» → «Запустить».
- Очередь: карточка профиля → «Посмотреть очередь». Клипы лежат в `queue/<профиль>/`, постер `.jpg` рядом.
- Публикация вручную: `POST /api/profiles/{id}/publish`.
- Вход в TikTok: `POST /api/profiles/{id}/login`, потом Enter в консоли или дождаться `sessionid`.
- Финансы: `+15 TON`, `+2500 руб FunPay`, `-300 руб реклама`. Файл `stats.json` не коммитить.

## Тесты и аудит
- Офлайн-тесты: `python -m unittest discover -s tests -t . -v`.
- Статика: `pyflakes .` и `ruff check --select F,E9,B,UP,SIM,BLE .`.
- Сценарий защиты IP без сети: `tests/test_proxy_guard.py`.

## Если что-то сломалось
- «Прокси не отвечает на проверку IP» → проверьте прокси профиля или отключите `proxy_guard.enabled` только осознанно.
- «Реклама не вставлена» → не задан `ad_video` или `banner_image`, либо путь не существует (смотрите лог).
- «NVENC недоступен» → рендер идёт на CPU, это штатно.
- «Нет сессии» при публикации → повторить вход в TikTok.
- Ollama не отвечает → включается запасной список хуков и эвристика моментов.

## Git
- Ветка: `arena/03372a19-autobanner`, PR #1.
- Не коммитить: `work/`, `queue/`, `uploaded/`, `sessions/`, `stats.json`, `__pycache__/`.
