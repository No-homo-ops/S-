from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class SmtcController:
    """Optional Windows SMTC integration. Safe no-op when unavailable."""

    def __init__(self, *, on_play, on_pause, on_next, on_prev):
        self._on_play = on_play
        self._on_pause = on_pause
        self._on_next = on_next
        self._on_prev = on_prev
        self._smtc = None
        self._updater = None
        self._media_player = None
        self._MediaPlaybackStatus = None
        self._Button = None

    def _import_runtime(self):
        # winsdk (legacy package name) or winrt (PyWinRT namespaces)
        errors = []
        for base in ("winsdk.windows", "winrt.windows"):
            try:
                media_mod = __import__(f"{base}.media", fromlist=["MediaPlaybackStatus", "MediaPlaybackType", "SystemMediaTransportControlsButton"])
                playback_mod = __import__(f"{base}.media.playback", fromlist=["MediaPlayer"])
                return media_mod, playback_mod
            except Exception as e:
                errors.append(f"{base}: {e}")
        raise ImportError("; ".join(errors))

    def initialize(self) -> bool:
        try:
            media_mod, playback_mod = self._import_runtime()
            MediaPlaybackStatus = media_mod.MediaPlaybackStatus
            MediaPlaybackType = media_mod.MediaPlaybackType
            SystemMediaTransportControlsButton = media_mod.SystemMediaTransportControlsButton
            MediaPlayer = playback_mod.MediaPlayer

            self._MediaPlaybackStatus = MediaPlaybackStatus
            self._Button = SystemMediaTransportControlsButton

            self._media_player = MediaPlayer()
            # Some runtimes expose command_manager; guard it.
            try:
                self._media_player.command_manager.is_enabled = False
            except Exception:
                pass
            self._smtc = self._media_player.system_media_transport_controls
            self._smtc.is_enabled = True
            self._smtc.is_play_enabled = True
            self._smtc.is_pause_enabled = True
            self._smtc.is_next_enabled = True
            self._smtc.is_previous_enabled = True
            self._smtc.add_button_pressed(self._on_button_pressed)

            self._updater = self._smtc.display_updater
            self._updater.type = MediaPlaybackType.MUSIC
            self._updater.music_properties.title = "Sквиртл"
            self._updater.music_properties.artist = ""
            self._updater.update()
            log.info("SMTC инициализирован")
            return True
        except Exception as e:
            log.warning("SMTC недоступен: %s", e)
            self._smtc = None
            return False

    def _on_button_pressed(self, _smtc, args):
        try:
            btn = args.button
            if btn == self._Button.PLAY:
                self._on_play()
            elif btn == self._Button.PAUSE:
                self._on_pause()
            elif btn == self._Button.NEXT:
                self._on_next()
            elif btn == self._Button.PREVIOUS:
                self._on_prev()
        except Exception:
            log.exception("SMTC button handler error")

    def set_playback_status(self, *, playing: bool) -> None:
        if not self._smtc or not self._MediaPlaybackStatus:
            return
        try:
            self._smtc.playback_status = (
                self._MediaPlaybackStatus.PLAYING if playing else self._MediaPlaybackStatus.PAUSED
            )
        except Exception:
            pass

    def set_track(self, *, title: str, artist: str) -> None:
        if not self._updater:
            return
        try:
            music = self._updater.music_properties
            music.title = title or "Unknown"
            music.artist = artist or ""
            self._updater.update()
        except Exception:
            pass
