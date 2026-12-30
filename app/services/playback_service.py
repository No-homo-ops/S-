from __future__ import annotations

import inspect
import logging
import time
from pathlib import Path

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal

from app.player.mpv_player import MpvPlayer
from app.player.queue import PlayQueue, QueueItem
from app.services.cache_service import CacheService
from app.storage.repositories.state_repo import PlaybackState, StateRepository
from app.storage.repositories.tracks_repo import TracksRepository
from app.workers.tasks import run_task

log = logging.getLogger(__name__)

# Cached VK stream URLs expire quickly; re-request via audio.getById when older than this.
_URL_TTL_SEC = 120
# Ignore stale mpv observer echoes for this long after a requested volume change.
_VOLUME_ECHO_HOLD_SEC = 0.25


class PlaybackService(QObject):
    queue_changed = Signal()
    track_changed = Signal(object)  # QueueItem | None
    status_changed = Signal(str)
    cache_status_changed = Signal(str, bool)
    playing_changed = Signal(bool)  # authoritative playback state for UI
    playlist_context_changed = Signal()  # active playlist context changed (or cleared)

    def __init__(
        self,
        *,
        player: MpvPlayer,
        tracks_repo: TracksRepository,
        state_repo: StateRepository,
        thread_pool: QThreadPool,
        cache_service: CacheService | None = None,
        vk_client=None,
        auto_cache: bool = True,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.player = player
        self._player_play_accepts_request_id = self._callable_accepts_kwarg(
            getattr(player, "play", None), "request_id"
        )
        loop_setter = getattr(player, "set_loop_file", None)
        self._player_loop_setter = loop_setter if callable(loop_setter) else None
        self._player_loop_accepts_request_id = self._callable_accepts_kwarg(
            self._player_loop_setter, "request_id"
        )
        self.tracks_repo = tracks_repo
        self.state_repo = state_repo
        self.pool = thread_pool
        self.cache_service = cache_service
        self.vk_client = vk_client
        self.auto_cache = auto_cache
        self.queue = PlayQueue()
        # Playlist that the current queue was started from: (owner_id, playlist_id).
        self._playlist_context: tuple[int, int] | None = None
        # Serialized context id: new format "playlist:<owner>:<pid>" when supplied,
        # legacy "<owner>_<pid>" for direct tuple/old callers.
        self._playlist_context_id: str | None = None

        self._last_position_ms = 0
        self._last_volume = 80
        self._last_volume_set_at = 0.0
        self._pending_seek_ms: int | None = None
        self._consecutive_errors = 0
        self._has_active_source = False
        self._play_request_id = 0
        self._switch_id = 0
        self._retried_error_request_id = -1
        self._url_cache: dict[str, tuple[float, str]] = {}

        # Authoritative playback state machine (all mutated on GUI thread via Qt signals).
        self._playing = False
        self._mpv_paused = True
        self._mpv_idle = True
        self._paused_for_cache = False
        self._loading_track = False
        self._resolving_url = False
        self._user_paused = False
        self._internal_stop = False
        # Per-request timing (no URLs/tokens in timing logs).
        self._switch_timings: dict[int, dict] = {}
        self._pending_nav_timing: tuple[str, float, float] | None = None
        self._slow_step_ms = 50.0

        self.player.position_ms_changed.connect(self._on_position)
        self.player.ended.connect(self.next)
        self.player.error_occurred.connect(self._on_player_error)
        self.player.volume_changed.connect(self._on_volume)
        self._connect_player_signal("pause_changed", self._on_player_pause_changed)
        self._connect_player_signal("idle_changed", self._on_player_idle_changed)
        self._connect_player_signal("paused_for_cache_changed", self._on_player_paused_for_cache)
        self._connect_player_signal("playback_restarted", self._on_playback_restarted)
        self._connect_player_signal("stopped", self._on_player_stopped)

        self._save_timer = QTimer(self)
        self._save_timer.setInterval(5000)
        self._save_timer.timeout.connect(self.save_state_async)
        self._save_timer.start()

    @staticmethod
    def _callable_accepts_kwarg(fn, name: str) -> bool:
        if fn is None:
            return False
        try:
            params = inspect.signature(fn).parameters
        except Exception:
            return False
        if name in params:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def _set_player_loop_file(self, mode: str, *, request_id: int | None = None) -> bool:
        """Queue mpv loop-file=inf/no asynchronously; never blocks GUI."""
        setter = getattr(self, "_player_loop_setter", None)
        if setter is None:
            setter = getattr(self.player, "set_loop_file", None)
        if not callable(setter):
            # Fallback for lightweight fake players exposing only a loop_file attribute.
            try:
                if hasattr(self.player, "loop_file"):
                    setattr(self.player, "loop_file", "inf" if str(mode or "").strip().lower() in ("inf", "one") else "no")
                    return True
            except Exception:
                pass
            return False
        value = "inf" if str(mode or "").strip().lower() in ("inf", "one") else "no"
        try:
            if request_id is not None and getattr(self, "_player_loop_accepts_request_id", False):
                setter(value, request_id=request_id)
            else:
                setter(value)
            return True
        except Exception:
            log.debug("Не удалось поставить команду loop-file в очередь", exc_info=True)
            return False

    def _dispatch_player_play(
        self,
        source: str,
        *,
        start_ms: int,
        title: str,
        request_id: int,
    ) -> None:
        fn = self.player.play
        if getattr(self, "_player_play_accepts_request_id", False):
            fn(source, start_ms=start_ms, title=title, request_id=request_id)
        else:
            fn(source, start_ms=start_ms, title=title)

    @staticmethod
    def _safe_source_label(source: str, source_is_url: bool) -> str:
        if source_is_url:
            return "<url>"
        try:
            return Path(str(source)).name
        except Exception:
            return "<source>"

    @staticmethod
    def _slow_stage_names(**steps: float) -> str:
        slow = [f"{name}>{50}ms" for name, value in steps.items() if float(value) > 50.0]
        return ",".join(slow) if slow else "none"

    def _finish_switch_timing(
        self,
        request_id: int | None,
        item: QueueItem | None,
        loadfile_ms: float = 0.0,
        *,
        error: str = "",
    ) -> None:
        if request_id is None:
            return
        timing = self._switch_timings.pop(int(request_id), None)
        if timing is None:
            return
        now = time.perf_counter()
        resolve_ms = timing.get("resolve_ms")
        if resolve_ms is None:
            resolve_ms = max(0.0, (now - float(timing.get("resolve_start", now))) * 1000.0)
        queue_ms = float(timing.get("queue_ms", 0.0))
        total_ms = max(0.0, (now - float(timing.get("t0", now))) * 1000.0)
        label = str(timing.get("label") or "Play")
        track_id = getattr(item, "track_id", None) or "?"
        ui_ms = float(timing.get("ui_update_ms", 0.0))
        cover_ms = float(timing.get("cover_load_ms", 0.0))
        resolve_url_ms = float(timing.get("resolve_url_ms", 0.0))
        sqlite_ms = float(timing.get("sqlite_write_ms", 0.0))
        mpv_loadfile_ms = float(timing.get("mpv_loadfile_ms", loadfile_ms))
        slow = self._slow_stage_names(
            queue=queue_ms,
            ui_update=ui_ms,
            resolve=resolve_ms,
            resolve_url=resolve_url_ms,
            cover_load=cover_ms,
            sqlite_write=sqlite_ms,
            loadfile=loadfile_ms,
        )
        suffix = f" error={error}" if error else ""
        log.info(
            "%s timing: track=%s switch_id=%s queue_ms=%.1f ui_update_ms=%.1f "
            "resolve_ms=%.1f resolve_url_ms=%.1f cover_load_ms=%.1f sqlite_write_ms=%.1f "
            "loadfile_ms=%.1f mpv_loadfile_ms=%.1f total_ms=%.1f slow=%s%s",
            label, track_id, int(timing.get("switch_id", request_id)), queue_ms, ui_ms,
            resolve_ms, resolve_url_ms, cover_ms, sqlite_ms,
            loadfile_ms, mpv_loadfile_ms, total_ms, slow, suffix,
        )

    def note_ui_timing(self, *, ui_update_ms: float | None = None, cover_load_ms: float | None = None) -> None:
        """Record GUI-side timing for the active track switch (must stay <20ms)."""
        timing = self._switch_timings.get(self._play_request_id)
        if timing is None:
            return
        if ui_update_ms is not None:
            timing["ui_update_ms"] = max(float(timing.get("ui_update_ms", 0.0)), float(ui_update_ms))
        if cover_load_ms is not None:
            timing["cover_load_ms"] = max(float(timing.get("cover_load_ms", 0.0)), float(cover_load_ms))

    def _connect_player_signal(self, name: str, slot) -> None:
        sig = getattr(self.player, name, None)
        if sig is not None and hasattr(sig, "connect"):
            sig.connect(slot)

    def _stop_player_internal(self) -> None:
        """Stop mpv during track switch without reporting a user stop/pause to UI."""
        self._internal_stop = True
        try:
            self.player.stop()
        except Exception:
            pass
        finally:
            self._internal_stop = False

    # ------------------------------------------------------- playback state

    @staticmethod
    def _parse_playlist_context(value) -> tuple[int, int] | None:
        if value is None:
            return None
        if isinstance(value, (tuple, list)) and len(value) == 2:
            try:
                return int(value[0]), int(value[1])
            except (TypeError, ValueError):
                return None
        text = str(value).strip()
        if not text:
            return None
        if text.startswith("playlist:"):
            parts = text.split(":")
            if len(parts) >= 3:
                try:
                    return int(parts[1]), int(parts[2])
                except (TypeError, ValueError):
                    return None
        if "_" in text:
            owner_s, playlist_s = text.split("_", 1)
            try:
                return int(owner_s), int(playlist_s)
            except (TypeError, ValueError):
                return None
        return None

    @property
    def playing_playlist(self) -> tuple[int, int] | None:
        """(owner_id, playlist_id) of the playlist context the queue belongs to."""
        return self._playlist_context

    @property
    def current_context_playlist_key(self) -> str | None:
        """Canonical '<owner_id>_<playlist_id>' key for the active playlist context."""
        ctx = self._playlist_context
        return f"{ctx[0]}_{ctx[1]}" if ctx else None

    @property
    def current_context_id(self) -> str | None:
        """Serialized playlist context id (playlist:owner:playlist_id or legacy)."""
        ctx = self._playlist_context
        if not ctx:
            return None
        return self._playlist_context_id or f"{ctx[0]}_{ctx[1]}"

    def set_playlist_context(self, value) -> None:
        ctx = self._parse_playlist_context(value)
        new_id: str | None = None
        if ctx is not None:
            raw = str(value).strip() if isinstance(value, str) else ""
            if raw.startswith("playlist:"):
                new_id = f"playlist:{ctx[0]}:{ctx[1]}"
            else:
                new_id = f"{ctx[0]}_{ctx[1]}"
        if ctx == self._playlist_context and new_id == self._playlist_context_id:
            return
        self._playlist_context = ctx
        self._playlist_context_id = new_id
        self.playlist_context_changed.emit()

    def is_playing(self) -> bool:
        return bool(self._playing)

    def _set_playing(self, playing: bool) -> None:
        playing = bool(playing)
        if self._playing == playing:
            return
        self._playing = playing
        self.playing_changed.emit(playing)

    def _on_player_pause_changed(self, paused: bool) -> None:
        # Delivered on GUI thread via queued Qt Signal from mpv observer thread.
        self._mpv_paused = bool(paused)
        if self._internal_stop:
            return
        if paused:
            # Genuine mpv pause (`pause` is never used by mpv for cache buffering).
            self._user_paused = True
            self._loading_track = False
            if self._resolving_url or self._has_active_source or self._playing:
                self._resolving_url = False
                self._play_request_id += 1  # cancel any in-flight URL resolve
                self._set_playing(False)
        else:
            # Engine explicitly unpaused -> playback is running/starting.
            self._user_paused = False
            if self._has_active_source and not self._resolving_url:
                self._loading_track = False
                self._set_playing(True)

    def _on_player_idle_changed(self, idle: bool) -> None:
        self._mpv_idle = bool(idle)
        # On natural EOF mpv emits idle-active=True slightly before end-file; do not
        # flip `playing` to False here to avoid a Play->Pause flicker on auto-advance.
        # `ended`, `stopped` and `error_occurred` handle that transition immediately.
        if not idle and self._has_active_source and not self._user_paused and not self._mpv_paused:
            self._set_playing(True)

    def _on_player_paused_for_cache(self, buffering: bool) -> None:
        self._paused_for_cache = bool(buffering)
        # Mid-stream network buffering keeps `playing=True` (Pause icon stays active).

    def _on_playback_restarted(self) -> None:
        if self._user_paused or self.queue.current is None:
            return
        if self._resolving_url and not self._has_active_source:
            return
        self._loading_track = False
        self._mpv_paused = False
        self._set_playing(True)

    def _on_player_stopped(self) -> None:
        if self._internal_stop or (self._resolving_url and not self._user_paused):
            return
        self._loading_track = False
        self._has_active_source = False
        self._set_playing(False)

    def set_vk_client(self, client) -> None:
        self.vk_client = client
        self._url_cache.clear()

    def _on_position(self, ms: int) -> None:
        self._last_position_ms = ms
        if self._pending_seek_ms is not None and ms > 0 and abs(ms - self._pending_seek_ms) > 1500:
            seek = self._pending_seek_ms
            self._pending_seek_ms = None
            try:
                self.player.seek_ms(seek)
            except Exception:
                pass
        elif self._pending_seek_ms is not None and ms >= 0:
            if ms >= max(0, self._pending_seek_ms - 1500):
                self._pending_seek_ms = None

    def _on_volume(self, volume: int) -> None:
        try:
            v = max(0, min(100, int(volume)))
        except (TypeError, ValueError):
            return
        # A late observer echo from an older queued mpv command must not roll
        # back the freshly requested target while the user is adjusting volume.
        if v != self._last_volume:
            age = time.monotonic() - float(getattr(self, "_last_volume_set_at", 0.0))
            if 0.0 <= age < _VOLUME_ECHO_HOLD_SEC:
                return
        self._last_volume = v

    @staticmethod
    def _is_vk_track(item: QueueItem) -> bool:
        if item.track_id.startswith("local:"):
            return False
        parts = item.track_id.split("_")
        if len(parts) != 2:
            return False
        try:
            int(parts[0])
            int(parts[1])
        except ValueError:
            return False
        return True

    def _on_player_error(self, message: str) -> None:
        log.error("Player error: %s", message)
        self.status_changed.emit(message)
        self._has_active_source = False
        self._loading_track = False
        self._resolving_url = False
        # Stream failed to load/play -> immediately return UI to Play state.
        self._set_playing(False)

        # mpv reports URL failures asynchronously (end-file reason=error), so a
        # synchronous try/except around play() cannot catch expired VK URLs.
        # Refresh the URL via audio.getById once and retry the current track.
        item = self.queue.current
        request_id = self._play_request_id
        if (
            item is not None
            and self.vk_client is not None
            and self._is_vk_track(item)
            and self._retried_error_request_id != request_id
            and not self._is_cached(item)
        ):
            self._retried_error_request_id = request_id
            log.info("Refreshing VK URL after playback error: %s", item.track_id)
            self._resolve_and_play(item, start_ms=0, request_id=request_id, force_refresh=True)
            return

        self._consecutive_errors += 1
        if self._consecutive_errors >= 3:
            self.status_changed.emit("Слишком много ошибок воспроизведения подряд. Воспроизведение остановлено.")
            try:
                self.player.stop()
            except Exception:
                pass

    def play_files(self, paths: list[Path]) -> None:
        items = [self._item_from_local_file(p) for p in paths if p.is_file()]
        if not items:
            return
        for item in items:
            run_task(
                self.pool,
                self.tracks_repo.upsert_local_track,
                track_id=item.track_id,
                title=item.title,
                artist=item.artist,
                duration_sec=item.duration_sec,
                local_audio_path=item.local_audio_path or "",
            )
        self.queue.set_items(items, start_track_id=items[0].track_id)
        self.set_playlist_context(None)
        self.queue_changed.emit()
        self.play_current()

    def play_track_ids(self, track_ids: list[str], start_track_id: str | None = None) -> None:
        rows = self.tracks_repo.get_by_ids(track_ids)
        items = [self._item_from_row(r) for r in rows]
        if not items:
            return
        self.queue.set_items(items, start_track_id=start_track_id)
        self.set_playlist_context(None)
        self.queue_changed.emit()
        self.play_current(start_ms=0)

    def play_rows(
        self,
        rows: list[dict],
        start_track_id: str | None = None,
        *,
        playlist_context=None,
    ) -> None:
        """Replace the queue and start playback.

        playlist_context=(owner_id, playlist_id) or 'owner_playlist' marks the
        queue as belonging to a playlist/album so the preview card can toggle
        Play/Pause and highlight the current track. Omit/None for other lists.
        """
        items = [self._item_from_row(r) for r in rows]
        if not items:
            return
        self.set_playlist_context(playlist_context)
        ctx_id = self.current_context_id
        for item in items:
            item.context_id = ctx_id
        self.queue.set_items(items, start_track_id=start_track_id or items[0].track_id)
        self.queue_changed.emit()
        self.play_current(start_ms=0)

    def _is_cached(self, item: QueueItem) -> bool:
        return bool(item.local_audio_path and Path(item.local_audio_path).is_file())

    def play_current(self, *, start_ms: int = 0) -> None:
        item = self.queue.current
        now0 = time.perf_counter()
        pending = self._pending_nav_timing
        self._pending_nav_timing = None
        if isinstance(pending, tuple) and len(pending) >= 3:
            timing_label, timing_t0, timing_queue_ms = str(pending[0]), float(pending[1]), float(pending[2])
        else:
            timing_label, timing_t0, timing_queue_ms = "Play", now0, 0.0
        self._play_request_id += 1
        request_id = self._play_request_id
        self._switch_id = request_id
        self._switch_timings[request_id] = {
            "label": timing_label,
            "t0": timing_t0,
            "queue_ms": timing_queue_ms,
            "play_start": now0,
            "resolve_start": now0,
            "resolve_ms": None,
            "switch_id": request_id,
            "ui_update_ms": 0.0,
            "cover_load_ms": 0.0,
            "resolve_url_ms": 0.0,
            "sqlite_write_ms": 0.0,
        }
        if len(self._switch_timings) > 16:
            for old_id in sorted(self._switch_timings.keys())[:-8]:
                if old_id != request_id:
                    self._switch_timings.pop(old_id, None)
        # Reset position for the new track so Prev doesn't treat stale position
        # from the previous track as "restart current".
        self._last_position_ms = max(0, int(start_ms))
        self._pending_seek_ms = None
        log.info(
            "play_current: req=%s label=%s item=%s start_ms=%s has_source=%s",
            request_id,
            timing_label,
            (item.track_id if item else None),
            start_ms,
            self._has_active_source,
        )
        if not item:
            self._abort_play_start("Очередь пуста", request_id=request_id, item=None)
            return

        # Optimistic immediate state: button switches to Pause and wave starts right
        # away, before cache check / URL resolve / HLS buffering completes in mpv.
        self._user_paused = False
        self._resolving_url = False
        self._loading_track = True
        t_ui = time.perf_counter()
        self.track_changed.emit(item)
        self.note_ui_timing(ui_update_ms=(time.perf_counter() - t_ui) * 1000.0)
        self._set_playing(True)

        # Monotonic switch_id cancels queued stale loadfile ops immediately.
        cancel_pending = getattr(self.player, "cancel_pending_play", None)
        if callable(cancel_pending):
            try:
                cancel_pending(request_id)
            except Exception:
                log.debug("Не удалось отменить устаревшие loadfile", exc_info=True)

        # repeat_one on a manual Next/Prev (or any new load): release the old
        # looped stream before the new loadfile, then re-arm it after queueing.
        if self.queue.repeat_mode == "one":
            self._set_player_loop_file("no", request_id=request_id)

        # All cache/disk checks, VK URL resolution and SQLite history writes run in
        # a background task tied to request_id/switch_id.
        self._prepare_and_play_async(item, start_ms=start_ms, request_id=request_id)

    def _abort_play_start(
        self,
        message: str,
        *,
        request_id: int | None = None,
        item: QueueItem | None = None,
    ) -> None:
        self._has_active_source = False
        self._loading_track = False
        self._resolving_url = False
        self._set_playing(False)
        self.status_changed.emit(message)
        self._finish_switch_timing(request_id, item or self.queue.current, 0.0, error=message)

    def _resolve_and_play(
        self,
        item: QueueItem,
        *,
        start_ms: int,
        request_id: int,
        force_refresh: bool = False,
    ) -> None:
        self._prepare_and_play_async(
            item,
            start_ms=start_ms,
            request_id=request_id,
            force_refresh=force_refresh,
            stop_old=True,
        )

    def _prepare_and_play_async(
        self,
        item: QueueItem,
        *,
        start_ms: int,
        request_id: int,
        force_refresh: bool = False,
        stop_old: bool | None = None,
    ) -> None:
        """Background source preparation: cache check, VK URL, SQLite history, cover-safe."""
        timing = self._switch_timings.get(request_id)
        if timing is not None:
            timing["resolve_start"] = time.perf_counter()
        client = self.vk_client
        is_vk = bool(client is not None and self._is_vk_track(item))
        cached_url: str | None = None
        if is_vk and not force_refresh:
            cached = self._url_cache.get(item.track_id)
            if cached and (time.monotonic() - cached[0]) < _URL_TTL_SEC:
                cached_url = cached[1]
        if stop_old is None:
            stop_old = bool(is_vk and not cached_url and not item.local_audio_path)
        if stop_old and is_vk:
            self._resolving_url = True
            self._stop_player_internal()
            self._has_active_source = False
            self.status_changed.emit(f"Загрузка: {item.artist} - {item.title}")

        def is_current() -> bool:
            return request_id == self._play_request_id

        def work():
            t_resolve0 = time.perf_counter()
            resolve_url_ms = 0.0
            sqlite_ms = 0.0
            # 1) Cache/file existence check strictly in the worker thread.
            local_path = item.local_audio_path or ""
            local_ok = False
            if local_path:
                try:
                    local_ok = Path(local_path).is_file()
                except OSError:
                    local_ok = False
            if local_ok:
                if not is_current():
                    return {"kind": "stale"}
                t_db = time.perf_counter()
                try:
                    self.tracks_repo.mark_played(item.track_id)
                except Exception:
                    log.debug("mark_played failed", exc_info=True)
                sqlite_ms = (time.perf_counter() - t_db) * 1000.0
                return {
                    "kind": "local",
                    "source": local_path,
                    "resolve_url_ms": 0.0,
                    "sqlite_write_ms": sqlite_ms,
                }
            if item.source == "local" and local_path:
                return {
                    "kind": "error",
                    "message": "Локальный файл не найден",
                    "resolve_url_ms": 0.0,
                    "sqlite_write_ms": 0.0,
                }
            # 2) VK stream URL: network call strictly in worker, stale jobs discarded.
            if is_vk:
                url = cached_url if (cached_url and not force_refresh) else None
                refreshed = False
                error_text = ""
                if not url:
                    try:
                        from app.vk_client.models import Track

                        owner_s, audio_s = item.track_id.split("_", 1)
                        track = Track(
                            owner_id=int(owner_s),
                            audio_id=int(audio_s),
                            title=item.title,
                            artist=item.artist,
                            duration_sec=item.duration_sec,
                            url=None if force_refresh else item.url,
                            access_key=getattr(item, "access_key", None),
                        )
                        url = client.resolve_stream_url(track)
                        refreshed = True
                    except Exception as e:
                        error_text = str(e)
                    resolve_url_ms = max(0.0, (time.perf_counter() - t_resolve0) * 1000.0)
                    if not url:
                        if item.url:
                            url = item.url
                            error_text = ""
                        else:
                            return {
                                "kind": "error",
                                "message": "Не удалось получить ссылку на трек (проверьте вход/сеть)",
                                "error": error_text,
                                "resolve_url_ms": resolve_url_ms,
                                "sqlite_write_ms": 0.0,
                            }
                if not is_current():
                    return {"kind": "stale"}
                t_db = time.perf_counter()
                if refreshed and url:
                    try:
                        self._update_track_url(item.track_id, str(url))
                    except Exception:
                        log.debug("Не удалось обновить URL трека", exc_info=True)
                try:
                    self.tracks_repo.mark_played(item.track_id)
                except Exception:
                    log.debug("mark_played failed", exc_info=True)
                sqlite_ms = (time.perf_counter() - t_db) * 1000.0
                return {
                    "kind": "url",
                    "source": str(url),
                    "refreshed": bool(refreshed),
                    "resolve_url_ms": resolve_url_ms,
                    "sqlite_write_ms": sqlite_ms,
                }
            # 3) Direct stream URL.
            if item.url:
                if not is_current():
                    return {"kind": "stale"}
                t_db = time.perf_counter()
                try:
                    self.tracks_repo.mark_played(item.track_id)
                except Exception:
                    log.debug("mark_played failed", exc_info=True)
                sqlite_ms = (time.perf_counter() - t_db) * 1000.0
                return {
                    "kind": "url",
                    "source": item.url,
                    "resolve_url_ms": 0.0,
                    "sqlite_write_ms": sqlite_ms,
                }
            return {
                "kind": "error",
                "message": "У трека нет доступного источника для воспроизведения",
                "resolve_url_ms": 0.0,
                "sqlite_write_ms": 0.0,
            }

        def on_ok(payload):
            if request_id != self._play_request_id or not isinstance(payload, dict):
                log.info(
                    "Skip stale prepared switch: switch_id=%s current=%s track=%s",
                    request_id, self._play_request_id, item.track_id,
                )
                return
            kind = str(payload.get("kind") or "")
            if kind == "stale":
                log.info(
                    "Skip stale prepared switch: switch_id=%s current=%s track=%s",
                    request_id, self._play_request_id, item.track_id,
                )
                return
            timing_now = self._switch_timings.get(request_id)
            if timing_now is not None:
                timing_now["resolve_url_ms"] = float(payload.get("resolve_url_ms", 0.0))
                timing_now["sqlite_write_ms"] = float(payload.get("sqlite_write_ms", 0.0))
            if kind == "local":
                self._resolving_url = False
                self._start_play(
                    item,
                    str(payload.get("source") or ""),
                    start_ms=start_ms,
                    source_is_url=False,
                    request_id=request_id,
                )
                return
            if kind == "url":
                url = str(payload.get("source") or "")
                if payload.get("refreshed") and url:
                    self._url_cache[item.track_id] = (time.monotonic(), url)
                    item.url = url
                self._resolving_url = False
                self._start_play(
                    item, url, start_ms=start_ms, source_is_url=True, request_id=request_id,
                )
                return
            self._resolving_url = False
            self._loading_track = False
            err_text = str(payload.get("error") or "")
            if err_text:
                log.warning("Не удалось получить свежий URL для %s: %s", item.track_id, err_text)
            self._abort_play_start(
                str(payload.get("message") or "Не удалось получить ссылку на трек"),
                request_id=request_id,
                item=item,
            )

        def on_err(err):
            if request_id != self._play_request_id:
                log.info(
                    "Skip stale prepared switch error: switch_id=%s current=%s track=%s",
                    request_id, self._play_request_id, item.track_id,
                )
                return
            self._resolving_url = False
            self._loading_track = False
            log.warning("Ошибка подготовки трека %s: %s", item.track_id, err)
            if item.url:
                self._start_play(item, item.url, start_ms=start_ms, source_is_url=True, request_id=request_id)
            else:
                self._abort_play_start(
                    "Не удалось получить ссылку на трек (проверьте вход/сеть)",
                    request_id=request_id,
                    item=item,
                )

        run_task(self.pool, work, on_result=on_ok, on_error=on_err)

    def _start_play(
        self,
        item: QueueItem,
        source: str,
        *,
        start_ms: int,
        source_is_url: bool,
        request_id: int,
    ) -> None:
        if request_id != self._play_request_id:
            log.info("Skip stale play start: req=%s current=%s track=%s", request_id, self._play_request_id, item.track_id)
            return
        t_start_play = time.perf_counter()
        timing = self._switch_timings.get(request_id)
        if timing is not None:
            timing["resolve_ms"] = max(
                0.0, (t_start_play - float(timing.get("resolve_start", t_start_play))) * 1000.0
            )
        log.info(
            "Starting playback: req=%s track=%s source_is_url=%s source=%s",
            request_id,
            item.track_id,
            source_is_url,
            self._safe_source_label(source, source_is_url),
        )
        self._resolving_url = False
        self._user_paused = False
        self._mpv_paused = False
        self._loading_track = True
        loop_after = self.queue.repeat_mode == "one"
        t_load = time.perf_counter()
        try:
            self._dispatch_player_play(
                source,
                start_ms=start_ms,
                title=f"{item.artist} - {item.title}",
                request_id=request_id,
            )
            self._consecutive_errors = 0
            self._has_active_source = True
        except Exception as e:
            # fallback to cache
            if source_is_url and item.local_audio_path and Path(item.local_audio_path).is_file():
                try:
                    self._dispatch_player_play(
                        item.local_audio_path,
                        start_ms=start_ms,
                        title=f"{item.artist} - {item.title}",
                        request_id=request_id,
                    )
                    source_is_url = False
                    self._consecutive_errors = 0
                    self._has_active_source = True
                except Exception as e2:
                    self._has_active_source = False
                    self._loading_track = False
                    self._finish_switch_timing(
                        request_id, item, max(0.0, (time.perf_counter() - t_load) * 1000.0), error=type(e2).__name__
                    )
                    self._on_player_error(str(e2))
                    return
            else:
                self._has_active_source = False
                self._loading_track = False
                loadfile_ms = max(0.0, (time.perf_counter() - t_load) * 1000.0)
                if source_is_url and self.vk_client and self._is_vk_track(item) and self._retried_error_request_id != request_id:
                    self._retried_error_request_id = request_id
                    log.warning("Play start failed for URL, trying to refresh URL: %s", item.track_id)
                    self._set_playing(False)
                    self._resolve_and_play(item, start_ms=start_ms, request_id=request_id, force_refresh=True)
                    return
                self._finish_switch_timing(request_id, item, loadfile_ms, error=type(e).__name__)
                self._on_player_error(str(e))
                return

        # repeat_one: re-arm loop-file AFTER queueing the new loadfile.
        if loop_after:
            self._set_player_loop_file("inf", request_id=request_id)
        loadfile_ms = max(0.0, (time.perf_counter() - t_load) * 1000.0)
        self._loading_track = False
        self._set_playing(True)
        # Re-notify with active source confirmed so UI elements that depend on
        # _has_active_source (mix hero state, indicators) finish syncing.
        self.track_changed.emit(item)
        self._finish_switch_timing(request_id, item, loadfile_ms)

        # Auto-cache when playing from URL
        if self.auto_cache and self.cache_service and item.url and source_is_url and not self._is_cached(item):
            self.cache_track_async(item)

    def cache_track_async(self, item: QueueItem) -> None:
        if not self.cache_service or not item.url:
            return

        def work():
            path = self.cache_service.ensure_cached(
                track_id=item.track_id,
                source_url=item.url,  # type: ignore[arg-type]
                local_audio_path=item.local_audio_path,
            )
            return item.track_id, path

        def on_done(payload):
            track_id, path = payload
            for q in self.queue.items:
                if q.track_id == track_id:
                    q.local_audio_path = path
            self.cache_status_changed.emit(track_id, True)
            self.status_changed.emit("Трек сохранён в кэш")

        def on_err(err):
            log.warning("Не удалось закэшировать трек %s: %s", item.track_id, err)
            self.status_changed.emit(f"Не удалось сохранить в кэш: {err}")

        run_task(self.pool, work, on_result=on_done, on_error=on_err)

    def _update_track_url(self, track_id: str, url: str) -> None:
        self.tracks_repo.db.execute(
            "UPDATE tracks SET url = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?",
            (url, track_id),
        )

    def toggle_pause(self) -> None:
        if self._playing:
            # Pause immediately and cancel any pending URL resolve so a slow network
            # response cannot start playback after the user asked for pause.
            self._user_paused = True
            self._loading_track = False
            self._resolving_url = False
            self._play_request_id += 1
            if self._has_active_source:
                try:
                    self.player.pause()
                except Exception:
                    try:
                        self.player.toggle_pause()
                    except Exception as e:
                        self.status_changed.emit(str(e))
            self._mpv_paused = True
            self._set_playing(False)
        else:
            self._user_paused = False
            # If nothing is loaded (restored state / stopped / after error), start current track.
            if not self._has_active_source:
                if self.queue.current:
                    start_ms = self._last_position_ms if self._last_position_ms > 0 else 0
                    self.play_current(start_ms=start_ms)
                else:
                    self._set_playing(False)
                    self.status_changed.emit("Очередь пуста")
                return
            try:
                self.player.resume()
            except Exception:
                try:
                    self.player.toggle_pause()
                except Exception as e:
                    self.status_changed.emit(str(e))
                    return
            self._mpv_paused = False
            self._set_playing(True)
        self.save_state_async()

    def stop(self) -> None:
        self._play_request_id += 1  # invalidate in-flight URL resolves
        self._user_paused = False
        self._loading_track = False
        self._resolving_url = False
        self._has_active_source = False
        self._mpv_idle = True
        self._paused_for_cache = False
        try:
            self.player.stop()
        except Exception:
            pass
        self._mpv_paused = True
        self._set_playing(False)
        self.save_state_async()

    def next(self, manual: bool = False) -> None:
        t_nav = time.perf_counter()
        item = self.queue.next(manual=manual)
        log.info(
            "Next track (%s): %s (pos=%s, repeat=%s)",
            "manual" if manual else "auto",
            item.track_id if item else None,
            self.queue.current_index,
            self.queue.repeat_mode,
        )
        if item is None:
            self.status_changed.emit("Конец очереди")
            self.stop()
            return
        self.queue_changed.emit()
        t_after_queue = time.perf_counter()
        self._pending_nav_timing = (
            "Next" if manual else "AutoNext",
            t_nav,
            (t_after_queue - t_nav) * 1000.0,
        )
        self.play_current()

    def prev(self, manual: bool = False) -> None:
        t_nav = time.perf_counter()
        can_go_prev = (
            self.queue.current_index > 0
            or self.queue.repeat_mode == "all"
            or (manual and self.queue.repeat_mode == "one")
        )
        if not can_go_prev:
            # First track: restart it from the beginning (async seek).
            t_seek = time.perf_counter()
            self.player.seek_ms(0)
            seek_ms = max(0.0, (time.perf_counter() - t_seek) * 1000.0)
            cur = self.queue.current
            log.info(
                "Prev timing: track=%s queue_ms=0.0 resolve_ms=0.0 loadfile_ms=%.1f total_ms=%.1f slow=%s",
                getattr(cur, "track_id", "?") or "?",
                seek_ms,
                seek_ms,
                self._slow_stage_names(loadfile=seek_ms),
            )
            self.status_changed.emit("Первый трек в очереди")
            return
        item = self.queue.prev(manual=manual)
        log.info(
            "Previous track (%s): %s (pos=%s, repeat=%s)",
            "manual" if manual else "auto",
            item.track_id if item else None,
            self.queue.current_index,
            self.queue.repeat_mode,
        )
        if item is None:
            return
        self.queue_changed.emit()
        t_after_queue = time.perf_counter()
        self._pending_nav_timing = (
            "Prev" if manual else "AutoPrev",
            t_nav,
            (t_after_queue - t_nav) * 1000.0,
        )
        self.play_current()

    def jump_to(self, order_pos: int) -> None:
        item = self.queue.jump_to(order_pos)
        if item:
            self.queue_changed.emit()
            self.play_current()

    def set_volume(self, volume: int) -> None:
        self._last_volume = max(0, min(100, int(volume)))
        self._last_volume_set_at = time.monotonic()
        try:
            self.player.set_volume(self._last_volume)
        except Exception:
            pass

    def seek_ms(self, position_ms: int) -> None:
        self._last_position_ms = max(0, int(position_ms))
        try:
            self.player.seek_ms(self._last_position_ms)
        except Exception:
            pass

    def set_shuffle(self, enabled: bool) -> None:
        self.queue.set_shuffle(enabled)
        self.queue_changed.emit()
        self.save_state_async()

    def set_repeat_mode(self, mode: str) -> None:
        t0 = time.perf_counter()
        if mode not in ("off", "all", "one"):
            mode = "off"
        mode_changed = (mode != self.queue.repeat_mode)
        self.queue.repeat_mode = mode
        self.queue_changed.emit()
        t_mode = time.perf_counter()
        loop_value = "inf" if mode == "one" else "no"
        self._set_player_loop_file(loop_value)
        t_loop = time.perf_counter()
        self.save_state_async()
        mode_ms = max(0.0, (t_mode - t0) * 1000.0)
        loop_ms = max(0.0, (t_loop - t_mode) * 1000.0)
        total_ms = max(0.0, (t_loop - t0) * 1000.0)
        slow = self._slow_stage_names(mode=mode_ms, loop_file=loop_ms)
        log.info(
            "Repeat timing: mode=%s changed=%s mode_ms=%.1f loop_file_ms=%.1f total_ms=%.1f slow=%s",
            mode, int(mode_changed), mode_ms, loop_ms, total_ms, slow,
        )

    def reorder_queue(self, new_track_ids: list[str]) -> None:
        if self.queue.reorder(new_track_ids):
            self.queue_changed.emit()
            self.save_state_async()

    def save_state(self) -> None:
        state = self._snapshot_state()
        self.state_repo.save_playback_state(state)

    def save_state_async(self) -> None:
        state = self._snapshot_state()
        run_task(self.pool, self.state_repo.save_playback_state, state)

    def _snapshot_state(self) -> PlaybackState:
        return PlaybackState(
            current_track_id=self.queue.current.track_id if self.queue.current else None,
            position_ms=self._last_position_ms,
            volume=self._last_volume,
            shuffle_enabled=self.queue.shuffle,
            repeat_mode=self.queue.repeat_mode,
            queue_track_ids=self.queue.snapshot_ids(),
            queue_index=self.queue.current_index,
            context_kind=("playlist" if self._playlist_context else None),
            context_id=self.current_context_id,
        )

    def restore_state_async(self) -> None:
        def load():
            state = self.state_repo.get_playback_state()
            rows = self.tracks_repo.get_by_ids(state.queue_track_ids)
            return state, rows

        def on_loaded(payload):
            state, rows = payload
            items = [self._item_from_row(r) for r in rows]
            self.set_volume(state.volume)
            if not items:
                return
            self.queue.shuffle = bool(state.shuffle_enabled)
            self.queue.repeat_mode = state.repeat_mode or "off"
            self.queue.set_items(items, start_track_id=state.current_track_id)
            if state.current_track_id:
                for pos, item in enumerate(self.queue.ordered_items()):
                    if item.track_id == state.current_track_id:
                        self.queue.jump_to(pos)
                        break
            self.set_playlist_context(
                state.context_id if (state.context_kind == "playlist" and state.context_id) else None
            )
            ctx_id = self.current_context_id
            if ctx_id:
                for item in items:
                    item.context_id = ctx_id
            self.queue_changed.emit()
            self.track_changed.emit(self.queue.current)
            self._last_position_ms = int(state.position_ms or 0)
            self.status_changed.emit("Готово. Нажмите Play для продолжения.")

        def on_err(err):
            log.warning("Не удалось восстановить состояние: %s", err)

        run_task(self.pool, load, on_result=on_loaded, on_error=on_err)

    @staticmethod
    def _item_from_row(row: dict) -> QueueItem:
        return QueueItem(
            track_id=row["id"],
            title=row.get("title") or "Untitled",
            artist=row.get("artist") or "Unknown",
            duration_sec=int(row.get("duration_sec") or 0),
            local_audio_path=row.get("local_audio_path"),
            url=row.get("url"),
            source=row.get("source"),
            access_key=row.get("access_key"),
        )

    @staticmethod
    def _item_from_local_file(path: Path) -> QueueItem:
        name = path.stem
        artist = "Локальный файл"
        title = name
        if " - " in name:
            a, t = name.split(" - ", 1)
            artist, title = a.strip() or artist, t.strip() or name
        track_id = f"local:{path.resolve()}"
        return QueueItem(
            track_id=track_id,
            title=title,
            artist=artist,
            duration_sec=0,
            local_audio_path=str(path.resolve()),
            source="local",
        )
