"""Загрузка источника: локальный видеофайл или ссылка через yt-dlp + SponsorBlock."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from tqdm import tqdm

from core import binary, ensure_dirs, logger, probe_media, resolve_path, run_command

_PERCENT_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


class Downloader:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.cfg = self.config.get("downloader", {})
        self.work_dir = resolve_path(self.cfg.get("work_dir", "work"))
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def _ytdlp_cmd(self) -> list[str]:
        exe = shutil.which("yt-dlp")
        return [exe] if exe else [sys.executable, "-m", "yt_dlp"]

    def _build_cmd(
        self,
        url: str,
        out_template: str,
        proxy: str | None = None,
    ) -> list[str]:
        cmd = self._ytdlp_cmd() + [
            "--no-playlist",
            "--newline",
            "--socket-timeout", str(self.cfg.get("socket_timeout", 30)),
            "--retries", str(self.cfg.get("retries", 3)),
        ]
        sponsor = self.cfg.get("sponsorblock_remove")
        if sponsor:
            cmd += ["--sponsorblock-remove", str(sponsor)]
        cmd += [
            "-f", str(self.cfg.get("format", "best")),
            "--merge-output-format", "mp4",
            "-o", out_template,
        ]
        use_proxy = proxy if proxy is not None else self.cfg.get("proxy")
        if use_proxy:
            cmd += ["--proxy", str(use_proxy)]
        cmd.append(url)
        return cmd

    def _run_ytdlp(self, cmd: list[str]) -> None:
        logger.info("Загрузка через yt-dlp...")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        bar = tqdm(total=100, unit="%", desc="yt-dlp", leave=False)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                m = _PERCENT_RE.search(line)
                if m:
                    pct = float(m.group(1))
                    bar.n = max(bar.n, min(100.0, pct))
                    bar.refresh()
                elif "[download]" in line:
                    bar.write(line.strip())
        finally:
            bar.close()
            code = proc.wait()
        if code != 0:
            raise RuntimeError(f"yt-dlp завершился с кодом {code}")

    def _to_mp4(self, src: Path, dest: Path) -> Path:
        """Переупаковка в MP4 без перекодирования (только видео + аудио)."""
        run_command(
            [binary("ffmpeg", self.config), "-y", "-hide_banner", "-loglevel", "error",
             "-i", str(src),
             "-map", "0:v:0", "-map", "0:a:0?",
             "-c", "copy", "-sn", "-dn",
             "-map_metadata", "-1", str(dest)],
            config=self.config,
        )
        src.unlink(missing_ok=True)
        return dest

    def ingest_url(
        self,
        url: str,
        dest_dir: str | Path | None = None,
        proxy: str | None = None,
    ) -> Path:
        target_dir = Path(dest_dir) if dest_dir else self.work_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        # Удаляем прошлые source.*, чтобы не смешивать файлы разных скачиваний
        for stale in target_dir.glob("source.*"):
            if stale.is_file():
                stale.unlink()
        out_template = str(target_dir / "source.%(ext)s")
        cmd = self._build_cmd(url, out_template, proxy=proxy)
        self._run_ytdlp(cmd)
        candidates = sorted(target_dir.glob("source.*"), key=lambda p: p.stat().st_mtime, reverse=True)
        candidates = [p for p in candidates if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".m4v"}]
        if not candidates:
            raise FileNotFoundError(f"yt-dlp не создал видеофайл в {target_dir}")
        picked = candidates[0]
        dest = target_dir / "source.mp4"
        if picked.resolve() == dest.resolve():
            return dest
        return self._to_mp4(picked, dest)

    def ingest_file(self, path: str | Path, dest_dir: str | Path | None = None) -> Path:
        src = Path(path)
        if not src.is_file():
            raise FileNotFoundError(f"Локальный файл не найден: {src}")
        target_dir = Path(dest_dir) if dest_dir else self.work_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / f"source{src.suffix.lower() or '.mp4'}"
        if src.resolve() == dest.resolve():
            return dest
        size = src.stat().st_size
        with src.open("rb") as fin, dest.open("wb") as fout, \
                tqdm(total=size, unit="B", unit_scale=True, desc="Копирование", leave=False) as bar:
            while chunk := fin.read(1024 * 1024):
                fout.write(chunk)
                bar.update(len(chunk))
        if dest.suffix.lower() != ".mp4":
            dest = self._to_mp4(dest, dest.with_suffix(".mp4"))
        return dest

    def ingest(
        self,
        source: str | Path,
        dest_dir: str | Path | None = None,
        proxy: str | None = None,
    ) -> Path:
        """Единая точка входа: путь к файлу или URL → work/source.mp4."""
        ensure_dirs(self.config)
        text = str(source).strip()
        if text.startswith(("http://", "https://")):
            return self.ingest_url(text, dest_dir=dest_dir, proxy=proxy)
        return self.ingest_file(text, dest_dir=dest_dir)

    def info(self, path: str | Path) -> dict[str, Any]:
        return probe_media(path, self.config)


def ingest_source(
    source: str | Path,
    config: dict[str, Any] | None = None,
    dest_dir: str | Path | None = None,
    proxy: str | None = None,
) -> Path:
    """Удобная функция: загрузить локальный файл или ссылку."""
    return Downloader(config).ingest(source, dest_dir=dest_dir, proxy=proxy)
