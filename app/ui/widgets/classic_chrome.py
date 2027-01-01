"""Meridius Classic chrome: compact top bar, left sidebar and mini now-playing queue."""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.player.queue import QueueItem
from app.vk_client.models import positive_user_id
from app.ui.theme import (
    PALETTE,
    ElidedLabel,
    cover_pixmap,
    current_layout_preset,
    icon,
    make_circular_pixmap,
    make_widget_background_opaque,
    restore_widget_background,
)
from app.ui.ui_i18n import t
from app.ui.ui_animations import install_smooth_wheel
from app.ui.ui_icons import render_icon_pixmap
from app.ui.ui_themes import LAYOUT_CLASSIC

SIDEBAR_WIDTH = 220
TOPBAR_HEIGHT = 40
SETTINGS_BUTTON_SIZE = 36
SETTINGS_BUTTON_ICON_SIZE = 20
SETTINGS_MORPH_DURATION_MS = 200
QUEUE_ROW_HEIGHT = 44
QUEUE_COVER_SIZE = 34
PROFILE_AVATAR_SIZE = 116


def _initials(text: str, fallback: str = "VK") -> str:
    parts = [p for p in str(text or "").replace("_", " ").split() if p]
    if not parts:
        return fallback
    if len(parts) == 1:
        return parts[0][:1].upper()
    return (parts[0][:1] + parts[1][:1]).upper()


def _initials_avatar_pixmap(
    text: str,
    size: int = PROFILE_AVATAR_SIZE,
    dpr: float = 1.0,
    *,
    radius: int | None = None,
) -> QPixmap:
    """Build a square initials stub and pass it through the shared circle mask."""
    del radius  # legacy kwarg kept only for compatibility; avatars are always circular
    size = max(1, int(size))
    try:
        ratio = max(0.5, float(dpr or 1.0))
    except (TypeError, ValueError):
        ratio = 1.0
    px = max(1, int(round(size * ratio)))
    source = QPixmap(px, px)
    source.fill(QColor(PALETTE.get("surface_hover", "#222226")))
    painter = QPainter(source)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    font = QFont("Segoe UI")
    font.setPixelSize(max(18, int(size * 0.34)))
    font.setWeight(QFont.Weight.DemiBold)
    painter.setFont(font)
    painter.setPen(QColor(PALETTE.get("text", "#F0F0F2")))
    painter.drawText(source.rect(), int(Qt.AlignmentFlag.AlignCenter), _initials(text))
    painter.end()
    return make_circular_pixmap(source, size, ratio)


class AnimatedSettingsCloseButton(QAbstractButton):
    """Classic top-right morph button: theme settings gear <-> rounded close cross.

    Progress p=0.0 paints the symmetric gear (rotating 0->90 deg while fading
    out); p=1.0 paints the close cross (counter-rotating -45->0 deg, scaling
    0.85->1.0 while fading in). QVariantAnimation 200ms OutCubic drives p.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicMenuButton")
        self.setFixedSize(SETTINGS_BUTTON_SIZE, SETTINGS_BUTTON_SIZE)
        self.setIconSize(QSize(SETTINGS_BUTTON_ICON_SIZE, SETTINGS_BUTTON_ICON_SIZE))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._progress = 0.0
        self._settings_open = False
        self._hovered = False

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(SETTINGS_MORPH_DURATION_MS)
        self._anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutCubic))
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(0.0)
        self._anim.valueChanged.connect(self._on_anim_value)
        self._anim.finished.connect(self._on_anim_finished)
        self.refresh_language()

    # ------------------------------------------------------------- state API

    def settings_open(self) -> bool:
        return bool(self._settings_open)

    def progress(self) -> float:
        return float(self._progress)

    def is_animating(self) -> bool:
        return self._anim.state() == QVariantAnimation.State.Running

    def set_settings_open(self, is_open: bool, *, animated: bool = True) -> None:
        open_state = bool(is_open)
        target = 1.0 if open_state else 0.0
        self._settings_open = open_state
        self.refresh_language()
        self._anim.stop()
        if not animated or abs(self._progress - target) < 1e-6:
            self._progress = target
            self.update()
            return
        self._anim.setStartValue(float(self._progress))
        self._anim.setEndValue(target)
        self._anim.start()

    def _on_anim_value(self, value) -> None:
        try:
            self._progress = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        self.update()

    def _on_anim_finished(self) -> None:
        self._progress = 1.0 if self._settings_open else 0.0
        self.update()

    # -------------------------------------------------------------- theming

    def refresh_theme(self) -> None:
        self.update()

    def refresh_language(self) -> None:
        key = "classic.close_settings" if self._settings_open else "classic.menu"
        text = t(key)
        self.setToolTip(text)
        self.setAccessibleName(text)
        self.update()

    def _icon_color(self) -> str:
        if self._hovered or self.isDown():
            return PALETTE.get("icon_hover", PALETTE.get("text", "#F0F0F2"))
        return PALETTE.get("icon_idle", "#8E8E93")

    # --------------------------------------------------------------- input

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    # ------------------------------------------------------------- painting

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        if self._hovered or self.isDown():
            key = "classic_active" if self.isDown() else "classic_hover"
            fallback = PALETTE.get("surface_active" if self.isDown() else "surface_hover", "#222226")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(PALETTE.get(key, fallback)))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0), 10.0, 10.0)

        p = max(0.0, min(1.0, float(self._progress)))
        color = self._icon_color()
        try:
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        except Exception:
            dpr = 1.0
        gear = render_icon_pixmap("settings", SETTINGS_BUTTON_ICON_SIZE, color, dpr=dpr)
        cross = render_icon_pixmap("close", SETTINGS_BUTTON_ICON_SIZE, color, dpr=dpr)
        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        half = SETTINGS_BUTTON_ICON_SIZE / 2.0

        if p < 0.999:
            painter.save()
            painter.setOpacity(max(0.0, 1.0 - p))
            painter.translate(center)
            painter.rotate(90.0 * p)
            painter.drawPixmap(QPointF(-half, -half), gear)
            painter.restore()

        if p > 0.001:
            painter.save()
            painter.setOpacity(p)
            painter.translate(center)
            painter.rotate(-45.0 * (1.0 - p))
            scale = 0.85 + 0.15 * p
            painter.scale(scale, scale)
            painter.drawPixmap(QPointF(-half, -half), cross)
            painter.restore()

        painter.end()


class ClassicTopBar(QWidget):
    """Compact 40px top bar for the Meridius Classic layout."""

    back_clicked = Signal()
    forward_clicked = Signal()
    settings_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicTopBar")
        self.setFixedHeight(TOPBAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.brand = QWidget()
        self.brand.setObjectName("ClassicTopBrand")
        self.brand.setFixedWidth(SIDEBAR_WIDTH)
        brand_lay = QHBoxLayout(self.brand)
        brand_lay.setContentsMargins(0, 0, 0, 0)
        self.title_label = QLabel(t("app.title"))
        self.title_label.setObjectName("ClassicTopTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_lay.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.brand, 0)

        main = QWidget()
        main.setObjectName("ClassicTopMain")
        main_lay = QHBoxLayout(main)
        main_lay.setContentsMargins(12, 0, 10, 0)
        main_lay.setSpacing(4)
        self.back_btn = QPushButton()
        self.back_btn.setObjectName("ClassicHistoryButton")
        self.back_btn.setFixedSize(28, 28)
        self.back_btn.setIconSize(QSize(18, 18))
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self.back_clicked)
        self.forward_btn = QPushButton()
        self.forward_btn.setObjectName("ClassicHistoryButton")
        self.forward_btn.setFixedSize(28, 28)
        self.forward_btn.setIconSize(QSize(18, 18))
        self.forward_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.forward_btn.clicked.connect(self.forward_clicked)
        main_lay.addWidget(self.back_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        main_lay.addWidget(self.forward_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        main_lay.addStretch(1)

        self.menu_btn = AnimatedSettingsCloseButton()
        self.menu_btn.clicked.connect(lambda _checked=False: self.settings_clicked.emit())
        main_lay.addWidget(self.menu_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(main, 1)

        self.set_history_state(False, False)
        self.refresh_theme()
        self.refresh_language()

    def set_history_state(self, can_back: bool, can_forward: bool) -> None:
        self.back_btn.setEnabled(bool(can_back))
        self.forward_btn.setEnabled(bool(can_forward))

    def refresh_theme(self) -> None:
        self.back_btn.setIcon(icon("chevron_left", 18, PALETTE.get("icon_idle", "#8E8E93")))
        self.forward_btn.setIcon(icon("chevron_right", 18, PALETTE.get("icon_idle", "#8E8E93")))
        self.menu_btn.refresh_theme()
        self.update()

    def set_settings_open(self, is_open: bool, *, animated: bool = True) -> None:
        self.menu_btn.set_settings_open(is_open, animated=animated)

    def refresh_language(self) -> None:
        self.title_label.setText(t("app.title"))
        self.back_btn.setToolTip(t("classic.back"))
        self.back_btn.setAccessibleName(t("classic.back"))
        self.forward_btn.setToolTip(t("classic.forward"))
        self.forward_btn.setAccessibleName(t("classic.forward"))
        self.menu_btn.refresh_language()


class ClassicQueueRow(QFrame):
    """One dense 44px queue row in the classic sidebar."""

    activated = Signal(int)

    def __init__(
        self,
        order_pos: int,
        item: QueueItem,
        *,
        cover_cache=None,
        cover_url_lookup: Callable[[str], str | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.order_pos = int(order_pos)
        self.item = item
        self._cover_cache = cover_cache
        self._cover_url_lookup = cover_url_lookup
        self.setObjectName("ClassicQueueRow")
        self.setFixedHeight(QUEUE_ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("current", False)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 8, 0)
        lay.setSpacing(8)
        self.cover = QLabel()
        self.cover.setObjectName("ClassicQueueCover")
        self.cover.setFixedSize(QUEUE_COVER_SIZE, QUEUE_COVER_SIZE)
        self.cover.setScaledContents(True)
        self.cover.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)
        self.title_label = ElidedLabel(item.title or "—")
        self.title_label.setObjectName("ClassicQueueTitle")
        self.title_label.setProperty("current", False)
        self.title_label.setFixedHeight(17)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.artist_label = ElidedLabel(item.artist or "")
        self.artist_label.setObjectName("ClassicQueueArtist")
        self.artist_label.setFixedHeight(14)
        self.artist_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.artist_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_col.addStretch(1)
        text_col.addWidget(self.title_label, 0)
        text_col.addWidget(self.artist_label, 0)
        text_col.addStretch(1)
        lay.addLayout(text_col, 1)
        self.refresh_cover()

    def refresh_cover(self) -> None:
        url = ""
        if self._cover_url_lookup is not None:
            try:
                url = str(self._cover_url_lookup(self.item.track_id) or "")
            except Exception:
                url = ""
        seed = self.item.track_id or self.item.title or "track"
        pix = None
        if self._cover_cache is not None and url:
            try:
                pix = self._cover_cache.get(url, size=QUEUE_COVER_SIZE, radius=4, seed=seed)
            except Exception:
                pix = None
        if pix is None or pix.isNull():
            pix = cover_pixmap(QUEUE_COVER_SIZE, seed, radius=4)
        self.cover.setPixmap(pix)

    def set_current(self, current: bool) -> None:
        current = bool(current)
        if bool(self.property("current")) == current:
            return
        for w in (self, self.title_label):
            w.setProperty("current", current)
            try:
                w.style().unpolish(w)
                w.style().polish(w)
            except Exception:
                pass
            w.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.activated.emit(self.order_pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ClassicSidebar(QWidget):
    """Fixed 220px dark sidebar: profile, search, 3 nav items, now-playing queue."""

    nav_requested = Signal(str)
    search_requested = Signal(str)
    queue_item_activated = Signal(int)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        cover_cache=None,
        cover_url_lookup: Callable[[str], str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicSidebar")
        self.setFixedWidth(SIDEBAR_WIDTH)
        self._cover_cache = cover_cache
        self._cover_url_lookup = cover_url_lookup
        self._profile = None
        self._profile_photo_url = ""
        self._profile_name = ""
        self._profile_handle = ""
        self._queue_items: list[QueueItem] = []
        self._queue_rows: list[ClassicQueueRow] = []
        self._current_pos = -1
        self._source_text = t("classic.source.default")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Profile block
        profile = QWidget()
        profile.setObjectName("ClassicProfileBlock")
        prof_lay = QVBoxLayout(profile)
        prof_lay.setContentsMargins(12, 16, 12, 10)
        prof_lay.setSpacing(4)
        self.avatar_label = QLabel()
        self.avatar_label.setObjectName("ClassicProfileAvatar")
        self.avatar_label.setFixedSize(PROFILE_AVATAR_SIZE, PROFILE_AVATAR_SIZE)
        self.avatar_label.setScaledContents(False)
        self.avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prof_lay.addWidget(self.avatar_label, 0, Qt.AlignmentFlag.AlignHCenter)
        self.name_label = QLabel(t("classic.guest"))
        self.name_label.setObjectName("ClassicProfileName")
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.name_label.setWordWrap(True)
        prof_lay.addWidget(self.name_label)
        self.handle_label = QLabel(t("classic.guest_handle"))
        self.handle_label.setObjectName("ClassicProfileHandle")
        self.handle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        prof_lay.addWidget(self.handle_label)
        root.addWidget(profile, 0)

        # 2. Search
        search_wrap = QWidget()
        search_wrap.setObjectName("ClassicSearchWrap")
        search_lay = QHBoxLayout(search_wrap)
        search_lay.setContentsMargins(14, 4, 14, 10)
        search_lay.setSpacing(0)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("ClassicSearchEdit")
        self.search_edit.setPlaceholderText(t("main.search_placeholder"))
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedHeight(32)
        self._search_action = self.search_edit.addAction(
            icon("search", 16, PALETTE.get("icon_idle", "#8E8E93")),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        self.search_edit.returnPressed.connect(self._emit_search)
        search_lay.addWidget(self.search_edit, 1)
        root.addWidget(search_wrap, 0)

        # 3. Navigation: only Home / Music / Explore.
        nav = QWidget()
        nav.setObjectName("ClassicNavBlock")
        nav_lay = QVBoxLayout(nav)
        nav_lay.setContentsMargins(10, 0, 10, 8)
        nav_lay.setSpacing(2)
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self.nav_buttons: dict[str, QPushButton] = {}
        self._nav_icons = {
            "home": "home",
            "vk_library": "music",
            "discover": "explore",
            "playlists": "queue_music",
        }
        for kind, label_key in (
            ("home", "classic.nav.home"),
            ("vk_library", "classic.nav.music"),
            ("discover", "classic.nav.discover"),
            ("playlists", "nav.playlists"),
        ):
            btn = QPushButton(t(label_key))
            btn.setObjectName("ClassicNavButton")
            btn.setProperty("navKey", kind)
            btn.setProperty("i18nKey", label_key)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setIconSize(QSize(18, 18))
            btn.setFixedHeight(38)
            btn.clicked.connect(lambda _checked=False, k=kind: self.nav_requested.emit(k))
            self._nav_group.addButton(btn)
            nav_lay.addWidget(btn, 0)
            self.nav_buttons[kind] = btn
        root.addWidget(nav, 0)

        # 4. Now playing header + queue list
        header = QWidget()
        header.setObjectName("ClassicNowPlayingHeader")
        head_lay = QVBoxLayout(header)
        head_lay.setContentsMargins(16, 10, 16, 6)
        head_lay.setSpacing(2)
        self.now_playing_title = QLabel(t("classic.now_playing"))
        self.now_playing_title.setObjectName("ClassicNowPlayingTitle")
        head_lay.addWidget(self.now_playing_title)
        self.source_label = QLabel(self._source_text)
        self.source_label.setObjectName("ClassicNowPlayingSource")
        self.source_label.setWordWrap(False)
        head_lay.addWidget(self.source_label)
        root.addWidget(header, 0)

        self.queue_scroll = QScrollArea()
        self.queue_scroll.setObjectName("ClassicQueueScroll")
        self.queue_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.queue_scroll.setWidgetResizable(True)
        install_smooth_wheel(self.queue_scroll)
        self.queue_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.queue_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.queue_content = QWidget()
        self.queue_content.setObjectName("ClassicQueueContent")
        self.queue_content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.queue_layout = QVBoxLayout(self.queue_content)
        self.queue_layout.setContentsMargins(8, 0, 8, 68)
        self.queue_layout.setSpacing(2)
        self.queue_layout.addStretch(1)
        self.queue_scroll.setWidget(self.queue_content)
        try:
            self.queue_scroll.viewport().setObjectName("ClassicQueueViewport")
        except Exception:
            pass
        self.apply_opaque_backgrounds()
        root.addWidget(self.queue_scroll, 1)

        self.set_profile(None)
        self.refresh_theme()
        self.refresh_language()

    # ------------------------------------------------------------- profile

    def _opaque_widgets(self) -> tuple[QWidget | None, ...]:
        try:
            viewport = self.queue_scroll.viewport()
        except Exception:
            viewport = None
        return (self, self.queue_scroll, viewport, self.queue_content)

    def apply_opaque_backgrounds(self) -> None:
        """Keep sidebar + «Сейчас играет» scroll/viewport opaque over GIF/video."""
        color = PALETTE.get("sidebar_bg", "#0F0F10")
        for widget in self._opaque_widgets():
            make_widget_background_opaque(widget, color)

    def restore_opaque_backgrounds(self) -> None:
        for widget in self._opaque_widgets():
            restore_widget_background(widget)

    def _avatar_dpr(self) -> float:
        try:
            return max(1.0, float(self.devicePixelRatioF() or 1.0))
        except Exception:
            return 1.0

    def _apply_avatar(self) -> None:
        dpr = self._avatar_dpr()
        if self._profile_photo_url and self._cover_cache is not None:
            try:
                uid = (
                    positive_user_id(getattr(self._profile, "user_id", None))
                    if self._profile is not None
                    else None
                )
                source = None
                cached_fn = getattr(self._cover_cache, "cached_pixmap", None)
                if callable(cached_fn):
                    source = cached_fn(
                        self._profile_photo_url,
                        size=PROFILE_AVATAR_SIZE,
                        radius=0,
                        seed=f"avatar_{uid or self._profile_name}",
                    )
                if source is None or source.isNull():
                    avatar_path = str(getattr(self._profile, "avatar_path", None) or "").strip()
                    file_fn = getattr(self._cover_cache, "pixmap_from_file", None)
                    if avatar_path and callable(file_fn):
                        source = file_fn(avatar_path, size=PROFILE_AVATAR_SIZE, radius=0, dpr=dpr)
                if source is None or source.isNull():
                    source = self._cover_cache.get(
                        self._profile_photo_url,
                        size=PROFILE_AVATAR_SIZE,
                        radius=0,
                        seed=f"avatar_{uid or self._profile_name}",
                    )
                if source is not None and not source.isNull():
                    self.avatar_label.setPixmap(
                        make_circular_pixmap(source, PROFILE_AVATAR_SIZE, dpr)
                    )
                    return
            except Exception:
                pass
        self.avatar_label.setPixmap(
            _initials_avatar_pixmap(self._profile_name or "VK", PROFILE_AVATAR_SIZE, dpr)
        )

    def set_profile(self, profile) -> None:
        self._profile = profile
        if profile is None:
            self._profile_name = t("classic.guest")
            self._profile_handle = t("classic.guest_handle")
            self._profile_photo_url = ""
        else:
            uid = positive_user_id(getattr(profile, "user_id", None))
            name = str(getattr(profile, "display_name", "") or ("VK" if uid is None else f"id{uid}"))
            domain = str(getattr(profile, "domain", None) or getattr(profile, "screen_name", None) or "").strip()
            # If only numeric id is known, never show the stale guest stub.
            self._profile_name = name
            if domain:
                self._profile_handle = f"@{domain}"
            else:
                self._profile_handle = f"id{uid}" if uid is not None else ""
            self._profile_photo_url = str(getattr(profile, "photo_url", "") or "")
        self.name_label.setText(self._profile_name)
        self.handle_label.setText(self._profile_handle)
        self._apply_avatar()

    def refresh_covers(self) -> None:
        self._apply_avatar()
        for row in self._queue_rows:
            row.refresh_cover()

    # ---------------------------------------------------------------- nav

    def set_active(self, kind: str) -> None:
        active = kind if kind in self.nav_buttons else ""
        self._nav_group.setExclusive(False)
        for key, btn in self.nav_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == active)
            btn.blockSignals(False)
        self._nav_group.setExclusive(True)
        self._refresh_nav_icons()

    def active_nav(self) -> str:
        for key, btn in self.nav_buttons.items():
            if btn.isChecked():
                return key
        return ""

    def _refresh_nav_icons(self) -> None:
        active_color = "#FFFFFF"
        idle_color = PALETTE.get("icon_idle", "#8E8E93")
        for kind, btn in self.nav_buttons.items():
            name = self._nav_icons.get(kind, "music")
            btn.setIcon(icon(name, 18, active_color if btn.isChecked() else idle_color))

    # -------------------------------------------------------------- search

    def _emit_search(self) -> None:
        self.search_requested.emit(self.search_edit.text().strip())

    def set_search_text(self, text: str) -> None:
        if self.search_edit.text() == text:
            return
        self.search_edit.blockSignals(True)
        self.search_edit.setText(text)
        self.search_edit.blockSignals(False)

    # --------------------------------------------------------------- queue

    def set_source(self, text: str) -> None:
        self._source_text = str(text or t("classic.source.default"))
        self.source_label.setText(self._source_text)
        self.source_label.setToolTip(self._source_text)

    def set_queue(self, items: list[QueueItem], current_pos: int) -> None:
        self._queue_items = list(items)
        self._current_pos = int(current_pos)
        while self.queue_layout.count():
            item = self.queue_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._queue_rows = []
        for pos, queue_item in enumerate(self._queue_items):
            row = ClassicQueueRow(
                pos,
                queue_item,
                cover_cache=self._cover_cache,
                cover_url_lookup=self._cover_url_lookup,
            )
            row.set_current(pos == self._current_pos)
            row.activated.connect(self.queue_item_activated)
            self.queue_layout.addWidget(row, 0)
            self._queue_rows.append(row)
        self.queue_layout.addStretch(1)
        self.queue_content.adjustSize()

    def set_current(self, current_pos: int) -> None:
        pos = int(current_pos)
        old = int(getattr(self, "_current_pos", -1))
        if old == pos:
            return
        self._current_pos = pos
        # Only the old and new active rows change state (no full sidebar rebuild).
        for idx in {old, pos}:
            if 0 <= idx < len(self._queue_rows):
                self._queue_rows[idx].set_current(idx == pos)

    # ----------------------------------------------------------- lifecycle

    def refresh_language(self) -> None:
        self.search_edit.setPlaceholderText(t("main.search_placeholder"))
        self.now_playing_title.setText(t("classic.now_playing"))
        for kind, btn in self.nav_buttons.items():
            key = btn.property("i18nKey")
            if key:
                btn.setText(t(str(key)))
        if self._profile is None:
            self.name_label.setText(t("classic.guest"))
            self.handle_label.setText(t("classic.guest_handle"))
        self.source_label.setText(self._source_text)
        self.update()

    def refresh_theme(self) -> None:
        if current_layout_preset() == LAYOUT_CLASSIC:
            self.apply_opaque_backgrounds()
        else:
            self.restore_opaque_backgrounds()
        self._search_action.setIcon(icon("search", 16, PALETTE.get("icon_idle", "#8E8E93")))
        self._refresh_nav_icons()
        self._apply_avatar()
        # Covers themselves do not depend on the color scheme; keep them cached.
        self.update()
