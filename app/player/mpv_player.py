from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
from collections import deque
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal

from app.equalizer import build_af_chain, normalize_bands
from app.logging_setup import log_mpv_event

log = logging.getLogger(__name__)


class MpvPlayer(QObject):
    position_ms_changed = Signal(int)
    duration_ms_changed = Signal(int)
    pause_changed = Signal(bool)
    idle_changed = Signal(bool)  # mpv "idle-active" property
    paused_for_cache_changed = Signal(bool)  # mpv "paused-for-cache" (network buffering)
    playback_restarted = Signal()  # mpv playback-restart event (buffered and running)
    stopped = Signal()  # explicit stop requested via stop()/shutdown()
    ended = Signal()
    error_occurred = Signal(str)
    volume_changed = Signal(int)
    title_changed = Signal(str)

    # Observer callbacks run on python-mpv's event thread. They only emit these
    # private signals; the queued connections below deliver them on the GUI thread.
    _obs_position = Signal(int)
    _obs_duration = Signal(int)
    _obs_pause = Signal(bool)
    _obs_idle = Signal(bool)
    _obs_paused_for_cache = Signal(bool)
    _obs_playback_restarted = Signal()
    _obs_ended = Signal()
    _obs_error = Signal(str)
    _obs_volume = Signal(int)
    _obs_title = Signal(str)
    _obs_file_loaded = Signal()

    def __init__(self, dll_path: Path | None = None, parent: QObject | None = None):
        super().__init__(parent)
        # Marker used by PlaybackService for request-generation aware calls.
        self.is_async_mpv = True
        self._manual_stop_expected = False
        self._last_pause: bool | None = None
        self._last_idle: bool | None = None
        self._last_paused_for_cache: bool | None = None
        self._last_volume = 80
        self._mpv = self._create_mpv(dll_path)
        self._eq_enabled = False
        self._eq_bands: list[int] = [0] * 10
        self._eq_applied_filters: list[str] = []
        self._last_eq_requested: tuple[bool, tuple[int, ...]] | None = None
        self._latest_af_generation = 0

        # All runtime mpv commands/property writes go through one daemon worker
        # (strict FIFO). Nothing in the GUI thread or mpv observers touches mpv.
        self._cmd_queue: queue.Queue = queue.Queue()
        self._latest_play_request_id = -1
        self._shutting_down = False
        self._worker_thread = threading.Thread(
            target=self._command_worker,
            name="mpv-command-worker",
            daemon=True,
        )
        self._worker_thread.start()

        # Observer -> public signal relays are explicitly queued to the GUI thread.
        for src, dst in (
            (self._obs_position, self.position_ms_changed),
            (self._obs_duration, self.duration_ms_changed),
            (self._obs_pause, self.pause_changed),
            (self._obs_idle, self.idle_changed),
            (self._obs_paused_for_cache, self.paused_for_cache_changed),
            (self._obs_playback_restarted, self.playback_restarted),
            (self._obs_ended, self.ended),
            (self._obs_error, self.error_occurred),
            (self._obs_volume, self.volume_changed),
            (self._obs_title, self.title_changed),
        ):
            src.connect(dst, Qt.ConnectionType.QueuedConnection)

        # file-loaded arrives on mpv's event thread; handle it on the GUI thread
        # and only enqueue an af refresh into the single mpv command worker.
        self._obs_file_loaded.connect(self._on_file_loaded_queued, Qt.ConnectionType.QueuedConnection)

        self._bind_events()

    def _on_file_loaded_queued(self) -> None:
        """Re-assert the latest equalizer chain after mpv actually loaded a file."""
        if self._shutting_down:
            return
        self._latest_af_generation += 1
        generation = self._latest_af_generation
        try:
            self._enqueue(
                "af_file_loaded",
                self._apply_equalizer_filters_if_latest,
                args=(generation, bool(self._eq_enabled), list(self._eq_bands), True),
            )
        except Exception:
            log.debug("Не удалось поставить af после file-loaded в очередь", exc_info=True)

    def _create_mpv(self, dll_path: Path | None):
        if os.name == "nt" and dll_path and dll_path.is_file():
            dll_dir = str(dll_path.parent)
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(dll_dir)
                except OSError:
                    pass
            os.environ["PATH"] = dll_dir + os.pathsep + os.environ.get("PATH", "")
            ctypes.CDLL(str(dll_path))

        import mpv  # type: ignore

        # Audio-only guard: never decode video/embedded cover art and never create
        # a video output/window (libmpv can otherwise pop a separate OS window).
        log_mpv_event(
            log, "create", role="audio", wid="-", vo="null", hwdec="no",
            opts="vid=no,audio-display=no,osc=no,osd-level=0,input-default-bindings=no,input-vo-keyboard=no,"
                 "cache=yes,demuxer-max-bytes=16MiB,demuxer-max-back-bytes=4MiB,network-timeout=8",
        )
        player = mpv.MPV(
            vo="null",
            vid="no",
            audio_display="no",
            osc="no",
            osd_level=0,
            input_default_bindings="no",
            input_vo_keyboard="no",
            force_window="no",
            hwdec="no",
            idle="yes",
            keep_open="no",
            cache="yes",
            demuxer_max_bytes="16MiB",
            demuxer_max_back_bytes="4MiB",
            network_timeout=8,
            ytdl=False,
            terminal=False,
            log_handler=self._on_mpv_log,
            loglevel="warn",
        )
        for key, value in (
            ("vid", "no"),
            ("vo", "null"),
            ("audio-display", "no"),
            ("osc", "no"),
            ("osd-level", 0),
            ("input-default-bindings", "no"),
            ("input-vo-keyboard", "no"),
            ("force-window", "no"),
            ("hwdec", "no"),
            ("idle", "yes"),
            ("keep-open", "no"),
            ("cache", "yes"),
            ("demuxer-max-bytes", "16MiB"),
            ("demuxer-max-back-bytes", "4MiB"),
            ("network-timeout", 8),
        ):
            try:
                player[key] = value
            except Exception:
                log.debug("mpv audio option failed: %s=%s", key, value, exc_info=True)
        log_mpv_event(log, "created", role="audio", wid="-", vo="null", hwdec="no")
        return player

    # ------------------------------------------------------- command worker

    def _command_worker(self) -> None:
        while True:
            item = self._cmd_queue.get()
            try:
                if item is None:
                    return
                name, fn, args, kwargs, request_id, report_error = item
                if request_id is not None and request_id != self._latest_play_request_id:
                    log.debug(
                        "mpv command skipped (stale): %s req=%s latest=%s",
                        name, request_id, self._latest_play_request_id,
                    )
                    continue
                try:
                    fn(*args, **kwargs)
                except Exception as exc:
                    if report_error:
                        log.error("mpv command failed: %s: %s", name, type(exc).__name__)
                        self._obs_error.emit(f"Ошибка воспроизведения (mpv): {exc}")
                    else:
                        log.debug("mpv command failed: %s", name, exc_info=True)
            finally:
                try:
                    self._cmd_queue.task_done()
                except Exception:
                    pass

    def _drop_pending_play_commands(self) -> int:
        """Remove queued (not yet started) loadfile/play ops before a newer switch."""
        removed = 0
        q = self._cmd_queue
        with q.mutex:
            if not q.queue:
                return 0
            kept = deque()
            for item in q.queue:
                if item is not None and len(item) >= 1 and item[0] == "play":
                    removed += 1
                else:
                    kept.append(item)
            if removed:
                q.queue.clear()
                q.queue.extend(kept)
                try:
                    q.unfinished_tasks = max(0, int(q.unfinished_tasks) - removed)
                except Exception:
                    pass
                try:
                    q.not_empty.notify_all()
                except Exception:
                    pass
        return removed

    def cancel_pending_play(self, request_id: int) -> None:
        """Monotonic switch_id entry point: cancel older pending loadfile requests."""
        try:
            req = int(request_id)
        except (TypeError, ValueError):
            return
        if req > self._latest_play_request_id:
            self._latest_play_request_id = req
        removed = self._drop_pending_play_commands()
        if removed:
            log.debug("mpv pending loadfile dropped: %s (new req=%s)", removed, req)

    def _enqueue(
        self,
        name: str,
        fn,
        *,
        args: tuple = (),
        kwargs: dict | None = None,
        request_id: int | None = None,
        report_error: bool = False,
    ) -> None:
        req: int | None = None
        if request_id is not None:
            try:
                req = int(request_id)
            except (TypeError, ValueError):
                req = None
        if req is not None and req > self._latest_play_request_id:
            self._latest_play_request_id = req
        if name == "play":
            removed = self._drop_pending_play_commands()
            if removed:
                log.debug("mpv pending loadfile coalesced before new play: %s", removed)
        self._cmd_queue.put((name, fn, args, kwargs or {}, req, bool(report_error)))

    def _command_worker_depth(self) -> int:
        try:
            return int(self._cmd_queue.qsize())
        except Exception:
            return 0

    @staticmethod
    def _safe_source_label(source: str) -> str:
        """Never log tokens/URLs (only a local file name or a placeholder)."""
        raw = str(source or "")
        if "://" in raw:
            return "<url>"
        try:
            return Path(raw).name
        except Exception:
            return "<source>"

    def _on_mpv_log(self, level: str, prefix: str, text: str) -> None:
        # Runs on python-mpv's event thread: logging only, no mpv/Qt calls.
        msg = f"[mpv/{prefix}] {text}".strip()
        if level in ("error", "fatal"):
            log.error(msg)
        else:
            log.debug(msg)

    # ---------------------------------------------------------- mpv observers

    def _bind_events(self) -> None:
        mpv = self._mpv

        @mpv.property_observer("time-pos")
        def _on_time(_name, value):
            # Observer thread: only emit a queued Qt signal.
            if value is not None:
                try:
                    self._obs_position.emit(int(float(value) * 1000))
                except Exception:
                    pass

        @mpv.property_observer("duration")
        def _on_duration(_name, value):
            try:
                self._obs_duration.emit(int(float(value) * 1000) if value is not None else 0)
            except Exception:
                pass

        @mpv.property_observer("pause")
        def _on_pause(_name, value):
            if value is not None:
                paused = bool(value)
                if paused != self._last_pause:
                    self._last_pause = paused
                    self._obs_pause.emit(paused)

        @mpv.property_observer("idle-active")
        def _on_idle_active(_name, value):
            if value is not None:
                idle = bool(value)
                if idle != self._last_idle:
                    self._last_idle = idle
                    self._obs_idle.emit(idle)

        @mpv.property_observer("paused-for-cache")
        def _on_paused_for_cache(_name, value):
            buffering = bool(value) if value is not None else False
            if buffering != self._last_paused_for_cache:
                self._last_paused_for_cache = buffering
                self._obs_paused_for_cache.emit(buffering)

        @mpv.event_callback("playback-restart")
        def _on_playback_restart(_event):
            self._obs_playback_restarted.emit()

        @mpv.event_callback("file-loaded")
        def _on_file_loaded(_event):
            # Event thread callback: only emit a queued signal, never touch mpv/Qt here.
            self._obs_file_loaded.emit()

        @mpv.property_observer("volume")
        def _on_volume(_name, value):
            if value is not None:
                try:
                    volume = int(float(value))
                except Exception:
                    return
                self._last_volume = volume
                self._obs_volume.emit(volume)

        @mpv.property_observer("media-title")
        def _on_title(_name, value):
            if value:
                self._obs_title.emit(str(value))

        @mpv.event_callback("end-file")
        def _on_end_file(event):
            reason_raw = ""
            reason_name = ""
            reason_num = None
            try:
                data = getattr(event, "data", None)
                if data is not None:
                    r = getattr(data, "reason", None)
                    reason_raw = repr(r)
                    if r is None:
                        reason_name = ""
                    elif hasattr(r, "name"):
                        reason_name = str(r.name)
                    else:
                        reason_name = str(r)
                    try:
                        if hasattr(r, "value"):
                            reason_num = int(r.value)
                        elif str(r).strip().lstrip("-").isdigit():
                            reason_num = int(str(r).strip())
                    except Exception:
                        reason_num = None
            except Exception:
                log.exception("Failed to parse mpv end-file reason")

            manual_stop = self._manual_stop_expected
            self._manual_stop_expected = False

            reason_norm = (reason_name or "").strip().lower()
            log.info("mpv end-file reason=%s num=%s raw=%s manual_stop=%s", reason_norm, reason_num, reason_raw, manual_stop)

            is_error = ("error" in reason_norm) or reason_norm.endswith(".error") or reason_num == 4
            is_eof = ("eof" in reason_norm) or reason_norm.endswith(".eof") or reason_norm == "eof" or reason_num == 0
            is_stop_like = (
                any(x in reason_norm for x in ("stop", "quit", "redirect", "abort", "restart"))
                or reason_num in (2, 3, 5)
            )

            if is_error:
                msg = "Ошибка воспроизведения (mpv)."
                try:
                    data = getattr(event, "data", None)
                    err = getattr(data, "error", None) or getattr(data, "file_error", None)
                    if err:
                        msg = f"Ошибка воспроизведения (mpv): {err}"
                except Exception:
                    pass
                self._obs_error.emit(msg)
                return

            if manual_stop or is_stop_like:
                return

            # EOF or unknown reason: advance to next track via queued signal.
            self._obs_ended.emit()

    # ----------------------------------------------------------- worker ops

    def _op_play(self, source: str, start_ms: int, title: str | None, eq_state: tuple[bool, list[int]]) -> None:
        safe_source = self._safe_source_label(source)
        log_mpv_event(log, "loadfile", role="audio", wid="-", vo="null", hwdec="no", source=safe_source)
        log.info("mpv loadfile: %s", safe_source)
        if title:
            self._mpv["force-media-title"] = title
        try:
            self._mpv.command("loadfile", source, "replace")
        except Exception:
            # Fallback for some python-mpv builds
            log_mpv_event(log, "loadfile_fallback", role="audio", wid="-", vo="null", hwdec="no", source=safe_source)
            self._mpv.play(source)
        self._mpv.pause = False
        if start_ms > 0:
            try:
                self._mpv.command("seek", max(0, int(start_ms)) / 1000.0, "absolute")
            except Exception:
                log.debug("Не удалось выполнить стартовый seek", exc_info=True)
        # Re-assert the equalizer chain on every new track (inside worker thread).
        self._apply_equalizer_filters(eq_state[0], eq_state[1])

    def _op_set_property(self, name: str, value) -> None:
        if name == "loop-file":
            self._mpv["loop-file"] = value
        else:
            self._mpv[name] = value

    def _op_command(self, *command) -> None:
        self._mpv.command(*command)

    def _op_stop(self) -> None:
        log_mpv_event(log, "stop", role="audio", wid="-", vo="null", hwdec="no")
        self._mpv.command("stop")

    def _op_shutdown(self) -> None:
        log_mpv_event(log, "quit", role="audio", wid="-", vo="null", hwdec="no")
        try:
            self._mpv.command("quit")
        except Exception:
            pass
        log_mpv_event(log, "terminate", role="audio", wid="-", vo="null", hwdec="no")
        try:
            self._mpv.terminate()
        except Exception:
            pass

    # -------------------------------------------------------------- transport

    def play(self, source: str, *, start_ms: int = 0, title: str | None = None, request_id: int | None = None) -> None:
        log.info(
            "Play queued: req=%s title=%s source=%s",
            request_id, (title or "")[:80], self._safe_source_label(source),
        )
        self._manual_stop_expected = False
        eq_snapshot = (bool(self._eq_enabled), list(self._eq_bands))
        # Announce unpaused intent explicitly on every play(); the GUI stays immediate.
        self._last_pause = False
        self.pause_changed.emit(False)
        self._enqueue(
            "play",
            self._op_play,
            args=(source, int(start_ms or 0), title, eq_snapshot),
            request_id=request_id,
            report_error=True,
        )

    def set_loop_file(self, mode: str, *, request_id: int | None = None) -> None:
        value = "inf" if str(mode or "").strip().lower() in ("inf", "one", "1", "true", "yes") else "no"
        self._enqueue(
            "loop-file",
            self._op_set_property,
            args=("loop-file", value),
            request_id=request_id,
        )

    # ------------------------------------------------------------- equalizer

    @staticmethod
    def _af_entry_to_spec(entry) -> str:
        if isinstance(entry, str):
            return entry
        if isinstance(entry, dict):
            name = str(entry.get("name") or "")
            if not name:
                return ""
            params = entry.get("params") or {}
            if not isinstance(params, dict) or not params:
                return name
            return name + "=" + ":".join(f"{k}={v}" for k, v in params.items())
        return ""

    def _current_af_specs(self) -> list[str]:
        # Only called from the mpv command worker (or diagnostic scripts).
        try:
            raw = self._mpv.af
        except Exception:
            return []
        if isinstance(raw, str):
            return [part.strip() for part in raw.split(",") if part.strip()]
        if isinstance(raw, (list, tuple)):
            specs = [self._af_entry_to_spec(item) for item in raw]
            return [spec for spec in specs if spec]
        return []

    def _apply_equalizer_filters(
        self,
        enabled: bool | None = None,
        bands: list[int] | None = None,
        *,
        check_current: bool = False,
    ) -> None:
        if enabled is None:
            enabled = bool(self._eq_enabled)
        if bands is None:
            bands = list(self._eq_bands)
        new_filters = build_af_chain(bool(enabled), list(bands))
        if not check_current and new_filters == self._eq_applied_filters:
            # Same EQ chain as the previous track: do not touch/read mpv af.
            return
        applied = list(self._eq_applied_filters)
        current = self._current_af_specs()
        applied_set = set(applied)
        base = [spec for spec in current if spec not in applied_set]
        combined = base + new_filters
        chain = ",".join(combined)
        if chain == ",".join(current):
            self._eq_applied_filters = new_filters
            return
        try:
            self._mpv.af = chain
            self._eq_applied_filters = new_filters
        except Exception:
            log.debug("Не удалось применить эквалайзер к mpv", exc_info=True)

    def _apply_equalizer_filters_if_latest(
        self,
        generation: int,
        enabled: bool,
        bands: list[int],
        check_current: bool = False,
    ) -> None:
        # Coalesce rapid af updates: only the newest queued state touches mpv.
        if generation != self._latest_af_generation:
            log.debug("Skip stale equalizer update: gen=%s latest=%s", generation, self._latest_af_generation)
            return
        self._apply_equalizer_filters(enabled, bands, check_current=check_current)

    def set_equalizer(self, enabled: bool, bands: list[int] | tuple[int, ...]) -> None:
        self._eq_enabled = bool(enabled)
        self._eq_bands = normalize_bands(list(bands or []))
        requested = (bool(self._eq_enabled), tuple(self._eq_bands))
        if requested == self._last_eq_requested:
            # Avoid re-queuing an identical af chain on every track change.
            return
        self._last_eq_requested = requested
        self._latest_af_generation += 1
        generation = self._latest_af_generation
        self._enqueue(
            "af",
            self._apply_equalizer_filters_if_latest,
            args=(generation, bool(enabled), list(self._eq_bands)),
        )

    def equalizer_state(self) -> tuple[bool, list[int]]:
        return bool(self._eq_enabled), list(self._eq_bands)

    def pause(self) -> None:
        if self._last_pause is not True:
            self._last_pause = True
            self.pause_changed.emit(True)
        self._enqueue("pause", self._op_set_property, args=("pause", True))

    def resume(self) -> None:
        if self._last_pause is not False:
            self._last_pause = False
            self.pause_changed.emit(False)
        self._enqueue("pause", self._op_set_property, args=("pause", False))

    def toggle_pause(self) -> None:
        target = (not self._last_pause) if self._last_pause is not None else True
        if self._last_pause == target:
            # State already matches; still ensure mpv converges.
            self._enqueue("pause", self._op_set_property, args=("pause", bool(target)))
            return
        if target:
            self.pause()
        else:
            self.resume()

    def stop(self) -> None:
        self._manual_stop_expected = True
        self._enqueue("stop", self._op_stop)
        self.stopped.emit()

    def seek_ms(self, position_ms: int) -> None:
        self._enqueue(
            "seek",
            self._op_command,
            args=("seek", max(0, int(position_ms)) / 1000.0, "absolute+exact"),
        )

    def set_volume(self, volume: int) -> None:
        self._last_volume = max(0, min(100, int(volume)))
        self._enqueue("volume", self._op_set_property, args=("volume", self._last_volume))

    def volume(self) -> int:
        # Non-blocking cached value; set_volume/observer keep it up to date.
        return int(self._last_volume)

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._manual_stop_expected = True
        self.stopped.emit()
        try:
            self._enqueue("shutdown", self._op_shutdown, report_error=False)
            self._cmd_queue.put(None)
        except Exception:
            pass
        try:
            self._worker_thread.join(timeout=0.4)
        except Exception:
            pass
