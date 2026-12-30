from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter

log = logging.getLogger(__name__)

WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000

VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3

user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None


class MediaKeysFilter(QAbstractNativeEventFilter):
    def __init__(self, *, on_play_pause, on_next, on_prev, on_stop=None):
        super().__init__()
        self.callbacks = {
            1: on_play_pause,
            2: on_next,
            3: on_prev,
            4: on_stop or (lambda: None),
        }
        self._registered = False

    def register(self) -> bool:
        if user32 is None:
            return False
        pairs = [
            (1, VK_MEDIA_PLAY_PAUSE),
            (2, VK_MEDIA_NEXT_TRACK),
            (3, VK_MEDIA_PREV_TRACK),
            (4, VK_MEDIA_STOP),
        ]
        ok_any = False
        for hotkey_id, vk in pairs:
            try:
                ok = bool(user32.RegisterHotKey(None, hotkey_id, MOD_NOREPEAT, vk))
            except Exception:
                ok = False
            if ok:
                ok_any = True
            else:
                log.warning("Не удалось зарегистрировать media hotkey vk=0x%X", vk)
        self._registered = ok_any
        return ok_any

    def unregister(self) -> None:
        if not self._registered or user32 is None:
            return
        for hotkey_id in (1, 2, 3, 4):
            try:
                user32.UnregisterHotKey(None, hotkey_id)
            except Exception:
                pass
        self._registered = False

    def nativeEventFilter(self, eventType, message):
        if eventType not in ("windows_generic_MSG", "windows_dispatcher_MSG"):
            return False, 0
        try:
            msg = wintypes.MSG.from_address(int(message))
        except Exception:
            return False, 0
        if msg.message == WM_HOTKEY:
            callback = self.callbacks.get(int(msg.wParam))
            if callback:
                try:
                    callback()
                except Exception:
                    log.exception("Ошибка обработки media hotkey")
                return True, 0
        return False, 0
