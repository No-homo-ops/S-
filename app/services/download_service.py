from __future__ import annotations

import logging
import sys
from pathlib import Path

from app.paths import find_ffmpeg
from app.utils.files import atomic_replace, safe_unlink

log = logging.getLogger(__name__)


class DownloadError(RuntimeError):
    pass


class DownloadService:
    def __init__(self, data_dir: Path, ffmpeg_path: Path | None = None):
        self.audio_dir = data_dir / "cache" / "audio"
        self.tmp_dir = data_dir / "cache" / "tmp"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg_path = ffmpeg_path or find_ffmpeg()

    def is_cached(self, local_audio_path: str | None) -> bool:
        return bool(local_audio_path) and Path(local_audio_path).is_file()

    def cache_path_for(self, track_id: str, ext: str = ".m4a") -> Path:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in track_id)
        return self.audio_dir / f"{safe}{ext}"

    def download_audio(self, *, track_id: str, source_url: str) -> Path:
        ffmpeg = self.ffmpeg_path
        if ffmpeg is None or not Path(ffmpeg).is_file():
            raise DownloadError("ffmpeg.exe не найден. Положите его в resources/bin или рядом с exe.")

        src = source_url or ""
        is_hls = ".m3u8" in src.lower()

        common = [
            str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        ]
        if is_hls:
            common += ["-allowed_extensions", "ALL", "-protocol_whitelist", "file,http,https,tcp,tls,crypto"]

        attempts: list[tuple[Path, list[str]]] = []
        if is_hls:
            # HLS is usually AAC segments; remux/transcode to m4a first, then mp3 fallback.
            final_m4a = self.cache_path_for(track_id, ".m4a")
            tmp_m4a = self.tmp_dir / f"{final_m4a.stem}.part.m4a"
            attempts.append((final_m4a, common + ["-i", src, "-vn", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(tmp_m4a)]))
            final_mp3 = self.cache_path_for(track_id, ".mp3")
            tmp_mp3 = self.tmp_dir / f"{final_mp3.stem}.part.mp3"
            attempts.append((final_mp3, common + ["-i", src, "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(tmp_mp3)]))
        else:
            # Direct audio URL (often mp3). Try stream-copy to mp3, then to m4a, then transcode.
            final_mp3 = self.cache_path_for(track_id, ".mp3")
            tmp_mp3 = self.tmp_dir / f"{final_mp3.stem}.part.mp3"
            attempts.append((final_mp3, common + ["-i", src, "-vn", "-c", "copy", str(tmp_mp3)]))
            final_m4a = self.cache_path_for(track_id, ".m4a")
            tmp_m4a = self.tmp_dir / f"{final_m4a.stem}.part.m4a"
            attempts.append((final_m4a, common + ["-i", src, "-vn", "-c", "copy", "-movflags", "+faststart", str(tmp_m4a)]))
            final_mp3_t = self.cache_path_for(track_id, ".mp3")
            tmp_mp3_t = self.tmp_dir / f"{final_mp3_t.stem}.part.mp3"
            attempts.append((final_mp3_t, common + ["-i", src, "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(tmp_mp3_t)]))

        log.info("Кэширование трека %s через ffmpeg%s", track_id, " (HLS)" if is_hls else "")
        last_err = ""
        for final_path, cmd in attempts:
            tmp_path = Path(cmd[-1])
            safe_unlink(tmp_path)
            ok, err = self._run(cmd)
            if ok and tmp_path.exists() and tmp_path.stat().st_size > 0:
                atomic_replace(tmp_path, final_path)
                return final_path
            safe_unlink(tmp_path)
            if err:
                last_err = err

        raise DownloadError(f"ffmpeg не смог скачать/сконвертировать трек {track_id}. {last_err}".strip())

    def _run(self, cmd: list[str]) -> tuple[bool, str]:
        import subprocess
        try:
            kwargs: dict = {
                "capture_output": True,
                "text": True,
                "timeout": 15 * 60,
                "stdin": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                try:
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
                    kwargs["startupinfo"] = startupinfo
                except Exception:
                    pass
            proc = subprocess.run(cmd, **kwargs)
        except Exception as e:
            msg = f"ffmpeg запуск не удался: {e}"
            log.warning(msg)
            return False, msg
        if proc.returncode != 0:
            tail = " ".join((proc.stderr or "").strip().splitlines()[-2:])[:600]
            msg = f"ffmpeg error: {tail}"
            log.warning(msg)
            return False, msg
        return True, ""
