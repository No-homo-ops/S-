from __future__ import annotations

from PySide6.QtCore import QObject, QTimer, Signal


class NullPlayer(QObject):
    """Fallback when libmpv is unavailable (UI can still be tested)."""
    position_ms_changed = Signal(int)
    duration_ms_changed = Signal(int)
    pause_changed = Signal(bool)
    idle_changed = Signal(bool)
    paused_for_cache_changed = Signal(bool)
    playback_restarted = Signal()
    stopped = Signal()
    ended = Signal()
    error_occurred = Signal(str)
    volume_changed = Signal(int)
    title_changed = Signal(str)

    def __init__(self, reason: str = "", parent: QObject | None = None):
        super().__init__(parent)
        self._reason = reason
        self._volume = 80
        self._paused = True
        self.loop_file = "no"
        self.loop_file_history: list[tuple[str, int | None]] = []

    def set_loop_file(self, mode: str, *, request_id: int | None = None) -> None:
        value = "inf" if str(mode or "").strip().lower() in ("inf", "one") else "no"
        self.loop_file = value
        self.loop_file_history.append((value, request_id))

    def _warn(self) -> None:
        if self._reason:
            self.error_occurred.emit(self._reason)

    def play(self, source: str, *, start_ms: int = 0, title: str | None = None) -> None:
        self._paused = False
        if title:
            self.title_changed.emit(title)
        self.idle_changed.emit(False)
        self.pause_changed.emit(False)
        self.playback_restarted.emit()
        if self._reason:
            # Report engine failure asynchronously (like mpv end-file error).
            QTimer.singleShot(0, self._warn)

    def toggle_pause(self) -> None:
        if self._paused:
            self.resume()
        else:
            self.pause()

    def pause(self) -> None:
        self._paused = True
        self.pause_changed.emit(True)

    def resume(self) -> None:
        self._paused = False
        self.pause_changed.emit(False)

    def stop(self) -> None:
        self._paused = True
        self.idle_changed.emit(True)
        self.stopped.emit()

    def seek_ms(self, position_ms: int) -> None:
        self.position_ms_changed.emit(max(0, int(position_ms)))

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        self.volume_changed.emit(self._volume)

    def volume(self) -> int:
        return self._volume

    def set_equalizer(self, enabled: bool, bands) -> None:
        self._eq_enabled = bool(enabled)
        self._eq_bands = list(bands or [])

    def equalizer_state(self) -> tuple[bool, list[int]]:
        return bool(getattr(self, "_eq_enabled", False)), list(getattr(self, "_eq_bands", [0] * 10))

    def shutdown(self) -> None:
        self.stopped.emit()
