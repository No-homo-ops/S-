from __future__ import annotations

import logging
from pathlib import Path

from app.services.download_service import DownloadService
from app.storage.repositories.tracks_repo import TracksRepository
from app.utils.files import safe_unlink

log = logging.getLogger(__name__)


class CacheService:
    def __init__(self, *, data_dir: Path, tracks_repo: TracksRepository, download_service: DownloadService, limit_mb: int = 1024):
        self.data_dir = data_dir
        self.tracks_repo = tracks_repo
        self.downloads = download_service
        self.limit_bytes = max(128, int(limit_mb)) * 1024 * 1024

    def has_cached_file(self, local_audio_path: str | None) -> bool:
        return self.downloads.is_cached(local_audio_path)

    def ensure_cached(self, *, track_id: str, source_url: str, local_audio_path: str | None = None) -> str:
        if self.has_cached_file(local_audio_path):
            return local_audio_path  # type: ignore[return-value]
        result_path = self.downloads.download_audio(track_id=track_id, source_url=source_url)
        size = result_path.stat().st_size
        self.tracks_repo.set_cached_path(track_id, str(result_path), size)
        self.enforce_limit(exclude_track_ids={track_id})
        return str(result_path)

    def enforce_limit(self, *, exclude_track_ids: set[str] | None = None) -> None:
        exclude_track_ids = exclude_track_ids or set()
        rows = self.tracks_repo.list_cached()
        valid = []
        total = 0
        for row in rows:
            path = Path(row["local_audio_path"])
            if not path.is_file():
                self.tracks_repo.clear_cached_path(row["id"])
                continue
            size = int(row["file_size_bytes"] or path.stat().st_size)
            row["_size"] = size
            valid.append(row)
            total += size
        if total <= self.limit_bytes:
            return
        def sort_key(r: dict):
            return (r.get("last_played_at") or "", r.get("cached_at") or "")
        for row in sorted(valid, key=sort_key):
            if total <= self.limit_bytes:
                break
            if row["id"] in exclude_track_ids:
                continue
            path = Path(row["local_audio_path"])
            size = int(row.get("_size") or 0)
            safe_unlink(path)
            self.tracks_repo.clear_cached_path(row["id"])
            total -= size
            log.info("LRU cache eviction: %s (%s bytes)", row["id"], size)

    def clear_all(self, *, exclude_track_ids: set[str] | None = None) -> int:
        exclude_track_ids = exclude_track_ids or set()
        removed = 0
        for row in self.tracks_repo.list_cached():
            if row["id"] in exclude_track_ids:
                continue
            safe_unlink(Path(row["local_audio_path"]))
            self.tracks_repo.clear_cached_path(row["id"])
            removed += 1
        return removed
