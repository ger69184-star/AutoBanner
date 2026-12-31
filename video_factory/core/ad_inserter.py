"""Вставка собственной рекламы в готовый ролик.

Что делает модуль (одним проходом FFmpeg, один filter_complex):
- в выбранных точках основное видео ОСТАНАВЛИВАЕТСЯ (стоп-кадр, размытый по фону);
- поверх стоп-кадра показывается реклама длительностью ``duration_sec`` (по умолчанию 5 с),
  занимающая не менее 50% высоты кадра (``ad_height_ratio``, по умолчанию 60%);
- сверху кадра — баннер высотой 25% (``banner_height_ratio``);
- звук рекламы играет вместо звука основного ролика; после рекламы ролик продолжается.

Раскладка кадра (H = высота, по умолчанию 1920):
    0 .. 25% H   — баннер (загруженная картинка)
    25% .. 85% H — реклама (видео, обрезка по центру до полного заполнения области)
    85% .. 100%  — стоп-кадр основного ролика (размытый), виден во время паузы
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from core import binary, load_config, logger, probe_media

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "count": 3,
    "positions": "auto",          # auto: равномерно внутри ролика; или список долей, например [0.3, 0.5, 0.7]
    "duration_sec": 5.0,
    "ad_height_ratio": 0.60,      # не меньше 0.50 — требование «реклама не менее 50% экрана»
    "banner_height_ratio": 0.25,  # баннер сверху
    "min_gap_sec": 3.0,           # между точками вставки и от краёв ролика
    "blur_background": True,
    "preset": "veryfast",
}


def ad_settings(config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    merged = dict(DEFAULTS)
    merged.update(cfg.get("ad_insert", {}) or {})
    return merged


def plan_insert_times(duration: float, settings: dict[str, Any]) -> list[float]:
    """Точки вставки (секунды на таймлайне основного ролика).

    Возвращает пустой список, если ролик слишком короткий для рекламы.
    Точки отстоят друг от друга и от краёв не меньше ``min_gap_sec``.
    """
    count = max(0, int(settings.get("count", 3)))
    gap = float(settings.get("min_gap_sec", 3.0))
    positions = settings.get("positions", "auto")
    if count == 0 or duration <= 0:
        return []
    if isinstance(positions, (list, tuple)) and positions:
        fractions = sorted(float(p) for p in positions)
    else:
        fractions = [i / (count + 1) for i in range(1, count + 1)]
    times: list[float] = []
    for frac in fractions[:count]:
        t = duration * frac
        if t < gap or t > duration - gap:
            continue
        times.append(round(t, 3))
    # Точки не должны слипаться: между соседними минимум gap секунд основного ролика
    cleaned: list[float] = []
    for t in times:
        if not cleaned or t - cleaned[-1] >= gap:
            cleaned.append(t)
    if not cleaned:
        logger.warning("Ролик %.1f сек слишком короткий для вставки рекламы — пропуск", duration)
    return cleaned


def build_filter_graph(
    *, width: int, height: int, fps: int, main_duration: float, times: list[float],
    settings: dict[str, Any], main_has_audio: bool, ad_has_audio: bool,
) -> tuple[str, int, list[float]]:
    """Собрать filter_complex. Входы: 0 — основной ролик, 1 — баннер (картинка), 2 — реклама.

    Возвращает (граф, число выходных сегментов, точки на выходном таймлайне).
    """
    ad_len = float(settings.get("duration_sec", 5.0))
    ad_ratio = float(settings.get("ad_height_ratio", 0.60))
    banner_ratio = float(settings.get("banner_height_ratio", 0.25))
    ad_h = int(round(height * ad_ratio)) // 2 * 2
    banner_h = int(round(height * banner_ratio)) // 2 * 2
    if ad_h / height < 0.5:
        raise ValueError("Реклама должна занимать не менее 50% высоты кадра (ad_height_ratio ≥ 0.5)")
    if banner_h + ad_h > height:
        raise ValueError("Баннер и реклама не помещаются в кадр")
    blur = bool(settings.get("blur_background", True))
    n = len(times)
    fps_s = str(fps)

    parts: list[str] = []
    bounds = [0.0] + times + [main_duration]
    seg_labels: list[str] = []
    out_times: list[float] = []

    # Реклама (вход 2): один раз, потом split на n копий
    parts.append(
        f"[2:v]tpad=stop_mode=clone:stop_duration={ad_len + 1:.3f},trim=duration={ad_len:.3f},"
        f"setpts=PTS-STARTPTS,fps={fps_s},scale={width}:{ad_h}:force_original_aspect_ratio=increase,"
        f"crop={width}:{ad_h},format=yuv420p,setsar=1,split={n}"
        + "".join(f"[ad{i}]" for i in range(n))
    )
    if ad_has_audio:
        parts.append(
            f"[2:a]apad=whole_dur={ad_len + 1:.3f},atrim=duration={ad_len:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=channel_layouts=stereo,asplit={n}"
            + "".join(f"[aad{i}]" for i in range(n))
        )
    else:
        parts.append(
            f"anullsrc=r=48000:cl=stereo,atrim=duration={ad_len:.3f},asplit={n}"
            + "".join(f"[aad{i}]" for i in range(n))
        )
    # Баннер (вход 1): картинка уже дана на ad_len секунд, split на n копий
    parts.append(
        f"[1:v]trim=duration={ad_len:.3f},setpts=PTS-STARTPTS,"
        f"scale={width}:{banner_h}:force_original_aspect_ratio=increase,crop={width}:{banner_h},"
        f"fps={fps_s},format=yuv420p,setsar=1,split={n}"
        + "".join(f"[ban{i}]" for i in range(n))
    )

    t_out = 0.0
    for k in range(n + 1):
        s, e = bounds[k], bounds[k + 1]
        seg_len = e - s
        # Основной сегмент
        parts.append(
            f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS,fps={fps_s},"
            f"format=yuv420p,setsar=1[mv{k}]"
        )
        if main_has_audio:
            parts.append(
                f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS,"
                f"aresample=48000,aformat=channel_layouts=stereo[ma{k}]"
            )
        else:
            parts.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={seg_len:.3f},asetpts=PTS-STARTPTS[ma{k}]")
        seg_labels += [f"[mv{k}]", f"[ma{k}]"]
        out_times.append(round(t_out, 3))
        t_out += seg_len
        if k == n:
            break
        # Вставка рекламы в точке bounds[k+1] = times[k]
        t_stop = times[k]
        nloop = max(1, int(round(ad_len * fps)))
        parts.append(
            f"[0:v]trim=start={t_stop:.3f}:duration={1.0 / fps:.5f},setpts=PTS-STARTPTS,"
            f"loop=loop={nloop}:size=1:start=0,setpts=N/{fps_s}/TB,trim=duration={ad_len:.3f},"
            f"setpts=PTS-STARTPTS[fz{k}]"
        )
        bg_chain = (
            f"[fz{k}]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
        )
        if blur:
            bg_chain += ",boxblur=luma_radius=24:luma_power=2:chroma_radius=24:chroma_power=2"
        parts.append(bg_chain + f"[bg{k}]")
        parts.append(f"[bg{k}][ad{k}]overlay=0:{banner_h}[t{k}]")
        parts.append(f"[t{k}][ban{k}]overlay=0:0,setsar=1,fps={fps_s},format=yuv420p[ins{k}]")
        seg_labels += [f"[ins{k}]", f"[aad{k}]"]
        out_times.append(round(t_out, 3))
        t_out += ad_len

    parts.append(f"{''.join(seg_labels)}concat=n={len(seg_labels) // 2}:v=1:a=1[outv][outa]")
    graph = ";".join(parts)
    return graph, len(seg_labels) // 2, out_times


def insert_ads(
    video_path: str | Path,
    ad_path: str | Path,
    banner_path: str | Path,
    out_path: str | Path,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Вставить рекламу в ролик. Возвращает отчёт: точки, длительности, кодировщик.

    Если ролик слишком короткий или входы не читаются — исходник не меняется, в отчёте причина.
    """
    from core.multi_renderer import MultiRenderer

    cfg = config or load_config()
    settings = ad_settings(cfg)
    video_path, ad_path, banner_path, out_path = (Path(p) for p in (video_path, ad_path, banner_path, out_path))
    report: dict[str, Any] = {"inserted": 0, "times": [], "output": str(video_path), "skipped": None}

    if not settings.get("enabled", True):
        report["skipped"] = "выключено в config.json (ad_insert.enabled)"
        return report
    for label, p in (("ролик", video_path), ("реклама", ad_path), ("баннер", banner_path)):
        if not p.is_file():
            report["skipped"] = f"нет файла: {label} ({p.name})"
            logger.warning("Вставка рекламы пропущена: %s", report["skipped"])
            return report

    main = probe_media(video_path, cfg)
    ad = probe_media(ad_path, cfg)
    if main["duration"] <= 0 or main["width"] <= 0:
        report["skipped"] = "не удалось прочитать основной ролик"
        return report
    if ad["duration"] <= 0 or ad["width"] <= 0:
        report["skipped"] = "не удалось прочитать рекламу"
        return report

    width, height = int(main["width"]), int(main["height"])
    fps = int(cfg.get("render", {}).get("fps", 30))
    times = plan_insert_times(main["duration"], settings)
    if not times:
        report["skipped"] = "ролик короче минимального отступа для рекламы"
        return report

    graph, _segments, out_times = build_filter_graph(
        width=width, height=height, fps=fps, main_duration=main["duration"], times=times,
        settings=settings, main_has_audio=bool(main["has_audio"]), ad_has_audio=bool(ad["has_audio"]),
    )
    ad_len = float(settings.get("duration_sec", 5.0))
    renderer = MultiRenderer(cfg)
    tmp = out_path.with_name(out_path.stem + ".ads_tmp.mp4")
    cmd = [
        binary("ffmpeg", cfg), "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-loop", "1", "-framerate", str(fps), "-t", f"{ad_len:.3f}", "-i", str(banner_path),
        "-i", str(ad_path),
        "-filter_complex", graph,
        "-map", "[outv]", "-map", "[outa]",
        "-c:a", "aac", "-b:a", str(cfg.get("ffmpeg", {}).get("audio_bitrate", "128k")),
        "-movflags", "+faststart",
    ]
    preset = str(settings.get("preset", "veryfast"))
    # Для этого прохода — свой пресет (быстрее), без изменения общих настроек рендера
    renderer.ffmpeg_cfg = dict(renderer.ffmpeg_cfg, preset=preset)
    encoder = renderer._encode(cmd, tmp, cwd=tmp.parent)
    tmp.replace(out_path)
    report.update({
        "inserted": len(times),
        "times": times,
        # out_times чередуется: начало основного сегмента, начало рекламы, ... — рекламе нужны нечётные
        "ad_windows": [round(t, 3) for t in out_times[1::2]],
        "output": str(out_path),
        "encoder": encoder,
        "duration_before": round(main["duration"], 3),
    })
    logger.info("Вставлено %d рекламы по %.1f сек: %s (кодер %s)",
                len(times), ad_len, ", ".join(f"{t:.1f}с" for t in times), encoder)
    return report


__all__ = ["ad_settings", "build_filter_graph", "insert_ads", "plan_insert_times"]
