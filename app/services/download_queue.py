from __future__ import annotations

import logging
from threading import Lock

from PySide6.QtCore import QObject, QThreadPool, Signal

from app.services.cache_service import CacheService
from app.workers.tasks import run_task

log = logging.getLogger(__name__)


class DownloadQueue(QObject):
    progress = Signal(int, int, str)   # done, total, current
    finished = Signal(int, int)        # ok, failed
    item_cached = Signal(str, str)     # track_id, local_path

    def __init__(self, cache_service: CacheService):
        super().__init__()
        self.cache = cache_service
        self.pool = QThreadPool()
        self.pool.setMaxThreadCount(2)
        self._lock = Lock()
        self._total = 0
        self._done = 0
        self._failed = 0
        self._active = False

    def enqueue(self, rows: list[dict]) -> None:
        pending = []
        for r in rows:
            path = r.get("local_audio_path")
            url = r.get("url")
            if url and not (path and self.cache.has_cached_file(path)):
                pending.append(r)
        with self._lock:
            self._total = len(pending)
            self._done = 0
            self._failed = 0
            self._active = self._total > 0
        if not pending:
            self.progress.emit(0, 0, "Все треки уже в кэше")
            self.finished.emit(0, 0)
            return
        self.progress.emit(0, self._total, "Начинается скачивание...")
        for row in pending:
            run_task(self.pool, self._download_one, row, on_result=self._on_ok, on_error_obj=self._on_err)

    def _download_one(self, row: dict) -> tuple[str, str]:
        path = self.cache.ensure_cached(
            track_id=row["id"],
            source_url=row["url"],
            local_audio_path=row.get("local_audio_path"),
        )
        return row["id"], path

    def _on_ok(self, payload) -> None:
        track_id, path = payload
        self.item_cached.emit(track_id, path)
        self._tick(failed=False)

    def _on_err(self, err) -> None:
        log.warning("Download failed: %s", err)
        self._tick(failed=True)

    def _tick(self, *, failed: bool) -> None:
        with self._lock:
            if failed:
                self._failed += 1
            else:
                self._done += 1
            done = self._done + self._failed
            total = self._total
            finished_now = done >= total and self._active
            if finished_now:
                self._active = False
            ok = self._done
            bad = self._failed
        self.progress.emit(done, total, "")
        if finished_now:
            self.finished.emit(ok, bad)
