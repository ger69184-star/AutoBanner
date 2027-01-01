# AutoBanner — локальный комбайн коротких видео

Нарезка, уникализация и автопостинг коротких роликов (TikTok, YT Shorts, VK Клипы, Rutube) без CapCut: прямой рендер через FFmpeg (`subprocess`), локальный ИИ Ollama.

## Установка

```bash
cd video_factory
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Нужны системные **FFmpeg + ffprobe** (libx264, libass, aac) и Ollama с моделью:
`ollama pull qwen2.5:3b` (по умолчанию `http://localhost:11434/api/generate`, таймаут 15 сек).

## Запуск полного цикла (этапы 1–2)

```python
from core.multi_renderer import process_clip

results = process_clip("/path/to/source.mp4", start_time=120)  # или URL
# → queue/acc_1..3/*.mp4 со вшитыми .ass + соседние *.txt
```

Или по шагам:

```python
from core.downloader import ingest_source
from core.ad_cleaner import clean_ads
from core.multi_renderer import cut_moment, MultiRenderer
from core.subtitles import generate_subtitles, transcript_from_ass
from core.local_ai import generate_captions

src = ingest_source("/path/to/source.mp4")     # локальный файл или yt-dlp + SponsorBlock
clean = clean_ads(src).output                  # вырезка рекламы до нарезки (-c copy)
clip = cut_moment(clean, start_time=120)       # чистый 55-сек момент
subs = generate_subtitles(clip)                # 1× faster-whisper → 3 .ass по профилям
captions = generate_captions(transcript_from_ass(next(iter(subs.values()))), 3)
results = MultiRenderer().render_all(clip, subtitles=subs, captions=captions)
```

## Модули

| Модуль | Назначение |
|---|---|
| `core/downloader.py` | Локальный файл или ссылка через `yt-dlp --sponsorblock-remove all`, опциональный прокси |
| `core/ad_cleaner.py` | Громкость (+`ad_volume_threshold_db`, отрезки 10–45 сек) → 1 кадр/2 сек easyocr (ru, en) → whisper + `is_ad_segment` → склейка `ffmpeg -c copy` + tqdm |
| `core/local_ai.py` | `is_ad_segment(text) -> bool`, `generate_captions(transcript, count=3)` (15 сек таймаут, fallback из `captions_fallback`) |
| `core/subtitles.py` | Один проход faster-whisper `int8` + `word_timestamps=True`, 3 .ass в стиле CapCut по настройкам профилей |
| `core/multi_renderer.py` | 1 проход `filter_complex` на профиль: верх 1080×960, низ случайный фон, баннер по центру, `.ass`, уникализация (скорость/зум/поворот/цветокор), 3 `.txt` |

## Настройка

- `config.json → ad_cleaner.ad_volume_threshold_db` — порог превышения средней громкости (по умолчанию 5 дБ); `min_segment_sec`/`max_segment_sec` — 10/45 сек; `stop_words`, `ocr_frame_interval_sec`, `loudness_overflow_db`.
- `config.json → profiles[].subtitle` — `font`, `font_size`, `primary_color`, `highlight_color`, `outline`, `outline_color`, `shadow`, `margin_v`, `uppercase` (цвета `#RRGGBB` или `&H00BBGGRR&`). `margin_v` считается от нижнего края 1920; для верхнего окна 960 берите ~1000–1050.
- `assets/backgrounds/acc_1..3/` — беззвучные фоновые видео (без них чёрный фон), `assets/banners/` — PNG-баннеры (сейчас заглушки).

## Автопостинг (этап 3)

| Модуль | Назначение |
|---|---|
| `posting/tiktok_uploader.py` | Playwright (chromium). `login_and_save_session(pid)` — видимый браузер, вход вручную (куки `sessionid` или Enter), сохранение `sessions/{pid}.json`. `upload_to_tiktok(pid, video, caption)` — загрузка, описание, «Опубликовать», ожидание подтверждения. Прокси профиля — только у окна браузера (`launch(proxy=...)`), антидетект: `navigator.webdriver`, UA, 1920×1080, задержки 1–4 сек. |
| `posting/social_api.py` | `upload_to_vk_clips(token, group_id, video, caption)` — `video.save` (`is_short=1`, `wallpost=1`) → POST файла на `upload_url`. `upload_to_rutube(token, video, caption)` — PartnerAPI `POST /api/video/` с `url`. Оба без прокси, с `try/except`. |
| `posting/scheduler.py` | `publish_next_for_profile(pid)` — самый старый `.mp4` + `.txt` из `queue/{pid}/`, публикация, перенос в `uploaded/{pid}/` при успехе хотя бы на одной площадке. `PostScheduler` — ежедневно в `schedule.daily_plan_time` (00:05) 3 случайных времени в `schedule_windows` на профиль, `DateTrigger`, `get_next_runs()`. |

Важно:
- **TikTok**: сначала создайте сессию `login_and_save_session("acc_1")`. Прокси в `profiles[].proxy` (`socks5://127.0.0.1:10808` или `http://user:pass@ip:port`).
- **Rutube**: PartnerAPI принимает только URL файла на внешнем хранилище, а не локальный файл. Укажите `config.json → rutube.public_base_url` (адрес, по которому доступны ролики) и `profiles[].rutube.access_token`.
- **VK**: `profiles[].vk.access_token` и `group_id` (необязательно). Токен должен иметь право `video`.
- Автопостинг включается по профилю: `profiles[].enabled` (тот же флаг отключает рендер профиля). Планировщик стартует вместе с `app.py`.

## Веб-панель (этап 4)

Запуск на Windows: двойной клик по **`start.bat`** (активирует `.venv` или `venv`, если есть, откроет браузер на http://127.0.0.1:8000).

Вручную: `python -m uvicorn app:app --host 127.0.0.1 --port 8000`.

При старте `app.py` создаёт недостающие папки (`assets/backgrounds/acc_1..3`, `assets/banners`, `sessions`, `queue/acc_1..3`, `uploaded/acc_1..3`, `work/uploads`) и запускает `PostScheduler`.

Что на панели:
- **Статус**: Ollama (пинг `/api/tags`, кэш 5 сек) и APScheduler. Обновление раз в 2 сек без перезагрузки страницы.
- **Конвейер**: ссылка или локальный файл, «Вырезать рекламу» (вкл. по умолчанию), длительность клипа (55 сек), лимит клипов (0 = весь фильм, N = первые N для теста). Работает в фоне (`BackgroundTasks`), одна нарезка за раз; ход выполнения и логи — в блоке снизу.
- **Профили**: статус сессии TikTok, подключение VK/Rutube, счётчики `queue/` и `uploaded/`, времена постов на сегодня и ближайший пост.
  - «Войти в TikTok» открывает браузер с прокси профиля в отдельном потоке. Сессия сохраняется сама по куке `sessionid`. Enter в консоли тоже работает.
  - «Выгрузить 1 ролик сейчас» запускает `publish_next_for_profile` без ожидания таймера.
  - Переключатель автопостинга меняет `profiles[].enabled` в `config.json` и сразу перепланирует профиль. **Внимание:** этот же флаг отключает рендер профиля, потому что рендер берёт только включённые профили.

API (для отладки): `GET /api/status`, `POST /api/upload`, `POST /api/pipeline`, `POST /api/profiles/{id}/login|publish|autopost`.

## Обновление 2.0

**Что изменилось в нарезке и рендере (Часть 1):**
- Путь к `.ass` больше не ломает FFmpeg: субтитры копируются во временную папку под именем `subtitle.ass`, в том числе для путей с апострофом.
- Границы клипов привязываются к паузам речи Whisper: каждый следующий клип начинается там, где закончился предыдущий.
- Пустой или битый фон/баннер не роняет рендер: файл пропускается, в логе предупреждение, фон берётся чёрный.
- GPU: `ffmpeg.use_gpu: true` включает `h264_nvenc`. При ошибке кодировщика ролик перекодируется через libx264, в результате стоит `encoder: "cpu"`. **Проверено только откатом:** реальный NVENC на машине с видеокартой ещё нужно проверить.

**ИИ-Режиссер (умный поиск, 2.1):**
- В панели переключатель режима: «Подряд (по 55 сек)» или «Умный поиск (ИИ-Режиссер)».
- В умном режиме фильм делится на блоки ~3 мин с перехлёстом 30 сек, Ollama возвращает моменты по 45–65 сек. Моменты вне блока отбрасываются, перекрытия убираются.
- Если Ollama недоступна или ответ пустой, берутся самые плотные по речи участки (`source: "heuristic"` в логе).

**Хук-заголовок (2.2):** первые 3.5 сек крупный капсом текст на красной плашке (до 6 слов, по одному на аккаунт). Ollama генерирует хуки, при сбое — запасной список из `config.json → hook.fallback`. Выключается `hook.enabled: false`.

**Звук (2.3):** голос нормализуется `loudnorm` до −16 LUFS. Если в `assets/music/` есть треки, на каждый ролик подмешивается случайный кусок трека на громкости 0.08 (`audio.music_volume`). Папка пустая — музыки нет.

**Очередь и финансы (2.4):**
- Карточка профиля → «Посмотреть очередь»: окно с плеером, описанием и кнопкой удаления клипа.
- Блок «Финансы и Статистика»: записи вида `+15 TON`, `+2500 руб FunPay`, `покупка NFT-подарка`, `-300 руб реклама`. Хранятся в `stats.json` (в `.gitignore`). Итоги за месяц считаются по валютам отдельно, курса TON к рублю в системе нет. Запись без суммы сохраняется с нулём и на прибыль не влияет.

API: `GET /api/profiles/{id}/queue`, `GET|DELETE /api/profiles/{id}/queue/{name}[/video]`, `GET|POST /api/stats`, `DELETE /api/stats/{id}`.

## Вырезка рекламы и очередь (обновление 2.0, итерация 2)

- **Реклама в видео вырезается без утечки кадров рекламы.** `-c copy` режет только по ключевым кадрам, поэтому границы рекламы расширяются до ближайших I-кадров наружу (`ad_cleaner.keyframe_snap`, по умолчанию включено). Цена — до одного GOP сюжета рядом с рекламой; в логе видно, сколько добавлено к вырезке.
- **Детектор громкости исправлен.** Раньше он молча не находил ни одного кандидата: `astats` пишет `RMS_level=…`, а разбор ждал `:`. Если нет звука, OCR или Whisper, вырезка пропускается с предупреждением, и нарезка идёт с исходным видео.
- **Постер для каждого клипа.** Рядом с `.mp4` создаётся `.jpg` (кадр на 1 секунде, 360 px). Миниатюры видны в окне очереди, постер переезжает в `uploaded/` вместе с роликом.
- **Прогресс нарезки** в панели: полоса по сообщению «Клип N/M».

## Обновление 3.0

**Защита от утечки IP (`posting/proxy_guard.py`).** Перед публикацией в TikTok выходной IP прокси профиля проверяется через ipify (запрос идёт через тот же прокси). Публикация прерывается и пишется в лог, если: запрос упал или истёк по таймауту; выходной IP совпал с домашним (прокси не работает); страна IP в `proxy_guard.block_countries` (по умолчанию RU); геолокация недоступна (fail-closed). Профиль без прокси не проверяется. Настройки: блок `proxy_guard` в `config.json`.

**Автокомментарий (`auto_comment`).** У каждого профиля список вариантов призыва к действию. После подтверждённой публикации в TikTok оставляется случайный комментарий (открывается свой ролик или первый ролик в профиле). В VK Клипы комментарий ставится через `video.createComment`. В Rutube комментариев нет: API для этого не использовался. Ошибка комментария не отменяет публикацию.

**Умное кадрирование по лицам (`core/face_crop.py`).** `render.smart_crop: true`. Haar-каскад OpenCV проверяет 12 кадров клипа, медиана центров лиц задаёт окно кропа под 1080×960. Без лиц или без `opencv-python-headless` — центральный кроп, как раньше. Окно статичное на весь клип.

**Тесты.** Офлайн-тесты без FFmpeg, сети и браузера:
```
cd video_factory
python -m unittest discover -s tests -t . -v
```

**Ограничения, которые нужно проверить вживую:** TikTok-комментарии и проверка прокси (подменены в тестах), NVENC (в песочнице не было GPU), Windows-установщик.
