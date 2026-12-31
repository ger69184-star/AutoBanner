"""Динамические .ass-субтитры в стиле CapCut через faster-whisper (int8).

Клип распознаётся ОДИН раз (``word_timestamps=True``), затем по таймкодам слов
собираются 3 отдельных .ass-файла — по одному для каждого профиля из config.json,
с его шрифтом, размером, цветами и отступом. На экране 2–3 слова, текущее
произносимое слово подсвечивается (караоке-эффект).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core import binary, format_ass_time, load_config, logger, resolve_path, run_command

_MODEL_CACHE: dict[tuple[str, str, int], Any] = {}
_TAG_RE = re.compile(r"\{[^}]*\}")


def _sub_cfg(config: dict[str, Any] | None) -> dict[str, Any]:
    return (config if config is not None else load_config()).get("subtitles", {})


def ass_color(value: str) -> str:
    """Привести '#RRGGBB' или 'RRGGBB' к формату ASS '&H00BBGGRR&'."""
    text = str(value or "#FFFFFF").strip()
    if text.upper().startswith("&H"):
        return text if text.endswith("&") else f"{text}&"
    hex_rgb = text.lstrip("#")
    if len(hex_rgb) == 6 and all(c in "0123456789abcdefABCDEF" for c in hex_rgb):
        r, g, b = hex_rgb[0:2], hex_rgb[2:4], hex_rgb[4:6]
        return f"&H00{b}{g}{r}&".upper()
    return "&H00FFFFFF&"


def _escape_ass(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\n", r"\N")
        .strip()
    )


def _get_model(config: dict[str, Any]) -> Any:
    """Ленивая загрузка и кэширование WhisperModel (int8, CPU)."""
    cfg = _sub_cfg(config)
    model_name = str(cfg.get("model", "base"))
    compute_type = str(cfg.get("compute_type", "int8"))
    threads = int((config or {}).get("ffmpeg", {}).get("threads", 4))
    key = (model_name, compute_type, threads)
    if key not in _MODEL_CACHE:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError("Установите faster-whisper: pip install faster-whisper") from exc
        logger.info("Загрузка faster-whisper '%s' (%s, CPU)...", model_name, compute_type)
        _MODEL_CACHE[key] = WhisperModel(
            model_name,
            device="cpu",
            compute_type=compute_type,
            cpu_threads=threads,
        )
    return _MODEL_CACHE[key]


def extract_audio(
    video_path: str | Path,
    config: dict[str, Any] | None = None,
    out_wav: str | Path | None = None,
    *,
    start: float | None = None,
    duration: float | None = None,
) -> Path:
    """Извлечь моно-WAV 16 кГц (весь клип или отрезок start..start+duration)."""
    cfg = config or load_config()
    work_dir = resolve_path(_sub_cfg(cfg).get("work_dir", "work")) / "asr"
    work_dir.mkdir(parents=True, exist_ok=True)
    dest = Path(out_wav) if out_wav else work_dir / f"{Path(video_path).stem}_{start or 0:.1f}.wav"
    cmd = [binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error"]
    if start is not None:
        cmd += ["-ss", f"{max(0.0, start):.3f}"]
    cmd += ["-i", str(video_path)]
    if duration is not None:
        cmd += ["-t", f"{max(0.1, duration):.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dest)]
    run_command(cmd, config=cfg)
    return dest


def transcribe_audio(wav_path: str | Path, config: dict[str, Any] | None = None) -> str:
    """Распознать готовый WAV в обычный текст (используется ad_cleaner.py)."""
    cfg = config or load_config()
    sub = _sub_cfg(cfg)
    model = _get_model(cfg)
    segments, _info = model.transcribe(
        str(wav_path),
        language=sub.get("language", "ru"),
        beam_size=int(sub.get("beam_size", 5)),
        vad_filter=True,
    )
    return " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip())


def transcribe_words(
    video_path: str | Path,
    config: dict[str, Any] | None = None,
    *,
    start: float | None = None,
    duration: float | None = None,
) -> list[dict[str, Any]]:
    """Один вызов faster-whisper → плоский список слов {start, end, text}.

    При указании ``start`` таймкоды возвращаются абсолютными (от начала исходного видео).
    """
    cfg = config or load_config()
    sub = _sub_cfg(cfg)
    wav_path = extract_audio(video_path, cfg, start=start, duration=duration)
    try:
        model = _get_model(cfg)
        offset = float(start or 0.0)
        segments, _info = model.transcribe(
            str(wav_path),
            language=sub.get("language", "ru"),
            beam_size=int(sub.get("beam_size", 5)),
            word_timestamps=True,
            vad_filter=True,
        )
        words: list[dict[str, Any]] = []
        for segment in segments:
            for word in getattr(segment, "words", None) or []:
                text = (word.word or "").strip()
                if not text or word.start is None or word.end is None:
                    continue
                words.append({
                    "start": offset + float(word.start),
                    "end": offset + max(float(word.end), float(word.start) + 0.05),
                    "text": text,
                })
        logger.info("Распознано %d слов", len(words))
        return words
    finally:
        wav_path.unlink(missing_ok=True)


def group_words(
    words: list[dict[str, Any]],
    words_per_screen: int = 3,
    max_group_sec: float = 2.4,
) -> list[list[dict[str, Any]]]:
    """Разбить слова на группы по 2–3 слова с учётом пауз и длительности."""
    if not words:
        return []
    size = max(2, min(3, int(words_per_screen)))
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for word in words:
        if current:
            gap = word["start"] - current[-1]["end"]
            too_long = word["end"] - current[0]["start"] > max_group_sec
            if len(current) >= size or gap > 0.8 or too_long:
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)
    return groups


def profile_subtitle_style(profile: dict[str, Any]) -> dict[str, Any]:
    """Настройки субтитров профиля с дефолтами."""
    defaults = {
        "font": "Arial",
        "font_size": 86,
        "primary_color": "#FFFFFF",
        "highlight_color": "#FFD000",
        "outline": 4,
        "outline_color": "#000000",
        "shadow": 2,
        "margin_v": 1020,
        "uppercase": False,
    }
    defaults.update(profile.get("subtitle") or {})
    return defaults


def build_ass(
    words: list[dict[str, Any]],
    profile: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> str:
    """Собрать .ass для конкретного профиля с караоке-подсветкой активного слова."""
    cfg = config or load_config()
    sub = _sub_cfg(cfg)
    render = cfg.get("render", {})
    w = int(render.get("width", 1080))
    h = int(render.get("height", 1920))
    style = profile_subtitle_style(profile)
    primary = ass_color(style["primary_color"])
    highlight = ass_color(style["highlight_color"])
    outline_color = ass_color(style["outline_color"])
    font = str(style["font"])
    fontsize = int(style["font_size"])
    outline = float(style["outline"])
    shadow = float(style["shadow"])
    margin_v = int(style["margin_v"])
    uppercase = bool(style["uppercase"])
    style_name = f"{profile.get('id', 'profile')}_capcut"

    header = f"""[Script Info]
Title: AutoBanner CapCut subtitles ({profile.get('id', '')})
ScriptType: v4.00+
WrapStyle: 2
ScaledBorderAndShadow: yes
PlayResX: {w}
PlayResY: {h}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: {style_name},{font},{fontsize},{primary},{highlight},{outline_color},&H80000000&,-1,0,0,0,100,100,0,0,1,{outline},{shadow},2,48,48,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    groups = group_words(words, int(sub.get("words_per_screen", 3)))
    lines: list[str] = []
    for group in groups:
        # Перерисовываем группу на каждый момент смены активного слова:
        # на экране всегда 2–3 слова, подсветка переходит по словам в такт речи.
        for active_idx in range(len(group)):
            seg_start = group[active_idx]["start"]
            seg_end = (
                group[active_idx + 1]["start"]
                if active_idx + 1 < len(group)
                else group[-1]["end"] + 0.12
            )
            if seg_end <= seg_start:
                continue
            parts: list[str] = []
            for idx, word in enumerate(group):
                text = _escape_ass(word["text"])
                if uppercase:
                    text = text.upper()
                if idx == active_idx:
                    parts.append(r"{\1c" + highlight + "}" + text + r"{\1c" + primary + "}")
                else:
                    parts.append(text)
                if idx < len(group) - 1:
                    parts.append(" ")
            fade = r"{\fad(40,40)}" if active_idx == 0 else ""
            lines.append(
                f"Dialogue: 0,{format_ass_time(seg_start)},{format_ass_time(seg_end)},"
                f"{style_name},,0,0,0,,{fade}{''.join(parts)}"
            )
    return header + "\n".join(lines) + "\n"


def transcript_from_ass(ass_path: str | Path) -> str:
    """Собрать чистый текст транскрибации из .ass (без тегов и повторов строк)."""
    seen: set[str] = set()
    chunks: list[str] = []
    for line in Path(ass_path).read_text(encoding="utf-8").splitlines():
        if not line.startswith("Dialogue:"):
            continue
        text = _TAG_RE.sub("", line.rsplit(",,", 1)[-1]).strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            chunks.append(text)
    return " ".join(chunks)


def generate_subtitles(
    clip_path: str | Path,
    config: dict[str, Any] | None = None,
    *,
    profiles: list[dict[str, Any]] | None = None,
    out_dir: str | Path | None = None,
) -> dict[str, Path]:
    """Распознать чистый клип 1 раз и записать по .ass на каждый профиль.

    Возвращает ``{profile_id: path_to_ass}``.
    """
    cfg = config or load_config()
    sub = _sub_cfg(cfg)
    if not sub.get("enabled", True):
        return {}
    clip_path = Path(clip_path)
    if not clip_path.is_file():
        raise FileNotFoundError(f"Клип не найден: {clip_path}")
    selected = list(profiles) if profiles is not None else cfg.get("profiles", [])
    if not selected:
        return {}

    words = transcribe_words(clip_path, cfg)
    if not words:
        logger.warning("Речь не распознана — .ass не созданы")
        return {}

    dest_dir = Path(out_dir) if out_dir else resolve_path(sub.get("work_dir", "work")) / "subs"
    dest_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}
    for profile in selected:
        pid = profile["id"]
        ass = build_ass(words, profile, cfg)
        out = dest_dir / f"{clip_path.stem}_{pid}.ass"
        out.write_text(ass, encoding="utf-8")
        result[pid] = out
        logger.info("Субтитры %s: %s", pid, out)
    return result


__all__ = [
    "ass_color",
    "build_ass",
    "extract_audio",
    "generate_subtitles",
    "group_words",
    "profile_subtitle_style",
    "transcribe_audio",
    "transcribe_words",
    "transcript_from_ass",
]
