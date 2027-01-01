from __future__ import annotations

import logging
import sys
import traceback

from PySide6.QtCore import QThreadPool, qInstallMessageHandler, QtMsgType
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from app.autostart import AUTOSTART_FLAG
from app.cleanup import CLEANUP_USERDATA_FLAG, cleanup_userdata
from app.config import load_config, save_config
from app.logging_setup import setup_logging
from app.paths import app_icon_path, ensure_data_layout, find_libmpv
from app.player.mpv_player import MpvPlayer
from app.services.cache_service import CacheService
from app.services.download_service import DownloadService
from app.services.library_service import LibraryService
from app.services.playback_service import PlaybackService
from app.storage.db import Database
from app.storage.migrations import apply_migrations
from app.storage.repositories.playlists_repo import PlaylistsRepository
from app.storage.repositories.state_repo import StateRepository
from app.storage.repositories.tracks_repo import TracksRepository
from app.ui.main_window import MainWindow
from app.ui.tray import TrayController
from app.version import APP_VERSION
from app.vk_client.auth import AuthManager
from app.vk_client.client import VKClient

log = logging.getLogger(__name__)

APP_USER_MODEL_ID = "VKMusicPlayer.Desktop"
# Must match AppMutex in installer/setup.iss.
APP_MUTEX_NAME = "VKMusicDesktop_SingleInstance_Mutex"
_APP_MUTEX_HANDLE: int | None = None


def _create_app_mutex() -> bool:
    """Create the named Windows mutex used by Inno Setup AppMutex (lives while app runs)."""
    global _APP_MUTEX_HANDLE
    if _APP_MUTEX_HANDLE is not None:
        return True
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        create_mutex.restype = ctypes.c_void_p
        handle = create_mutex(None, False, APP_MUTEX_NAME)
        if not handle:
            return False
        _APP_MUTEX_HANDLE = int(handle)
        return True
    except Exception:
        return False


def _set_windows_app_user_model_id() -> None:
    """Give Windows a stable AppUserModelID so the taskbar shows our icon, not Python's."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        log.warning("Не удалось задать Windows AppUserModelID", exc_info=True)


def _install_excepthook() -> None:
    def excepthook(exc_type, exc, tb):
        logging.getLogger(__name__).critical("Unhandled exception", exc_info=(exc_type, exc, tb))
        traceback.print_exception(exc_type, exc, tb)

    sys.excepthook = excepthook


def main() -> int:
    if CLEANUP_USERDATA_FLAG in sys.argv[1:]:
        return cleanup_userdata()
    _install_excepthook()
    mutex_ok = _create_app_mutex()
    config = load_config()
    data_dir = ensure_data_layout(config.resolved_data_dir())
    setup_logging(data_dir)
    if not mutex_ok:
        log.warning("Не удалось создать AppMutex %s", APP_MUTEX_NAME)
    log.info("Sквиртл v%s | Data dir: %s", APP_VERSION, data_dir)
    try:
        import faulthandler
        fh = open(data_dir / "logs" / "faulthandler.log", "a", encoding="utf-8")
        faulthandler.enable(file=fh, all_threads=True)
    except Exception:
        pass

    # Must run before the QApplication/window is created (Windows taskbar grouping/icon).
    _set_windows_app_user_model_id()

    app = QApplication(sys.argv)
    app.setApplicationName("Sквиртл")
    app.setApplicationDisplayName("Sквиртл")
    app.setApplicationVersion(APP_VERSION)
    app.setQuitOnLastWindowClosed(False)
    app.setProperty("minimize_to_tray", bool(config.minimize_to_tray))

    icon_path = app_icon_path()
    app_icon = QIcon(str(icon_path)) if icon_path is not None else QIcon()
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)
    else:
        log.warning("Иконка приложения не найдена (assets/app_icon.ico/.png)")

    # Apply the saved language/palette + generated QSS before any widget is created (no flash).
    try:
        from app.ui.ui_i18n import set_language

        applied_language = set_language(getattr(config, "language", "ru"))
        log.info("Язык интерфейса: %s", applied_language)
    except Exception:
        log.warning("Не удалось применить язык интерфейса", exc_info=True)
    try:
        from app.ui.theme import apply_theme as apply_app_theme

        applied_theme = apply_app_theme(
            app,
            getattr(config, "theme_id", "vk_blue"),
            layout_preset=getattr(config, "layout_preset", "islands"),
        )
        log.info("Тема оформления: %s", applied_theme)
    except Exception:
        log.warning("Не удалось применить тему оформления", exc_info=True)

    db = Database(data_dir / "library.db")
    apply_migrations(db)
    tracks_repo = TracksRepository(db)
    state_repo = StateRepository(db)
    playlists_repo = PlaylistsRepository(db)

    dll_path = find_libmpv()
    if dll_path is None:
        log.warning("libmpv-2.dll не найдена. Положите её в resources/bin или рядом с exe.")

    try:
        player = MpvPlayer(dll_path=dll_path)
    except Exception as e:
        log.exception("Не удалось инициализировать mpv, включён fallback")
        from app.player.null_player import NullPlayer

        player = NullPlayer(
            reason=(
                "Аудиодвижок mpv не инициализирован. "
                "Положите libmpv-2.dll в resources\\bin или рядом с exe. "
                f"Детали: {e}"
            )
        )

    pool = QThreadPool.globalInstance()
    pool.setMaxThreadCount(max(2, min(8, pool.maxThreadCount())))

    cache_service = CacheService(
        data_dir=data_dir,
        tracks_repo=tracks_repo,
        download_service=DownloadService(data_dir=data_dir),
        limit_mb=getattr(config, "cache_limit_mb", 1024),
    )

    playback = PlaybackService(
        player=player,
        tracks_repo=tracks_repo,
        state_repo=state_repo,
        thread_pool=pool,
        cache_service=cache_service,
        auto_cache=bool(getattr(config, "auto_cache_enabled", True)),
    )

    auth = AuthManager(data_dir=data_dir)
    library_service = LibraryService(tracks_repo=tracks_repo, playlists_repo=playlists_repo)

    window = MainWindow(
        playback=playback,
        tracks_repo=tracks_repo,
        library_service=library_service,
        auth=auth,
        thread_pool=pool,
        cache_service=cache_service,
        app=app,
        config=config,
    )
    if not app_icon.isNull():
        window.setWindowIcon(app_icon)
    # Apply saved size/position before the only MainWindow.show() call below.
    window.resize(max(320, int(config.window_width or 1280)), max(240, int(config.window_height or 800)))
    if getattr(config, "window_x", None) is not None and getattr(config, "window_y", None) is not None:
        try:
            window.move(int(config.window_x), int(config.window_y))
        except (TypeError, ValueError):
            pass
    try:
        app.aboutToQuit.connect(window.shutdown_background)
    except Exception:
        pass

    tray = TrayController(
        window,
        app,
        on_play_pause=playback.toggle_pause,
        on_next=lambda *_args: playback.next(manual=True),
        on_prev=lambda *_args: playback.prev(manual=True),
    )
    window.tray = tray
    tray_available = False
    try:
        tray_available = tray.available()
        tray.show()
        tray_available = bool(tray_available and tray.tray.isVisible())
        app.setProperty("tray_available", tray_available)
        if not tray_available:
            log.warning("Системный трей недоступен/не отображается; закрытие будет обычным")
    except Exception:
        app.setProperty("tray_available", False)
        log.warning("Не удалось создать трей", exc_info=True)

    # Diagnostics: surface Qt/Python errors in log (helps with silent crashes on Windows).
    def _qt_message_handler(mode, context, message):
        try:
            msg = str(message)
        except Exception:
            msg = repr(message)
        if mode == QtMsgType.QtFatalMsg:
            log.critical("Qt fatal: %s", msg)
        elif mode == QtMsgType.QtCriticalMsg:
            log.error("Qt critical: %s", msg)
        elif mode == QtMsgType.QtWarningMsg:
            log.warning("Qt warning: %s", msg)
        else:
            log.info("Qt: %s", msg)

    try:
        qInstallMessageHandler(_qt_message_handler)
    except Exception:
        pass

    # Global media keys (Windows). Optional.
    media_keys = None
    try:
        from app.integrations.media_keys import MediaKeysFilter

        media_keys = MediaKeysFilter(
            on_play_pause=playback.toggle_pause,
            on_next=lambda *_args: playback.next(manual=True),
            on_prev=lambda *_args: playback.prev(manual=True),
            on_stop=playback.stop,
        )
        if media_keys.register():
            app.installNativeEventFilter(media_keys)
            log.info("Глобальные медиа-клавиши зарегистрированы")
        else:
            media_keys = None
    except Exception:
        log.warning("Не удалось зарегистрировать media keys", exc_info=True)
        media_keys = None

    # Windows SMTC (optional).
    smtc = None
    try:
        from app.integrations.smtc import SmtcController

        smtc = SmtcController(
            on_play=playback.player.resume,
            on_pause=playback.player.pause,
            on_next=lambda *_args: playback.next(manual=True),
            on_prev=lambda *_args: playback.prev(manual=True),
        )
        if not smtc.initialize():
            smtc = None
        else:
            playback.track_changed.connect(
                lambda item: smtc.set_track(title=item.title, artist=item.artist) if (smtc and item) else None
            )
            playback.player.pause_changed.connect(
                lambda paused: smtc.set_playback_status(playing=not paused) if smtc else None
            )
    except Exception:
        log.warning("SMTC init failed", exc_info=True)
        smtc = None

    playback.set_volume(config.volume)

    start_in_tray = AUTOSTART_FLAG in sys.argv[1:]
    auth.autostart_mode = bool(start_in_tray)
    # Restore VK session from keyring BEFORE starting profile/library background jobs.
    # restore_session() silently refreshes a web session that expires within 5 minutes.
    try:
        session = auth.restore_session()
        if session is not None:
            window.set_vk_client(VKClient(session))
            log.info("VK session restored for user_id=%s", session.user_id)
        else:
            log.info("VK session not found in keyring")
    except Exception:
        log.warning("Не удалось восстановить VK session", exc_info=True)

    window.reload_library()
    playback.restore_state_async()

    shown_once = False
    if start_in_tray:
        # --autostart: never show the main window; only the tray icon is shown.
        window.hide()
        if tray_available:
            log.info("Автозапуск: окно скрыто в системный трей")
        else:
            log.warning("Автозапуск: системный трей недоступен, окно остаётся скрытым")
    else:
        window.show()
        shown_once = True
    exit_code = app.exec()

    try:
        # Close any auth_profile browser process, keeping the persistent profile.
        from app.vk_client.web_session import close_auth_profile_browsers

        close_auth_profile_browsers()
    except Exception:
        pass
    try:
        # Let short background DB/HTTP tasks finish before closing SQLite.
        pool.waitForDone(1500)
    except Exception:
        pass
    try:
        last_volume = getattr(playback, "_last_volume", None)
        if last_volume is None:
            last_volume = playback.player.volume()
        config.volume = max(0, min(100, int(last_volume)))
        config.window_width = window.width()
        config.window_height = window.height()
        if shown_once and not window.isMinimized():
            try:
                pos = window.pos()
                config.window_x = int(pos.x())
                config.window_y = int(pos.y())
            except Exception:
                pass
        config.minimize_to_tray = bool(app.property("minimize_to_tray"))
        save_config(config)
        playback.save_state()
    except Exception:
        log.exception("Не удалось сохранить конфиг/состояние")

    try:
        if media_keys is not None:
            media_keys.unregister()
    except Exception:
        pass
    try:
        db.close()
    except Exception:
        pass
    try:
        from app.http_pool import shutdown_http_pool

        shutdown_http_pool()
    except Exception:
        pass
    return exit_code




