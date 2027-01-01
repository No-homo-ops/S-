from __future__ import annotations

import inspect
import logging
import random
import time
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QStatusBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.paths import app_icon_path
from app.player.queue import QueueItem
from app.services.download_queue import DownloadQueue
from app.services.library_service import LibraryService
from app.services.playback_service import PlaybackService
from app.services.showcase_service import (
    MIX_FAMILIARITY_VALUES,
    MIX_LANGUAGE_VALUES,
    MOOD_LABELS_LOOKUP,
    MOODS,
    ShowcaseService,
)
from app.storage.repositories.playlists_repo import PlaylistsRepository
from app.storage.repositories.state_repo import StateRepository
from app.storage.repositories.tracks_repo import TracksRepository
from app.ui.cover_cache import CoverCache
from app.ui.dialogs.captcha_dialog import CaptchaDialog
from app.config import save_config
from app.ui.layout_metrics import (
    BOTTOM_OVERLAY_BOTTOM_MARGIN,
    BOTTOM_OVERLAY_CLEARANCE,
    BOTTOM_OVERLAY_SIDE_MARGIN,
    BOTTOM_OVERLAY_TOP_GAP,
    PLAYER_BAR_HEIGHT,
)
from app.ui.theme import (
    PALETTE,
    apply_theme as apply_app_theme,
    current_theme_id,
    icon,
    make_widget_background_opaque,
    restore_widget_background,
)
from app.ui.ui_themes import LAYOUT_CLASSIC, LAYOUT_ISLANDS, normalize_layout_preset
from app.ui.ui_animations import GOVERNOR, EqualizerAnimator, fade_in_widget, install_smooth_wheel
from app.ui.ui_i18n import apply_language as apply_ui_language, get_language, normalize_language, set_language, t
from app.ui.widgets.background_media import BackgroundMediaWidget, snap_dimming
from app.ui.widgets.classic_chrome import ClassicSidebar, ClassicTopBar
from app.ui.widgets.classic_home import ClassicHome
from app.ui.widgets.equalizer_popup import EqualizerPopup
from app.ui.widgets.home_showcase import HomeShowcase, TrackGridSection
from app.equalizer import (
    CUSTOM_PRESET_ID,
    DEFAULT_PRESET_ID,
    bands_for_preset,
    clone_user_presets,
    is_user_preset,
    normalize_bands,
    normalize_preset,
    normalize_user_presets,
    remove_user_preset,
    upsert_user_preset,
    user_preset_by_id,
)
from app.ui.widgets.mix_settings_dialog import MixSettingsDialog
from app.ui.widgets.player_bar import PlayerBar
from app.ui.widgets.playlist_preview_dialog import PlaylistPreviewDialog
from app.ui.widgets.playlist_carousel import PlaylistCarousel, PlaylistGridPage
from app.ui.widgets.playlist_sidebar import SectionTabs
from app.ui.widgets.queue_panel import QueuePanel
from app.ui.widgets.settings_view import SettingsView, extract_raw_token, mask_token, sanitize_sensitive
from app.ui.widgets.track_list import TrackListWidget
from app.vk_client.auth import AuthManager, browser_friendly_error
from app.vk_client.client import VKClient
from app.vk_client.errors import VkAuthError, VkCaptchaRequired, VkClientError, VkNetworkError, VkTwoFactorRequired
from app.vk_client.models import (
    AuthSession,
    CaptchaSolution,
    Track,
    is_user_access_token,
    positive_user_id,
)
from app.vk_client.web_session import (
    FallbackControl,
    TemporaryChromiumSession,
    browser_display_name,
    find_installed_chromium_browser,
    format_fallback_cookies_line,
    make_session_from_devtools_cookies,
    request_web_token,
    request_web_token_via_devtools,
)
from app.workers.tasks import run_task

log = logging.getLogger(__name__)

# Volume wheel responsiveness: quick mpv coalescing, tiny echo guard, deferred disk save.
VOLUME_SEND_THROTTLE_MS = 30
VOLUME_SAVE_DEBOUNCE_MS = 300
VOLUME_ECHO_HOLD_MS = 250


class MainWindow(QMainWindow):
    browser_auth_result = Signal(int, object)

    def __init__(self, *, playback: PlaybackService, tracks_repo: TracksRepository, library_service: LibraryService,
                 auth: AuthManager, thread_pool, cache_service=None, app=None, parent=None, config=None):
        super().__init__(parent)
        self.config = config
        self._current_theme_id = current_theme_id()
        configured_language = getattr(config, "language", None) if config is not None else None
        self._current_language = set_language(configured_language) if configured_language else get_language()
        self._current_background_path = ""
        self._background_dimming = 55
        self._background_autopause = True
        self._eq_enabled = False
        self._eq_preset = DEFAULT_PRESET_ID
        self._eq_bands: list[int] = [0] * 10
        self._eq_user_presets: list[dict] = []
        self._layout_preset = LAYOUT_ISLANDS
        self._style_persist_pending: dict[str, object] = {}
        self._style_switch_gen = 0
        self._style_persist_timer = QTimer(self)
        self._style_persist_timer.setSingleShot(True)
        self._style_persist_timer.setInterval(0)
        self._style_persist_timer.timeout.connect(self._flush_style_persist)
        # Volume: leading+trailing throttle to mpv, debounced SQLite/config save.
        self._volume_target = 80
        self._volume_sent: int | None = None
        self._volume_send_pending: int | None = None
        self._volume_send_last_at = 0.0
        self._volume_dirty = False
        self._volume_send_timer = QTimer(self)
        self._volume_send_timer.setSingleShot(True)
        self._volume_send_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._volume_send_timer.setInterval(VOLUME_SEND_THROTTLE_MS)
        self._volume_send_timer.timeout.connect(self._flush_volume_send)
        self._volume_save_timer = QTimer(self)
        self._volume_save_timer.setSingleShot(True)
        self._volume_save_timer.setInterval(VOLUME_SAVE_DEBOUNCE_MS)
        self._volume_save_timer.timeout.connect(self._save_volume_now)
        self._classic_collections: list[dict] = []
        self._classic_playlists: list[dict] = []
        self._home_data_cache: dict = {"collections": [], "playlists": [], "recent": [], "new_tracks": []}
        self._classic_profile = None
        self._classic_source_mode = "default"
        self._classic_source_value = ""
        self._classic_history: list[str] = ["home"]
        self._classic_history_index = 0
        self._classic_history_navigating = False
        self._classic_settings_return_kind = "home"
        self._queue_ui_sig: tuple | None = None
        self._queue_items_sig: tuple | None = None
        self._queue_current_ui: int | None = None
        self._section_title_key = "main.my_music"
        self._current_section_kind = "home"
        self.playback = playback
        self.tracks_repo = tracks_repo
        self.library_service = library_service
        self.auth = auth
        self.pool = thread_pool
        self.cache_service = cache_service
        self.app = app
        self._library_rows: list[dict] = []
        self._current_track_id: str | None = None
        self._playing = False
        self.vk_client: VKClient | None = None

        # Showcase / cache / animation collaborators.
        playlists_repo = getattr(library_service, "playlists_repo", None) or PlaylistsRepository(tracks_repo.db)
        self.playlists_repo = playlists_repo
        self.state_repo = getattr(playback, "state_repo", None) or StateRepository(tracks_repo.db)
        self._playlists_remote_ts: float | None = None
        self._playlists_remote_applied_at: float = 0.0
        self._my_music_remote_ts: float | None = None
        self._my_music_remote_applied_at: float = 0.0
        self._discover_rows: list[dict] = []
        self._discover_remote_ts: float | None = None
        self._discover_remote_applied_at: float = 0.0
        self.showcase_service = ShowcaseService(
            tracks_repo=tracks_repo,
            playlists_repo=playlists_repo,
            library_service=library_service,
        )
        self.cover_cache = CoverCache(parent=self)
        self.eq_animator = EqualizerAnimator(parent=self)

        self._track_covers: dict[str, str] = {}
        self._home_req_id = 0
        self._home_loaded_once = False
        self._home_remote_ts: float | None = None
        self._track_page_req = 0
        self._mix_req_id = 0

        # VK Mix state (persisted in SQLite app_settings).
        self._mix_active = False
        self._mix_starting = False
        self._mix_prefetching = False
        try:
            saved_mix = self._normalize_mix_settings(self.state_repo.get_mix_settings())
        except Exception:
            log.warning("Не удалось прочитать настройки VK Микса", exc_info=True)
            saved_mix = self._normalize_mix_settings({})
        self._mix_mood = saved_mix["mood"] or "default"
        self._mix_familiarity = saved_mix["familiarity"]
        self._mix_language = saved_mix["language"]
        self.mix_settings_dialog: MixSettingsDialog | None = None
        self.playlist_preview_dialog: PlaylistPreviewDialog | None = None
        self._playlist_preview_req = 0
        self._playlist_owner_req = 0
        self._playlist_library_busy = False
        # «Войти через сайт»: persistent auth_profile window via DevTools state.
        self._browser_generation = 0
        self._browser_login_busy = False
        self._browser_login_timeout_sec = 180.0
        self._browser_fallback_control: FallbackControl | None = None
        self._browser_diag_line_text = ""
        self._browser_diag_last_logged = ""
        self._browser_timeout_timer = QTimer(self)
        self._browser_timeout_timer.setSingleShot(True)
        self._browser_timeout_timer.setInterval(int(self._browser_login_timeout_sec * 1000))
        self._browser_timeout_timer.timeout.connect(self._on_browser_cookie_timeout)
        self._login_req_id = 0
        self._pending_login_raw = ""
        self._pending_captcha_sid = ""
        self.browser_auth_result.connect(
            self._on_browser_auth_result,
            Qt.ConnectionType.QueuedConnection,
        )
        self._mix_variant = 0
        self._mix_seen_ids: set[str] = set()

        self.setWindowTitle("Sквиртл")
        _icon_path = app_icon_path()
        if _icon_path is not None:
            self.setWindowIcon(QIcon(str(_icon_path)))
        initial_w, initial_h = 1400, 860
        if config is not None:
            try:
                initial_w = int(getattr(config, "window_width", initial_w) or initial_w)
                initial_h = int(getattr(config, "window_height", initial_h) or initial_h)
            except (TypeError, ValueError):
                initial_w, initial_h = 1400, 860
        self.resize(max(320, initial_w), max(240, initial_h))
        if config is not None:
            wx = getattr(config, "window_x", None)
            wy = getattr(config, "window_y", None)
            if wx is not None and wy is not None:
                try:
                    self.move(int(wx), int(wy))
                except (TypeError, ValueError):
                    pass
        self._pending_startup_background_path = ""

        # The central root is parented to the hidden MainWindow immediately so
        # every nested widget/native HWND is born as a child, never top-level.
        central = QWidget(self)
        central.setObjectName("CentralRoot")
        self.central_root = central

        self.sidebar = SectionTabs(parent=central)
        # Single persistent islands navigation wrappers (never recreated/re-added).
        self.top_nav_wrap = self.sidebar
        self.top_nav_island = self.sidebar.island
        self.track_list = TrackListWidget(parent=central, cover_provider=self.cover_cache.track_pixmap)
        self.track_list.set_bottom_clearance(BOTTOM_OVERLAY_CLEARANCE)
        self.queue_panel = QueuePanel(parent=central)
        self.player_bar = PlayerBar(parent=central)
        self.status = QStatusBar(self)
        self.setStatusBar(self.status)
        # Keep showMessage() working programmatically, but hide the status strip so
        # the docked PlayerBar sits flush with the very bottom of the window.
        self.status.setSizeGripEnabled(False)
        self.status.setVisible(False)

        self.home_showcase = HomeShowcase(
            parent=central,
            cover_provider=self.cover_cache.card_pixmap,
            track_cover_provider=self.cover_cache.track_pixmap,
        )
        self.home_showcase.hero.set_filters_state(self.current_mix_settings())
        self.carousel: PlaylistCarousel = self.home_showcase.playlists_carousel
        self.carousel_heading: QLabel = self.carousel.heading
        self.playlists_page = PlaylistGridPage(parent=central, cover_provider=self.cover_cache.card_pixmap)
        # Meridius Classic chrome/home (hidden while the default islands preset is active).
        self.classic_topbar = ClassicTopBar(parent=central)
        self.classic_topbar.setVisible(False)
        self.classic_sidebar = ClassicSidebar(
            parent=central,
            cover_cache=self.cover_cache,
            cover_url_lookup=lambda tid: self._track_covers.get(str(tid or "")),
        )
        self.classic_sidebar.setVisible(False)
        self.classic_home = ClassicHome(parent=central, cover_provider=self._classic_playlist_cover)
        self.classic_home.setVisible(False)

        self.add_files_btn = QPushButton("Файлы", central)
        self.add_files_btn.setToolTip("Добавить локальные аудиофайлы")
        self.refresh_btn = QPushButton("Обновить", central)
        self.refresh_btn.setToolTip("Обновить список треков")
        self.clear_queue_btn = QPushButton("Очистить", central)
        self.clear_queue_btn.setToolTip("Очистить очередь")
        self.download_btn = QPushButton("В кэш", central)
        self.download_btn.setToolTip("Скачать выбранный трек в кэш")
        self.download_all_btn = QPushButton("Все в кэш", central)
        self.download_all_btn.setToolTip("Скачать список в кэш")
        self.clear_cache_btn = QPushButton("Очистить кэш", central)

        self.login_btn = QPushButton("Войти в VK", central)
        self.login_btn.setObjectName("AccentButton")
        self.login_btn.setToolTip("Войти через токен или QR/ссылку VK")
        self.logout_btn = QPushButton("Выйти", central)
        self.load_playlists_btn = QPushButton("Плейлисты", central)
        self.load_playlists_btn.setToolTip("Загрузить плейлисты VK")
        for btn in (
            self.add_files_btn, self.refresh_btn, self.clear_queue_btn,
            self.download_btn, self.download_all_btn, self.clear_cache_btn,
            self.login_btn, self.logout_btn, self.load_playlists_btn,
        ):
            btn.setObjectName("ToolButton")

        self.search_edit = QLineEdit(central)
        self.search_edit.setObjectName("SearchEdit")
        self.search_edit.setPlaceholderText(t("main.search_placeholder"))
        self._search_icon_action = self.search_edit.addAction(
            icon("search", 18, PALETTE["icon_idle"]), QLineEdit.ActionPosition.LeadingPosition
        )
        self.search_btn = QPushButton(central)
        self.search_btn.setObjectName("SearchClear")
        self.search_btn.setIcon(icon("close", 18, PALETTE["icon_idle"]))
        self.search_btn.setIconSize(self.search_btn.iconSize().expandedTo(self.player_bar.shuffle_btn.iconSize()))
        self.search_btn.setToolTip(t("main.search_clear"))

        # Central root already exists and is owned by this MainWindow.
        # Own the hidden classic topbar from the start: it is reused on switch.
        try:
            self.classic_topbar.setParent(central)
            self.classic_topbar.hide()
        except Exception:
            pass
        self.background_widget = BackgroundMediaWidget(central)
        self.background_widget.media_failed.connect(self._on_background_media_failed)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Horizontal section tabs with sliding indicator (top of window).
        # (ClassicTopBar is inserted into this root layout only in meridius_classic.)
        root.addWidget(self.sidebar)

        # 2. Search bar directly below tab row (hidden on «Настройки»).
        search_wrap = QWidget(central)
        search_wrap.setObjectName("SearchWrap")
        self.search_wrap = search_wrap
        search_row = QHBoxLayout(search_wrap)
        search_row.setContentsMargins(28, 6, 28, 8)
        search_row.setSpacing(6)
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.search_btn)
        root.addWidget(search_wrap)

        # 3. Main content area (stretch=1) between top nav/search and bottom bar.
        body = QWidget(central)
        body.setObjectName("MainBody")
        self.body = body
        body_lay = QHBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(0)

        content_area = QWidget(body)
        content_area.setObjectName("MainContentArea")
        content_lay = QVBoxLayout(content_area)
        content_lay.setContentsMargins(0, 0, 0, 0)
        content_lay.setSpacing(0)

        self.pages = QStackedWidget(content_area)
        self.pages.setObjectName("MainPages")
        # Page 0: «Главная» showcase (hero, collections, playlists, 2-col grids).
        self.home_container = QWidget(self.pages)
        self.home_container.setObjectName("HomeContainer")
        home_host_lay = QVBoxLayout(self.home_container)
        home_host_lay.setContentsMargins(0, 0, 0, 0)
        home_host_lay.setSpacing(0)
        home_host_lay.addWidget(self.home_showcase)
        self.classic_home.setVisible(False)
        home_host_lay.addWidget(self.classic_home)
        self.home_scroll = QScrollArea(self.pages)
        self.home_scroll.setObjectName("ContentScroll")
        self.home_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.home_scroll.setWidgetResizable(True)
        self.home_scroll.setWidget(self.home_container)
        install_smooth_wheel(self.home_scroll)
        self.pages.addWidget(self.home_scroll)  # index 0

        # Page 1: full track list («Моя музыка», playlist view, search, «Обзор»).
        self.library_page = QWidget(self.pages)
        self.library_page.setObjectName("LibraryPage")
        lib_lay = QVBoxLayout(self.library_page)
        lib_lay.setContentsMargins(28, 4, 28, 14)
        lib_lay.setSpacing(10)

        card_head = QHBoxLayout()
        card_head.setSpacing(4)
        self.section_title = QLabel(t("main.my_music"), self.library_page)
        self.section_title.setObjectName("SectionHeading")
        card_head.addWidget(self.section_title)
        card_head.addStretch(1)
        # VK login/logout and service controls are kept as hidden attributes for
        # backwards compatibility with handlers/settings, but no longer appear
        # in the «Моя музыка» layout.
        self.login_btn.setVisible(False)
        self.logout_btn.setVisible(False)
        self.load_playlists_btn.setVisible(False)
        lib_lay.addLayout(card_head)

        # The service strip («Файлы», «Обновить», «В кэш», «Все в кэш»,
        # «Очистить кэш») stays hidden and detached from the page layout; its
        # buttons and handlers are still available programmatically and from
        # «Настройки» / the track context menu.
        self.library_tool_strip = self._tool_strip([
            self.add_files_btn, self.refresh_btn, self.download_btn,
            self.download_all_btn, self.clear_cache_btn,
        ], parent=central)
        self.library_tool_strip.setVisible(False)
        for btn in (self.add_files_btn, self.refresh_btn, self.download_btn,
                    self.download_all_btn, self.clear_cache_btn, self.load_playlists_btn):
            btn.setVisible(False)

        self.lyrics_placeholder = QLabel("Текст песни пока недоступен в прототипе", self.library_page)
        self.lyrics_placeholder.setObjectName("StubNote")
        self.lyrics_placeholder.setVisible(False)
        lib_lay.addWidget(self.lyrics_placeholder)

        track_card = QFrame(self.library_page)
        track_card.setObjectName("ContentCard")
        tc_lay = QVBoxLayout(track_card)
        tc_lay.setContentsMargins(6, 6, 6, 6)
        tc_lay.setSpacing(0)
        tc_lay.addWidget(self.track_list)
        lib_lay.addWidget(track_card, 1)
        self.pages.addWidget(self.library_page)  # index 1

        # Page 2: «Плейлисты» card grid.
        self.pages.addWidget(self.playlists_page)  # index 2
        # Page 3: «Настройки» (VK account, authorization, cache).
        self.settings_view = SettingsView(self, parent=central)
        self.pages.addWidget(self.settings_view)  # index 3
        self.pages.setCurrentIndex(0)

        content_lay.addWidget(self.pages, 1)
        body_lay.insertWidget(0, self.classic_sidebar)
        body_lay.addWidget(content_area, 1)

        self.queue_drawer = QFrame(body)
        self.queue_drawer.setObjectName("QueueDrawer")
        self.queue_drawer.setFixedWidth(300)
        qd_lay = QVBoxLayout(self.queue_drawer)
        qd_lay.setContentsMargins(10, 10, 10, BOTTOM_OVERLAY_CLEARANCE)
        qd_lay.setSpacing(6)
        qd_head = QHBoxLayout()
        qd_head.addStretch(1)
        qd_head.addWidget(self.clear_queue_btn)
        qd_lay.addLayout(qd_head)
        qd_lay.addWidget(self.queue_panel, 1)
        try:
            self.queue_panel.list.viewport().setObjectName("QueueListViewport")
        except Exception:
            pass
        self.queue_drawer.setVisible(False)
        body_lay.addWidget(self.queue_drawer)

        self.lyrics_drawer = QFrame(body)
        self.lyrics_drawer.setObjectName("LyricsDrawer")
        self.lyrics_drawer.setFixedWidth(320)
        ld_lay = QVBoxLayout(self.lyrics_drawer)
        ld_lay.setContentsMargins(14, 12, 14, 12)
        ld_lay.setSpacing(8)
        ld_head = QHBoxLayout()
        ld_title = QLabel("Текст песни", self.lyrics_drawer)
        ld_title.setObjectName("SectionHeading")
        ld_head.addWidget(ld_title, 1)
        self.close_lyrics_btn = QPushButton("Скрыть", self.lyrics_drawer)
        self.close_lyrics_btn.setObjectName("ToolButton")
        self.close_lyrics_btn.clicked.connect(lambda: self.lyrics_drawer.setVisible(False))
        ld_head.addWidget(self.close_lyrics_btn, 0)
        ld_lay.addLayout(ld_head)
        self.lyrics_view = QTextEdit(self.lyrics_drawer)
        self.lyrics_view.setObjectName("LyricsView")
        self.lyrics_view.setReadOnly(True)
        self.lyrics_view.setPlaceholderText("Выберите трек, чтобы увидеть текст песни")
        try:
            self.lyrics_view.viewport().setObjectName("LyricsViewport")
        except Exception:
            pass
        ld_lay.addWidget(self.lyrics_view, 1)
        self.lyrics_drawer.setVisible(False)
        body_lay.addWidget(self.lyrics_drawer)

        root.addWidget(body, 1)

        # 4. Floating bottom PlayerBar overlay: it is NOT part of the root
        # QVBoxLayout, so body pages/QScrollArea extend to the window bottom.
        # The transparent wrapper is a mouse-transparent overlay layer; the
        # island itself is its sibling directly inside central, raised above
        # the pages, so clicks/wheel in gaps reach content while the card
        # itself still receives all control input.
        bottom_wrap = QWidget(central)
        bottom_wrap.setObjectName("BottomPlayerWrap")
        bottom_wrap.setAutoFillBackground(False)
        bottom_wrap.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        bottom_wrap.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.bottom_bar_wrap = bottom_wrap
        self.player_bar.setParent(central)
        self.setCentralWidget(central)
        self.player_bar.show()
        self.background_widget.lower()
        self.background_widget.setGeometry(central.rect())
        self._sync_bottom_overlay_geometry()
        self.equalizer_popup = EqualizerPopup(self)
        self.equalizer_popup.hide()
        self.equalizer_popup.state_changed.connect(self._on_equalizer_state_changed)
        self.equalizer_popup.visibility_changed.connect(self._on_equalizer_visibility_changed)

        self._cover_refresh_timer = QTimer(self)
        self._cover_refresh_timer.setSingleShot(True)
        self._cover_refresh_timer.setInterval(150)
        self._cover_refresh_timer.timeout.connect(self._refresh_visible_covers)
        self.cover_cache.cover_ready.connect(self._on_cover_ready)

        self.download_queue = DownloadQueue(self.cache_service) if self.cache_service else None
        if self.download_queue:
            self.download_queue.progress.connect(self._on_download_progress)
            self.download_queue.finished.connect(self._on_download_finished)
            self.download_queue.item_cached.connect(self._on_item_cached)

        self._bind()
        self._load_background_state()
        self._load_equalizer_state()
        self._load_layout_preset_state()
        self.refresh_home()

    # ------------------------------------------------------ style switching

    def _schedule_style_persist(self, **values: object) -> None:
        """Update in-memory config now; defer SQLite/config disk writes to the next loop tick."""
        cfg = getattr(self, "config", None)
        if cfg is not None:
            for key, value in values.items():
                if hasattr(cfg, key):
                    try:
                        setattr(cfg, key, value)
                    except Exception:
                        pass
        pending = getattr(self, "_style_persist_pending", None)
        if pending is None:
            self._style_persist_pending = {}
            pending = self._style_persist_pending
        pending.update(values)
        timer = getattr(self, "_style_persist_timer", None)
        if timer is not None:
            if not timer.isActive():
                timer.start()
        else:
            QTimer.singleShot(0, self._flush_style_persist)

    def _flush_style_persist(self) -> None:
        pending = dict(getattr(self, "_style_persist_pending", {}) or {})
        try:
            self._style_persist_pending.clear()
        except Exception:
            pass
        if not pending:
            return
        for key, value in pending.items():
            try:
                self.state_repo.set_app_setting(key, value)
            except Exception:
                pass
        cfg = getattr(self, "config", None)
        if cfg is not None:
            for key, value in pending.items():
                if hasattr(cfg, key):
                    try:
                        setattr(cfg, key, value)
                    except Exception:
                        pass
            try:
                save_config(cfg)
            except Exception:
                log.warning("Не удалось сохранить настройки темы/раскладки", exc_info=True)

    def _capture_style_switch_state(self) -> dict:
        state: dict = {
            "section_kind": getattr(self, "_current_section_kind", "home"),
            "playing": bool(getattr(self, "_playing", False)),
            "bars": [],
        }
        try:
            state["page"] = self.pages.currentWidget()
        except Exception:
            state["page"] = None
        sv = getattr(self, "settings_view", None)
        if sv is not None and hasattr(sv, "capture_view_state"):
            try:
                state["settings_state"] = sv.capture_view_state()
            except Exception:
                pass
        try:
            state["eq_visible"] = bool(self.equalizer_popup.isVisible())
        except Exception:
            pass
        bars: list[tuple[object, int]] = []
        for holder in (
            getattr(self, "home_scroll", None),
            getattr(getattr(self, "playlists_page", None), "scroll", None),
            getattr(getattr(self, "classic_sidebar", None), "queue_scroll", None),
        ):
            if holder is None:
                continue
            try:
                bar = holder.verticalScrollBar()
                bars.append((bar, int(bar.value())))
            except Exception:
                pass
        try:
            bar = self.track_list.verticalScrollBar()
            bars.append((bar, int(bar.value())))
        except Exception:
            pass
        state["bars"] = bars
        return state

    def _restore_style_switch_state(self, state: dict | None) -> None:
        if not isinstance(state, dict):
            return
        page = state.get("page")
        if page is not None:
            try:
                if self.pages.currentWidget() is not page:
                    self.pages.setCurrentWidget(page)
            except Exception:
                pass
        sv = getattr(self, "settings_view", None)
        if sv is not None and state.get("settings_state") is not None:
            try:
                sv.restore_view_state(state.get("settings_state"))
            except Exception:
                pass
        for bar, value in state.get("bars", []) or []:
            try:
                if bar is not None:
                    bar.setValue(int(value))
            except Exception:
                pass

    def _schedule_delayed_style_restore(self, state: dict) -> None:
        self._style_switch_gen = int(getattr(self, "_style_switch_gen", 0)) + 1
        gen = self._style_switch_gen

        def _restore_later() -> None:
            if gen != getattr(self, "_style_switch_gen", 0):
                return
            try:
                self._restore_style_switch_state(state)
            except Exception:
                pass
            # Delayed restore must never resurrect islands chrome in classic.
            self._refresh_layout_root_after_switch()

        QTimer.singleShot(0, _restore_later)

    def _apply_layout_chrome_visibility(self, preset: str | None = None) -> None:
        """Explicitly show/hide islands chrome and classic chrome for the active preset."""
        target = normalize_layout_preset(self._layout_preset if preset is None else preset)
        classic = target == LAYOUT_CLASSIC
        sidebar = getattr(self, "sidebar", None)
        wrap = getattr(self, "top_nav_wrap", None) or sidebar
        island = getattr(self, "top_nav_island", None) or getattr(sidebar, "island", None)
        if classic:
            for widget in (island, wrap):
                if widget is not None:
                    try:
                        widget.hide()
                    except Exception:
                        pass
            for name in ("classic_topbar", "classic_sidebar", "classic_home"):
                widget = getattr(self, name, None)
                if widget is not None:
                    try:
                        widget.show()
                    except Exception:
                        pass
            for name in ("bottom_bar_wrap", "search_wrap", "home_showcase"):
                widget = getattr(self, name, None)
                if widget is not None:
                    try:
                        widget.hide()
                    except Exception:
                        pass
        else:
            for name in ("classic_topbar", "classic_sidebar", "classic_home"):
                widget = getattr(self, name, None)
                if widget is not None:
                    try:
                        widget.hide()
                    except Exception:
                        pass
            if wrap is not None:
                try:
                    wrap.show()
                except Exception:
                    pass
            if island is not None:
                try:
                    island.show()
                except Exception:
                    pass
            for name in ("home_showcase", "bottom_bar_wrap"):
                widget = getattr(self, name, None)
                if widget is not None:
                    try:
                        widget.show()
                    except Exception:
                        pass
            search_wrap = getattr(self, "search_wrap", None)
            if search_wrap is not None:
                try:
                    search_wrap.setVisible(getattr(self, "_current_section_kind", "") != "settings")
                except Exception:
                    pass

    def _refresh_layout_root_after_switch(self) -> None:
        """Re-activate root layout and clear stale backing-store pixels after a switch."""
        self._apply_layout_chrome_visibility(self._layout_preset)
        central = self.centralWidget() if hasattr(self, "centralWidget") else None
        if central is not None:
            try:
                layout = central.layout()
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
            except Exception:
                pass
            try:
                central.update()
            except Exception:
                pass
        try:
            self.update()
        except Exception:
            pass

    def _repolish_style_shell(self, preset: str) -> None:
        """Targeted unpolish/polish on chrome/root containers only (never track rows)."""
        central = self.centralWidget() if hasattr(self, "centralWidget") else None
        for root in (self, central, getattr(self, "central_root", None)):
            if root is None:
                continue
            try:
                if root.property("layoutPreset") != preset:
                    root.setProperty("layoutPreset", preset)
            except Exception:
                pass
        pb = getattr(self, "player_bar", None)
        pb_host = getattr(pb, "_layout_host", None) if pb is not None else None
        cs = getattr(self, "classic_sidebar", None)
        qp = getattr(self, "queue_panel", None)
        roots = [
            self, central, getattr(self, "central_root", None), getattr(self, "body", None),
            pb, pb_host, getattr(self, "bottom_bar_wrap", None), getattr(self, "sidebar", None),
            getattr(self, "search_wrap", None), getattr(self, "classic_topbar", None), cs,
            getattr(self, "classic_home", None), getattr(self, "home_showcase", None),
            getattr(self, "home_scroll", None), getattr(self, "library_page", None),
            getattr(self, "playlists_page", None), getattr(self, "settings_view", None),
            getattr(self, "queue_drawer", None), getattr(self, "queue_panel", None),
            getattr(self, "lyrics_drawer", None), getattr(self, "track_list", None),
        ]
        if cs is not None:
            roots.extend([
                getattr(cs, "queue_scroll", None),
                getattr(getattr(cs, "queue_scroll", None), "viewport", lambda: None)(),
                getattr(cs, "queue_content", None),
            ])
        if qp is not None:
            try:
                roots.extend([qp.list, qp.list.viewport()])
            except Exception:
                pass
        seen: set[int] = set()
        for widget in roots:
            if widget is None or id(widget) in seen:
                continue
            seen.add(id(widget))
            try:
                style = widget.style()
                style.unpolish(widget)
                style.polish(widget)
                widget.update()
            except Exception:
                pass

    def _sync_classic_sidebar_queue(self) -> None:
        sb = getattr(self, "classic_sidebar", None)
        if sb is None:
            return
        try:
            qitems = self.playback.queue.ordered_items()
            current = int(self.playback.queue.current_index)
        except Exception:
            return
        existing = list(getattr(sb, "_queue_items", []) or [])

        def _sig(items) -> list[tuple]:
            return [
                (str(getattr(it, "track_id", "")), str(getattr(it, "title", "")),
                 str(getattr(it, "artist", "")), int(getattr(it, "duration_sec", 0) or 0))
                for it in items
            ]

        if _sig(qitems) == _sig(existing):
            if int(getattr(sb, "_current_pos", -1)) != current:
                try:
                    sb.set_current(current)
                except Exception:
                    pass
            return
        try:
            sb.set_queue(qitems, current)
        except Exception:
            pass

    # --------------------------------------------------------------- theming

    def _classic_playlist_cover(self, row: dict):
        return self.cover_cache.card_pixmap(row, size=144, radius=4)

    def refresh_theme(self) -> None:
        try:
            self._search_icon_action.setIcon(icon("search", 18, PALETTE["icon_idle"]))
            self.search_btn.setIcon(icon("close", 18, PALETTE["icon_idle"]))
        except Exception:
            pass
        self.update()
        try:
            self.centralWidget().update()
        except Exception:
            pass

    def apply_theme(self, theme_id: str) -> str:
        """Switch color scheme atomically, preserving page/scroll/playback/equalizer/background.

        Cached QSS is applied exactly once to this root window while updates are
        suspended; only custom-painted widgets are refreshed via ``refresh_theme``.
        Persistence (SQLite/config) is deferred to the next event-loop tick.
        """
        t_total = time.perf_counter()
        t_snapshot = time.perf_counter()
        snapshot = self._capture_style_switch_state()
        snapshot_ms = (time.perf_counter() - t_snapshot) * 1000.0
        timings: dict = {}
        applied = self._current_theme_id
        self.setUpdatesEnabled(False)
        try:
            bg_active = bool(getattr(self, "background_widget", None) and self.background_widget.has_media())
            applied = apply_app_theme(
                self.app,
                theme_id,
                background_active=bg_active,
                layout_preset=self._layout_preset,
                target_window=self,
                timings=timings,
            )
            self._current_theme_id = applied
            try:
                self.setProperty("themeId", applied)
                central = self.centralWidget()
                if central is not None:
                    central.setProperty("themeId", applied)
            except Exception:
                pass
            t_shell = time.perf_counter()
            self._repolish_style_shell(self._layout_preset)
            shell_ms = (time.perf_counter() - t_shell) * 1000.0
            t_opacity = time.perf_counter()
            self._apply_classic_panel_opacity()
            opacity_ms = (time.perf_counter() - t_opacity) * 1000.0
            self._schedule_style_persist(theme_id=applied)
        finally:
            self.setUpdatesEnabled(True)
            self._restore_style_switch_state(snapshot)
            self._schedule_delayed_style_restore(snapshot)
            self.update()
        total_ms = (time.perf_counter() - t_total) * 1000.0
        log.info(
            "Тема оформления применена: %s | timing: total=%.1fms snapshot=%.1fms palette=%.1fms "
            "qss_lookup=%.1fms setStyleSheet=%.1fms custom_widgets=%.1fms (%d widgets) "
            "shell=%.1fms opacity=%.1fms",
            applied,
            total_ms,
            snapshot_ms,
            float(timings.get("palette_ms", 0.0)),
            float(timings.get("qss_ms", 0.0)),
            float(timings.get("setStyleSheet_ms", 0.0)),
            float(timings.get("widgets_ms", 0.0)),
            int(timings.get("custom_widgets", 0)),
            shell_ms if "shell_ms" in locals() else 0.0,
            opacity_ms if "opacity_ms" in locals() else 0.0,
        )
        return applied

    # ------------------------------------------------------------- language

    def refresh_language(self) -> None:
        self.setWindowTitle(t("app.title"))
        for widget in (
            self.sidebar, self.settings_view, self.player_bar, self.equalizer_popup,
            self.classic_topbar, self.classic_sidebar, self.classic_home,
        ):
            fn = getattr(widget, "refresh_language", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        self._refresh_classic_source_label()
        self.settings_view.refresh_autostart_state()
        self.search_edit.setPlaceholderText(t("main.search_placeholder"))
        self.search_btn.setToolTip(t("main.search_clear"))
        if getattr(self, "_section_title_key", ""):
            self.section_title.setText(t(self._section_title_key))
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.refresh_language()
            except Exception:
                pass
        self.update()

    def apply_language(self, language: str) -> str:
        applied = self._current_language
        # Atomic repaint: language refresh touches the whole widget tree.
        self.setUpdatesEnabled(False)
        try:
            applied = apply_ui_language(self.app, language)
            self._current_language = applied
            self.refresh_language()
            try:
                self.state_repo.set_app_setting("language", applied)
            except Exception:
                pass
            cfg = getattr(self, "config", None)
            if cfg is not None:
                try:
                    cfg.language = applied
                    save_config(cfg)
                except Exception:
                    log.warning("Не удалось сохранить язык интерфейса", exc_info=True)
        finally:
            self.setUpdatesEnabled(True)
            self.update()
        log.info("Язык интерфейса применён: %s", applied)
        return applied

    # -------------------------------------------------------- layout preset

    def _load_layout_preset_state(self) -> None:
        if self.config is not None:
            raw = getattr(self.config, "layout_preset", LAYOUT_ISLANDS)
        else:
            raw = self._config_attr("layout_preset", LAYOUT_ISLANDS)
        self.apply_layout_preset(normalize_layout_preset(raw), persist=False)

    def apply_layout_preset(self, preset: str | None = None, *, persist: bool = True) -> str:
        """Switch between islands and Meridius Classic atomically without rebuilding lists/covers."""
        target = normalize_layout_preset(preset)
        classic = target == LAYOUT_CLASSIC
        snapshot = self._capture_style_switch_state()
        self.setUpdatesEnabled(False)
        try:
            self._layout_preset = target
            for root in (self, self.centralWidget(), getattr(self, "central_root", None)):
                if root is not None:
                    try:
                        root.setProperty("layoutPreset", target)
                    except Exception:
                        pass
            try:
                self.settings_view.set_current_layout_preset(target)
            except Exception:
                pass

            central = self.centralWidget()
            root = central.layout() if central is not None else None
            if root is not None:
                try:
                    idx = root.indexOf(self.classic_topbar)
                    if classic and idx < 0:
                        root.insertWidget(0, self.classic_topbar)
                    elif not classic and idx >= 0:
                        root.removeWidget(self.classic_topbar)
                except Exception:
                    pass

            # Reset mode-specific visibility, chrome and overlay wrappers explicitly.
            self._apply_layout_chrome_visibility(target)

            # Bottom clearance is only needed for the floating islands overlay.
            try:
                self.track_list.set_bottom_clearance(0 if classic else BOTTOM_OVERLAY_CLEARANCE)
            except Exception:
                pass

            # Re-arrange the existing player widgets (same controls/signals/state).
            try:
                self.player_bar.set_layout_mode(target)
            except Exception:
                log.warning("Не удалось перестроить панель плеера для раскладки %s", target, exc_info=True)
            self._refresh_player_cover()

            if classic:
                # Data/widgets stay alive: only sync lightweight state, never rebuild lists/cards/tiles.
                try:
                    self.classic_sidebar.set_active(self._current_section_kind)
                    self.classic_sidebar.set_profile(self._classic_profile)
                    self._sync_classic_sidebar_queue()
                    self._refresh_classic_source_label()
                    self.classic_home.set_mix_filters(self.current_mix_settings())
                    self.classic_home.set_mix_playing(self._is_mix_playing())
                except Exception:
                    pass

            bg_active = bool(getattr(self, "background_widget", None) and self.background_widget.has_media())
            try:
                apply_app_theme(
                    self.app,
                    self._current_theme_id or current_theme_id(),
                    background_active=bg_active,
                    layout_preset=target,
                    target_window=self,
                )
                self._current_theme_id = current_theme_id()
            except Exception:
                log.warning("Не удалось применить QSS раскладки %s", target, exc_info=True)
            try:
                self.classic_topbar.refresh_theme()
                self.classic_sidebar.refresh_theme()
                self.classic_home.refresh_theme()
            except Exception:
                pass
            self._sync_classic_settings_button(animated=False)
            self._repolish_style_shell(target)
            self._apply_classic_panel_opacity()

            # Raise/geometry for the active preset only.
            try:
                self._sync_bottom_overlay_geometry()
                if classic:
                    self.classic_topbar.raise_()
                    self.classic_sidebar.raise_()
                    self.player_bar.raise_()
                else:
                    self.sidebar.raise_()
                    self._raise_bottom_overlay()
            except Exception:
                pass
            self._update_classic_history_buttons()
            if persist:
                self._schedule_style_persist(layout_preset=target)
        finally:
            self.setUpdatesEnabled(True)
            self._restore_style_switch_state(snapshot)
            # Force layout recalculation + clean repaint of the root container so
            # no clipped/double island remnant remains in the backing store.
            self._refresh_layout_root_after_switch()
            self._schedule_delayed_style_restore(snapshot)
            self.update()
        log.info("Раскладка интерфейса применена: %s", target)
        return target

    # ------------------------------------------------- classic navigation

    def _on_profile_changed(self, profile) -> None:
        self._classic_profile = profile
        try:
            self.classic_sidebar.set_profile(profile)
        except Exception:
            pass
        try:
            uid = positive_user_id(getattr(profile, "user_id", None))
            if uid is not None and getattr(self, "vk_client", None) is not None:
                self.login_btn.setText(f"VK: id{uid}")
        except Exception:
            pass

    def _on_classic_nav_requested(self, kind: str) -> None:
        if kind in ("home", "vk_library", "discover", "playlists"):
            self.on_section_selected(kind, {"kind": kind})

    def _on_classic_search_requested(self, text: str) -> None:
        query = str(text or "").strip()
        if not query:
            self._clear_search()
            return
        self.search_edit.blockSignals(True)
        self.search_edit.setText(query)
        self.search_edit.blockSignals(False)
        self._set_classic_source("search", query)
        self.search_tracks()

    def _set_classic_source(self, mode: str, value: str = "") -> None:
        self._classic_source_mode = mode
        self._classic_source_value = str(value or "")
        self._refresh_classic_source_label()

    def _refresh_classic_source_label(self) -> None:
        if not hasattr(self, "classic_sidebar"):
            return
        if self._classic_source_mode == "search":
            if self._classic_source_value:
                text = t("classic.source.search").format(q=self._classic_source_value)
            else:
                text = t("classic.source.default")
        elif self._classic_source_mode == "text":
            text = self._classic_source_value or t("classic.source.default")
        else:
            text = t("classic.source.default")
        self.classic_sidebar.set_source(text)

    def _record_classic_history(self, kind: str) -> None:
        if self._classic_history_navigating:
            return
        if kind not in ("home", "vk_library", "discover", "playlists", "settings"):
            return
        hist = list(self._classic_history)
        if 0 <= self._classic_history_index < len(hist) - 1:
            hist = hist[: self._classic_history_index + 1]
        if not hist or hist[-1] != kind:
            hist.append(kind)
        self._classic_history = hist
        self._classic_history_index = len(hist) - 1
        self._update_classic_history_buttons()

    def _update_classic_history_buttons(self) -> None:
        if not hasattr(self, "classic_topbar"):
            return
        self.classic_topbar.set_history_state(
            self._classic_history_index > 0,
            self._classic_history_index < len(self._classic_history) - 1,
        )

    def _classic_history_back(self) -> None:
        if self._classic_history_index <= 0:
            return
        self._classic_history_index -= 1
        kind = self._classic_history[self._classic_history_index]
        self._classic_history_navigating = True
        try:
            self.on_section_selected(kind, {"kind": kind})
        finally:
            self._classic_history_navigating = False
        self._update_classic_history_buttons()

    def _classic_history_forward(self) -> None:
        if self._classic_history_index >= len(self._classic_history) - 1:
            return
        self._classic_history_index += 1
        kind = self._classic_history[self._classic_history_index]
        self._classic_history_navigating = True
        try:
            self.on_section_selected(kind, {"kind": kind})
        finally:
            self._classic_history_navigating = False
        self._update_classic_history_buttons()

    def open_settings_from_classic(self) -> None:
        self.on_section_selected("settings", {"kind": "settings"})

    def toggle_settings_from_classic(self) -> None:
        """Gear opens Settings; close cross returns to the remembered previous section."""
        if self._current_section_kind == "settings":
            self.close_settings_from_classic()
        else:
            self.open_settings_from_classic()

    def close_settings_from_classic(self) -> None:
        if self._current_section_kind != "settings":
            return
        target = self._classic_settings_return_kind
        if target not in ("home", "vk_library", "discover", "playlists"):
            target = "home"
        hist = self._classic_history
        idx = self._classic_history_index
        if 0 < idx < len(hist) and hist[idx - 1] == target:
            self._classic_history_back()
        else:
            self.on_section_selected(target, {"kind": target})

    def _sync_classic_settings_button(self, *, animated: bool = True) -> None:
        topbar = getattr(self, "classic_topbar", None)
        if topbar is None:
            return
        try:
            topbar.set_settings_open(
                getattr(self, "_current_section_kind", "") == "settings",
                animated=animated,
            )
        except Exception:
            pass

    def _refresh_player_cover(self) -> None:
        try:
            size = self.player_bar.cover_size()
            radius = self.player_bar.cover_radius()
            tid = self._current_track_id or ""
            cover_url = self._track_covers.get(tid)
            if cover_url and self.player_bar.isVisible():
                pix = self.cover_cache.get(cover_url, size=size, radius=radius, seed=tid or "cur")
                self.player_bar.cover.setPixmap(pix)
            elif tid:
                self.player_bar.set_track(
                    self.player_bar.title.text(), self.player_bar.subtitle.text(), tid
                )
        except RuntimeError:
            pass

    # ------------------------------------------------------ background media

    def _config_attr(self, name: str, default):
        cfg = getattr(self, "config", None)
        if cfg is not None and hasattr(cfg, name):
            return getattr(cfg, name)
        try:
            value = self.state_repo.get_app_setting(name, default)
            return value if value is not None else default
        except Exception:
            return default

    def _persist_background_state(self) -> None:
        try:
            self.state_repo.set_app_setting("background_path", self._current_background_path)
            self.state_repo.set_app_setting("background_dimming", int(self._background_dimming))
            self.state_repo.set_app_setting("background_autopause", bool(self._background_autopause))
        except Exception:
            pass
        cfg = getattr(self, "config", None)
        if cfg is not None:
            try:
                cfg.background_path = self._current_background_path
                cfg.background_dimming = int(self._background_dimming)
                cfg.background_autopause = bool(self._background_autopause)
                save_config(cfg)
            except Exception:
                log.warning("Не удалось сохранить настройки фона окна", exc_info=True)

    def _apply_classic_panel_opacity(self) -> None:
        """Make classic sidebar/queue and right-side drawers opaque over video/GIF.

        Other presets keep their original translucent QSS surface; switching back
        to islands restores the previous widget palette/autofill state.
        """
        classic = getattr(self, "_layout_preset", LAYOUT_ISLANDS) == LAYOUT_CLASSIC
        sidebar = getattr(self, "classic_sidebar", None)
        if sidebar is not None:
            try:
                if classic:
                    sidebar.apply_opaque_backgrounds()
                else:
                    sidebar.restore_opaque_backgrounds()
            except Exception:
                pass
        widgets: list[QWidget] = []
        for name in ("queue_drawer", "queue_panel", "lyrics_drawer", "lyrics_view"):
            widget = getattr(self, name, None)
            if widget is not None:
                widgets.append(widget)
        queue_panel = getattr(self, "queue_panel", None)
        if queue_panel is not None:
            try:
                widgets.extend([queue_panel.list, queue_panel.list.viewport()])
            except Exception:
                pass
        lyrics_view = getattr(self, "lyrics_view", None)
        if lyrics_view is not None:
            try:
                widgets.append(lyrics_view.viewport())
            except Exception:
                pass
        surface = PALETTE.get("surface", "#18181B")
        for widget in widgets:
            if classic:
                make_widget_background_opaque(widget, surface)
            else:
                restore_widget_background(widget)

    def _apply_background_style(self, active: bool) -> None:
        if self.app is None:
            return
        snapshot = self._capture_style_switch_state()
        self.setUpdatesEnabled(False)
        try:
            try:
                apply_app_theme(
                    self.app,
                    self._current_theme_id,
                    background_active=bool(active),
                    layout_preset=self._layout_preset,
                    target_window=self,
                )
            except Exception:
                log.warning("Не удалось обновить QSS фона окна", exc_info=True)
            self._repolish_style_shell(self._layout_preset)
            self._apply_classic_panel_opacity()
        finally:
            self.setUpdatesEnabled(True)
            self._restore_style_switch_state(snapshot)
            self._schedule_delayed_style_restore(snapshot)

    def _sync_background_geometry(self) -> None:
        bw = getattr(self, "background_widget", None)
        central = self.centralWidget() if hasattr(self, "centralWidget") else None
        if bw is None or central is None:
            return
        bw.setGeometry(central.rect())
        bw.lower()

    # ----------------------------------------------------- bottom bar overlay

    def _raise_bottom_overlay(self) -> None:
        """Keep the float bar above every page/drawer, but below dialogs/popup."""
        wrap = getattr(self, "bottom_bar_wrap", None)
        bar = getattr(self, "player_bar", None)
        if self._layout_preset != LAYOUT_CLASSIC and wrap is not None:
            try:
                if not wrap.isHidden():
                    wrap.raise_()
            except RuntimeError:
                pass
        if bar is not None:
            try:
                bar.raise_()
            except RuntimeError:
                pass

    def _sync_bottom_overlay_geometry(self) -> None:
        """Position the floating bar and its mouse-transparent wrapper."""
        central = self.centralWidget() if hasattr(self, "centralWidget") else None
        wrap = getattr(self, "bottom_bar_wrap", None)
        bar = getattr(self, "player_bar", None)
        if central is None or wrap is None or bar is None:
            return
        width = max(0, int(central.width()))
        height = max(0, int(central.height()))
        if self._layout_preset == LAYOUT_CLASSIC:
            # Classic uses only the flat full-width bar; the islands overlay wrapper stays hidden.
            try:
                wrap.hide()
            except Exception:
                pass
            bar_h = max(1, min(height, int(bar.height()) or 60))
            bar_y = max(0, height - bar_h)
            wrap.setGeometry(0, bar_y, width, bar_h)
            bar.setGeometry(0, bar_y, width, bar_h)
            try:
                bar.show()
            except Exception:
                pass
            self._raise_bottom_overlay()
            return
        try:
            if not wrap.isVisible():
                wrap.show()
        except Exception:
            pass
        bar_h = int(PLAYER_BAR_HEIGHT)

        wrap_h = bar_h + BOTTOM_OVERLAY_TOP_GAP + BOTTOM_OVERLAY_BOTTOM_MARGIN
        wrap_y = max(0, height - wrap_h)
        wrap.setGeometry(0, wrap_y, width, wrap_h)

        avail_w = max(0, width - 2 * BOTTOM_OVERLAY_SIDE_MARGIN)
        max_w = int(bar.maximumWidth())
        if max_w <= 0 or max_w > 16777215:
            max_w = avail_w
        bar_w = max(0, min(avail_w, max_w))
        bar_x = BOTTOM_OVERLAY_SIDE_MARGIN + max(0, (avail_w - bar_w) // 2)
        bar_y = max(0, height - BOTTOM_OVERLAY_BOTTOM_MARGIN - bar_h)
        bar.setGeometry(bar_x, bar_y, bar_w, bar_h)
        self._raise_bottom_overlay()

    def _sync_background_pause(self) -> None:
        bw = getattr(self, "background_widget", None)
        if bw is None:
            return
        inactive = bool(self.isMinimized() or self.isHidden() or not self.isVisible())
        bw.set_window_paused(inactive)

    def _load_background_state(self) -> None:
        raw_path = str(self._config_attr("background_path", "") or "")
        dim = snap_dimming(self._config_attr("background_dimming", 55))
        auto = bool(self._config_attr("background_autopause", True))
        self._background_dimming = dim
        self._background_autopause = auto
        self.background_widget.set_dimming(dim)
        self.background_widget.set_autopause(auto)
        self.settings_view.set_background_state(raw_path, dim, auto)
        self._pending_startup_background_path = ""
        if raw_path:
            try:
                valid = Path(raw_path).expanduser().is_file()
            except OSError:
                valid = False
            if valid:
                # Do not create the native video HWND / start mpv while the main
                # window is still hidden: activate the overlay on first show.
                self._pending_startup_background_path = raw_path
                self._current_background_path = raw_path
                self._sync_background_geometry()
                self._apply_background_style(True)
                self._sync_background_pause()
                self._persist_background_state()
                return
            log.info("Сохранённый фон окна недоступен — сброшен на цвет темы")
            self._current_background_path = ""
            self.settings_view.set_background_path("")
            self._persist_background_state()
        self._apply_background_style(False)
        self._persist_background_state()

    def _start_pending_background_media(self) -> None:
        """Start saved background media only after MainWindow is actually shown."""
        raw = str(getattr(self, "_pending_startup_background_path", "") or "")
        if not raw:
            return
        self._pending_startup_background_path = ""
        try:
            valid = Path(raw).expanduser().is_file()
        except OSError:
            valid = False
        if not valid:
            self._on_background_media_failed("missing")
            return
        if not self.background_widget.set_media(raw):
            self._on_background_media_failed("invalid")
            return
        self._current_background_path = raw
        self._sync_background_geometry()
        self._sync_background_pause()

    def set_background_media(self, path: str) -> bool:
        raw = str(path or "").strip()
        self._pending_startup_background_path = ""
        if not raw:
            self.clear_background_media()
            return False
        if not self.background_widget.set_media(raw):
            self._on_background_media_failed("invalid")
            return False
        self._current_background_path = raw
        self._background_dimming = snap_dimming(self._background_dimming)
        self.background_widget.set_dimming(self._background_dimming)
        self.background_widget.set_autopause(self._background_autopause)
        self._sync_background_geometry()
        self._apply_background_style(True)
        self._sync_background_pause()
        self.settings_view.set_background_state(
            raw, self._background_dimming, self._background_autopause
        )
        self._persist_background_state()
        log.info("Фон окна установлен: %s", Path(raw).name)
        return True

    def clear_background_media(self) -> None:
        self._pending_startup_background_path = ""
        self.background_widget.clear_media()
        self._current_background_path = ""
        self._apply_background_style(False)
        self.settings_view.set_background_path("")
        self._persist_background_state()

    def _on_background_media_failed(self, reason: str = "invalid") -> None:
        if self._current_background_path:
            log.info("Фон окна недоступен или повреждён (%s) — сброшен на цвет темы", reason)
        self.clear_background_media()

    def set_background_dimming(self, value: int) -> None:
        snapped = snap_dimming(value)
        self._background_dimming = snapped
        self.background_widget.set_dimming(snapped)
        self.settings_view.set_background_dimming(snapped)
        self._persist_background_state()

    def set_background_autopause(self, enabled: bool) -> None:
        value = bool(enabled)
        self._background_autopause = value
        self.background_widget.set_autopause(value)
        self.settings_view.set_background_autopause(value)
        self._sync_background_pause()
        self._persist_background_state()

    def shutdown_background(self) -> None:
        bw = getattr(self, "background_widget", None)
        if bw is not None:
            try:
                bw.shutdown()
            except Exception:
                pass

    # ------------------------------------------------------------- equalizer

    def _load_equalizer_state(self) -> None:
        if self.config is not None:
            enabled = bool(getattr(self.config, "eq_enabled", False))
            raw_preset = getattr(self.config, "eq_preset", DEFAULT_PRESET_ID)
            raw_bands = getattr(self.config, "eq_bands", None)
            raw_user = getattr(self.config, "eq_user_presets", None)
        else:
            enabled = bool(self._config_attr("eq_enabled", False))
            raw_preset = self._config_attr("eq_preset", DEFAULT_PRESET_ID)
            raw_bands = self._config_attr("eq_bands", None)
            raw_user = self._config_attr("eq_user_presets", [])
        user_presets = normalize_user_presets(raw_user)
        preset = normalize_preset(raw_preset, user_presets=user_presets)
        if is_user_preset(preset) and user_preset_by_id(user_presets, preset) is None:
            preset = DEFAULT_PRESET_ID
            raw_bands = None
        # If bands are missing, use the saved preset's values.
        if raw_bands in (None, "", []):
            bands = [0] * 10 if preset == CUSTOM_PRESET_ID else bands_for_preset(preset, user_presets=user_presets)
        else:
            bands = normalize_bands(raw_bands)
        self._eq_user_presets = user_presets
        self._eq_enabled = enabled
        self._eq_preset = preset
        self._eq_bands = bands
        self._apply_equalizer_to_player()
        self._persist_equalizer_state()
        self._sync_equalizer_views()

    def _apply_equalizer_to_player(self) -> None:
        player = getattr(self.playback, "player", None)
        setter = getattr(player, "set_equalizer", None)
        if callable(setter):
            try:
                setter(bool(self._eq_enabled), list(self._eq_bands))
            except Exception:
                log.warning("Не удалось применить эквалайзер к плееру", exc_info=True)

    def _persist_equalizer_state(self) -> None:
        user_presets = clone_user_presets(self._eq_user_presets)
        try:
            self.state_repo.set_app_setting("eq_enabled", bool(self._eq_enabled))
            self.state_repo.set_app_setting("eq_preset", str(self._eq_preset))
            self.state_repo.set_app_setting("eq_bands", list(self._eq_bands))
            self.state_repo.set_app_setting("eq_user_presets", user_presets)
        except Exception:
            pass
        cfg = getattr(self, "config", None)
        if cfg is not None:
            try:
                cfg.eq_enabled = bool(self._eq_enabled)
                cfg.eq_preset = str(self._eq_preset)
                cfg.eq_bands = list(self._eq_bands)
                cfg.eq_user_presets = clone_user_presets(user_presets)
                save_config(cfg)
            except Exception:
                log.warning("Не удалось сохранить настройки эквалайзера", exc_info=True)

    def _sync_equalizer_views(self) -> None:
        """Push the single equalizer state/user presets to popup + Settings card."""
        user_presets = clone_user_presets(self._eq_user_presets)
        self.equalizer_popup.set_user_presets(user_presets)
        self.equalizer_popup.set_state(
            self._eq_enabled, self._eq_preset, list(self._eq_bands), emit=False
        )
        try:
            self.settings_view.set_equalizer_user_presets(user_presets)
            self.settings_view.set_equalizer_state(
                self._eq_enabled, self._eq_preset, list(self._eq_bands)
            )
        except Exception:
            log.warning("Не удалось обновить встроенную карточку эквалайзера", exc_info=True)
        self._sync_equalizer_button()

    def _sync_equalizer_button(self) -> None:
        btn = getattr(self.player_bar, "equalizer_btn", None)
        if btn is None:
            return
        checked = bool(self.equalizer_popup.isVisible() or self._eq_enabled)
        btn.blockSignals(True)
        btn.setChecked(checked)
        btn.blockSignals(False)
        try:
            btn._refresh_icon()
        except Exception:
            pass

    def _on_equalizer_visibility_changed(self, _visible: bool) -> None:
        self._sync_equalizer_button()

    def _toggle_equalizer_popup(self) -> None:
        anchor = self.player_bar.equalizer_btn
        self.equalizer_popup.toggle_above(anchor)
        self._sync_equalizer_button()

    def _on_equalizer_state_changed(self, enabled: bool, preset: str, bands: object) -> None:
        normalized_preset = normalize_preset(preset, user_presets=self._eq_user_presets)
        if is_user_preset(normalized_preset) and user_preset_by_id(self._eq_user_presets, normalized_preset) is None:
            normalized_preset = DEFAULT_PRESET_ID
        self._eq_enabled = bool(enabled)
        self._eq_preset = normalized_preset
        self._eq_bands = normalize_bands(bands if isinstance(bands, (list, tuple)) else [])
        self._apply_equalizer_to_player()
        self._persist_equalizer_state()
        self._sync_equalizer_views()

    def _on_equalizer_preset_save_requested(self, name: str, bands: object) -> None:
        updated, preset = upsert_user_preset(
            self._eq_user_presets,
            name,
            normalize_bands(bands if isinstance(bands, (list, tuple)) else self._eq_bands),
        )
        self._eq_user_presets = updated
        self._eq_preset = str(preset["id"])
        self._eq_bands = normalize_bands(preset["bands"])
        self._apply_equalizer_to_player()
        self._persist_equalizer_state()
        self._sync_equalizer_views()
        log.info("Пользовательский пресет эквалайзера сохранён: %s", preset["name"])

    def _on_equalizer_preset_delete_requested(self, preset_id: str) -> None:
        pid = str(preset_id or "")
        if not is_user_preset(pid):
            return
        updated = remove_user_preset(self._eq_user_presets, pid)
        if len(updated) == len(self._eq_user_presets):
            return
        self._eq_user_presets = updated
        if self._eq_preset == pid:
            self._eq_preset = DEFAULT_PRESET_ID
            self._eq_bands = [0] * 10
            self._apply_equalizer_to_player()
        self._persist_equalizer_state()
        self._sync_equalizer_views()
        log.info("Пользовательский пресет эквалайзера удалён: %s", pid)

    # ------------------------------------------------------------------ wiring

    @staticmethod
    def _tool_strip(buttons: list[QPushButton], *, parent: QWidget | None = None) -> QScrollArea:
        """Compact horizontal action strip that never forces the column wider."""
        strip = QScrollArea(parent)
        strip.setObjectName("ToolStrip")
        strip.setFrameShape(QFrame.Shape.NoFrame)
        strip.setWidgetResizable(True)
        strip.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        strip.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        strip.setFixedHeight(34)
        strip.setMinimumWidth(0)
        inner = QWidget(strip)
        inner.setObjectName("ToolStripContent")
        row = QHBoxLayout(inner)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        for btn in buttons:
            row.addWidget(btn)
        row.addStretch(1)
        strip.setWidget(inner)
        return strip

    def _bind(self) -> None:
        self.add_files_btn.clicked.connect(self.add_files)
        self.refresh_btn.clicked.connect(self.reload_library)
        self.clear_queue_btn.clicked.connect(self._clear_queue)
        self.download_btn.clicked.connect(self.download_selected)
        self.download_all_btn.clicked.connect(self.download_current_list)
        self.clear_cache_btn.clicked.connect(lambda: self.clear_cache(confirm=True))

        self.login_btn.clicked.connect(self.open_settings_auth)
        self.logout_btn.clicked.connect(self.logout_vk)
        self.load_playlists_btn.clicked.connect(lambda: self.load_playlists(activate=True))
        self.search_btn.clicked.connect(self._clear_search)
        self.search_edit.returnPressed.connect(self.search_tracks)
        self.sidebar.section_selected.connect(self.on_section_selected)
        self.classic_topbar.back_clicked.connect(self._classic_history_back)
        self.classic_topbar.forward_clicked.connect(self._classic_history_forward)
        self.classic_topbar.settings_clicked.connect(self.toggle_settings_from_classic)
        self.classic_sidebar.nav_requested.connect(self._on_classic_nav_requested)
        self.classic_sidebar.search_requested.connect(self._on_classic_search_requested)
        self.classic_sidebar.queue_item_activated.connect(self._on_queue_item_activated)
        self.classic_home.collection_activated.connect(self._open_collection)
        self.classic_home.playlist_activated.connect(self.open_playlist_preview)
        self.classic_home.mix_play_requested.connect(self.on_mix_hero_clicked)
        self.classic_home.mix_settings_requested.connect(self.open_mix_settings)
        self.search_edit.textChanged.connect(self.classic_sidebar.set_search_text)

        self.carousel.playlist_activated.connect(self.open_playlist_preview)
        self.carousel.playlist_play_requested.connect(self._play_playlist)

        collections_car = self.home_showcase.collections_carousel
        collections_car.playlist_activated.connect(self._open_collection)
        collections_car.playlist_play_requested.connect(self._play_collection)

        self.playlists_page.playlist_activated.connect(self.open_playlist_preview)
        self.playlists_page.playlist_play_requested.connect(self._play_playlist)

        self.home_showcase.mix_play_requested.connect(self.on_mix_hero_clicked)
        self.home_showcase.mix_mood_changed.connect(self.on_mix_mood_changed)
        self.home_showcase.mix_settings_requested.connect(self.open_mix_settings)

        for tl in [self.track_list] + self.home_showcase.all_track_lists():
            self._wire_track_list(tl)

        self.queue_panel.set_library_checker(self.library_service.is_in_my_music)
        self.queue_panel.item_activated.connect(self._on_queue_item_activated)
        self.queue_panel.library_toggle_requested.connect(self._toggle_row_in_library)
        self.queue_panel.list.reordered.connect(self.playback.reorder_queue)

        self.player_bar.play_toggled.connect(self._on_play_button)
        self.player_bar.next_clicked.connect(lambda: self.playback.next(manual=True))
        self.player_bar.prev_clicked.connect(lambda: self.playback.prev(manual=True))
        self.player_bar.seek_requested.connect(self.playback.seek_ms)
        self.player_bar.volume_changed.connect(self._on_user_volume_changed)
        self.player_bar.shuffle_toggled.connect(self.playback.set_shuffle)
        self.player_bar.repeat_changed.connect(self.playback.set_repeat_mode)
        self.player_bar.equalizer_clicked.connect(self._toggle_equalizer_popup)
        self.player_bar.queue_toggled.connect(self._on_queue_toggled)
        self.player_bar.library_toggle_requested.connect(self._toggle_current_in_library)

        self.settings_view.login_requested.connect(self._start_settings_login)
        self.settings_view.browser_login_requested.connect(self._start_browser_login)
        self.settings_view.browser_login_cancel_requested.connect(self._cancel_browser_login)
        self.settings_view.captcha_key_submitted.connect(self._submit_settings_captcha)
        self.settings_view.logout_requested.connect(self.logout_vk)
        self.settings_view.refresh_library_requested.connect(self._refresh_library_from_settings)
        self.settings_view.clear_cache_requested.connect(self._clear_cache_from_settings)
        self.settings_view.theme_selected.connect(self.apply_theme)
        self.settings_view.language_selected.connect(self.apply_language)
        self.settings_view.background_path_selected.connect(self.set_background_media)
        self.settings_view.background_cleared.connect(self.clear_background_media)
        self.settings_view.background_dimming_changed.connect(self.set_background_dimming)
        self.settings_view.background_autopause_changed.connect(self.set_background_autopause)
        self.settings_view.layout_preset_selected.connect(self.apply_layout_preset)
        self.settings_view.profile_changed.connect(self._on_profile_changed)
        self.settings_view.equalizer_state_changed.connect(self._on_equalizer_state_changed)
        self.settings_view.equalizer_preset_save_requested.connect(self._on_equalizer_preset_save_requested)
        self.settings_view.equalizer_preset_delete_requested.connect(self._on_equalizer_preset_delete_requested)

        self.playback.queue_changed.connect(self._on_queue_changed)
        self.playback.track_changed.connect(self._on_track_changed)
        self.playback.status_changed.connect(self._on_playback_status)

        self.playback.player.position_ms_changed.connect(self.player_bar.set_position)
        self.playback.player.duration_ms_changed.connect(self.player_bar.set_duration)
        # Single source of truth for top bar + track rows: controller playback state.
        self.playback.playing_changed.connect(self.player_bar.set_playing)
        self.playback.playing_changed.connect(self._on_playing_changed)
        self.playback.player.volume_changed.connect(self._on_player_volume_changed)

    def _wire_track_list(self, tl: TrackListWidget) -> None:
        tl.set_equalizer_animator(self.eq_animator)
        tl.set_library_checker(self.library_service.is_in_my_music)
        tl.track_activated.connect(lambda index, tl=tl: self._play_from_list(tl, index))
        tl.play_next_requested.connect(lambda index, tl=tl: self._list_play_next(tl, index))
        tl.add_to_queue_requested.connect(lambda index, tl=tl: self._list_add_to_end(tl, index))
        tl.library_toggle_requested.connect(lambda index, tl=tl: self._toggle_row_in_library(tl, index))
        tl.download_requested.connect(lambda index, tl=tl: self._download_row(tl.row_at(index)))
        tl.play_toggle_requested.connect(self._on_list_play_toggle)

    # -------------------------------------------------------------- page state

    def _switch_to_library_page(self) -> None:
        self.search_wrap.setVisible(True)
        if self.pages.currentWidget() is not self.library_page:
            self.pages.setCurrentWidget(self.library_page)
        fade_in_widget(self.library_page)
        self._raise_bottom_overlay()
        QTimer.singleShot(0, self._refresh_animation_states)

    def _switch_to_playlists_page(self) -> None:
        self.search_wrap.setVisible(True)
        if self.pages.currentWidget() is not self.playlists_page:
            self.pages.setCurrentWidget(self.playlists_page)
        fade_in_widget(self.playlists_page)
        self._raise_bottom_overlay()

    def on_section_selected(self, kind: str, payload: dict) -> None:
        if kind == "settings" and self._current_section_kind in ("home", "vk_library", "discover", "playlists"):
            self._classic_settings_return_kind = self._current_section_kind
        if self.sidebar.active != kind and kind in ("home", "vk_library", "discover", "playlists", "settings"):
            self.sidebar.select(kind, animate=True)

        # Invalidate any still-running track-page fetch from a previous tab.
        self._track_page_req += 1

        if kind == "settings":
            self.search_wrap.setVisible(False)
            if self.pages.currentWidget() is not self.settings_view:
                self.pages.setCurrentWidget(self.settings_view)
            self.settings_view.refresh_account_state()
            self.settings_view.refresh_cache_info()
            self.settings_view.refresh_autostart_state()
            fade_in_widget(self.settings_view)
        elif kind == "home":
            self.search_wrap.setVisible(True)
            if self.pages.currentWidget() is not self.home_scroll:
                self.pages.setCurrentWidget(self.home_scroll)
            fade_in_widget(self.home_scroll.widget() or self.home_showcase)
            self.refresh_home(force=False)
        elif kind == "vk_library":
            self._switch_to_library_page()
            self._section_title_key = "main.my_music"
            self.section_title.setText(t("main.my_music"))
            self._set_classic_source("default")
            self.load_my_music(activate=False)
        elif kind == "discover":
            self._switch_to_library_page()
            self._section_title_key = "main.explore"
            self.section_title.setText(t("main.explore"))
            self._set_classic_source("text", t("main.explore"))
            self.load_discover()
        elif kind == "playlists":
            self._switch_to_playlists_page()
            self.load_playlists(activate=False)
        elif kind == "playlist":
            self.search_wrap.setVisible(True)
            self._load_playlist(payload)
        else:
            self.search_wrap.setVisible(True)

        self._current_section_kind = kind
        if self._layout_preset == LAYOUT_CLASSIC:
            self.search_wrap.setVisible(False)
        if kind in ("home", "vk_library", "discover", "playlists", "settings"):
            self._record_classic_history(kind)
        try:
            self.classic_sidebar.set_active(kind)
        except Exception:
            pass
        self._sync_classic_settings_button(animated=True)
        self._raise_bottom_overlay()
        self._refresh_animation_states()

    def _refresh_animation_states(self) -> None:
        self.eq_animator.refresh()
        self.home_showcase.hero.set_mix_playing(self._is_mix_playing())
        try:
            self.classic_home.set_mix_playing(self._is_mix_playing())
        except Exception:
            pass
        self.player_bar.refresh_animations()

    # ------------------------------------------------------------- window life

    def _window_is_active(self) -> bool:
        return self.isVisible() and not self.isMinimized() and not self.isHidden()

    def _sync_governor(self) -> None:
        active = self._window_is_active()
        GOVERNOR.set_window_active(active)
        if not active:
            self.eq_animator.stop_now()
            self.home_showcase.stop_animations()
            try:
                self.classic_home.stop_animations()
            except Exception:
                pass
            self.player_bar.stop_animations()
        else:
            self._refresh_animation_states()

    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if (
            event.key() == Qt.Key.Key_Escape
            and getattr(self, "_layout_preset", LAYOUT_ISLANDS) == LAYOUT_CLASSIC
            and getattr(self, "_current_section_kind", "") == "settings"
        ):
            self.close_settings_from_classic()
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_governor()
            self._sync_background_pause()
        super().changeEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._sync_background_geometry()
        self._sync_bottom_overlay_geometry()
        if self._layout_preset == LAYOUT_ISLANDS:
            try:
                if hasattr(self, "sidebar") and not self.sidebar.isHidden():
                    self.sidebar.raise_()
                if hasattr(self, "top_nav_island") and self.top_nav_island is not None and not self.top_nav_island.isHidden():
                    self.top_nav_island.raise_()
                self._raise_bottom_overlay()
            except Exception:
                pass
        else:
            # Never show/raise islands chrome while meridius_classic is active.
            for widget in (getattr(self, "top_nav_island", None), getattr(self, "top_nav_wrap", None)):
                if widget is not None and not widget.isHidden():
                    try:
                        widget.hide()
                    except Exception:
                        pass

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._sync_governor()
        self.eq_animator.stop_now()
        self.home_showcase.stop_animations()
        try:
            self.classic_home.stop_animations()
        except Exception:
            pass
        self.player_bar.stop_animations()
        self._sync_background_pause()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self._apply_layout_chrome_visibility(self._layout_preset)
        self._sync_governor()
        self._sync_background_geometry()
        self._start_pending_background_media()
        self._sync_bottom_overlay_geometry()
        self._refresh_layout_root_after_switch()
        self._sync_background_pause()
        QTimer.singleShot(0, self._refresh_animation_states)

    # ------------------------------------------------------------------ covers

    def _remember_covers(self, rows: list[dict] | None) -> None:
        if not rows:
            return
        if len(self._track_covers) > 4000:
            self._track_covers.clear()
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = r.get("id")
            url = r.get("cover_url")
            if rid and url:
                self._track_covers[str(rid)] = str(url)

    def _on_cover_ready(self, _url: str) -> None:
        if not self._cover_refresh_timer.isActive():
            self._cover_refresh_timer.start()

    def _refresh_visible_covers(self) -> None:
        try:
            if self.track_list.isVisibleTo(self):
                self.track_list.viewport().update()
            if self.home_showcase.isVisibleTo(self):
                self.home_showcase.refresh_covers()
                for tl in self.home_showcase.all_track_lists():
                    tl.viewport().update()
            if self.playlists_page.isVisibleTo(self):
                self.playlists_page.refresh_covers()
            if self.classic_home.isVisibleTo(self):
                self.classic_home.refresh_covers()
            if self.classic_sidebar.isVisibleTo(self):
                self.classic_sidebar.refresh_covers()
            self._refresh_player_cover()
        except RuntimeError:
            pass

    # ----------------------------------------------------------- showcase data

    def refresh_home(self, *, force: bool = True) -> None:
        now = time.monotonic()
        need_remote = self.vk_client is not None and (
            force or self._home_remote_ts is None or (now - self._home_remote_ts) > 90.0
        )
        if not force and not need_remote and self._home_loaded_once:
            return
        self._home_req_id += 1
        req = self._home_req_id
        client = self.vk_client
        if need_remote:
            self._home_remote_ts = now

        run_task(
            self.pool,
            self.showcase_service.load_local_home,
            on_result=lambda data, r=req: self._on_local_home(data, r),
            on_error=self._on_background_error,
        )
        if need_remote and client is not None:
            run_task(
                self.pool,
                self.showcase_service.load_remote_home,
                client,
                on_result=lambda data, r=req: self._on_remote_home(data, r),
                on_error=self._on_background_error,
            )

    def _on_local_home(self, data: dict, req: int) -> None:
        if req != self._home_req_id:
            return
        # Keep playlists from fresher playlist loads if already shown.
        self._apply_home_data(data)

    def _on_remote_home(self, data: dict, req: int) -> None:
        if req != self._home_req_id:
            return
        self._apply_home_data(data)
        self.eq_animator.refresh()

    def _remember_classic_playlists(self, playlists: list[dict]) -> None:
        self._classic_playlists = [dict(p) for p in (playlists or []) if isinstance(p, dict)]
        try:
            if not isinstance(getattr(self, "_home_data_cache", None), dict):
                self._home_data_cache = {"collections": [], "playlists": [], "recent": [], "new_tracks": []}
            self._home_data_cache["playlists"] = list(self._classic_playlists)
        except Exception:
            pass
        try:
            self.classic_home.set_playlists(self._classic_playlists)
        except Exception:
            pass

    def _apply_home_data(self, data: dict, *, classic_only: bool = False) -> None:
        self._home_loaded_once = True
        collections = list(data.get("collections") or [])
        playlists = list(data.get("playlists") or [])
        recent = list(data.get("recent") or [])
        new_tracks = list(data.get("new_tracks") or [])

        for col in collections:
            self._remember_covers(col.get("rows") or [])
        self._remember_covers(recent)
        self._remember_covers(new_tracks)

        self._home_data_cache = {
            "collections": collections,
            "playlists": playlists,
            "recent": recent,
            "new_tracks": new_tracks,
        }
        self._classic_collections = [dict(c) for c in collections if isinstance(c, dict)]
        self._classic_playlists = [dict(p) for p in playlists if isinstance(p, dict)]
        try:
            self.classic_home.set_collections(self._classic_collections)
            self.classic_home.set_playlists(self._classic_playlists)
        except Exception:
            pass
        if classic_only:
            return

        self.home_showcase.collections_carousel.set_playlists(collections)
        self.carousel.set_playlists(playlists)
        self.carousel_heading.setVisible(bool(playlists))
        self.playlists_page.set_playlists(playlists)
        self.home_showcase.recent_section.set_tracks(recent)
        self.home_showcase.new_section.set_tracks(new_tracks)
        self.home_showcase.set_playing_state(
            track_id=self._current_track_id,
            playing=self._playing,
            mix_playing=self._is_mix_playing(),
        )

    def _open_collection(self, col: dict) -> None:
        rows = list(col.get("rows") or [])
        # Real VK playlists/albums open in the VK-style preview modal; local smart
        # collections keep the full-page track list behaviour.
        if col.get("playlist") or str(col.get("id") or "").startswith("vkpl_"):
            payload = dict(col)
            pl = col.get("playlist")
            if isinstance(pl, dict):
                for k, v in pl.items():
                    if v is not None and not payload.get(k):
                        payload[k] = v
                payload.setdefault("kind", pl.get("kind"))
            payload["rows"] = rows
            self.open_playlist_preview(payload)
            return
        if not rows:
            self.status.showMessage("В подборке пока нет треков")
            return
        self._track_page_req += 1
        self._show_rows(rows, source_label=str(col.get("title") or "Подборка"), switch_to_list=True)

    def _play_collection(self, col: dict) -> None:
        rows = list(col.get("rows") or [])
        if not rows:
            self.status.showMessage("В подборке пока нет треков")
            return
        payload = col.get("playlist") if isinstance(col.get("playlist"), dict) else col
        playlist_context = None
        if str(payload.get("id") or "").startswith(("vkpl_", "vkb_")) or payload.get("vk_playlist_id"):
            ctx = self._playlist_context_from_payload(payload) or self._playlist_context_from_payload(col)
            playlist_context = f"playlist:{ctx[0]}:{ctx[1]}" if ctx else None
        self._play_rows_standard(rows, start_track_id=rows[0]["id"], playlist_context=playlist_context)

    # ------------------------------------------------------------------ VK / auth

    def _require_vk(self) -> bool:
        if self.vk_client is None:
            self.status.showMessage("Для этой функции нужен вход в VK — открыта вкладка «Настройки»")
            self.open_settings_auth()
            return False
        return True

    def open_settings_auth(self) -> None:
        if self.sidebar.active != "settings":
            self.sidebar.select("settings", animate=True)
        self.on_section_selected("settings", {"kind": "settings"})
        QTimer.singleShot(0, self.settings_view.focus_token_input)

    def login_vk(self) -> None:
        # Legacy entry point kept for compatibility: opens the inline Settings auth card.
        self.open_settings_auth()

    # ---------------------------------------------------- «Войти через сайт»

    def _cancel_browser_fallback(self) -> None:
        control = self._browser_fallback_control
        self._browser_fallback_control = None
        if control is not None:
            try:
                control.cancel()
            except Exception:
                pass

    def _stop_browser_login(self) -> None:
        self._browser_generation += 1
        try:
            self._browser_timeout_timer.stop()
        except Exception:
            pass
        self._browser_login_busy = False
        self._cancel_browser_fallback()
        try:
            self.settings_view.set_browser_waiting(False)
        except Exception:
            pass

    def _browser_login_active(self) -> bool:
        return bool(
            self._browser_login_busy
            or self._browser_timeout_timer.isActive()
            or getattr(self.settings_view, "_browser_waiting", False)
        )

    def _cancel_browser_login(self) -> None:
        if not self._browser_login_active():
            return
        self._stop_browser_login()
        self.settings_view.set_auth_status(
            "info",
            "Ожидание входа через сайт отменено. Временное окно закрыто. Можно нажать «Войти через сайт» ещё раз или вставить токен вручную.",
        )

    def _update_browser_diag(self, text: str) -> None:
        line = str(text or "").strip()
        if not line:
            return
        self._browser_diag_line_text = line
        try:
            self.settings_view.set_browser_diag(line)
        except Exception:
            pass
        if line != self._browser_diag_last_logged:
            self._browser_diag_last_logged = line
            log.info("Вход через сайт: %s", line)

    def _start_browser_login(self) -> None:
        self._stop_browser_login()
        self._browser_generation += 1
        gen = self._browser_generation
        self._browser_login_busy = True
        self._browser_diag_line_text = ""
        self._browser_diag_last_logged = ""
        try:
            self.settings_view.set_browser_diag("")
        except Exception:
            pass
        self.settings_view.hide_captcha_challenge()
        self.settings_view.set_browser_waiting(
            True,
            text="Открываем временное окно Chrome/Edge для входа на vk.ru…",
        )
        control = FallbackControl()
        self._browser_fallback_control = control
        self._browser_timeout_timer.start()
        run_task(
            self.pool,
            self._browser_login_worker,
            gen,
            control,
            float(self._browser_login_timeout_sec),
        )

    def _browser_login_worker(
        self,
        gen: int,
        control: FallbackControl,
        timeout_sec: float,
    ) -> None:
        """Worker: launch one profile Chrome/Edge window and complete VK login via DevTools."""

        def emit(event: dict) -> None:
            try:
                # Emitted from the worker thread; the MainWindow slot runs queued on the GUI thread.
                self.browser_auth_result.emit(int(gen), event)
            except Exception:
                pass

        final_result: dict[str, Any] | None = None
        session_obj: TemporaryChromiumSession | None = None
        browser_closed = False

        def close_auth_browser(reason: str = "finally") -> None:
            """Close only this login browser process; auth_profile stays on disk."""
            nonlocal browser_closed
            if browser_closed:
                return
            browser_closed = True
            if session_obj is None:
                return
            log.info("Вход через сайт: закрытие окна браузера (%s)", reason)
            try:
                control.detach()
            except Exception:
                pass
            try:
                session_obj.close()
            except Exception as e:
                log.warning(
                    "Вход через сайт: ошибка закрытия окна браузера (%s)",
                    type(e).__name__,
                )

        try:
            profile_dir = self.auth.auth_profile_dir
            profile_existing = profile_dir.is_dir()
            profile_label = f"профиль: {profile_dir} · existing={str(profile_existing)}"
            log.info(
                "Вход через сайт: auth_profile=%s existing=%s",
                profile_dir,
                profile_existing,
            )
            found = find_installed_chromium_browser(None)
            if found is None:
                diag = f"Chrome/Edge не найден в стандартных путях Windows · {profile_label}"
                emit({"stage": "browser_event", "diag": diag})
                final_result = {"stage": "browser_login", "status": "unavailable", "diag": diag}
            else:
                bname, exe = found
                label = browser_display_name(bname)
                session_kwargs: dict[str, Any] = {"start_url": "https://vk.ru"}
                try:
                    if "profile_dir" in inspect.signature(TemporaryChromiumSession).parameters:
                        session_kwargs["profile_dir"] = profile_dir
                except (TypeError, ValueError):
                    pass
                session_obj = TemporaryChromiumSession(bname, exe, **session_kwargs)
                if not control.cancelled:
                    control.attach(session_obj)
                    try:
                        session_obj.start()
                    except Exception as e:
                        diag = f"Временное окно {label}: не удалось запустить ({type(e).__name__}) · {profile_label}"
                        emit({"stage": "browser_event", "diag": diag})
                        final_result = {"stage": "browser_login", "status": "error", "diag": diag}
                    else:
                        diag_started = (
                            f"Временное окно: {label} · порт {session_obj.port} · {profile_label} · ожидание входа на vk.ru"
                        )
                        emit({"stage": "browser_event", "diag": diag_started})
                        deadline = time.monotonic() + float(timeout_sec)
                        exchange_fp = ""
                        exchange_attempts = 0
                        last_cookie_diag = ""
                        last_token_diag = ""
                        while (
                            not control.cancelled
                            and not browser_closed
                            and not getattr(session_obj, "_auth_completed", False)
                            and time.monotonic() < deadline
                        ):
                            window_open = getattr(session_obj, "is_window_open", None)
                            if callable(window_open) and not window_open():
                                final_result = {
                                    "stage": "browser_login",
                                    "status": "closed",
                                    "diag": "Временное окно входа закрыто",
                                }
                                break
                            raw_cookies = session_obj.read_cookies(timeout=3.0)
                            user_agent = str(getattr(session_obj, "user_agent", "") or "")
                            cookie_session = make_session_from_devtools_cookies(
                                bname,
                                raw_cookies,
                                require_domain="vk.ru",
                                user_agent=user_agent or None,
                            )
                            if cookie_session is not None and cookie_session.has_auth:
                                cookie_diag = format_fallback_cookies_line(bname, cookie_session)
                                if cookie_diag != last_cookie_diag:
                                    last_cookie_diag = cookie_diag
                                    emit({
                                        "stage": "browser_event",
                                        "diag": f"{cookie_diag} · получаем веб-токен…",
                                    })
                                fingerprint = str(cookie_session.fingerprint or "")
                                if fingerprint != exchange_fp:
                                    exchange_fp = fingerprint
                                    exchange_attempts = 0
                                if exchange_attempts < 3:
                                    exchange_attempts += 1
                                    # Primary: exchange inside the authorized Chrome tab via CDP.
                                    cdp_res = request_web_token_via_devtools(
                                        session_obj,
                                        timeout=self.auth.transport_config.timeout_read_sec,
                                    )
                                    token_res = cdp_res
                                    if not getattr(token_res, "token", None):
                                        # Fallback: httpx with follow_redirects=True
                                        # (login.vk.ru first, then login.vk.com).
                                        http_res = request_web_token(
                                            cookie_session,
                                            timeout=self.auth.transport_config.timeout_read_sec,
                                        )
                                        if getattr(http_res, "token", None):
                                            token_res = http_res
                                        elif http_res.code == "anonymous_token":
                                            # Guest token: keep polling cookies/API, do not close the window.
                                            token_res = http_res
                                        else:
                                            # If httpx got HTML/parse_error/redirect (often on vk.com),
                                            # immediately retry inside the authorized DevTools tab and
                                            # then on the already authorized https://vk.ru/audio page.
                                            needs_tab_retry = bool(
                                                http_res.code in ("parse_error", "redirect")
                                                or int(http_res.http_status or 0) == 200
                                                or "vk.com" in str(http_res.endpoint or "").lower()
                                            )
                                            if needs_tab_retry:
                                                log.info(
                                                    "Вход через сайт: httpx web_token без токена (code=%s), "
                                                    "повторяем обмен через CDP и страницу /audio",
                                                    http_res.code or "parse_error",
                                                )
                                                retry_cdp = request_web_token_via_devtools(
                                                    session_obj,
                                                    timeout=self.auth.transport_config.timeout_read_sec,
                                                )
                                                if getattr(retry_cdp, "token", None):
                                                    token_res = retry_cdp
                                                elif retry_cdp.code != "network_error" or not cdp_res.http_status:
                                                    token_res = retry_cdp
                                                else:
                                                    token_res = http_res
                                            elif http_res.code != "network_error" or not cdp_res.http_status:
                                                token_res = http_res
                                    last_token_diag = token_res.summary_line()
                                    token_value = str(getattr(token_res, "token", "") or "")
                                    if token_value and not is_user_access_token(token_value):
                                        token_value = ""
                                    if token_value:
                                        try:
                                            setattr(session_obj, "_auth_completed", True)
                                        except Exception:
                                            pass
                                        uid = positive_user_id(getattr(token_res, "user_id", None))
                                        log.info(
                                            "Вход через сайт: web_token ok — сохранение в keyring (user_id=%s)",
                                            uid or "—",
                                        )
                                        try:
                                            session = self.auth.save_web_cookie_session(
                                                cookie_session,
                                                token_result=token_res,
                                            )
                                        except Exception as e:
                                            log.warning(
                                                "Вход через сайт: ошибка сохранения сессии в keyring (%s)",
                                                browser_friendly_error(e),
                                            )
                                            close_auth_browser("keyring_save_failed")
                                            final_result = {
                                                "stage": "browser_login",
                                                "status": "error",
                                                "diag": f"{cookie_diag} · {last_token_diag} · не удалось сохранить сессию",
                                            }
                                            break
                                        else:
                                            log.info(
                                                "Вход через сайт: web_token ok — сессия сохранена в keyring (user_id=%s)",
                                                session.user_id or "—",
                                            )
                                            # Close the login browser BEFORE any profile/library loading.
                                            close_auth_browser("web_token_ok")
                                            log.info(
                                                "Вход через сайт: web_token ok — окно браузера закрыто, опрос CDP остановлен (user_id=%s)",
                                                session.user_id or "—",
                                            )
                                            final_result = {
                                                "stage": "browser_login",
                                                "status": "ok",
                                                "session": session,
                                                "profile": None,
                                                "browser": f"{bname}_devtools",
                                                "diag": f"{cookie_diag} · {last_token_diag} · {profile_label}",
                                            }
                                            break
                                    else:
                                        guest_result = bool(
                                            token_res.code == "anonymous_token"
                                            or (
                                                getattr(token_res, "token", None)
                                                and not is_user_access_token(str(token_res.token))
                                            )
                                        )
                                        if guest_result:
                                            # Not logged in yet: reset exchange limit and wait for real cookies.
                                            exchange_attempts = 0
                                            emit({
                                                "stage": "browser_event",
                                                "diag": f"{cookie_diag} · ожидаем вход на vk.ru…",
                                            })
                                        else:
                                            emit({
                                                "stage": "browser_event",
                                                "diag": f"{cookie_diag} · {last_token_diag}",
                                            })
                                            if exchange_attempts >= 3:
                                                log.warning(
                                                    "Вход через сайт: токен не получен после %s попыток (код=%s)",
                                                    exchange_attempts,
                                                    token_res.code or "unknown",
                                                )
                                                final_result = {
                                                    "stage": "browser_login",
                                                    "status": "token_failed",
                                                    "diag": (
                                                        f"{cookie_diag} · {last_token_diag} · "
                                                        "не удалось получить токен после 3 попыток"
                                                    ),
                                                }
                                                break
                            else:
                                window_open = getattr(session_obj, "is_window_open", None)
                                if callable(window_open) and not window_open():
                                    final_result = {
                                        "stage": "browser_login",
                                        "status": "closed",
                                        "diag": "Временное окно входа закрыто",
                                    }
                                    break
                            if control.cancel_event.wait(1.5):
                                break
                        if final_result is None and not control.cancelled:
                            final_result = {
                                "stage": "browser_login",
                                "status": "timeout",
                                "diag": "Время ожидания входа через сайт истекло",
                            }
        except Exception as e:
            final_result = {
                "stage": "browser_login",
                "status": "error",
                "diag": f"Ошибка временного окна входа ({type(e).__name__})",
            }
        finally:
            # Always close this login process (soft CDP Browser.close -> taskkill tree);
            # never delete auth_profile here.
            close_auth_browser("finally")
        # Emit the final result only after the login browser is closed; auth_profile stays on disk.
        if final_result is not None and not control.cancelled:
            if str(final_result.get("status") or "") == "ok":
                session_ok = final_result.get("session")
                uid_ok = int(getattr(session_ok, "user_id", 0) or 0)
                log.info(
                    "Вход через сайт: web_token ok — emit сигнала завершения входа (user_id=%s)",
                    uid_ok,
                )
            emit(final_result)

    def _on_browser_auth_result(self, gen: int, result: object) -> None:
        if int(gen) != int(self._browser_generation) or not isinstance(result, dict):
            return
        stage = str(result.get("stage") or "")
        if stage == "browser_event":
            diag = str(result.get("diag") or "")
            if diag:
                self._update_browser_diag(diag)
            return
        if stage != "browser_login":
            return
        self._browser_timeout_timer.stop()
        self._browser_login_busy = False
        diag = str(result.get("diag") or "")
        if diag:
            self._update_browser_diag(diag)
        status = str(result.get("status") or "")
        if status == "ok":
            self._finish_browser_cookie_login(result)
            return
        # Any non-success outcome: clean up and reset waiting state.
        self._browser_generation += 1
        self._browser_timeout_timer.stop()
        self._browser_login_busy = False
        self._cancel_browser_fallback()
        self.settings_view.set_browser_waiting(False)
        if status == "timeout":
            self._show_browser_login_timeout_status()
        elif status == "closed":
            self.settings_view.set_auth_status(
                "warn",
                "Временное окно входа закрыто. Нажмите «Войти через сайт» ещё раз, чтобы открыть его снова.",
            )
        elif status == "unavailable":
            self.settings_view.set_auth_status(
                "error",
                "Не найден установленный Chrome или Edge в стандартных путях Windows. "
                "Установите Chrome/Edge или вставьте токен вручную в поле ниже.",
            )
        elif status == "token_failed":
            self.settings_view.set_auth_status(
                "error",
                "Не удалось получить токен VK после 3 попыток. Проверьте, что вход на vk.ru выполнен, "
                "и попробуйте ещё раз или вставьте токен вручную.",
            )
        else:
            self.settings_view.set_auth_status(
                "error",
                "Не удалось завершить вход через временное окно браузера. Попробуйте ещё раз или вставьте токен вручную.",
            )

    def _show_browser_login_timeout_status(self) -> None:
        self.settings_view.set_auth_status(
            "warn",
            "Время ожидания входа через сайт истекло (3 минуты). Временное окно закрыто. "
            "Нажмите «Войти через сайт» ещё раз или вставьте токен вручную в поле ниже.",
        )

    def _on_browser_cookie_timeout(self) -> None:
        self._browser_generation += 1  # ignore any in-flight worker result
        try:
            self._browser_timeout_timer.stop()
        except Exception:
            pass
        self._browser_login_busy = False
        self._cancel_browser_fallback()
        self.settings_view.set_browser_waiting(False)
        self._show_browser_login_timeout_status()

    def _finish_browser_cookie_login(self, result: dict) -> None:
        self._browser_generation += 1  # invalidate any other in-flight result
        self._browser_timeout_timer.stop()
        self._browser_login_busy = False
        self._cancel_browser_fallback()
        self.settings_view.set_browser_waiting(False)
        session = result.get("session")
        profile = result.get("profile")
        if session is None:
            self._on_settings_login_error(
                VkAuthError(code=5, message="VK не вернул сессию входа. Попробуйте ещё раз.", method="browser"),
                token="",
            )
            return
        try:
            client = VKClient(session, transport_config=self.auth.transport_config)
        except Exception as e:
            self._on_settings_login_error(e, token="")
            return
        token_value = str(getattr(session, "access_token", "") or "")
        uid = positive_user_id(getattr(session, "user_id", None))
        log.info(
            "Вход через сайт: emit завершения входа получен в GUI-потоке (user_id=%s)",
            uid or "—",
        )
        log.info(
            "Вход через сайт: обновление vk_client и вызов обновления карточки «Аккаунт VK» / Meridus beta (user_id=%s)",
            uid or "—",
        )
        self._finish_settings_login(client, profile, token=token_value)
        log.info(
            "Вход через сайт: карточка «Аккаунт VK» и левый сайдбар Meridus beta обновлены (user_id=%s)",
            uid or "—",
        )

    def _start_settings_login(self, raw_text: str) -> None:
        raw = (raw_text or "").strip()
        if not raw:
            self.settings_view.set_auth_status("warn", "Вставьте access token или полную ссылку после входа VK.")
            return
        if self._browser_login_active():
            # Manual token/URL entry supersedes an unfinished browser login wait.
            self._stop_browser_login()

        req = int(getattr(self, "_login_req_id", 0)) + 1
        self._login_req_id = req
        self._pending_login_raw = raw
        self._pending_captcha_sid = ""
        self.settings_view.set_auth_busy(True, "Проверяем токен в фоне (запрос users.get)… Окно и музыка не блокируются.")
        self.settings_view.hide_captcha_challenge()

        def work():
            try:
                session = self.auth.login_with_token(raw)
                return VKClient(session, transport_config=self.auth.transport_config)
            except VkAuthError as e:
                if int(getattr(e, "code", 0) or 0) != 14:
                    raise
            # AuthManager._fetch_profile raises VkAuthError(code=14) without
            # captcha_sid/captcha_img. Re-request users.get via VKClient so VK's
            # _raise_api_error raises VkCaptchaRequired WITH captcha_sid + captcha_img.
            token_value = extract_raw_token(raw)
            if "access_token=" in raw or raw.startswith("http") or raw.startswith("access_token="):
                try:
                    token_value = self.auth.parse_redirect_url(raw).access_token
                except Exception:
                    pass
            if not token_value:
                raise VkAuthError(code=5, message="Не удалось извлечь access_token", method="users.get")
            probe = VKClient(
                AuthSession(user_id=0, access_token=token_value),
                transport_config=self.auth.transport_config,
            )
            try:
                profile = probe.get_profile()
            finally:
                probe.close()
            session = AuthSession(user_id=profile.user_id, access_token=token_value)
            self.auth.store.save(session)
            return VKClient(session, transport_config=self.auth.transport_config)

        def on_ok(client: VKClient) -> None:
            if req != self._login_req_id:
                try:
                    client.close()
                except Exception:
                    pass
                return
            self._finish_settings_login(client, None, token=raw)

        def on_err(err) -> None:
            self._on_settings_login_error(err, token=raw, req=req)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def _submit_settings_captcha(self, key: str) -> None:
        raw = getattr(self, "_pending_login_raw", "") or self.settings_view.token_edit.text().strip()
        sid = getattr(self, "_pending_captcha_sid", "") or ""
        if not raw or not sid:
            self.settings_view.set_auth_status("warn", "Сессия проверки капчи истекла. Нажмите «Сохранить и войти» ещё раз.")
            return

        token_value = extract_raw_token(raw)
        if "access_token=" in raw or raw.startswith("http"):
            try:
                token_value = self.auth.parse_redirect_url(raw).access_token
            except Exception:
                token_value = extract_raw_token(raw)

        req = int(getattr(self, "_login_req_id", 0)) + 1
        self._login_req_id = req
        self.settings_view.set_auth_busy(True, f"Проверяем введённую капчу в фоне (маска токена {mask_token(token_value)})…")

        def work():
            # Verify token + captcha solution against users.get (same check as
            # AuthManager.login_with_token), saving to store ONLY on success.
            probe_session = AuthSession(user_id=0, access_token=token_value)
            client = VKClient(probe_session, transport_config=self.auth.transport_config)
            try:
                profile = client.get_profile(captcha=CaptchaSolution(sid=sid, key=key))
            finally:
                try:
                    client.close()
                except Exception:
                    pass
            session = AuthSession(user_id=profile.user_id, access_token=token_value)
            self.auth.store.save(session)
            return VKClient(session), profile

        def on_ok(res) -> None:
            if req != self._login_req_id:
                return
            client, profile = res
            self._finish_settings_login(client, profile, token=raw)

        def on_err(err) -> None:
            self._on_settings_login_error(err, token=token_value, req=req)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def _finish_settings_login(self, client: VKClient, profile, *, token: str) -> None:
        self.settings_view.set_browser_waiting(False)
        self.settings_view.set_auth_busy(False)
        self.settings_view.hide_captcha_challenge()
        self.settings_view.reset_token_fields()
        self._pending_login_raw = ""
        self._pending_captcha_sid = ""
        if profile is not None:
            try:
                self.settings_view.mark_profile_validated(
                    profile,
                    token_key=str(getattr(client.session, "access_token", "") or ""),
                )
            except Exception:
                pass
        # set_vk_client also refreshes the account card and keeps music playing.
        # The login worker already validated the profile/token, so do not force
        # an immediate duplicate network fetch here.
        self.set_vk_client(client, refresh_profile=False)
        if profile is not None:
            # Show the already validated profile immediately (e.g. «Войти через сайт»).
            try:
                self.settings_view.set_profile(profile)
            except Exception:
                pass
        uid = positive_user_id(getattr(client.session, "user_id", None))
        auth_text = (
            f"Вход выполнен: id{uid}. Токен проверен и сохранён в Windows Credential Manager — "
            "после перезапуска сессия восстановится автоматически."
            if uid is not None
            else "Вход выполнен. Токен проверен и сохранён в Windows Credential Manager — "
            "профиль подгружается автоматически."
        )
        self.settings_view.set_auth_status(
            "ok",
            auth_text,
            token=token,
        )
        self.status.showMessage("Вход в VK выполнен. Токен сохранён в Credential Manager.")

    def _on_settings_login_error(self, err, *, token: str, req: int | None = None) -> None:
        if req is not None and req != getattr(self, "_login_req_id", req):
            return
        self.settings_view.set_auth_busy(False)
        safe_err = sanitize_sensitive(str(err), token)
        log.info("Ошибка входа в VK через Настройки (%s): %s", type(err).__name__, safe_err)

        code = int(getattr(err, "code", 0) or 0)
        if isinstance(err, VkCaptchaRequired) or code == 14:
            challenge = getattr(err, "challenge", None)
            if challenge is None:
                from app.vk_client.models import CaptchaChallenge

                challenge = CaptchaChallenge(
                    sid=str(getattr(err, "captcha_sid", "") or ""),
                    img_url=str(getattr(err, "captcha_img", "") or ""),
                    redirect_url=None,
                )
            self._pending_captcha_sid = str(getattr(challenge, "sid", "") or "")
            if self._pending_captcha_sid:
                self.settings_view.show_captcha_challenge(challenge)
            else:
                self.settings_view.hide_captcha_challenge()
                self.settings_view.set_auth_status(
                    "warn",
                    "VK запросил проверку безопасности (капчу). Нажмите «Войти через сайт», пройдите проверку "
                    "в браузере и вставьте итоговую ссылку (или access_token) в поле токена.",
                    token=token,
                )
                return
            self.settings_view.set_auth_status(
                "warn",
                "VK запросил капчу. Введите символы с картинки ниже и нажмите «Отправить капчу» — "
                "проверка выполнится в фоне. Если картинка не открылась, используйте «Войти через сайт».",
                token=token,
            )
            return

        if isinstance(err, VkTwoFactorRequired) or "двухфактор" in safe_err.lower() or "two-factor" in safe_err.lower():
            self.settings_view.hide_captcha_challenge()
            phone = f" (телефон {err.phone_mask})" if getattr(err, "phone_mask", None) else ""
            self.settings_view.set_auth_status(
                "warn",
                f"VK требует подтверждение двухфакторной авторизации{phone}. "
                "Нажмите «Войти через сайт», подтвердите вход в браузере и вставьте полную ссылку "
                "или access_token в поле токена. Текущая сессия и музыка не прерывались.",
                token=token,
            )
            return

        if isinstance(err, VkNetworkError) or isinstance(err, (TimeoutError, ConnectionError)):
            self.settings_view.hide_captcha_challenge()
            self.settings_view.set_auth_status(
                "error",
                f"Сетевая ошибка при обращении к VK: {safe_err}. Проверьте интернет/VPN и повторите попытку. "
                "Уже сохранённая сессия и воспроизведение не изменены.",
                token=token,
            )
            return

        if isinstance(err, VkAuthError):
            self.settings_view.hide_captcha_challenge()
            msg = sanitize_sensitive(str(getattr(err, "message", "") or safe_err), token)
            self.settings_view.set_auth_status(
                "error",
                f"Ошибка авторизации VK: {msg}. Проверьте токен и его права (audio, offline) или нажмите "
                "«Войти через сайт». Сохранённая ранее сессия не перезаписана.",
                token=token,
            )
            return

        self.settings_view.hide_captcha_challenge()
        self.settings_view.set_auth_status(
            "error",
            f"Не удалось выполнить вход: {safe_err}. Попробуйте ещё раз или используйте вход через браузер. "
            "Текущая сессия и музыка не изменены.",
            token=token,
        )

    def logout_vk(self) -> None:
        self._stop_browser_login()
        self._login_req_id = int(getattr(self, "_login_req_id", 0)) + 1
        self._pending_login_raw = ""
        self._pending_captcha_sid = ""
        try:
            self.auth.logout()
        except Exception as e:
            log.warning("Не удалось удалить токен VK из keyring: %s", sanitize_sensitive(str(e)))
        self.set_vk_client(None)
        self.settings_view.set_auth_busy(False)
        self.settings_view.hide_captcha_challenge()
        self.settings_view.reset_token_fields()
        self.settings_view.set_auth_status(
            "info",
            "Вы вышли из аккаунта VK. Токен удалён из хранилища сессий. Локальные файлы и кэш продолжают играть.",
        )
        self.status.showMessage("VK-сессия удалена из keyring")

    def set_vk_client(self, client: VKClient | None, *, refresh_profile: bool = True) -> None:
        self.vk_client = client
        if client is not None:
            setter = getattr(client, "set_auth_manager", None)
            if callable(setter):
                try:
                    setter(self.auth)
                except Exception:
                    pass
        # Account/cache generation changed: force fresh local-first snapshot + remote refresh.
        self._my_music_remote_ts = None
        self._my_music_remote_applied_at = 0.0
        self._playlists_remote_ts = None
        self._playlists_remote_applied_at = 0.0
        self._discover_rows = []
        self._discover_remote_ts = None
        self._discover_remote_applied_at = 0.0
        self.playback.set_vk_client(client)
        self.settings_view.refresh_account_state(
            force_profile=bool(client is not None and refresh_profile)
        )
        if client:
            uid = positive_user_id(getattr(client.session, "user_id", None))
            if uid is not None:
                self.login_btn.setText(f"VK: id{uid}")
                self.status.showMessage(f"VK подключён (id{uid})")
            else:
                self.login_btn.setText("VK: профиль загружается…")
                self.status.showMessage("VK подключён, профиль загружается…")
            # Load VK library and playlists automatically in background without
            # yanking the user off the current tab.
            self.load_my_music(activate=False)
            self.load_playlists(activate=False)
            self.refresh_home()
        else:
            self.login_btn.setText("Войти в VK")
            self._track_page_req += 1
            self.reload_library()
            run_task(
                self.pool,
                self.playlists_repo.list_all,
                on_result=self._apply_local_playlists,
                on_error=self._on_background_error,
            )
            self.refresh_home()
        self._apply_equalizer_to_player()
        self._repaint_library_badges()

    def _refresh_library_from_settings(self) -> None:
        btn = self.settings_view.refresh_library_btn
        btn.setEnabled(False)
        btn.setText("Обновляем…")
        client = self.vk_client

        def work():
            remote_ok = False
            remote_err = ""
            if client is not None:
                try:
                    self.library_service.load_my_music(client)
                    remote_ok = True
                except Exception as e:
                    remote_err = sanitize_sensitive(str(e))
            rows = self.tracks_repo.list_my_music(5000)
            return len(rows), remote_ok, remote_err

        def on_ok(res) -> None:
            count, remote_ok, remote_err = res
            btn.setEnabled(True)
            btn.setText("Обновить библиотеку")
            self.reload_library()
            self.settings_view.refresh_account_state(force_profile=client is not None)
            self.settings_view.refresh_cache_info(force=True)
            if remote_err:
                self.status.showMessage(f"Локальная библиотека обновлена ({count}). Ошибка VK: {remote_err}")
            elif remote_ok:
                self.status.showMessage(f"Библиотека VK обновлена: {count} треков")
            else:
                self.status.showMessage(f"Локальная библиотека обновлена: {count} треков (для синхронизации с VK войдите в аккаунт)")

        def on_err(err) -> None:
            btn.setEnabled(True)
            btn.setText("Обновить библиотеку")
            self.reload_library()
            self.status.showMessage(f"Ошибка обновления библиотеки: {sanitize_sensitive(str(err))}")

        run_task(self.pool, work, on_result=on_ok, on_error=on_err)

    # ----------------------------------------------------------- track loading

    def load_my_music(self, *, activate: bool = False) -> None:
        if activate:
            self._switch_to_library_page()

        if self.vk_client is None:
            self._section_title_key = "main.my_music"
            self.section_title.setText(t("main.my_music"))
            self.reload_library(switch_to_list=False)
            return

        req = self._track_page_req
        client = self.vk_client
        # 1) Stale-while-revalidate: SQLite snapshot appears immediately.
        started = time.monotonic()

        def on_local(rows):
            if req != self._track_page_req:
                return
            if self._my_music_remote_applied_at >= started:
                return  # fresher remote data was already applied after this read began
            self._show_rows(list(rows or []), source_label="Моя музыка", switch_to_list=False)

        run_task(
            self.pool,
            self.tracks_repo.list_my_music,
            5000,
            on_result=on_local,
            on_error=self._on_background_error,
        )

        # 2) Network refresh runs in parallel; skip if a recent refresh already ran.
        now = time.monotonic()
        if (
            not activate
            and self._my_music_remote_ts is not None
            and (now - self._my_music_remote_ts) < 60.0
        ):
            return
        self._my_music_remote_ts = now
        self.status.showMessage("Обновляем музыку из VK в фоне...")

        def work():
            # Return rows in the exact VK order from service (already position-stamped in DB).
            return self.library_service.load_my_music(client)

        def on_ok(rows):
            self._repaint_library_badges()
            if req != self._track_page_req or client is not self.vk_client:
                return
            self._my_music_remote_applied_at = time.monotonic()
            self._show_rows(rows, source_label="Моя музыка VK", switch_to_list=False)

        def on_err(err):
            if client is self.vk_client:
                self._my_music_remote_ts = None
            err_cb = self._on_vk_error if activate else self._on_background_error
            err_cb(err)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def load_discover(self) -> None:
        req = self._track_page_req
        client = self.vk_client
        # Cached recommendations or local recent tracks are shown immediately.
        if self._discover_rows:
            self._show_rows(list(self._discover_rows), source_label="Обзор", switch_to_list=False)
        else:
            started = time.monotonic()

            def on_local(rows):
                if req != self._track_page_req:
                    return
                if self._discover_remote_applied_at >= started:
                    return
                self._show_rows(list(rows or []), source_label="Обзор", switch_to_list=False)

            run_task(
                self.pool,
                self.tracks_repo.list_recent,
                400,
                on_result=on_local,
                on_error=self._on_background_error,
            )

        now = time.monotonic()
        if (
            client is not None
            and self._discover_rows
            and self._discover_remote_ts is not None
            and (now - self._discover_remote_ts) < 60.0
        ):
            return
        self.status.showMessage("Подбираем рекомендации для раздела «Обзор»...")
        self._discover_remote_ts = now

        def work():
            rows = self.showcase_service.build_mix_batch(
                client,
                mood="default",
                library_rows=self.tracks_repo.list_recent(400),
                exclude_ids=set(),
                count=60,
            )
            return rows

        def on_ok(rows):
            if req != self._track_page_req or client is not self.vk_client:
                return
            self._discover_remote_applied_at = time.monotonic()
            self._discover_rows = list(rows or [])
            self._show_rows(rows, source_label="Обзор", switch_to_list=False)

        def on_err(err):
            if client is self.vk_client:
                self._discover_remote_ts = None
            self._on_background_error(err)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def load_playlists(self, *, activate: bool = False) -> None:
        if activate:
            self._switch_to_playlists_page()

        # Stale-while-revalidate: always paint the SQLite snapshot first.
        started = time.monotonic()
        run_task(
            self.pool,
            self.playlists_repo.list_all,
            on_result=lambda rows, s=started: self._on_local_playlists(rows, s),
            on_error=self._on_background_error,
        )

        if self.vk_client is None:
            return

        now = time.monotonic()
        if (
            not activate
            and self._playlists_remote_ts is not None
            and (now - self._playlists_remote_ts) < 60.0
        ):
            return

        client = self.vk_client
        self.status.showMessage("Обновляем плейлисты VK в фоне...")
        self._playlists_remote_ts = now

        def work():
            return self.library_service.get_playlists_cached(client, force=activate)

        def on_ok(rows):
            if client is not self.vk_client:
                return
            self._playlists_remote_applied_at = time.monotonic()
            formatted = ShowcaseService._playlist_rows_with_subtitle(rows)
            self.carousel.set_playlists(formatted)
            self.carousel_heading.setVisible(bool(formatted))
            self.playlists_page.set_playlists(formatted)
            self._remember_classic_playlists(formatted)
            self.status.showMessage(f"Плейлистов: {len(formatted)}")

        def on_err(err):
            if client is self.vk_client:
                self._playlists_remote_ts = None
            err_cb = self._on_vk_error if activate else self._on_background_error
            err_cb(err)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def _on_local_playlists(self, rows: list[dict], started: float) -> None:
        # Do not overwrite fresher remote data that arrived after this SQLite read began.
        if self.vk_client is not None and self._playlists_remote_applied_at >= started:
            return
        self._apply_local_playlists(rows)

    def _apply_local_playlists(self, rows: list[dict]) -> None:
        formatted = ShowcaseService._playlist_rows_with_subtitle(rows)
        self.carousel.set_playlists(formatted)
        self.carousel_heading.setVisible(bool(formatted))
        self.playlists_page.set_playlists(formatted)
        self._remember_classic_playlists(formatted)
        self.status.showMessage(f"Плейлистов (локально): {len(formatted)}")

    @staticmethod
    def _playlist_from_payload(payload: dict):
        from app.vk_client.models import Playlist

        def _int_or_none(value):
            if value in (None, ""):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        kind_raw = str(payload.get("kind") or "owned")
        kind = kind_raw if kind_raw in ("owned", "album", "mix", "system") else "owned"
        return Playlist(
            owner_id=int(payload.get("owner_id") or 0),
            playlist_id=int(payload.get("vk_playlist_id") or payload.get("playlist_id") or 0),
            title=str(payload.get("title") or "Плейлист"),
            description=str(payload.get("description") or ""),
            cover_url=payload.get("cover_url"),
            track_count=int(payload.get("track_count") or 0),
            access_key=str(payload.get("access_key") or "").strip() or None,
            kind=kind,  # type: ignore[arg-type]
            author=str(payload.get("author") or ""),
            genre=str(payload.get("genre") or ""),
            year=_int_or_none(payload.get("year")),
            plays=int(payload.get("plays") or 0),
            updated_at=_int_or_none(payload.get("updated_at") or payload.get("update_time")),
            is_following=bool(payload.get("is_following")),
            in_library=payload.get("in_library"),
            owner_name=str(payload.get("owner_name") or ""),
            owner_photo=payload.get("owner_photo"),
            original_owner_id=_int_or_none(payload.get("original_owner_id")),
            original_playlist_id=_int_or_none(payload.get("original_playlist_id")),
            original_access_key=str(payload.get("original_access_key") or "").strip() or None,
            followed_playlist_id=_int_or_none(payload.get("followed_playlist_id")),
        )

    def _load_local_playlist_tracks(self, playlist_row_id: str) -> list[dict]:
        rows = self.tracks_repo.db.query_all(
            """
            SELECT t.* FROM playlist_tracks pt
            INNER JOIN tracks t ON t.id = pt.track_id
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC
            """,
            (str(playlist_row_id),),
        )
        return [dict(r) for r in rows]

    # ---------------------------------------------------- playlist preview modal

    @staticmethod
    def _playlist_key(payload: dict) -> str:
        pid = str(payload.get("id") or "").strip()
        if pid:
            return pid
        owner = payload.get("owner_id")
        vk_id = payload.get("vk_playlist_id") or payload.get("playlist_id")
        if owner not in (None, "") and vk_id not in (None, ""):
            return f"{owner}_{vk_id}"
        return str(payload.get("title") or "").strip()

    def _saved_playlist_ids(self) -> list[str]:
        try:
            raw = self.state_repo.get_app_setting("playlist_library_ids", [])
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        return [str(x) for x in raw if str(x or "").strip()]

    def _current_user_id(self) -> int:
        try:
            return int(getattr(getattr(self.vk_client, "session", None), "user_id", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _playlist_context_from_payload(payload: dict | None) -> tuple[int, int] | None:
        payload = payload or {}
        owner = payload.get("owner_id")
        vk_id = payload.get("vk_playlist_id") or payload.get("playlist_id")
        try:
            if owner not in (None, "") and vk_id not in (None, ""):
                return int(owner), int(vk_id)
        except (TypeError, ValueError):
            pass
        pid = str(payload.get("id") or "").strip()
        if pid and "_" in pid and not pid.startswith(("vkpl_", "vkb_", "smart_")):
            owner_s, playlist_s = pid.split("_", 1)
            try:
                return int(owner_s), int(playlist_s)
            except (TypeError, ValueError):
                return None
        return None

    def _playlist_is_own(self, payload: dict | None) -> bool:
        payload = payload or {}
        uid = self._current_user_id()
        try:
            owner = int(payload.get("owner_id")) if payload.get("owner_id") not in (None, "") else None
        except (TypeError, ValueError):
            owner = None
        if not uid or owner != uid:
            return False
        # Followed foreign playlists are stored by VK as copies owned by the user
        # with `original_*` / is_following set: those are not "own" playlists.
        if payload.get("original_owner_id") or payload.get("original_playlist_id"):
            return False
        if payload.get("is_following") and payload.get("followed_playlist_id"):
            return False
        return True

    @staticmethod
    def _set_playlist_override(payload: dict, value: bool | None) -> None:
        if value is None:
            payload.pop("_library_override", None)
        else:
            payload["_library_override"] = bool(value)

    def is_playlist_in_library(self, payload: dict) -> bool:
        payload = payload or {}
        if payload.get("_library_override") is not None:
            return bool(payload.get("_library_override"))
        if self._playlist_is_own(payload):
            return True
        if payload.get("is_following") or payload.get("in_library"):
            return True
        key = self._playlist_key(payload)
        try:
            owner = int(payload.get("owner_id")) if payload.get("owner_id") not in (None, "") else None
        except (TypeError, ValueError):
            owner = None
        raw_vk_id = payload.get("vk_playlist_id") or payload.get("playlist_id")
        try:
            vk_id = int(raw_vk_id) if raw_vk_id not in (None, "") else None
        except (TypeError, ValueError):
            vk_id = None
        try:
            if self.playlists_repo.is_in_library(
                owner_id=owner, vk_playlist_id=vk_id, current_user_id=self._current_user_id() or None
            ):
                return True
        except Exception:
            log.debug("Не удалось проверить плейлист в SQLite", exc_info=True)
        return bool(key and key in self._saved_playlist_ids())

    def _set_playlist_in_library(self, payload: dict, in_library: bool) -> None:
        key = self._playlist_key(payload or {})
        if not key:
            return
        ids = self._saved_playlist_ids()
        if in_library:
            if key not in ids:
                ids.append(key)
        else:
            ids = [x for x in ids if x != key]
        try:
            self.state_repo.set_app_setting("playlist_library_ids", ids)
        except Exception:
            log.warning("Не удалось сохранить список плейлистов библиотеки", exc_info=True)
        # Persist the flag in the playlists SQLite table too (when the row exists).
        try:
            db_key = key
            ctx = self._playlist_context_from_payload(payload)
            if ctx is not None:
                db_key = f"{ctx[0]}_{ctx[1]}"
            row = self.playlists_repo.get(db_key) or self.playlists_repo.get(key)
            if row is not None:
                is_following = bool(row.get("is_following"))
                if not self._playlist_is_own(payload):
                    is_following = bool(in_library)
                self.playlists_repo.set_library_state(
                    str(row.get("id")), in_library=bool(in_library), is_following=is_following
                )
        except Exception:
            log.debug("Не удалось обновить флаг библиотеки плейлиста в SQLite", exc_info=True)

    def _playlist_display_owner_id(self, payload: dict) -> int:
        """Owner for the author label: source owner for followed copies."""
        owner = payload.get("original_owner_id")
        if owner in (None, ""):
            owner = payload.get("owner_id")
        try:
            return int(owner)
        except (TypeError, ValueError):
            return 0

    def _enrich_playlist_payload_from_profile(self, payload: dict) -> None:
        uid = self._current_user_id()
        if not uid or payload.get("owner_name") and payload.get("owner_photo"):
            return
        if payload.get("original_owner_id") not in (None, ""):
            return  # followed copy: author is the source owner, resolved via VK
        try:
            owner = int(payload.get("owner_id")) if payload.get("owner_id") not in (None, "") else 0
        except (TypeError, ValueError):
            owner = 0
        if owner != uid:
            return
        cached = None
        try:
            cache = getattr(self.settings_view, "_profile_cache", None)
            if isinstance(cache, dict):
                cached = cache.get(uid)
        except Exception:
            cached = None
        if cached is None:
            return
        name = str(getattr(cached, "display_name", "") or "").strip()
        photo = getattr(cached, "photo_url", None)
        if name and not payload.get("owner_name"):
            payload["owner_name"] = name
        if photo and not payload.get("owner_photo"):
            payload["owner_photo"] = str(photo)

    def _load_playlist_owner(self, payload: dict, dlg: PlaylistPreviewDialog) -> None:
        client = self.vk_client
        if client is None or not hasattr(client, "get_owner_info"):
            return
        owner_id = self._playlist_display_owner_id(payload)
        if not owner_id:
            return
        if payload.get("owner_name") and payload.get("owner_photo"):
            return
        self._playlist_owner_req += 1
        req = self._playlist_owner_req

        def work():
            return client.get_owner_info(owner_id)

        def on_ok(info):
            if req != self._playlist_owner_req or self.playlist_preview_dialog is not dlg:
                return
            if not isinstance(info, dict):
                return
            name = str(info.get("name") or "").strip()
            photo = info.get("photo_url")
            if name:
                payload["owner_name"] = name
            if photo:
                payload["owner_photo"] = str(photo)
            try:
                if dlg.isVisible():
                    dlg.set_owner(name, photo)
            except RuntimeError:
                pass

        def on_err(err):
            log.info("Не удалось загрузить владельца плейлиста %s: %s", owner_id, type(err).__name__)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def open_playlist_preview(self, payload: dict) -> PlaylistPreviewDialog | None:
        if not payload:
            return None
        payload = dict(payload)
        self._enrich_playlist_payload_from_profile(payload)
        old = self.playlist_preview_dialog
        if old is not None:
            try:
                old.reject()
            except RuntimeError:
                pass
        self._playlist_preview_req += 1
        req = self._playlist_preview_req
        initial_rows = list(payload.get("rows") or payload.get("tracks") or [])
        dlg = PlaylistPreviewDialog(
            self,
            payload=payload,
            tracks=initial_rows,
            in_library=self.is_playlist_in_library(payload),
            cover_cache=self.cover_cache,
            playback=self.playback,
        )
        self.playlist_preview_dialog = dlg
        dlg.play_requested.connect(lambda shuffle: self._on_playlist_preview_play(dlg, shuffle))
        dlg.track_activated.connect(lambda index: self._on_playlist_preview_track(dlg, index))
        dlg.library_toggle_requested.connect(lambda: self._on_playlist_preview_library_toggle(dlg))
        dlg.queue_requested.connect(lambda: self._on_playlist_preview_queue(dlg))
        dlg.finished.connect(lambda _code, d=dlg: self._on_playlist_preview_closed(d))
        dlg.open()
        dlg.raise_()
        dlg.activateWindow()
        self._load_playlist_owner(payload, dlg)
        if not initial_rows:
            dlg.set_loading(True)
            self._load_preview_tracks(payload, dlg, req)
        return dlg

    def _on_playlist_preview_closed(self, dlg: PlaylistPreviewDialog) -> None:
        if self.playlist_preview_dialog is dlg:
            self.playlist_preview_dialog = None
            self._playlist_preview_req += 1
            self._playlist_owner_req += 1

    def _playlist_cache_keys_from_payload(self, payload: dict | None) -> list[str]:
        payload = payload or {}
        keys: list[str] = []
        pid = str(payload.get("id") or "").strip()
        if pid and not pid.startswith(("vkpl_", "vkb_", "smart_")):
            keys.append(pid)
        ctx = self._playlist_context_from_payload(payload)
        if ctx is not None:
            ctx_key = f"{ctx[0]}_{ctx[1]}"
            if ctx_key not in keys:
                keys.append(ctx_key)
        orig_owner = payload.get("original_owner_id")
        orig_pid = payload.get("original_playlist_id")
        if orig_owner not in (None, "") and orig_pid not in (None, ""):
            try:
                orig_key = f"{int(orig_owner)}_{int(orig_pid)}"
            except (TypeError, ValueError):
                orig_key = ""
            if orig_key and orig_key not in keys:
                keys.append(orig_key)
        return keys

    def _load_cached_preview_rows(self, payload: dict | None) -> list[dict]:
        for key in self._playlist_cache_keys_from_payload(payload):
            rows = self._load_local_playlist_tracks(key)
            if rows:
                return rows
        return []

    def _load_playlist_preview_rows(self, payload: dict) -> list[dict]:
        owner = payload.get("owner_id")
        vk_id = payload.get("vk_playlist_id") or payload.get("playlist_id")
        if self.vk_client is not None and owner not in (None, "") and vk_id not in (None, ""):
            pl = self._playlist_from_payload(payload)
            try:
                rows = self.library_service.load_playlist_tracks(self.vk_client, pl)
            except Exception:
                cached = self._load_cached_preview_rows(payload)
                if cached:
                    log.info(
                        "VK playlist tracks: SQLite cache fallback owner_id=%s playlist_id=%s rows=%d",
                        pl.owner_id, pl.playlist_id, len(cached),
                    )
                    return cached
                raise
            if rows:
                return rows
        return self._load_cached_preview_rows(payload)

    def _load_preview_tracks(
        self, payload: dict, dlg: PlaylistPreviewDialog, req: int,
        on_loaded: Callable[[list[dict]], None] | None = None,
    ) -> None:
        def work():
            return self._load_playlist_preview_rows(payload)

        def on_ok(rows):
            rows = list(rows or [])
            if req != self._playlist_preview_req or self.playlist_preview_dialog is not dlg:
                return
            self._remember_covers(rows)
            dlg.set_tracks(rows)
            if on_loaded is not None and rows:
                on_loaded(rows)

        def on_err(err):
            if req != self._playlist_preview_req or self.playlist_preview_dialog is not dlg:
                return
            log.info("Не удалось загрузить треки плейлиста для карточки (%s, code=%s)", type(err).__name__, getattr(err, "code", None))
            cached = self._load_cached_preview_rows(payload)
            if cached:
                self._remember_covers(cached)
                dlg.set_tracks(cached)
                if on_loaded is not None:
                    on_loaded(cached)
                return
            dlg.set_tracks([])

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def _with_preview_tracks(self, dlg: PlaylistPreviewDialog, callback: Callable[[list[dict]], None]) -> None:
        rows = list(dlg.tracks or [])
        if rows:
            callback(rows)
            return
        dlg.set_loading(True)
        self._playlist_preview_req += 1
        req = self._playlist_preview_req
        self._load_preview_tracks(dlg.payload, dlg, req, on_loaded=callback)

    def _on_playlist_preview_play(self, dlg: PlaylistPreviewDialog, shuffle: bool) -> None:
        ctx = self._playlist_context_from_payload(dlg.payload)
        context = f"playlist:{ctx[0]}:{ctx[1]}" if ctx else None

        def start(rows: list[dict]) -> None:
            rows = list(rows or [])
            if not rows:
                self.status.showMessage("В плейлисте нет треков для воспроизведения")
                return
            if shuffle:
                random.shuffle(rows)
            self._remember_covers(rows)
            self._play_rows_standard(
                rows, start_track_id=str(rows[0]["id"]), playlist_context=context
            )

        self._with_preview_tracks(dlg, start)

    def _on_playlist_preview_track(self, dlg: PlaylistPreviewDialog, index: int) -> None:
        ctx = self._playlist_context_from_payload(dlg.payload)
        context = f"playlist:{ctx[0]}:{ctx[1]}" if ctx else None

        def play(rows: list[dict]) -> None:
            rows = list(rows or [])
            if not (0 <= index < len(rows)):
                return
            self._remember_covers(rows)
            self._play_rows_standard(
                rows, start_track_id=str(rows[index]["id"]), playlist_context=context
            )

        self._with_preview_tracks(dlg, play)

    def _on_playlist_preview_library_toggle(self, dlg: PlaylistPreviewDialog) -> None:
        payload = dlg.payload
        title = str(payload.get("title") or "Плейлист")
        if self._playlist_is_own(payload):
            self._set_playlist_override(payload, True)
            dlg.set_in_library(True)
            self.status.showMessage(f"Плейлист «{title}» — ваш, он уже в библиотеке")
            return
        if self._playlist_library_busy:
            return
        new_state = not self.is_playlist_in_library(payload)
        # Optimistic, immediate icon flip check <-> +.
        self._set_playlist_override(payload, new_state)
        self._set_playlist_in_library(payload, new_state)
        dlg.set_in_library(new_state)
        client = self.vk_client
        if client is None:
            self.status.showMessage(
                f"Плейлист «{title}» {'добавлен в библиотеку' if new_state else 'убран из библиотеки'} (локально, без входа в VK)"
            )
            return
        self._playlist_library_busy = True
        dlg.set_library_busy(True)
        uid = self._current_user_id()
        ctx = self._playlist_context_from_payload(payload) or (0, 0)
        source_owner, source_vk_id = int(ctx[0]), int(ctx[1])
        try:
            payload_owner = int(payload.get("owner_id")) if payload.get("owner_id") not in (None, "") else 0
        except (TypeError, ValueError):
            payload_owner = 0

        def work():
            pl = self._playlist_from_payload(payload)
            if new_state:
                client.follow_playlist(pl)
            else:
                copy_id: int | None = None
                followed_hint = payload.get("followed_playlist_id")
                try:
                    copy_id = int(followed_hint) if followed_hint not in (None, "") else None
                except (TypeError, ValueError):
                    copy_id = None
                if copy_id is None and payload_owner and payload_owner == uid and (
                    payload.get("is_following")
                    or payload.get("original_owner_id")
                    or payload.get("original_playlist_id")
                ):
                    copy_id = source_vk_id
                if copy_id is None:
                    copy_row = self.playlists_repo.find_followed_copy(
                        source_owner_id=source_owner, source_playlist_id=source_vk_id
                    )
                    if copy_row is not None:
                        try:
                            copy_id = int(copy_row.get("vk_playlist_id") or 0) or None
                        except (TypeError, ValueError):
                            copy_id = None
                if copy_id is None:
                    # Refresh the user's VK list once to locate the followed copy.
                    for p in client.get_playlists(owner_id=uid):
                        if (
                            int(getattr(p, "original_owner_id", 0) or 0) == source_owner
                            and int(getattr(p, "original_playlist_id", 0) or 0) == source_vk_id
                        ):
                            copy_id = int(p.playlist_id)
                            break
                        if payload_owner == uid and int(p.playlist_id) == source_vk_id:
                            copy_id = int(p.playlist_id)
                            break
                if copy_id is None:
                    raise VkClientError("Не удалось найти плейлист в библиотеке VK для удаления")
                client.unfollow_playlist(owner_id=uid, playlist_id=copy_id)
            # Re-sync playlists so SQLite reflects the new VK library state.
            rows = self.library_service.load_playlists(client)
            try:
                self.library_service.invalidate_playlists_cache()
            except Exception:
                pass
            return rows

        def on_ok(rows):
            self._playlist_library_busy = False
            self._playlists_remote_ts = None
            try:
                if dlg.isVisible():
                    dlg.set_library_busy(False)
                    dlg.set_in_library(new_state)
            except RuntimeError:
                pass
            self._set_playlist_override(payload, new_state)
            self._set_playlist_in_library(payload, new_state)
            self._sync_playlist_views(rows if isinstance(rows, list) else None)
            if new_state:
                self.status.showMessage(f"Плейлист «{title}» добавлен в библиотеку VK")
            else:
                self.status.showMessage(f"Плейлист «{title}» убран из библиотеки VK")

        def on_err(err):
            self._playlist_library_busy = False
            reverted = not new_state
            self._set_playlist_override(payload, reverted)
            self._set_playlist_in_library(payload, reverted)
            try:
                if dlg.isVisible():
                    dlg.set_library_busy(False)
                    dlg.set_in_library(reverted)
            except RuntimeError:
                pass
            msg = str(getattr(err, "message", "") or err or "неизвестная ошибка")
            log.info("Не удалось изменить библиотеку плейлистов VK: %s", msg)
            self.status.showMessage(f"Не удалось обновить библиотеку VK: {msg}")

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def _sync_playlist_views(self, rows: list[dict] | None = None) -> None:
        try:
            if rows is None:
                rows = self.playlists_repo.list_all()
            formatted = ShowcaseService._playlist_rows_with_subtitle(list(rows or []))
        except Exception:
            log.debug("Не удалось обновить витрину плейлистов", exc_info=True)
            return
        try:
            self.carousel.set_playlists(formatted)
            self.carousel_heading.setVisible(bool(formatted))
            self.playlists_page.set_playlists(formatted)
            self._remember_classic_playlists(formatted)
        except Exception:
            pass

    def _on_playlist_preview_queue(self, dlg: PlaylistPreviewDialog) -> None:
        def add(rows: list[dict]) -> None:
            rows = list(rows or [])
            if not rows:
                self.status.showMessage("В плейлисте нет треков для очереди")
                return
            self._remember_covers(rows)
            for row in rows:
                self.playback.queue.add_to_end(PlaybackService._item_from_row(row))
            self.playback.queue_changed.emit()
            self.status.showMessage(f"Добавлено в очередь треков: {len(rows)}")

        self._with_preview_tracks(dlg, add)

    def _load_playlist(self, payload: dict) -> None:
        if not payload:
            return
        if payload.get("rows") and str(payload.get("id", "")).startswith(("smart_", "vkpl_", "vkb_")):
            self._open_collection(payload)
            return

        req = self._track_page_req = self._track_page_req + 1
        title = str(payload.get("title") or "Плейлист")

        if self.vk_client is None:
            def local_work():
                return self._load_local_playlist_tracks(str(payload.get("id") or ""))

            def on_local(rows):
                if req != self._track_page_req:
                    return
                if rows:
                    self._show_rows(rows, source_label=title, switch_to_list=True)
                else:
                    self.status.showMessage(f"Плейлист «{title}» недоступен офлайн. Войдите в VK.")

            run_task(self.pool, local_work, on_result=on_local, on_error=self._on_background_error)
            return

        pl = self._playlist_from_payload(payload)
        self.status.showMessage(f"Загрузка плейлиста: {pl.title}...")

        def work():
            return self.library_service.load_playlist_tracks(self.vk_client, pl)  # type: ignore[arg-type]

        def on_ok(rows):
            if req != self._track_page_req:
                return
            self._show_rows(rows, source_label=pl.title, switch_to_list=True)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=self._on_vk_error)

    def _play_playlist(self, payload: dict) -> None:
        if not payload:
            return
        title = str(payload.get("title") or "Плейлист")
        self._set_classic_source("text", title)
        ctx = self._playlist_context_from_payload(payload)
        playlist_context = f"playlist:{ctx[0]}:{ctx[1]}" if ctx else None

        if self.vk_client is None:
            def local_work():
                return self._load_local_playlist_tracks(str(payload.get("id") or ""))

            def on_local(rows):
                if rows:
                    self._remember_covers(rows)
                    self._play_rows_standard(
                        rows, start_track_id=rows[0]["id"], playlist_context=playlist_context
                    )
                else:
                    self.status.showMessage(f"Плейлист «{title}» недоступен офлайн. Войдите в VK.")

            run_task(self.pool, local_work, on_result=on_local, on_error=self._on_background_error)
            return

        pl = self._playlist_from_payload(payload)
        self.status.showMessage(f"Загрузка плейлиста: {pl.title}...")

        def work():
            return self.library_service.load_playlist_tracks(self.vk_client, pl)  # type: ignore[arg-type]

        def on_ok(rows):
            if rows:
                self._remember_covers(rows)
                self._play_rows_standard(
                    rows, start_track_id=rows[0]["id"], playlist_context=playlist_context
                )
            else:
                self.status.showMessage(f"В плейлисте «{pl.title}» нет треков")

        run_task(self.pool, work, on_result=on_ok, on_error_obj=self._on_vk_error)

    def search_tracks(self) -> None:
        q = self.search_edit.text().strip()
        if not q:
            return
        if not self._require_vk():
            return
        req = self._track_page_req = self._track_page_req + 1
        self._set_classic_source("search", q)
        self.status.showMessage(f"Поиск: {q}...")

        def work():
            return self.library_service.search(self.vk_client, q, count=50)  # type: ignore[arg-type]

        def on_ok(rows):
            if req != self._track_page_req:
                return
            self._show_rows(rows, source_label=f"Поиск: {q}", switch_to_list=True)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=self._on_vk_error)

    def _clear_search(self) -> None:
        self.search_edit.clear()
        self._set_classic_source("default")
        if self.vk_client is not None:
            self.load_my_music(activate=False)
        else:
            self.reload_library()

    def _show_rows(self, rows: list[dict], *, source_label: str = "", switch_to_list: bool = True) -> None:
        ids = [r["id"] for r in rows if r.get("id")]
        merged = self.tracks_repo.get_by_ids(ids)
        by_id = {r["id"]: r for r in merged}
        display = [by_id.get(r["id"], r) for r in rows]
        self._library_rows = display
        self._remember_covers(display)
        self.track_list.set_tracks(display)
        self.track_list.set_playing_track(self._current_track_id, self._playing)
        if source_label:
            self.section_title.setText(source_label.removesuffix(" VK"))
            if not source_label.startswith("Поиск:"):
                self._set_classic_source("text", source_label.removesuffix(" VK"))
        if switch_to_list:
            self._switch_to_library_page()
        suffix = f" ({source_label})" if source_label else ""
        if not display:
            self.status.showMessage(f"Треков не найдено{suffix}. Проверьте права токена (audio) или попробуйте другой запрос.")
        else:
            self.status.showMessage(f"Треков: {len(display)}{suffix}")
        self.eq_animator.refresh()

    def _on_vk_error(self, err) -> None:
        safe_err = sanitize_sensitive(str(err))
        if isinstance(err, VkCaptchaRequired):
            dlg = CaptchaDialog(err.challenge, self.pool, self)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.solution:
                self.status.showMessage("Капча введена. Повторите действие.")
            else:
                self.status.showMessage("Капча отменена")
            return
        if isinstance(err, VkTwoFactorRequired):
            QMessageBox.warning(self, "VK", f"Требуется двухфакторная авторизация:\n{safe_err}")
            return
        if isinstance(err, VkAuthError):
            self.status.showMessage("Сессия VK недействительна. Войдите снова.")
            self.set_vk_client(None)
            QMessageBox.warning(self, "VK", f"Ошибка авторизации VK:\n{safe_err}")
            return
        if isinstance(err, VkNetworkError):
            self.status.showMessage("Ошибка сети VK. Можно слушать кэшированные треки.")
            QMessageBox.warning(self, "VK", f"Ошибка сети:\n{safe_err}")
            return
        log.warning("VK error: %s", safe_err)
        QMessageBox.warning(self, "VK", f"Ошибка:\n{safe_err}")

    def _on_background_error(self, err) -> None:
        log.info("Фоновая загрузка витрины не выполнена (работают локальные данные): %s", sanitize_sensitive(str(err)))
        self.status.showMessage("Часть данных VK временно недоступна — показаны локальные подборки")

    def reload_library(self, *, switch_to_list: bool = False) -> None:
        def load():
            self.library_service.refresh_membership_from_db()
            return self.tracks_repo.list_my_music(5000)

        def on_loaded(rows):
            self._library_rows = rows
            self._remember_covers(rows)
            self.track_list.set_tracks(rows)
            self.track_list.set_playing_track(self._current_track_id, self._playing)
            self._repaint_library_badges()
            if switch_to_list:
                self._switch_to_library_page()
            self.eq_animator.refresh()
            self.status.showMessage(f"Треков в локальной библиотеке: {len(rows)}")

        def on_err(err):
            self.status.showMessage(f"Ошибка загрузки библиотеки: {sanitize_sensitive(str(err))}")

        run_task(self.pool, load, on_result=on_loaded, on_error=on_err)

    def add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Выберите аудиофайлы",
            str(Path.home()),
            "Audio (*.mp3 *.flac *.wav *.m4a *.aac *.ogg *.opus *.mp4);;All files (*.*)",
        )
        if not files:
            return
        paths = [Path(f) for f in files]

        def save():
            for path in paths:
                name = path.stem
                artist, title = ("Локальный файл", name)
                if " - " in name:
                    a, t = name.split(" - ", 1)
                    artist, title = a.strip() or artist, t.strip() or name
                track_id = f"local:{path.resolve()}"
                self.tracks_repo.upsert_local_track(
                    track_id=track_id, title=title, artist=artist, duration_sec=0, local_audio_path=str(path.resolve())
                )
            return len(paths)

        def on_saved(count):
            self.reload_library()
            self._mix_active = False
            self.playback.play_files(paths)
            self.status.showMessage(f"Добавлено файлов: {count}")

        def on_error(err):
            QMessageBox.warning(self, "Ошибка", f"Не удалось добавить файлы:\n{err}")

        run_task(self.pool, save, on_result=on_saved, on_error=on_error)

    # ------------------------------------------------------------- playback UI

    # ------------------------------------------------------------- volume sync

    def _on_user_volume_changed(self, value: int) -> None:
        """User wheel/drag/mute changed the slider target (already animated)."""
        try:
            v = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            return
        self._volume_target = v
        self._volume_dirty = True
        # Single-shot 300ms debounce: only the last step writes SQLite/config.json.
        self._volume_save_timer.start(VOLUME_SAVE_DEBOUNCE_MS)
        self._volume_send_pending = v
        now = time.monotonic()
        last = float(getattr(self, "_volume_send_last_at", 0.0))
        elapsed_ms = (now - last) * 1000.0 if last > 0.0 else 1e9
        if last <= 0.0 or elapsed_ms >= VOLUME_SEND_THROTTLE_MS:
            # Leading edge: first tick reaches mpv immediately.
            self._flush_volume_send()
        elif not self._volume_send_timer.isActive():
            # Trailing edge: coalesce rapid ticks into one latest-target update.
            delay_ms = max(1, int(round(VOLUME_SEND_THROTTLE_MS - elapsed_ms)))
            self._volume_send_timer.start(delay_ms)

    def _flush_volume_send(self) -> None:
        try:
            self._volume_send_timer.stop()
        except Exception:
            pass
        pending = getattr(self, "_volume_send_pending", None)
        self._volume_send_pending = None
        if pending is None:
            return
        try:
            v = max(0, min(100, int(pending)))
        except (TypeError, ValueError):
            return
        self._volume_send_last_at = time.monotonic()
        if v == getattr(self, "_volume_sent", None):
            return
        self._volume_sent = v
        try:
            self.playback.set_volume(v)
        except Exception:
            log.warning("Не удалось отправить громкость в плеер", exc_info=True)

    def _on_player_volume_changed(self, volume: int) -> None:
        """Apply mpv volume observer updates, ignoring stale echoes during user input."""
        try:
            v = max(0, min(100, int(volume)))
        except (TypeError, ValueError):
            return
        slider = getattr(self.player_bar, "volume", None)
        if slider is None:
            return
        if getattr(self, "_volume_send_pending", None) is not None:
            return
        if self._volume_send_timer.isActive():
            return
        try:
            if slider.is_user_adjusting():
                return
        except Exception:
            pass
        last = float(getattr(self, "_volume_send_last_at", 0.0))
        if last > 0.0 and (time.monotonic() - last) * 1000.0 < VOLUME_ECHO_HOLD_MS:
            return
        display_raw = getattr(slider, "_display_volume", None)
        if display_raw is None:
            display_raw = slider.value()
        display = float(display_raw)
        if slider.value() == v and abs(display - float(v)) < 0.01:
            self._volume_sent = v
            return
        blocked = slider.blockSignals(True)
        try:
            slider.setValue(v)
        finally:
            slider.blockSignals(blocked)
        self._volume_target = v
        self._volume_sent = v
        try:
            self.player_bar.apply_external_volume(v)
        except Exception:
            pass

    def _save_volume_now(self) -> None:
        try:
            self._volume_save_timer.stop()
        except Exception:
            pass
        if getattr(self, "_volume_send_pending", None) is not None:
            self._flush_volume_send()
        raw_v = getattr(self, "_volume_target", None)
        if raw_v is None:
            raw_v = self.player_bar.volume.value()
        try:
            v = max(0, min(100, int(raw_v)))
        except (TypeError, ValueError):
            v = 80
        self._volume_dirty = False
        try:
            self.playback.save_state()
        except Exception:
            log.warning("Не удалось сохранить громкость в SQLite", exc_info=True)
        cfg = getattr(self, "config", None)
        if cfg is not None:
            try:
                cfg.volume = v
                save_config(cfg)
            except Exception:
                log.warning("Не удалось сохранить громкость в config.json", exc_info=True)

    def _flush_volume_on_close(self) -> None:
        """Before closing: flush coalesced mpv update and pending debounced save."""
        try:
            self._volume_send_timer.stop()
        except Exception:
            pass
        if getattr(self, "_volume_send_pending", None) is not None:
            self._flush_volume_send()
        active_save = False
        try:
            active_save = self._volume_save_timer.isActive()
            self._volume_save_timer.stop()
        except Exception:
            pass
        if not active_save and not getattr(self, "_volume_dirty", False):
            return
        raw_v = getattr(self, "_volume_target", None)
        if raw_v is None:
            raw_v = self.player_bar.volume.value()
        try:
            v = max(0, min(100, int(raw_v)))
        except (TypeError, ValueError):
            v = 80
        self._volume_dirty = False
        cfg = getattr(self, "config", None)
        if cfg is not None:
            try:
                cfg.volume = v
                save_config(cfg)
            except Exception:
                log.warning("Не удалось сохранить громкость в config.json", exc_info=True)

    def _on_playing_changed(self, playing: bool) -> None:
        self._playing = bool(playing)
        if self._playing:
            self.player_bar.set_buffering(False)
        self._sync_playing_ui()
        if self._playing and self._mix_active:
            self._maybe_prefetch_mix()

    def _on_pause_changed(self, paused: bool) -> None:
        # Compatibility wrapper; UI subscribes to PlaybackService.playing_changed.
        self._on_playing_changed(not paused)

    def _sync_playing_ui(self) -> None:
        mix_playing = self._is_mix_playing()
        self.player_bar.set_playing(self._playing)
        self.track_list.set_playing_track(self._current_track_id, self._playing)
        self.home_showcase.set_playing_state(
            track_id=self._current_track_id,
            playing=self._playing,
            mix_playing=mix_playing,
        )
        try:
            self.classic_home.set_mix_playing(mix_playing)
        except Exception:
            pass
        self.eq_animator.refresh()

    def _on_playback_status(self, msg: str) -> None:
        # Playback status messages are used only for buffering/stop UI state;
        # they are never displayed as an overlay/toast plate over the window.
        lower = (msg or "").lower()
        if "буфериз" in lower or "получаем ссылку" in lower or "обновляем ссылку" in lower:
            self.player_bar.set_buffering(True)
        elif "воспроизвед" in lower or "играет" in lower:
            self.player_bar.set_buffering(False)
        if msg in ("Конец очереди", "Очередь пуста") or "Воспроизведение остановлено" in msg:
            self.player_bar.set_buffering(False)
            if msg != "Очередь пуста" or not self._has_active_source():
                self._on_playing_changed(False)

    def _has_active_source(self) -> bool:
        return bool(getattr(self.playback, "_has_active_source", False))

    def _on_lyrics_toggled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self.lyrics_placeholder.setVisible(False)
        self.lyrics_drawer.setVisible(enabled)
        if enabled:
            self._load_lyrics_for_current()

    def _load_lyrics_for_current(self) -> None:
        track_id = self._current_track_id
        req = int(getattr(self, "_lyrics_req_id", 0)) + 1
        self._lyrics_req_id = req
        if not track_id:
            self.lyrics_view.setPlainText("Выберите трек, чтобы увидеть текст песни")
            return
        if self.vk_client is None:
            self.lyrics_view.setPlainText(
                "Для загрузки текста песни из VK нужен вход в аккаунт (вкладка «Настройки»).\n\n"
                "Воспроизведение музыки продолжается."
            )
            return

        client = self.vk_client
        self.lyrics_view.setPlainText("Загружаем текст песни…")

        def work():
            rows = self.tracks_repo.get_by_ids([track_id])
            lyrics_id = rows[0].get("lyrics_id") if rows else None
            if not lyrics_id:
                return None
            row = rows[0]
            parts = str(track_id).split("_", 1)
            try:
                oid, aid = int(parts[0]), int(parts[1])
            except (ValueError, IndexError):
                oid, aid = 0, 0
            track = Track(
                owner_id=oid,
                audio_id=aid,
                title=str(row.get("title") or ""),
                artist=str(row.get("artist") or ""),
                duration_sec=int(row.get("duration_sec") or 0),
                lyrics_id=int(lyrics_id),
            )
            return client.get_lyrics(track)

        def on_ok(lyrics) -> None:
            if req != getattr(self, "_lyrics_req_id", 0) or track_id != self._current_track_id:
                return
            if lyrics is None:
                self.lyrics_view.setPlainText("Для этого трека в VK нет текста песни.")
                return
            text = str(getattr(lyrics, "text", "") or "").strip()
            if text.startswith("{") and text.endswith("}"):
                try:
                    import json

                    data = json.loads(text)
                    if isinstance(data, dict):
                        inner = data.get("lyrics") if isinstance(data.get("lyrics"), dict) else data
                        text = str(inner.get("text") or text).strip()
                except Exception:
                    pass
            if not text and getattr(lyrics, "timestamps", None):
                text = "\n".join(line for _t, line in lyrics.timestamps if line)
            self.lyrics_view.setPlainText(text or "Текст песни пуст.")

        def on_err(err) -> None:
            if req != getattr(self, "_lyrics_req_id", 0):
                return
            log.info("Не удалось загрузить текст песни: %s", sanitize_sensitive(str(err)))
            self.lyrics_view.setPlainText(
                "Не удалось загрузить текст песни из VK (сеть, права токена или капча).\n\n"
                "Музыка продолжает играть."
            )

        run_task(self.pool, work, on_result=on_ok, on_error=on_err)

    def _on_queue_toggled(self, enabled: bool) -> None:
        self.queue_drawer.setVisible(bool(enabled))

    def _on_play_button(self) -> None:
        try:
            has_source = self._has_active_source()
            has_current = self.playback.queue.current is not None
            log.info("UI: play button pressed has_source=%s has_current=%s rows=%s", has_source, has_current, len(self._library_rows))
            if has_source or has_current:
                self.playback.toggle_pause()
                return
            if self.track_list.isVisibleTo(self):
                row = self.track_list.currentRow()
                if 0 <= row < len(self._library_rows):
                    self.play_from_library_index(row)
                    return
            # Nothing selected/loaded: on «Главная» start VK Микс, otherwise first library track.
            if self.pages.currentWidget() is self.home_scroll:
                self.start_mix(self._mix_mood)
            elif self._library_rows:
                self.play_from_library_index(0)
            else:
                self.reload_library()
                self.status.showMessage("Выберите трек в списке")
        except Exception:
            log.exception("Ошибка при нажатии Play")

    def _play_rows_standard(
        self,
        rows: list[dict],
        *,
        start_track_id: str | None = None,
        playlist_context: tuple[int, int] | None = None,
    ) -> None:
        self._mix_active = False
        self.playback.play_rows(
            rows,
            start_track_id=start_track_id or (rows[0]["id"] if rows else None),
            playlist_context=playlist_context,
        )
        self._sync_playing_ui()

    def play_from_library_index(self, index: int) -> None:
        self._play_from_list(self.track_list, index)

    def _on_list_play_toggle(self) -> None:
        self.playback.toggle_pause()
        self._sync_playing_ui()

    def _on_queue_item_activated(self, order_pos: int) -> None:
        if (
            order_pos == self.playback.queue.current_index
            and self.playback.queue.current is not None
            and (self._has_active_source() or self._playing)
        ):
            self.playback.toggle_pause()
            self._sync_playing_ui()
            return
        self.playback.jump_to(order_pos)

    def _play_from_list(self, tl: TrackListWidget, index: int) -> None:
        list_rows = tl.current_rows() if tl is not self.track_list else (self._library_rows or tl.current_rows())
        if not (0 <= index < len(list_rows)):
            self.status.showMessage("Не удалось запустить трек: неверный индекс")
            return

        # Grids on «Главная» play the whole 10-track section starting from the clicked track.
        pool_rows = list_rows
        for section in (self.home_showcase.recent_section, self.home_showcase.new_section):
            if tl in section.track_lists:
                pool_rows = section.all_tracks() or list_rows
                break

        ids = [row["id"] for row in pool_rows if row.get("id")]
        start_id = list_rows[index]["id"]

        # Repeated click on the already active track toggles pause instead of restart.
        current_q = self.playback.queue.current
        if (
            not self._mix_active
            and current_q is not None
            and current_q.track_id == start_id
            and (self._has_active_source() or self._playing)
        ):
            self.playback.toggle_pause()
            self._sync_playing_ui()
            return

        # Use the already-loaded list rows as-is: no synchronous SQLite get_by_ids
        # in the click handler. Cache/URL/history checks happen in PlaybackService's
        # background switch job.
        if not pool_rows:
            self.status.showMessage("Список треков пуст, воспроизведение невозможно")
            return
        merged = [dict(r) for r in pool_rows]
        log.info("UI: play_from_list idx=%s start=%s rows=%s", index, start_id, len(merged))
        self._play_rows_standard(merged, start_track_id=start_id)

    def _item_from_list_row(self, tl: TrackListWidget, index: int) -> QueueItem | None:
        row = self._library_rows[index] if tl is self.track_list and 0 <= index < len(self._library_rows) else tl.row_at(index)
        if not row:
            return None
        return PlaybackService._item_from_row(row)

    def _list_play_next(self, tl: TrackListWidget, index: int) -> None:
        item = self._item_from_list_row(tl, index)
        if item:
            self.playback.queue.play_next(item)
            self.playback.queue_changed.emit()
            self.status.showMessage("Трек добавлен следующим")

    def _list_add_to_end(self, tl: TrackListWidget, index: int) -> None:
        item = self._item_from_list_row(tl, index)
        if item:
            self.playback.queue.add_to_end(item)
            self.playback.queue_changed.emit()
            self.status.showMessage("Трек добавлен в конец очереди")

    def queue_play_next(self, index: int) -> None:
        self._list_play_next(self.track_list, index)

    def queue_add_to_end(self, index: int) -> None:
        self._list_add_to_end(self.track_list, index)

    def _repaint_library_badges(self) -> None:
        self.track_list.viewport().update()
        for tl in self.home_showcase.all_track_lists():
            tl.viewport().update()
        self.queue_panel.refresh_library_badges()
        self._sync_player_bar_library_button()

    def _current_item_row(self) -> dict | None:
        item = self.playback.queue.current
        if item is None:
            return None
        base = {
            "id": item.track_id,
            "track_id": item.track_id,
            "title": item.title,
            "artist": item.artist,
            "duration_sec": getattr(item, "duration_sec", 0),
            "url": getattr(item, "url", None),
            "local_audio_path": getattr(item, "local_audio_path", None),
        }
        try:
            rows = self.tracks_repo.get_by_ids([item.track_id])
            if rows:
                merged = dict(rows[0])
                for k, v in base.items():
                    if v is not None:
                        merged[k] = v
                return merged
        except Exception:
            pass
        return base

    def _sync_player_bar_library_button(self) -> None:
        track_id = self._current_track_id or (
            self.playback.queue.current.track_id if self.playback.queue.current else ""
        )
        if not track_id or self.playback.queue.current is None:
            self.player_bar.set_library_state(False, enabled=False)
            return
        is_local = str(track_id).startswith("local:")
        in_lib = False
        if not is_local:
            item = self.playback.queue.current
            try:
                if bool(getattr(self.library_service, "_mem_loaded", False)):
                    in_lib = bool(self.library_service.is_in_my_music(item))
                else:
                    # Never block track switch on a first-time SQLite membership load.
                    in_lib = str(getattr(item, "source", "") or "") in ("library", "local")
                    self._refresh_library_button_membership_async(track_id, item)
            except Exception:
                in_lib = False
        self.player_bar.set_library_state(in_lib, enabled=not is_local)

    def _refresh_library_button_membership_async(self, track_id: str, item) -> None:
        sample = {
            "id": track_id,
            "title": str(getattr(item, "title", "") or ""),
            "artist": str(getattr(item, "artist", "") or ""),
        }

        def work():
            try:
                return bool(self.library_service.is_in_my_music(sample))
            except Exception:
                return False

        def on_ok(in_lib):
            cur = self.playback.queue.current
            if cur is None or str(cur.track_id) != str(track_id):
                return
            if self._current_track_id and str(self._current_track_id) != str(track_id):
                return
            self.player_bar.set_library_state(bool(in_lib), enabled=True)

        run_task(self.pool, work, on_result=on_ok)

    def _toggle_current_in_library(self) -> None:
        row = self._current_item_row()
        if row:
            self._toggle_row_in_library(row)

    def _toggle_row_in_library(self, source, index: int | None = None) -> None:
        if isinstance(source, TrackListWidget):
            row = (
                self._library_rows[index]
                if source is self.track_list and index is not None and 0 <= index < len(self._library_rows)
                else (source.row_at(index) if index is not None else None)
            )
        elif isinstance(source, dict):
            row = source
        else:
            row = None

        if not row:
            return

        track_id = str(row.get("id") or "")
        if track_id.startswith("local:"):
            self.status.showMessage("Локальный файл уже в вашей библиотеке")
            return

        currently_in = self.library_service.is_in_my_music(row)
        target_in = not currently_in
        title = str(row.get("title") or "Трек")

        # Immediate optimistic flip so the 140ms scale-pop lands on the new glyph without lag.
        self.library_service.mark_in_my_music_optimistic(row, target_in)
        self._repaint_library_badges()

        client = self.vk_client

        def work():
            if target_in:
                return self.library_service.add_to_my_music(client, row)
            self.library_service.remove_from_my_music(client, row)
            return None

        def on_ok(_res):
            self._repaint_library_badges()
            if target_in:
                self.status.showMessage(f"Добавлено в Мою музыку: {title}")
            else:
                self.status.showMessage(f"Удалено из Моей музыки: {title}")

        def on_err(err):
            # Roll back optimistic state on failure.
            self.library_service.mark_in_my_music_optimistic(row, currently_in)
            self._repaint_library_badges()
            self._on_vk_error(err)

        run_task(self.pool, work, on_result=on_ok, on_error_obj=on_err)

    def _current_row(self) -> dict | None:
        idx = self.track_list.currentRow()
        if 0 <= idx < len(self._library_rows):
            return self._library_rows[idx]
        return None

    def _item_from_library(self, index: int) -> QueueItem | None:
        if not (0 <= index < len(self._library_rows)):
            return None
        row = self._library_rows[index]
        return PlaybackService._item_from_row(row)

    def _download_row(self, row: dict | None) -> None:
        if not row:
            return
        if row.get("url"):
            self.status.showMessage("Скачивание трека в кэш...")
            self.playback.cache_track_async(PlaybackService._item_from_row(row))
            return
        # No URL in row (e.g. from DB or recommendation): resolve via VK in background first.
        if self.vk_client is not None and self.playback._is_vk_track(PlaybackService._item_from_row(row)):
            item = PlaybackService._item_from_row(row)
            self.status.showMessage("Получаем ссылку для кэширования...")

            def work():
                owner_s, audio_s = item.track_id.split("_", 1)
                t = Track(owner_id=int(owner_s), audio_id=int(audio_s), title=item.title, artist=item.artist,
                          duration_sec=item.duration_sec, url=None,
                          access_key=getattr(item, "access_key", None))
                return self.vk_client.resolve_stream_url(t)  # type: ignore[union-attr]

            def on_url(url: str):
                item.url = url
                self.playback.cache_track_async(item)

            run_task(self.pool, work, on_result=on_url, on_error=self._on_background_error)
        else:
            self.status.showMessage("У трека нет URL для скачивания (локальный или нужно загрузить из VK).")

    def download_selected(self, index: int | None = None) -> None:
        row = self._library_rows[index] if index is not None and 0 <= index < len(self._library_rows) else self._current_row()
        self._download_row(row)

    def download_current_list(self) -> None:
        if not self.download_queue:
            self.status.showMessage("Кэш-сервис недоступен")
            return
        rows = [r for r in self._library_rows if r.get("url") or r.get("local_audio_path")]
        if not rows:
            self.status.showMessage("Нет треков для скачивания")
            return
        self.download_queue.enqueue(rows)

    def clear_cache(self, *, confirm: bool = True, on_ok=None, on_error=None) -> None:
        if not self.cache_service:
            if callable(on_error):
                on_error(RuntimeError("Кэш-сервис недоступен"))
            else:
                self.status.showMessage("Кэш-сервис недоступен")
            return
        if confirm and QMessageBox.question(self, "Очистить кэш", "Удалить все закэшированные аудиофайлы?") != QMessageBox.StandardButton.Yes:
            return

        def work():
            current = self.playback.queue.current.track_id if self.playback.queue.current else None
            exclude = {current} if current else set()
            return self.cache_service.clear_all(exclude_track_ids=exclude)

        def ok_cb(removed):
            self.reload_library()
            self.status.showMessage(f"Удалено файлов из кэша: {removed}")
            if callable(on_ok):
                on_ok(removed)

        def err_cb(e):
            self.status.showMessage(f"Ошибка очистки кэша: {e}")
            if callable(on_error):
                on_error(e)
            else:
                QMessageBox.warning(self, "Кэш", str(e))

        run_task(self.pool, work, on_result=ok_cb, on_error=err_cb)

    def _clear_cache_from_settings(self) -> None:
        self.settings_view.set_cache_status("info", "Очищаем кэшированные аудиофайлы в фоне…")
        self.clear_cache(
            confirm=False,
            on_ok=lambda removed: (
                self.settings_view.refresh_cache_info(force=True),
                self.settings_view.set_cache_status(
                    "ok",
                    f"Кэш очищен: удалено файлов {removed}. Текущий играющий трек и его файл не удалялись.",
                ),
            ),
            on_error=lambda err: (
                self.settings_view.refresh_cache_info(force=True),
                self.settings_view.set_cache_status(
                    "error", f"Не удалось очистить кэш: {sanitize_sensitive(str(err))}"
                ),
            ),
        )

    def _on_download_progress(self, done: int, total: int, _name: str) -> None:
        if total:
            self.status.showMessage(f"Скачивание: {done}/{total}")

    def _on_download_finished(self, ok: int, failed: int) -> None:
        self.status.showMessage(f"Скачивание завершено: {ok} ок, {failed} ошибок")
        self.reload_library()

    def _on_item_cached(self, track_id: str, path: str) -> None:
        for row in self._library_rows:
            if row["id"] == track_id:
                row["local_audio_path"] = path
        for item in self.playback.queue.items:
            if item.track_id == track_id:
                item.local_audio_path = path
        self.track_list.set_tracks(self._library_rows)
        self.track_list.set_playing_track(self._current_track_id, self._playing)
        self.eq_animator.refresh()

    def _clear_queue(self) -> None:
        self._mix_active = False
        self._mix_req_id += 1
        self.playback.queue.set_items([], start_track_id=None)
        self.playback.queue_changed.emit()
        self.playback.stop()
        self.playback.track_changed.emit(None)
        self._playing = False
        self._sync_playing_ui()
        self.status.showMessage("Очередь очищена")

    def _on_queue_changed(self) -> None:
        self._refresh_queue()
        if self._mix_active:
            self._maybe_prefetch_mix()

    def _refresh_queue(self) -> None:
        ordered = self.playback.queue.ordered_items()
        current = int(self.playback.queue.current_index)
        items_sig = tuple(
            (str(it.track_id), str(it.title), str(it.artist), int(it.duration_sec or 0))
            for it in ordered
        )
        classic = getattr(self, "_layout_preset", LAYOUT_ISLANDS) == LAYOUT_CLASSIC
        classic_visible = classic or bool(getattr(self.classic_sidebar, "isVisible", lambda: False)())
        if items_sig != getattr(self, "_queue_items_sig", None):
            self._queue_items_sig = items_sig
            self._queue_ui_sig = (current, items_sig)
            self.queue_panel.set_items(ordered, current)
            if classic_visible:
                try:
                    self.classic_sidebar.set_queue(ordered, current)
                except Exception:
                    pass
            self._queue_current_ui = current
        elif current != getattr(self, "_queue_current_ui", None):
            self._queue_ui_sig = (current, items_sig)
            self.queue_panel.set_current(current)
            if classic_visible:
                try:
                    self.classic_sidebar.set_current(current)
                except Exception:
                    pass
            self._queue_current_ui = current
        self.player_bar.set_shuffle(self.playback.queue.shuffle)
        self.player_bar.set_repeat(self.playback.queue.repeat_mode)

    def _on_track_changed(self, item) -> None:
        t_ui = time.perf_counter()
        self._current_track_id = item.track_id if item else None
        cover_ms = 0.0
        if item is None:
            self.player_bar.set_track("Ничего не играет", "")
        else:
            url = self._track_covers.get(item.track_id)
            cover = None
            t_cover = time.perf_counter()
            if url:
                cover = self.cover_cache.get(
                    url, size=self.player_bar.cover_size(), radius=self.player_bar.cover_radius(), seed=item.track_id
                )
            self.player_bar.set_track(item.title, item.artist, item.track_id, cover=cover)
            cover_ms = (time.perf_counter() - t_cover) * 1000.0
        self._sync_playing_ui()
        self._sync_player_bar_library_button()
        self._apply_equalizer_to_player()
        if self._mix_active:
            self._maybe_prefetch_mix()
        ui_ms = (time.perf_counter() - t_ui) * 1000.0
        note = getattr(self.playback, "note_ui_timing", None)
        if callable(note):
            try:
                note(ui_update_ms=ui_ms, cover_load_ms=cover_ms)
            except Exception:
                pass

    # ------------------------------------------------------------------ VK Mix

    def _is_mix_playing(self) -> bool:
        return bool(self._mix_active and self._playing and self._has_active_source())

    def on_mix_hero_clicked(self) -> None:
        # Toggle pause/resume when this mix session is already loaded in the player.
        if (
            self._mix_active
            and self.playback.queue.current is not None
            and (self._has_active_source() or self._playing)
        ):
            self.playback.toggle_pause()
            return
        self.start_mix(self._mix_mood)

    @staticmethod
    def _normalize_mix_settings(settings: dict | None) -> dict:
        data = settings if isinstance(settings, dict) else {}
        mood = data.get("mood")
        if mood in (None, "", "default") or mood not in MOODS:
            mood = None
        familiarity = data.get("familiarity")
        if familiarity not in MIX_FAMILIARITY_VALUES:
            familiarity = None
        language = data.get("language")
        if language not in MIX_LANGUAGE_VALUES:
            language = None
        return {"mood": mood, "familiarity": familiarity, "language": language}

    def current_mix_settings(self) -> dict:
        return self._normalize_mix_settings({
            "mood": None if self._mix_mood in (None, "", "default") else self._mix_mood,
            "familiarity": self._mix_familiarity,
            "language": self._mix_language,
        })

    def _persist_mix_settings(self) -> None:
        try:
            self.state_repo.save_mix_settings(self.current_mix_settings())
        except Exception:
            log.warning("Не удалось сохранить настройки VK Микса", exc_info=True)

    def open_mix_settings(self) -> MixSettingsDialog:
        dlg = self.mix_settings_dialog
        if dlg is not None:
            try:
                if dlg.isVisible():
                    dlg.raise_()
                    dlg.activateWindow()
                    return dlg
            except RuntimeError:
                self.mix_settings_dialog = None
        dlg = MixSettingsDialog(self, settings=self.current_mix_settings())
        self.mix_settings_dialog = dlg
        dlg.settings_applied.connect(self.apply_mix_settings)
        dlg.finished.connect(lambda _code, d=dlg: self._on_mix_settings_dialog_closed(d))
        dlg.open()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _on_mix_settings_dialog_closed(self, dlg) -> None:
        if self.mix_settings_dialog is dlg:
            self.mix_settings_dialog = None

    def apply_mix_settings(self, settings: dict | None) -> None:
        norm = self._normalize_mix_settings(settings)
        self._mix_mood = norm["mood"] or "default"
        self._mix_familiarity = norm["familiarity"]
        self._mix_language = norm["language"]
        self._mix_variant = 0
        self._persist_mix_settings()
        self.home_showcase.hero.set_mood(self._mix_mood, emit=False)
        self.home_showcase.hero.set_filters_state(norm)
        try:
            self.classic_home.set_mix_filters(norm)
        except Exception:
            pass
        if self._mix_active or self._mix_starting:
            self.start_mix()
        else:
            self.status.showMessage("Настройки VK Микса сохранены")

    def on_mix_mood_changed(self, mood: str) -> None:
        self._mix_mood = mood if mood in MOODS else "default"
        self._mix_variant = 0
        self.home_showcase.hero.set_mood(self._mix_mood, emit=False)
        self.home_showcase.hero.set_filters_state(self.current_mix_settings())
        try:
            self.classic_home.set_mix_filters(self.current_mix_settings())
        except Exception:
            pass
        self._persist_mix_settings()
        if self._is_mix_playing():
            self.start_mix(self._mix_mood)

    def start_mix(self, mood: str | None = None) -> None:
        if mood:
            self._mix_mood = mood if mood in MOODS else "default"
            self.home_showcase.hero.set_mood(self._mix_mood, emit=False)
            self.home_showcase.hero.set_filters_state(self.current_mix_settings())
        self._mix_req_id += 1
        req = self._mix_req_id
        self._mix_variant = 0
        self._mix_seen_ids = set()
        self._mix_starting = True
        self.home_showcase.hero.play_btn.setEnabled(False)
        self.status.showMessage("Запускаем VK Микс...")

        client = self.vk_client
        mood_value = self._mix_mood
        familiarity_value = self._mix_familiarity
        language_value = self._mix_language

        def work():
            lib_rows = self.tracks_repo.list_recent(500)
            rows = self.showcase_service.build_mix_batch(
                client,
                mood=mood_value,
                familiarity=familiarity_value,
                language=language_value,
                library_rows=lib_rows,
                exclude_ids=set(),
                seed_track=None,
                variant=0,
                count=45,
            )
            if not rows and client is not None:
                try:
                    rows = self.library_service.load_my_music(client, limit=120)
                    log.info("VK Mix fallback: метод audio.get (load_my_music) вернул %d треков", len(rows or []))
                except Exception as e:
                    log.info("Fallback load_my_music для микса не удался (%s, code=%s)", type(e).__name__, getattr(e, "code", None))
            if len(rows) < 4:
                rows = self._dedup_shuffled(rows, lib_rows, target=30)
            return rows

        def on_ok(rows):
            self._mix_starting = False
            self.home_showcase.hero.play_btn.setEnabled(True)
            if req != self._mix_req_id:
                return
            rows = list(rows or [])
            if not rows:
                self._mix_active = False
                self.status.showMessage("Нет треков для VK Микса. Добавьте музыку или войдите в VK.")
                self._sync_playing_ui()
                return
            self._mix_active = True
            self._mix_seen_ids.update(str(r["id"]) for r in rows if r.get("id"))
            self._remember_covers(rows)
            log.info(
                "VK Mix запущен: метод=%s, треков=%d, next_from=%s (mood=%s, familiarity=%s, language=%s)",
                self.showcase_service.last_mix_method or ("audio.get (load_my_music)" if client is not None else "local"),
                len(rows), self.showcase_service.last_mix_next_from or "-",
                mood_value, familiarity_value or "-", language_value or "-",
            )
            self.playback.play_rows(rows, start_track_id=rows[0]["id"])
            label = MOOD_LABELS_LOOKUP.get(mood_value, "По умолчанию")
            self.status.showMessage(f"VK Микс ({label}): {len(rows)} треков, поток продолжится автоматически")
            self._sync_playing_ui()
            QTimer.singleShot(600, self._maybe_prefetch_mix)

        def on_err(err):
            self._mix_starting = False
            self.home_showcase.hero.play_btn.setEnabled(True)
            if req != self._mix_req_id:
                return
            self._mix_active = False
            log.warning("Не удалось запустить VK Микс: %s", err)
            self.status.showMessage("Не удалось запустить VK Микс. Проверьте сеть или попробуйте снова.")
            self._sync_playing_ui()

        run_task(self.pool, work, on_result=on_ok, on_error=on_err)

    @staticmethod
    def _dedup_shuffled(primary: list[dict], extra: list[dict], *, target: int) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()
        for r in list(primary or []) + list(extra or []):
            rid = r.get("id")
            if rid and rid not in seen:
                seen.add(rid)
                out.append(r)
        random.Random(42).shuffle(out)
        return out[:target]

    def _maybe_prefetch_mix(self) -> None:
        if not self._mix_active or self._mix_prefetching or self._mix_starting:
            return
        queue = self.playback.queue
        if queue.current is None:
            return

        ordered = queue.ordered_items()
        pos = queue.current_index
        remaining = (len(ordered) - 1 - pos) if pos >= 0 else len(ordered)
        if remaining >= 14:
            return

        queue_ids = {it.track_id for it in queue.items}
        seen = set(self._mix_seen_ids) | queue_ids
        if len(seen) > 900:
            # Keep memory bounded on very long listening sessions.
            self._mix_seen_ids = set(list(self._mix_seen_ids)[-300:]) | queue_ids
            seen = set(self._mix_seen_ids) | queue_ids

        variant = self._mix_variant
        self._mix_variant += 1
        mood = self._mix_mood
        familiarity = self._mix_familiarity
        language = self._mix_language
        client = self.vk_client
        seed = None
        if variant % 2 == 1 and self._current_track_id:
            seed = self.showcase_service.track_from_row({"id": self._current_track_id})

        self._mix_prefetching = True

        def work():
            return self.showcase_service.build_mix_batch(
                client,
                mood=mood,
                familiarity=familiarity,
                language=language,
                exclude_ids=seen,
                seed_track=seed,
                variant=variant,
                count=30,
            )

        def on_ok(rows):
            self._mix_prefetching = False
            if not self._mix_active or not rows:
                return
            log.info(
                "VK Mix догрузка: метод=%s, получено=%d, next_from=%s",
                self.showcase_service.last_mix_method or "library",
                self.showcase_service.last_mix_track_count or len(rows),
                self.showcase_service.last_mix_next_from or "-",
            )
            existing = {it.track_id for it in self.playback.queue.items}
            added = 0
            for row in rows:
                rid = row.get("id")
                if rid and rid not in existing:
                    existing.add(rid)
                    self._mix_seen_ids.add(rid)
                    self.playback.queue.add_to_end(PlaybackService._item_from_row(row))
                    added += 1
            if added:
                self._remember_covers(rows)
                self.playback.queue_changed.emit()

        def on_err(err):
            self._mix_prefetching = False
            log.debug("Предзагрузка порции VK Микса не удалась: %s", err)

        run_task(self.pool, work, on_result=on_ok, on_error=on_err)

    # ------------------------------------------------------------------ closing

    def closeEvent(self, event) -> None:
        try:
            self._flush_style_persist()
        except Exception:
            pass
        try:
            self.equalizer_popup.hide()
        except Exception:
            pass
        try:
            self.settings_view.cancel_logout_confirmation()
        except Exception:
            pass
        try:
            self._stop_browser_login()
        except Exception:
            pass
        really_quit = bool(self.app.property("really_quit")) if self.app else False
        minimize = bool(self.app.property("minimize_to_tray")) if self.app else True
        tray_available = bool(self.app.property("tray_available")) if self.app else False
        if not really_quit and minimize and tray_available:
            event.ignore()
            self.hide()
            self.status.showMessage("Приложение свернуто в трей")
            return
        if not really_quit and minimize and not tray_available:
            log.warning("Трей недоступен, выполняется обычное закрытие")
        self.eq_animator.stop_now()
        self.home_showcase.stop_animations()
        try:
            self.player_bar.stop_animations()
        except Exception:
            pass
        try:
            self._flush_volume_on_close()
        except Exception:
            log.exception("Ошибка при сохранении громкости")
        try:
            self.playback.save_state()
        except Exception:
            log.exception("Ошибка при сохранении состояния")
        try:
            self.shutdown_background()
        except Exception:
            pass
        try:
            self.playback.player.shutdown()
        except Exception:
            log.exception("Ошибка при остановке плеера")
        super().closeEvent(event)
