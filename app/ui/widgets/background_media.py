"""Background video/GIF layer and 5%-step dimming slider for the main window."""
from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QMovie, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from app.logging_setup import log_mpv_event
from app.ui.theme import PALETTE
from app.ui.ui_sliders import ExpressiveStepSlider

log = logging.getLogger(__name__)

VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov"}
GIF_SUFFIXES = {".gif"}
BACKGROUND_SUFFIXES = VIDEO_SUFFIXES | GIF_SUFFIXES


def _is_headless_platform() -> bool:
    app = QGuiApplication.instance()
    name = str(app.platformName() if app is not None else "").strip().lower()
    return name in ("offscreen", "minimal")


def snap_dimming(value: object) -> int:
    """Clamp 0..100 and round to the nearest multiple of 5."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = 55.0
    return max(0, min(100, int(round(num / 5.0)) * 5))


class DimmingSlider(ExpressiveStepSlider):
    """Horizontal 0..100 slider with strict 5% steps and Material 3 Expressive styling.

    Reuses the straight track/pill painter of ExpressiveVolumeSlider: 4px
    rounded track (5px on hover/drag), theme accent left / neutral right,
    4x16px pill handle (6x20px while dragging) and transparent 6px gaps.
    Click, drag, keyboard arrows/wheel all snap strictly to 0, 5, ..., 100.
    """

    STEP = 5

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, step=self.STEP)
        self.setObjectName("DimmingSlider")
        self.setRange(0, 100)
        self.setValue(55)

    @classmethod
    def snap(cls, value: object) -> int:
        return snap_dimming(value)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        return QSize(220, 26)


class _DimOverlay(QWidget):
    """Mouse-transparent dark veil painted above the GIF/video frame."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BackgroundDimOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # Native sibling is required for a stable translucent layer above the
        # embedded libmpv video HWND on Windows (skip headless test platform).
        if not _is_headless_platform():
            self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._percent = 55

    def set_percent(self, percent: int) -> None:
        value = snap_dimming(percent)
        if value != self._percent:
            self._percent = value
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        if self._percent <= 0 or not PALETTE.get("bg"):
            return
        painter = QPainter(self)
        color = QColor(PALETTE["bg"])
        color.setAlphaF(max(0.0, min(1.0, self._percent / 100.0)))
        painter.fillRect(self.rect(), color)
        painter.end()


class BackgroundMediaWidget(QWidget):
    """GIF (QMovie) or muted looping mpv video behind the main window content."""

    media_failed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BackgroundMedia")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoFillBackground(False)

        self._path: Path | None = None
        self._kind = ""
        self._dim_percent = 55
        self._auto_pause = True
        self._window_paused = False
        self._movie: QMovie | None = None
        self._gif_scaled: QPixmap | None = None
        self._gif_cache_key: tuple[int, int, int] | None = None
        self._mpv = None
        self._video_callback = None
        self._shutting_down = False
        self._video_queue: queue.Queue = queue.Queue()
        self._video_worker_thread: threading.Thread | None = None
        self._video_worker_lock = threading.Lock()
        self._video_meta: dict[str, str] = {"wid": "-", "vo": "-", "hwdec": "no"}

        self._video_host = QWidget(self)
        self._video_host.setObjectName("BackgroundVideoHost")
        self._video_host.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._video_host.setAutoFillBackground(True)
        if not _is_headless_platform():
            # Persistent native host HWND for embedded libmpv video: never recreated
            # on theme/layout changes, and ancestors must not be made native by Qt.
            self._video_host.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
            self._video_host.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self._video_host.hide()

        self._overlay = _DimOverlay(self)
        self._overlay.hide()

        self._file_timer = QTimer(self)
        self._file_timer.setInterval(2000)
        self._file_timer.timeout.connect(self._check_file_exists)

        # Emitted from mpv's event thread on video EOF/error: deliver on GUI thread.
        self.media_failed.connect(self._on_media_failed_internal, Qt.ConnectionType.QueuedConnection)
        self.hide()

    # -------------------------------------------------------------- state API

    @property
    def media_path(self) -> str:
        return str(self._path) if self._path is not None else ""

    @property
    def media_kind(self) -> str:
        return self._kind

    @property
    def dimming_percent(self) -> int:
        return self._dim_percent

    @property
    def auto_pause(self) -> bool:
        return self._auto_pause

    @property
    def is_window_paused(self) -> bool:
        return self._window_paused

    def has_media(self) -> bool:
        return self._path is not None and self._kind in ("gif", "video")

    def set_dimming(self, percent: int) -> None:
        value = snap_dimming(percent)
        self._dim_percent = value
        self._overlay.set_percent(value)
        self.update()

    def set_autopause(self, enabled: bool) -> None:
        self._auto_pause = bool(enabled)
        self._apply_pause_state()

    def set_window_paused(self, paused: bool) -> None:
        self._window_paused = bool(paused)
        self._apply_pause_state()

    def _should_pause(self) -> bool:
        return bool(self._auto_pause and self._window_paused)

    def _apply_pause_state(self) -> None:
        paused = self._should_pause()
        movie = self._movie
        if movie is not None:
            try:
                state = movie.state()
                if paused:
                    if state == QMovie.MovieState.Running:
                        movie.setPaused(True)
                else:
                    if state == QMovie.MovieState.Paused:
                        movie.setPaused(False)
                    elif state == QMovie.MovieState.NotRunning:
                        movie.start()
            except Exception:
                pass
        if self._mpv is not None:
            try:
                self._enqueue_video_op(
                    "pause",
                    self._video_op_set_pause,
                    self._mpv,
                    bool(paused),
                    dict(self._video_meta),
                )
            except Exception:
                log.debug("Не удалось поставить паузу фонового mpv в очередь", exc_info=True)

    # ------------------------------------------------------------- lifecycle

    def set_media(self, path: str | Path | None) -> bool:
        raw = str(path or "").strip()
        self._stop_media()
        self._path = None
        self._kind = ""
        if not raw:
            self.hide()
            return False
        p = Path(raw).expanduser()
        if not p.is_file():
            log.info("Фоновый файл не найден: %s", p.name)
            self.hide()
            return False
        suffix = p.suffix.lower()
        self._layout_children()
        try:
            if suffix in GIF_SUFFIXES:
                self._start_gif(p)
                self._kind = "gif"
            elif suffix in VIDEO_SUFFIXES:
                self._video_host.show()
                self._video_host.lower()
                self._overlay.show()
                self._overlay.raise_()
                self._start_video(p)
                self._kind = "video"
            else:
                raise ValueError("unsupported suffix")
        except Exception as e:
            log.info("Не удалось запустить фон окна: %s", type(e).__name__)
            self._stop_media()
            self._path = None
            self._kind = ""
            self.hide()
            return False
        self._path = p
        self._dim_percent = snap_dimming(self._dim_percent)
        self._overlay.set_percent(self._dim_percent)
        self.show()
        self._layout_children()
        if self._kind == "video":
            self._video_host.show()
            self._video_host.lower()
            self._overlay.show()
            self._overlay.raise_()
        else:
            self._video_host.hide()
            self._overlay.show()
            self._overlay.raise_()
        self._file_timer.start()
        self._apply_pause_state()
        self.update()
        return True

    def clear_media(self) -> None:
        self._stop_media()
        self._path = None
        self._kind = ""
        self._video_host.hide()
        self._overlay.hide()
        self.hide()
        self.update()

    def shutdown(self) -> None:
        self._shutting_down = True
        self.clear_media()

    # --------------------------------------------------------------- GIF path

    def _start_gif(self, path: Path) -> None:
        movie = QMovie(str(path))
        if not movie.isValid():
            raise RuntimeError("invalid gif")
        try:
            movie.setCacheMode(QMovie.CacheMode.CacheAll)
        except Exception:
            pass
        movie.frameChanged.connect(self._on_gif_frame)
        self._movie = movie
        self._gif_scaled = None
        self._gif_cache_key = None
        movie.start()
        if not movie.isValid():
            raise RuntimeError("invalid gif")

    def _on_gif_frame(self, _frame: int) -> None:
        self.update()

    def _scaled_gif_pixmap(self) -> QPixmap | None:
        movie = self._movie
        if movie is None or self.width() <= 0 or self.height() <= 0:
            return None
        key = (int(movie.currentFrameNumber()), self.width(), self.height())
        if key == self._gif_cache_key and self._gif_scaled is not None:
            return self._gif_scaled
        pix = movie.currentPixmap()
        if pix.isNull():
            return None
        scaled = pix.scaled(
            QSize(self.width(), self.height()),
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._gif_scaled = scaled
        self._gif_cache_key = key
        return scaled

    # ------------------------------------------------------------- video path

    @staticmethod
    def _ensure_mpv_library() -> None:
        try:
            from app.paths import find_libmpv

            dll_path = find_libmpv()
        except Exception:
            dll_path = None
        if not dll_path or not Path(dll_path).is_file():
            return
        import ctypes
        import os

        dll_dir = str(Path(dll_path).parent)
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(dll_dir)
            except OSError:
                pass
        os.environ["PATH"] = dll_dir + os.pathsep + os.environ.get("PATH", "")
        ctypes.CDLL(str(dll_path))

    # ---------------------------------------------------- background mpv queue

    def _ensure_video_worker(self) -> None:
        with self._video_worker_lock:
            t = self._video_worker_thread
            if t is not None and t.is_alive():
                return
            t = threading.Thread(
                target=self._video_command_worker,
                name="bg-mpv-command-worker",
                daemon=True,
            )
            self._video_worker_thread = t
            t.start()

    def _video_command_worker(self) -> None:
        while True:
            item = self._video_queue.get()
            try:
                if item is None:
                    return
                name, fn, args, kwargs = item
                try:
                    fn(*args, **kwargs)
                except Exception:
                    log.debug("Фоновая команда mpv не выполнена: %s", name, exc_info=True)
            finally:
                try:
                    self._video_queue.task_done()
                except Exception:
                    pass

    def _enqueue_video_op(self, name: str, fn, *args, **kwargs) -> None:
        self._ensure_video_worker()
        self._video_queue.put((name, fn, args, kwargs))

    @staticmethod
    def _meta_fields(meta: dict | None) -> dict:
        data = meta if isinstance(meta, dict) else {}
        return {
            "wid": data.get("wid", "-"),
            "vo": data.get("vo", "-"),
            "hwdec": data.get("hwdec", "no"),
        }

    def _video_op_set_pause(self, player, paused: bool, meta: dict | None = None) -> None:
        log_mpv_event(log, "pause", role="video_bg", paused=bool(paused), **self._meta_fields(meta))
        try:
            player.pause = bool(paused)
        except Exception:
            log.debug("Не удалось изменить паузу фонового mpv", exc_info=True)

    def _video_op_play(self, player, path_str: str, meta: dict | None = None) -> None:
        label = Path(path_str).name
        log_mpv_event(log, "loadfile", role="video_bg", source=label, **self._meta_fields(meta))
        try:
            player.play(path_str)
        except Exception:
            log.warning("Не удалось загрузить фоновое видео в mpv", exc_info=True)

    def _video_op_stop(self, player, meta: dict | None = None) -> None:
        log_mpv_event(log, "stop", role="video_bg", **self._meta_fields(meta))
        try:
            player.command("stop")
        except Exception:
            log.debug("Не удалось остановить фоновый mpv", exc_info=True)

    def _video_op_release(self, player, meta: dict | None = None) -> None:
        fields = self._meta_fields(meta)
        log_mpv_event(log, "quit", role="video_bg", **fields)
        try:
            player.command("quit")
        except Exception:
            pass
        log_mpv_event(log, "terminate", role="video_bg", **fields)
        try:
            player.terminate()
        except Exception:
            pass

    def _start_video(self, path: Path) -> None:
        p = Path(path) if not isinstance(path, Path) else path
        try:
            is_file = p.is_file()
        except OSError:
            is_file = False
        if not is_file or p.suffix.lower() not in VIDEO_SUFFIXES:
            # GUI/QMovie background or missing path must never initialize video mpv.
            raise ValueError("background video file expected")

        self._ensure_mpv_library()
        import mpv  # type: ignore

        headless = _is_headless_platform()
        vo = "null" if headless else "gpu"
        hwdec = "no"
        wid_str = "-"
        options: dict[str, object] = {
            "vid": "auto",
            "vo": vo,
            "hwdec": hwdec,
            "mute": True,
            "audio": "no",
            "aid": "no",
            "loop_file": "inf",
            "keep_open": "yes",
            "osc": "no",
            "osd_level": 0,
            "input_default_bindings": "no",
            "input_vo_keyboard": "no",
            "ytdl": False,
            "terminal": False,
            "force_window": "no",
            "loglevel": "error",
        }
        if not headless:
            host = self._video_host
            # The host is created once in __init__ and never recreated; re-assert
            # native flags and compute wid strictly before creating mpv/loadfile.
            host.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
            host.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
            self._layout_children()
            wid_str = str(int(host.winId()))
            options["wid"] = wid_str

        meta = {"wid": wid_str, "vo": vo, "hwdec": hwdec}
        self._video_meta = meta
        log_mpv_event(
            log, "create", role="video_bg",
            wid=wid_str, vo=vo, hwdec=hwdec,
            opts="aid=no,audio=no,mute=yes,loop-file=inf,keep-open=yes,osc=no,osd-level=0,"
                 "input-default-bindings=no,input-vo-keyboard=no",
        )
        player = mpv.MPV(**options)
        for key, value in (
            ("mute", "yes"),
            ("audio", "no"),
            ("aid", "no"),
            ("loop-file", "inf"),
            ("keep-open", "yes"),
            ("osc", "no"),
            ("osd-level", 0),
            ("input-default-bindings", "no"),
            ("input-vo-keyboard", "no"),
            ("hwdec", hwdec),
            ("vo", vo),
            ("force-window", "no"),
        ):
            try:
                player[key] = value
            except Exception:
                log.debug("Фоновый mpv option failed: %s=%s", key, value, exc_info=True)
        log_mpv_event(log, "created", role="video_bg", wid=wid_str, vo=vo, hwdec=hwdec)

        self._mpv = player

        @player.event_callback("end-file")
        def _on_end_file(event) -> None:
            # Callback runs on mpv's event thread: never call stop/quit/terminate here.
            try:
                reason = str(getattr(getattr(event, "data", None), "reason", "") or "")
            except Exception:
                reason = ""
            if "error" in reason.lower():
                try:
                    if self._mpv is player:
                        self.media_failed.emit("video_error")
                except Exception:
                    pass

        self._video_callback = _on_end_file
        # FIFO background worker: loadfile runs after wid/options were applied at creation.
        self._enqueue_video_op("play", self._video_op_play, player, str(p), dict(meta))

    # --------------------------------------------------------------- painting

    def _layout_children(self) -> None:
        rect = self.rect()
        self._video_host.setGeometry(rect)
        self._overlay.setGeometry(rect)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._layout_children()
        self._gif_cache_key = None
        if self._overlay.isVisible():
            self._overlay.raise_()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        if self._kind != "gif" or self._movie is None:
            return
        pix = self._scaled_gif_pixmap()
        if pix is None:
            return
        painter = QPainter(self)
        x = (self.width() - pix.width()) // 2
        y = (self.height() - pix.height()) // 2
        painter.drawPixmap(x, y, pix)
        painter.end()

    def refresh_theme(self) -> None:
        self._overlay.update()
        self.update()

    # --------------------------------------------------------------- cleanup

    def _check_file_exists(self) -> None:
        if self._path is None:
            return
        try:
            exists = self._path.is_file()
        except OSError:
            exists = False
        if not exists and not self._shutting_down:
            log.info("Фоновый файл удалён: %s", self._path.name)
            self.media_failed.emit("missing")

    def _on_media_failed_internal(self, _reason: str) -> None:
        self.clear_media()

    def _stop_media(self) -> None:
        self._file_timer.stop()
        movie = self._movie
        self._movie = None
        if movie is not None:
            try:
                movie.stop()
                movie.frameChanged.disconnect(self._on_gif_frame)
            except Exception:
                pass
            try:
                movie.deleteLater()
            except Exception:
                pass
        self._gif_scaled = None
        self._gif_cache_key = None

        player = self._mpv
        self._mpv = None
        self._video_callback = None
        if player is not None:
            meta = dict(self._video_meta)
            try:
                # FIFO background worker: stop playback first, only then quit/terminate.
                self._enqueue_video_op("stop", self._video_op_stop, player, meta)
                self._enqueue_video_op("release", self._video_op_release, player, meta)
            except Exception:
                log.debug("Не удалось поставить освобождение фонового mpv в очередь", exc_info=True)
