"""Async cover loader with disk cache (userdata/cache/covers) and memory LRU.

- All HTTP and disk I/O runs in a bounded QThreadPool (7 workers); HTTP requests
  go through the shared pooled ``httpx.Client`` (keep-alive, 20/10 limits).
- Concurrent requests for the same URL are serialized by a per-URL lock so an
  image is downloaded once even if several sizes/cards ask for it at once.
- Workers only touch QImage (never QPixmap); QPixmap is created on GUI thread.
- Memory LRU keys include URL, target logical size, radius and devicePixelRatio;
  decoded/rounded pixmaps are reused on every repaint without disk reads.
- Returns the note-gradient placeholder only while loading or if missing/failed.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QThreadPool, QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPainter, QPainterPath, QPixmap

from app.http_pool import shared_http_client
from app.paths import default_data_dir
from app.ui.theme import TRACK_COVER_RADIUS, TRACK_COVER_SIZE, cover_pixmap
from app.workers.tasks import run_task

log = logging.getLogger(__name__)

MAX_MEM_ITEMS = 1024
COVER_WORKERS = 7
DOWNLOAD_TIMEOUT = 12.0
COVER_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VKMusicPlayer/1.0"

MemKey = tuple[str, int, int, float]


class CoverCache(QObject):
    cover_ready = Signal(str)  # url

    def __init__(self, cache_dir: Path | None = None, parent=None):
        super().__init__(parent)
        base = Path(cache_dir) if cache_dir else (default_data_dir() / "cache" / "covers")
        self.cache_dir = base
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(COVER_WORKERS)

        self._mem: OrderedDict[MemKey, QPixmap] = OrderedDict()
        self._inflight: set[MemKey] = set()
        self._failed: set[MemKey] = set()
        self._url_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def _disk_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
        return self.cache_dir / f"{digest}.jpg"

    def _url_lock(self, url: str) -> threading.Lock:
        with self._lock:
            lock = self._url_locks.get(url)
            if lock is None:
                lock = threading.Lock()
                self._url_locks[url] = lock
            return lock

    @staticmethod
    def _is_remote(url: str | None) -> bool:
        return bool(url) and str(url).startswith(("http://", "https://"))

    @staticmethod
    def current_dpr(dpr: float | None = None) -> float:
        if dpr is not None:
            try:
                return max(1.0, min(4.0, float(dpr)))
            except (TypeError, ValueError):
                pass
        try:
            screen = QGuiApplication.primaryScreen() if QGuiApplication.instance() is not None else None
            if screen is not None:
                return max(1.0, min(4.0, float(screen.devicePixelRatio() or 1.0)))
        except Exception:
            pass
        return 1.0

    @staticmethod
    def _mem_key(url: str, size: int, radius: int, dpr: float) -> MemKey:
        return (str(url), int(size), int(radius), round(float(dpr), 2))

    def get(
        self,
        url: str | None,
        *,
        size: int,
        radius: int = 12,
        seed: str = "",
        dpr: float | None = None,
    ) -> QPixmap:
        """Immediate QPixmap (memory hit, or placeholder while async load runs)."""
        fallback_seed = seed or str(url or "track")
        if not self._is_remote(url):
            return cover_pixmap(size, fallback_seed, radius)

        url = str(url)
        key = self._mem_key(url, size, radius, self.current_dpr(dpr))
        with self._lock:
            pix = self._mem.get(key)
            if pix is not None:
                self._mem.move_to_end(key)
                return pix
            if key in self._failed:
                return cover_pixmap(size, fallback_seed, radius)
            if key not in self._inflight:
                self._inflight.add(key)
                self._schedule(key)
        return cover_pixmap(size, fallback_seed, radius)

    def card_pixmap(self, row: dict, size: int = 148, radius: int = 12, dpr: float | None = None) -> QPixmap:
        seed = str(row.get("id") or row.get("title") or "card")
        return self.get(row.get("cover_url"), size=size, radius=radius, seed=seed, dpr=dpr)

    def track_pixmap(
        self,
        row: dict,
        size: int = TRACK_COVER_SIZE,
        radius: int = TRACK_COVER_RADIUS,
        dpr: float | None = None,
    ) -> QPixmap:
        seed = str(row.get("id") or row.get("title") or "track")
        return self.get(row.get("cover_url"), size=size, radius=radius, seed=seed, dpr=dpr)

    def disk_path(self, url: str) -> Path:
        """Stable local disk cache file for this URL."""
        return self._disk_path(str(url))

    def pixmap_from_file(
        self,
        path: Path | str | None,
        *,
        size: int,
        radius: int = 12,
        dpr: float | None = None,
    ) -> QPixmap | None:
        """Load a cached local avatar/cover file into a rounded high-DPI QPixmap."""
        if not path:
            return None
        try:
            p = Path(path)
            if not p.is_file():
                return None
            img = QImage(str(p))
            if img.isNull():
                return None
            dpr_val = self.current_dpr(dpr)
            px_size = max(1, int(round(size * dpr_val)))
            px_radius = max(0, int(round(radius * dpr_val)))
            qimg = self._rounded_image(img, px_size, px_radius)
            pix = QPixmap.fromImage(qimg)
            try:
                pix.setDevicePixelRatio(float(dpr_val))
            except Exception:
                pass
            return pix
        except Exception:
            return None

    def cached_pixmap(
        self,
        url: str | None,
        *,
        size: int,
        radius: int = 12,
        seed: str = "",
        dpr: float | None = None,
    ) -> QPixmap | None:
        """Return an already downloaded pixmap synchronously (memory or disk cache)."""
        if not self._is_remote(url):
            return None
        url = str(url)
        dpr_val = self.current_dpr(dpr)
        key = self._mem_key(url, size, radius, dpr_val)
        with self._lock:
            pix = self._mem.get(key)
            if pix is not None:
                self._mem.move_to_end(key)
                return pix
        disk = self._disk_path(url)
        if not disk.is_file():
            return None
        pix = self.pixmap_from_file(disk, size=size, radius=radius, dpr=dpr_val)
        if pix is None or pix.isNull():
            return None
        with self._lock:
            self._mem[key] = pix
            self._mem.move_to_end(key)
            while len(self._mem) > MAX_MEM_ITEMS:
                self._mem.popitem(last=False)
        return pix

    def clear_memory(self) -> None:
        with self._lock:
            self._mem.clear()
            self._failed.clear()

    def _schedule(self, key: MemKey) -> None:
        url, size, radius, dpr = key
        px_size = max(1, int(round(size * dpr)))
        px_radius = max(0, int(round(radius * dpr)))

        def work() -> QImage:
            raw_path = self._fetch_bytes_to_disk(url)
            img = QImage(str(raw_path))
            if img.isNull():
                raise ValueError("Некорректные данные обложки")
            return self._rounded_image(img, px_size, px_radius)

        def on_ok(qimg: QImage) -> None:
            with self._lock:
                self._inflight.discard(key)
                if qimg is None or qimg.isNull():
                    return
                pix = QPixmap.fromImage(qimg)
                try:
                    pix.setDevicePixelRatio(float(dpr))
                except Exception:
                    pass
                self._mem[key] = pix
                self._mem.move_to_end(key)
                while len(self._mem) > MAX_MEM_ITEMS:
                    self._mem.popitem(last=False)
            self.cover_ready.emit(url)

        def on_err(_msg: str) -> None:
            log.debug("Не удалось загрузить обложку %s", url)
            with self._lock:
                self._inflight.discard(key)
                if len(self._failed) > 2000:
                    self._failed.clear()
                self._failed.add(key)

        def on_fin() -> None:
            with self._lock:
                self._inflight.discard(key)

        run_task(self.pool, work, on_result=on_ok, on_error=on_err, on_finished=on_fin)

    def _fetch_bytes_to_disk(self, url: str) -> Path:
        path = self._disk_path(url)
        lock = self._url_lock(url)
        with lock:
            # Another worker may have downloaded this URL while we waited on the lock.
            if path.exists() and path.stat().st_size > 0:
                return path
            resp = shared_http_client().get(
                url,
                timeout=httpx_timeout(DOWNLOAD_TIMEOUT),
                headers={"User-Agent": COVER_USER_AGENT},
                follow_redirects=True,
            )
            resp.raise_for_status()
            content = resp.content
            if not content:
                raise ValueError("Пустая обложка")
            tmp = path.with_suffix(".part")
            tmp.write_bytes(content)
            os.replace(tmp, path)
            return path

    @staticmethod
    def _rounded_image(img: QImage, size: int, radius: int) -> QImage:
        size = max(1, int(size))
        scaled = img.scaled(
            size, size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = max(0, (scaled.width() - size) // 2)
        y = max(0, (scaled.height() - size) // 2)
        cropped = scaled.copy(x, y, size, size)

        out = QImage(size, size, QImage.Format.Format_ARGB32)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0.0, 0.0, float(size), float(size), float(radius), float(radius))
        p.setClipPath(path)
        p.drawImage(0, 0, cropped)
        p.end()
        return out


def httpx_timeout(seconds: float):
    """Small helper kept separate for easy patching in tests."""
    import httpx

    return httpx.Timeout(seconds)
