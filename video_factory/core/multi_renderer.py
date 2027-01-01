"""Сборка уникальных 1080×1920 роликов из одного момента за 1 проход FFmpeg.

Связан с этапом 2:
- ``core.ad_cleaner``   — вырезка рекламы из исходника до нарезки на клипы;
- ``core.subtitles``    — один вызов faster-whisper и 3 .ass по настройкам профилей;
- ``core.local_ai``     — заголовки + хештеги по транскрибации (с fallback).

Исправления аудита (часть 1):
- цепочки фильтров соединяются запятой, а не точкой с запятой (раньше рендер не запускался);
- .ass передаётся по ИМЕНИ файла из временной папки (без апострофов/кириллицы/двоеточий в пути);
- битые или пустые фоны и баннеры пропускаются с предупреждением, а не роняют рендер;
- кодек h264_nvenc при ``ffmpeg.use_gpu`` с автооткатом на libx264.

На выходе: ``queue/acc_X/<имя>.mp4`` со вшитыми .ass и соседний ``.txt`` описание.
"""
from __future__ import annotations

import math
import random
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from core import binary, load_config, logger, probe_media, resolve_path, run_command
from core.face_crop import crop_filter, focus_x
from core.overlays import build_hook_ass

VIDEO_EXTS = ("*.mp4", "*.mov", "*.mkv", "*.webm", "*.m4v")
IMAGE_EXTS = ("*.png", "*.jpg", "*.jpeg", "*.webp")
MUSIC_EXTS = ("*.mp3", "*.wav", "*.m4a", "*.aac", "*.ogg", "*.flac")

# Результат проверки NVENC (по пути к ffmpeg): проверяем один раз за процесс.
_GPU_CHECK: dict[str, bool] = {}


def _chain(*filters: str) -> str:
    """Склейка фильтров одной цепочки через запятую (``;`` разделяет цепочки графа)."""
    return ",".join(f for f in filters if f)


def _shift_start_after_clean(start: float, removed: list[dict[str, Any]]) -> float:
    """Скорректировать старт момента после вырезки рекламы из исходника."""
    for seg in removed:
        s, e = float(seg["start"]), float(seg["end"])
        if e <= start:
            start -= e - s
        elif s < start < e:
            start = s
    return max(0.0, start)


def _request_captions(config: dict[str, Any], count: int, transcript_text: str) -> list[dict[str, Any]]:
    """Заголовки и хештеги через local_ai.generate_captions (внутри — fallback)."""
    from core.local_ai import generate_captions

    return generate_captions(transcript_text, count=count, config=config)


def gpu_encoder_available(config: dict[str, Any]) -> bool:
    """h264_nvenc доступен? Проверяем реальным мини-кодированием, а не только списком энкодеров.

    Без NVIDIA-драйвера список энкодеров содержит h264_nvenc, но кодирование падает —
    поэтому пробуем закодировать 5 кадров. Результат кэшируется на процесс.
    """
    ff_cfg = config.get("ffmpeg", {})
    if not ff_cfg.get("use_gpu", False):
        return False
    ffmpeg = binary("ffmpeg", config)
    if ffmpeg in _GPU_CHECK:
        return _GPU_CHECK[ffmpeg]
    encoder = str(ff_cfg.get("gpu_encoder", "h264_nvenc"))
    result = run_command(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "color=c=black:s=256x256:r=25", "-frames:v", "5", "-c:v", encoder, "-f", "null", "-"],
        check=False, config=config,
    )
    ok = result.returncode == 0
    _GPU_CHECK[ffmpeg] = ok
    if ok:
        logger.info("GPU-кодек %s доступен — рендер на видеокарте", encoder)
    else:
        logger.warning("GPU-кодек %s недоступен — рендер на CPU (libx264)", encoder)
    return ok


def _is_usable_video(path: Path, config: dict[str, Any]) -> bool:
    """Видео читается и имеет длительность (для фонов)."""
    try:
        info = probe_media(path, config)
    except Exception:  # noqa: BLE001
        return False
    return info.get("duration", 0) > 0 and info.get("width", 0) > 0


def make_poster(video: Path, out_jpg: Path, *, at_sec: float = 1.0, config: dict[str, Any] | None = None) -> bool:
    """Кадр-превью (JPG, 360 px по ширине) для карточки в очереди. Ошибка не прерывает рендер."""
    cfg = config or load_config()
    try:
        run_command(
            [binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error",
             "-ss", f"{at_sec:.2f}", "-i", str(video), "-frames:v", "1",
             "-vf", "scale=360:-2", "-q:v", "4", str(out_jpg)],
            config=cfg,
        )
        return out_jpg.is_file()
    except Exception as exc:  # noqa: BLE001 — превью не должно ломать ролик
        logger.warning("Постер не создан для %s: %s", video.name, exc)
        return False

def _is_usable_audio(path: Path, config: dict[str, Any]) -> bool:
    try:
        info = probe_media(path, config)
    except Exception:  # noqa: BLE001
        return False
    return info.get("duration", 0) > 1.0 and bool(info.get("has_audio"))


def _is_usable_image(path: Path, config: dict[str, Any]) -> bool:
    """Картинка (PNG/JPG) читается и имеет размер (для баннеров). У картинок нет длительности."""
    try:
        info = probe_media(path, config)
    except Exception:  # noqa: BLE001
        return False
    return info.get("width", 0) > 0 and info.get("height", 0) > 0


class MultiRenderer:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or load_config()
        self.cfg = self.config
        self.ffmpeg_cfg = self.cfg.get("ffmpeg", {})
        self.clip_cfg = self.cfg.get("clip", {})
        self.render_cfg = self.cfg.get("render", {})
        self.work_dir = resolve_path(self.cfg.get("downloader", {}).get("work_dir", "work"))
        self._gpu_failed = False
        self._focus_cache: dict[str, float | None] = {}

    def _clip_focus(self, clip: str | Path) -> float | None:
        """Фокус по лицам для клипа (считается один раз на клип). None — центральный кроп."""
        if not self.render_cfg.get("smart_crop"):
            return None
        key = str(clip)
        if key not in self._focus_cache:
            try:
                self._focus_cache[key] = focus_x(
                    clip, self.config, target_ar=self.width / self.top_height,
                )
            except Exception as exc:  # noqa: BLE001 — детектор не должен ломать рендер
                logger.warning("Умный кроп пропущен: %s", exc)
                self._focus_cache[key] = None
        return self._focus_cache[key]

    @property
    def width(self) -> int:
        return int(self.render_cfg.get("width", 1080))

    @property
    def height(self) -> int:
        return int(self.render_cfg.get("height", 1920))

    @property
    def top_height(self) -> int:
        return int(self.render_cfg.get("top_height", 960))

    @property
    def bottom_height(self) -> int:
        return int(self.render_cfg.get("bottom_height", 960))

    def profiles(self) -> list[dict[str, Any]]:
        return [p for p in self.cfg.get("profiles", []) if p.get("enabled", True)]

    def _variant_params(self, profile: dict[str, Any], index: int) -> dict[str, Any]:
        variants = self.render_cfg.get("variants") or {}
        cfg = dict(variants.get(profile["id"]) or {})
        if not cfg and variants:
            cfg = dict(list(variants.values())[index % len(variants)])
        return {
            "speed": float(cfg.get("speed", 1.02 + 0.01 * index)),
            "zoom": float(cfg.get("zoom", 1.03 + 0.01 * index)),
            "rotation_deg": float(cfg.get("rotation_deg", 0.0)),
            "eq": cfg.get("eq") or {},
        }

    # ------------------------------------------------------------ ассеты
    def _valid_files(self, folder: Path, patterns: tuple[str, ...], *, probe: bool) -> list[Path]:
        if not folder.is_dir():
            return []
        files = [p for pat in patterns for p in folder.glob(pat) if p.is_file() and p.stat().st_size > 0]
        if not probe:
            return files
        good = []
        for p in files:
            if _is_usable_video(p, self.config):
                good.append(p)
            else:
                logger.warning("Файл повреждён или не читается, пропущен: %s", p.name)
        return good

    def pick_background(self, profile: dict[str, Any]) -> Path | None:
        """Случайный ПРИГОДНЫЙ фон профиля. Нет файлов → None (чёрный фон)."""
        bg_dir = resolve_path(profile.get("background_dir") or f"assets/backgrounds/{profile['id']}")
        files = self._valid_files(bg_dir, VIDEO_EXTS, probe=True)
        if not files:
            logger.warning("В %s нет пригодных видео — будет чёрный фон", bg_dir)
            return None
        return random.choice(files)

    def pick_banner(self, profile: dict[str, Any]) -> Path | None:
        """Баннер профиля. Нет файла или он битый → None (рендер без баннера)."""
        name = profile.get("banner")
        candidates: list[Path] = []
        if name:
            candidates += [resolve_path(name), resolve_path("assets/banners") / name]
        for path in candidates:
            if path.is_file() and path.stat().st_size > 0 and _is_usable_image(path, self.config):
                return path
        if name:
            logger.warning("Баннер %s не найден или повреждён — рендер без баннера", name)
        banners = [b for b in self._valid_files(resolve_path("assets/banners"), IMAGE_EXTS, probe=False)
                   if _is_usable_image(b, self.config)]
        return random.choice(banners) if banners else None

    def pick_music(self) -> Path | None:
        """Случайный трек из audio.music_dir (если папка пуста или трек битый — без музыки)."""
        audio_cfg = self.cfg.get("audio", {}) or {}
        if not audio_cfg.get("music_enabled", True):
            return None
        folder = resolve_path(audio_cfg.get("music_dir", "assets/music"))
        tracks = [t for t in self._valid_files(folder, MUSIC_EXTS, probe=False)]
        random.shuffle(tracks)
        for track in tracks:
            if _is_usable_audio(track, self.config):
                return track
        if tracks:
            logger.warning("В %s нет читаемых треков — рендер без музыки", folder)
        return None

    @staticmethod
    def _resolve_subtitle(subtitles: Any, profile_id: str, index: int) -> Path | None:
        if subtitles is None:
            return None
        if isinstance(subtitles, Mapping):
            value = subtitles.get(profile_id)
        elif isinstance(subtitles, (list, tuple)):
            value = subtitles[index] if index < len(subtitles) else None
        else:
            value = subtitles
        if not value:
            return None
        path = Path(value)
        return path if path.is_file() else None

    # ------------------------------------------------------------ граф FFmpeg
    def _build_filter(
        self,
        *,
        params: dict[str, Any],
        duration: float,
        subtitle_name: str | None,
        banner_input: int | None,
        has_audio: bool,
        audio_input: int,
        hook_name: str | None = None,
        music_input: int | None = None,
        focus: float | None = None,
    ) -> tuple[str, str]:
        """filter_complex одного варианта. Все .ass передаются только по имени файла.

        ``focus`` (0..1) — горизонтальный центр лиц: окно кропа смещается к нему.
        """
        w, top_h, bottom_h = self.width, self.top_height, self.bottom_height
        fps = int(self.render_cfg.get("fps", 30))
        speed, zoom, angle = params["speed"], params["zoom"], params["rotation_deg"]
        eq = params["eq"]
        eq_str = (
            f"eq=contrast={float(eq.get('contrast', 1.0)):.3f}:"
            f"saturation={float(eq.get('saturation', 1.0)):.3f}:"
            f"brightness={float(eq.get('brightness', 0.0)):.3f}"
        )

        # Запас длительности до ускорения: после setpts/atempo дорожки совпадут.
        src_duration = duration * speed
        zw, zh = round(w * zoom), round(top_h * zoom)
        top_filters = [
            f"trim=duration={src_duration:.3f}",
            "setpts=PTS-STARTPTS",
        ]
        if focus is not None:
            top_filters.append(crop_filter(focus, w / top_h))
        top_filters += [
            f"scale={zw}:{zh}:force_original_aspect_ratio=increase",
            f"crop={zw}:{zh}",
        ]
        if abs(angle) >= 0.01:
            rad = math.radians(angle)
            top_filters.append(
                f"rotate=a={rad:.6f}:ow=rotw({rad:.6f}):oh=roth({rad:.6f}):c=black@0"
            )
        top_filters += [
            f"scale={w}:{top_h}:force_original_aspect_ratio=increase",
            f"crop={w}:{top_h}",
            eq_str,
            f"setpts=PTS/{speed:.4f}",
            f"fps={fps}",
            "format=yuv420p",
        ]
        top_chain = "[0:v]" + _chain(*top_filters) + "[top]"
        bottom_chain = "[1:v]" + _chain(
            f"trim=duration={duration:.3f}",
            "setpts=PTS-STARTPTS",
            f"scale={w}:{bottom_h}:force_original_aspect_ratio=increase",
            f"crop={w}:{bottom_h}",
            f"fps={fps}",
            "format=yuv420p",
        ) + "[bottom]"

        parts = [top_chain, bottom_chain, "[top][bottom]vstack=inputs=2[stacked]"]
        current = "stacked"
        if banner_input is not None:
            parts.append(
                f"[{banner_input}:v]scale=800:-2:force_original_aspect_ratio=decrease,format=rgba[banner]"
            )
            parts.append(f"[{current}][banner]overlay=(W-w)/2:(H-h)/2:format=auto[with_banner]")
            current = "with_banner"
        # Слои ASS: субтитры, затем хук поверх (хук уходит в первые секунды)
        layers = []
        if subtitle_name:
            layers.append(f"ass=filename={subtitle_name}")
        if hook_name:
            layers.append(f"ass=filename={hook_name}")
        if layers:
            parts.append(f"[{current}]" + ",".join(layers) + "[vout]")
        else:
            parts.append(f"[{current}]null[vout]")

        # Звук: голос → loudnorm (одинаковая громкость клипов) → подложка музыки (тихо) → выход
        audio_cfg = self.cfg.get("audio", {}) or {}
        if has_audio:
            parts.append(
                f"[0:a]atrim=duration={src_duration:.3f},asetpts=PTS-STARTPTS,"
                f"atempo={speed:.4f},aresample=48000[v0]"
            )
        else:
            parts.append(f"[{audio_input}:a]atrim=duration={duration:.3f},asetpts=PTS-STARTPTS[v0]")
        if audio_cfg.get("loudnorm", True):
            parts.append(
                f"[v0]loudnorm=I={float(audio_cfg.get('loudnorm_I', -16)):.1f}"
                f":TP={float(audio_cfg.get('loudnorm_TP', -1.5)):.1f}"
                f":LRA={float(audio_cfg.get('loudnorm_LRA', 11)):.1f}[v1]"
            )
        else:
            parts.append("[v0]anull[v1]")
        if music_input is not None:
            volume = float(audio_cfg.get("music_volume", 0.08))
            parts.append(f"[{music_input}:a]atrim=duration={duration:.3f},asetpts=PTS-STARTPTS,volume={volume:.3f}[mus]")
            parts.append("[v1][mus]amix=inputs=2:duration=first:normalize=0[aout]")
        else:
            parts.append("[v1]anull[aout]")
        return ";".join(parts), "vout"

    def _video_codec_args(self, use_gpu: bool) -> list[str]:
        f = self.ffmpeg_cfg
        if use_gpu:
            return [
                "-c:v", str(f.get("gpu_encoder", "h264_nvenc")),
                "-preset", str(f.get("gpu_preset", "p4")),
                "-rc", "vbr", "-cq", str(f.get("gpu_cq", 23)), "-b:v", "0",
            ]
        return ["-c:v", "libx264", "-preset", str(f.get("preset", "veryfast")), "-crf", str(f.get("crf", 23))]

    def _encode(self, cmd: list[str], out_path: Path, cwd: Path) -> str:
        """Запуск с GPU, если доступен; при ошибке кодека — повтор на libx264.

        Аргументы кодека ОБЯЗАНЫ стоять до пути выходного файла: после него FFmpeg
        молча игнорирует их и кодирует по умолчанию (поэтому раньше «gpu» было ложью).
        """
        use_gpu = not self._gpu_failed and gpu_encoder_available(self.config)
        attempts = [True, False] if use_gpu else [False]
        for gpu in attempts:
            args = cmd + self._video_codec_args(gpu) + [str(out_path)]
            try:
                run_command(args, cwd=cwd, config=self.config)
                return "gpu" if gpu else "cpu"
            except RuntimeError as exc:
                if not gpu:
                    raise
                logger.warning("Ошибка NVENC, повтор этого ролика на libx264: %s", str(exc)[:200])
                self._gpu_failed = True
        raise RuntimeError("Не удалось закодировать видео")  # pragma: no cover

    def render_variant(
        self,
        clip_path: str | Path,
        profile: dict[str, Any],
        *,
        start_time: float = 0.0,
        duration: float | None = None,
        subtitle: str | Path | None = None,
        banner: str | Path | None = None,
        background: str | Path | None = None,
        out_dir: str | Path | None = None,
        caption: dict[str, Any] | None = None,
        index: int = 0,
        tag: str | None = None,
        hook_text: str | None = None,
    ) -> dict[str, Any]:
        """Один ролик для профиля за один проход FFmpeg + .txt описание."""
        clip_path = Path(clip_path).resolve()
        if not clip_path.is_file():
            raise FileNotFoundError(f"Клип не найден: {clip_path}")

        info = probe_media(clip_path, self.config)
        clip_duration = info["duration"]
        default_dur = float(self.clip_cfg.get("duration_sec", 55))
        min_dur = float(self.clip_cfg.get("min_duration_sec", 45))
        max_dur = float(self.clip_cfg.get("max_duration_sec", 60))
        start = max(0.0, float(start_time))
        if clip_duration > 0:
            if start >= clip_duration:
                raise ValueError(
                    f"start_time={start:.2f}с выходит за пределы клипа ({clip_duration:.2f}с): {clip_path}"
                )
            start = min(start, max(0.0, clip_duration - min_dur))
            avail = max(0.0, clip_duration - start)
            length = min(duration if duration is not None else default_dur, avail, max_dur)
        else:
            logger.warning("Не удалось определить длительность клипа %s", clip_path)
            length = duration if duration is not None else default_dur
        length = max(1.0, length)

        bg_path = Path(background).resolve() if background else self.pick_background(profile)
        if bg_path is not None and not _is_usable_video(bg_path, self.config):
            logger.warning("Фон %s повреждён — чёрный фон вместо него", bg_path.name)
            bg_path = None
        banner_path = Path(banner).resolve() if banner else self.pick_banner(profile)
        if banner_path is not None and not _is_usable_image(banner_path, self.config):
            logger.warning("Баннер %s повреждён — рендер без баннера", banner_path.name)
            banner_path = None
        subtitle_path = Path(subtitle).resolve() if subtitle else None
        params = self._variant_params(profile, index)

        dest_dir = Path(out_dir) if out_dir else resolve_path(profile.get("queue_dir") or f"queue/{profile['id']}")
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        stem = f"{stamp}_{profile['id']}_{uuid.uuid4().hex[:4]}"
        out_mp4 = (dest_dir / f"{stem}{tag or ''}.mp4").resolve()
        out_txt = out_mp4.with_suffix(".txt")

        # Временная папка: .ass копируются под безопасными именами, FFmpeg запускается в ней.
        tmp_dir = self.work_dir / "render_tmp" / uuid.uuid4().hex
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            subtitle_name = None
            if subtitle_path:
                shutil.copyfile(subtitle_path, tmp_dir / "subtitle.ass")
                subtitle_name = "subtitle.ass"
            hook_name = None
            if hook_text:
                (tmp_dir / "hook.ass").write_text(
                    build_hook_ass(hook_text, self.cfg.get("hook", {}), length, self.width, self.height),
                    encoding="utf-8",
                )
                hook_name = "hook.ass"

            cmd: list[str] = [
                binary("ffmpeg", self.config),
                "-y", "-hide_banner", "-loglevel", "error",
                "-threads", str(self.ffmpeg_cfg.get("threads", 4)),
                "-ss", f"{start:.3f}", "-i", str(clip_path),
            ]
            if bg_path:
                bg_info = probe_media(bg_path, self.config)
                bg_start = random.uniform(0, max(0.0, bg_info["duration"] - 1.0)) if bg_info["duration"] > 1.0 else 0.0
                cmd += ["-stream_loop", "-1", "-ss", f"{bg_start:.3f}", "-i", str(bg_path)]
            else:
                cmd += ["-f", "lavfi", "-i",
                        f"color=c=black:s={self.width}x{self.bottom_height}:r={self.render_cfg.get('fps', 30)}"]

            banner_input: int | None = None
            if banner_path:
                banner_input = 2
                cmd += ["-i", str(banner_path)]

            audio_input = 3 if banner_input is not None else 2
            if not info["has_audio"]:
                cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

            music_path = self.pick_music()
            music_input: int | None = None
            if music_path:
                music_input = audio_input + (0 if info["has_audio"] else 1)
                music_start = random.uniform(0, max(0.0, probe_media(music_path, self.config)["duration"] - length - 1.0))
                cmd += ["-stream_loop", "-1", "-ss", f"{music_start:.3f}", "-i", str(music_path)]

            filter_complex, vmap = self._build_filter(
                params=params,
                duration=length,
                subtitle_name=subtitle_name,
                banner_input=banner_input,
                has_audio=info["has_audio"],
                audio_input=audio_input,
                hook_name=hook_name,
                music_input=music_input,
                focus=self._clip_focus(clip_path),
            )
            cmd += [
                "-filter_complex", filter_complex,
                "-map", f"[{vmap}]", "-map", "[aout]",
                "-t", f"{length:.3f}",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", str(self.ffmpeg_cfg.get("audio_bitrate", "128k")),
                "-movflags", "+faststart",
                "-map_metadata", "-1", "-map_chapters", "-1",
            ]
            encoder = self._encode(cmd, out_mp4, cwd=tmp_dir)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        cap = dict(caption or {})
        title = str(cap.get("title") or "").strip()
        tags = cap.get("hashtags", [])
        if isinstance(tags, (list, tuple)):
            tags_str = " ".join(str(t).strip() for t in tags if str(t).strip())
        else:
            tags_str = str(tags).strip()
        description = f"{title}\n\n{tags_str}\n".strip() + "\n"
        out_txt.write_text(description, encoding="utf-8")
        make_poster(out_mp4, out_mp4.with_suffix(".jpg"), at_sec=min(1.0, max(0.0, length / 3)), config=self.config)
        logger.info("Рендер %s [%s]: speed=%.2fx zoom=%.2f rotate=%.1f° bg=%s dur=%.1fс sub=%s",
                    profile["id"], encoder, params["speed"], params["zoom"], params["rotation_deg"],
                    bg_path.name if bg_path else "black", length,
                    subtitle_path.name if subtitle_path else "нет")
        return {
            "profile": profile["id"],
            "video": str(out_mp4),
            "description": str(out_txt),
            "title": title,
            "hashtags": tags_str,
            "caption_source": cap.get("source", "none"),
            "background": str(bg_path) if bg_path else None,
            "banner": str(banner_path) if banner_path else None,
            "subtitle": str(subtitle_path) if subtitle_path else None,
            "encoder": encoder,
            "hook": hook_text,
            "start_time": start,
            "duration": round(length, 2),
            "speed": params["speed"],
            "zoom": params["zoom"],
            "rotation_deg": params["rotation_deg"],
        }

    def render_all(
        self,
        clip_path: str | Path,
        *,
        start_time: float | None = None,
        duration: float | None = None,
        subtitles: Any = None,
        captions: Iterable[dict[str, Any]] | None = None,
        profiles: Iterable[dict[str, Any]] | None = None,
        tag: str | None = None,
        caption_context: str | None = None,
        clean_first: bool = False,
        hooks: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Собрать уникальные ролики (по одному на профиль) с .ass, .txt и хуком."""
        clip_path = Path(clip_path)
        if not clip_path.is_file():
            raise FileNotFoundError(f"Клип не найден: {clip_path}")
        selected = list(profiles) if profiles is not None else self.profiles()
        if not selected:
            raise ValueError("Нет активных профилей в config.json")

        start = float(start_time if start_time is not None else self.clip_cfg.get("start_sec", 0))
        source = clip_path
        if clean_first:
            from core.ad_cleaner import clean_ads

            clean_result = clean_ads(clip_path, self.config)
            source = clean_result.output
            start = _shift_start_after_clean(start, clean_result.removed)
            logger.info("После ad_cleaner: %s (вырезано %d)", source, len(clean_result.removed))

        # Субтитры строятся по моменту, чтобы таймкоды .ass совпадали с рендером
        info = probe_media(source, self.config)
        need_cut = start > 0 or (
            duration is not None and info["duration"] > 0 and duration < info["duration"] - 1.0
        )
        if need_cut:
            source = cut_moment(source, start_time=start, duration=duration, config=self.config)
            start = 0.0

        if subtitles is None:
            from core.subtitles import generate_subtitles, transcript_from_ass

            subs_map = generate_subtitles(source, self.config, profiles=selected)
            subtitles = subs_map
            if captions is None and subs_map:
                first_ass = next(iter(subs_map.values()))
                caption_context = transcript_from_ass(first_ass)

        # Хук-заголовок: по одному уникальному на аккаунт (Ollama + запасной список)
        hook_cfg = self.cfg.get("hook", {}) or {}
        if hooks is None and hook_cfg.get("enabled", True):
            from core.local_ai import generate_hooks

            hooks = generate_hooks(caption_context or "", len(selected), self.config)

        cap_list = list(captions) if captions is not None else _request_captions(
            self.config, len(selected), caption_context or source.stem,
        )
        while len(cap_list) < len(selected):
            cap_list.extend(_request_captions(self.config, len(selected) - len(cap_list), ""))

        results = []
        for idx, profile in enumerate(selected):
            results.append(self.render_variant(
                source,
                profile,
                start_time=start,
                duration=duration,
                subtitle=self._resolve_subtitle(subtitles, profile["id"], idx),
                caption=cap_list[idx],
                index=idx,
                tag=tag,
                hook_text=(hooks[idx] if hooks and idx < len(hooks) else None),
            ))
        return results


def cut_moment(
    clean_video: str | Path,
    start_time: float = 0.0,
    duration: float | None = None,
    config: dict[str, Any] | None = None,
    out_dir: str | Path | None = None,
) -> Path:
    """Нарезать момент из исходника без перекодирования (-c copy).

    ``-ss`` стоит ДО ``-i``: старт сдвигается на ближайший ключевой кадр НАЗАД,
    поэтому первое слово фразы не теряется (лишнее начало безопаснее обрыва).
    """
    cfg = config or load_config()
    clean_video = Path(clean_video).resolve()
    clip_cfg = cfg.get("clip", {})
    length = float(duration if duration is not None else clip_cfg.get("duration_sec", 55))
    dest_dir = Path(out_dir) if out_dir else resolve_path(cfg.get("downloader", {}).get("work_dir", "work")) / "clips"
    dest_dir.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(start_time))
    stem = f"{clean_video.stem}_{start:.0f}s_{length:.0f}s"
    dest = dest_dir / f"{stem}.mp4"
    run_command(
        [binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error",
         "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(clean_video),
         "-map", "0:v:0", "-map", "0:a:0?",
         "-c", "copy", "-avoid_negative_ts", "make_zero",
         "-map_metadata", "-1", str(dest)],
        config=cfg,
    )
    return dest


def process_clip(
    source: str | Path,
    config: dict[str, Any] | None = None,
    *,
    start_time: float | None = None,
    duration: float | None = None,
    clean: bool = True,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    """Полный цикл этапов 1–2: загрузка → чистка рекламы → нарезка → субтитры → рендер."""
    cfg = config or load_config()
    from core.downloader import ingest_source

    src = ingest_source(source, cfg)
    cleaned = src
    clip_cfg = cfg.get("clip", {})
    start = float(start_time if start_time is not None else clip_cfg.get("start_sec", 0))
    if clean:
        from core.ad_cleaner import clean_ads

        clean_result = clean_ads(src, cfg)
        cleaned = clean_result.output
        start = _shift_start_after_clean(start, clean_result.removed)
        logger.info("Исходник очищен: %s (удалено %d интервалов)", cleaned, len(clean_result.removed))

    length = float(duration if duration is not None else clip_cfg.get("duration_sec", 55))
    moment = cut_moment(cleaned, start_time=start, duration=length, config=cfg)
    return MultiRenderer(cfg).render_all(moment, start_time=0.0, duration=length, tag=tag)


def render_variants(
    clip_path: str | Path,
    config: dict[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Удобная функция для вызова из app.py / пайплайна."""
    return MultiRenderer(config).render_all(clip_path, **kwargs)


__all__ = ["MultiRenderer", "cut_moment", "process_clip", "render_variants", "gpu_encoder_available"]
