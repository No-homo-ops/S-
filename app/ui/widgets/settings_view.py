"""«Настройки» screen: VK account, non-blocking authorization and cache storage cards."""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QRectF, QThreadPool, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.autostart import is_autostart_enabled, set_autostart
from app.paths import default_data_dir
from app.ui.layout_metrics import BOTTOM_OVERLAY_CLEARANCE
from app.ui.theme import PALETTE, current_layout_preset, current_theme_id
from app.ui.ui_animations import GOVERNOR, install_smooth_wheel
from app.ui.ui_i18n import get_language, normalize_language, t
from app.ui.ui_themes import (
    LAYOUT_CLASSIC,
    LAYOUT_ISLANDS,
    ThemeSpec,
    resolve_theme_id,
    theme_specs,
)
from app.ui.widgets.background_media import DimmingSlider, snap_dimming
from app.ui.widgets.equalizer_card import EqualizerCard
from app.vk_client.auth import friendly_oauth_error, oauth_error_from_text
from app.vk_client.errors import VkAuthError
from app.vk_client.models import UserProfile, positive_user_id
from app.workers.tasks import run_task

log = logging.getLogger(__name__)

ACCESS_TOKEN_RE = re.compile(r"(access_token=)[^&\s\"')]+", re.IGNORECASE)
CODE_PARAM_RE = re.compile(r"((?:^|[?&#\s])code=)[^&\s\"')]+", re.IGNORECASE)
REMIXSID_RE = re.compile(
    r"(remixsid=)(?!(?:True|False)(?:;|$|\s))[^&\s\"')]+",
    re.IGNORECASE,
)
INLINE_URL_TOKEN_RE = re.compile(r"access_token=([^&\s#]+)")


def extract_raw_token(text: str | None) -> str:
    """Extract bare token from a redirect URL or 'access_token=...' string for masking."""
    raw = (text or "").strip().strip('"').strip("'")
    m = INLINE_URL_TOKEN_RE.search(raw)
    if m:
        return m.group(1)
    if raw.startswith("access_token="):
        raw = raw.split("=", 1)[1].split("&", 1)[0]
    return raw


def mask_token(raw: str | None) -> str:
    """Safe masked token preview (`***...1a2b`) — never returns the full token."""
    token = extract_raw_token(raw)
    if not token:
        return "—"
    if token.startswith("vk1.") and len(token) >= 18:
        return f"{token[:6]}***...{token[-4:]}"
    if len(token) >= 16:
        return f"{token[:4]}***...{token[-4:]}"
    return "***..."


def sanitize_sensitive(text: Any, *secrets: str) -> str:
    """Remove tokens / access_token query params from any text before UI display or logging."""
    s = str(text or "")
    for sec in secrets:
        sec_s = (sec or "").strip()
        bare = extract_raw_token(sec_s)
        for candidate in {sec_s, bare}:
            if candidate and len(candidate) >= 4:
                s = s.replace(candidate, mask_token(candidate) if len(candidate) >= 16 else "***")
    s = ACCESS_TOKEN_RE.sub(r"\1***", s)
    s = CODE_PARAM_RE.sub(r"\1***", s)
    s = REMIXSID_RE.sub(r"\1***", s)
    return s


def is_stale_profile_record(uid: Any, rec: Any) -> bool:
    """True for legacy/placeholder/deleted profile cache entries (never a source of user_id)."""
    if isinstance(rec, dict):
        uid_value = positive_user_id(rec.get("user_id") or uid)
        first = str(rec.get("first_name") or "").strip()
        last = str(rec.get("last_name") or "").strip()
        screen = str(rec.get("screen_name") or rec.get("domain") or "").strip()
        photo = str(rec.get("photo_url") or "").strip()
    else:
        uid_value = positive_user_id(uid)
        first = last = screen = photo = ""
    if uid_value is None:
        return True
    if first.upper() == "DELETED" or last.upper() == "DELETED":
        return True
    if screen.lower() == f"id{uid_value}":
        return True
    if not (first or last or screen or photo):
        return True
    return False


def profile_error_detail(exc: BaseException) -> str:
    """Short safe profile error reason for log/tooltip: VK code+msg or exception type."""
    code = int(getattr(exc, "code", 0) or 0)
    raw_message = str(getattr(exc, "message", "") or "").strip()
    if raw_message:
        safe_msg = sanitize_sensitive(raw_message)[:180]
        if code:
            return f"VK error_code {code}: {safe_msg}"
        return safe_msg
    if code:
        return f"VK error_code {code}"
    text = sanitize_sensitive(str(exc or ""))[:180]
    if "empty_response" in text.lower() or "empty_response" in type(exc).__name__.lower():
        return "empty_response"
    chain: list[BaseException] = []
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen and len(chain) < 8:
        seen.add(id(node))
        chain.append(node)
        node = node.__cause__ or node.__context__
    reason = str(getattr(exc, "reason", "") or "").strip()
    if not reason:
        for item in chain:
            name = type(item).__name__
            low = f"{name} {item}".lower()
            if "certificate_verify_failed" in low or "sslerror" in low or "ssl:" in low or "ssl " in name.lower():
                reason = "SSLError"
                break
            if "readtimeout" in name.lower() or "read timeout" in low:
                reason = "ReadTimeout"
                break
            if "connecttimeout" in name.lower() or "connect timeout" in low:
                reason = "ConnectTimeout"
                break
            if "connect" in name.lower() or "connection" in name.lower() or "all connection attempts" in low:
                reason = "ConnectError"
                break
            if "timeout" in name.lower():
                reason = "Timeout"
                break
    if not reason:
        reason = type(exc).__name__ or "UnknownError"
    if text and text.lower() not in (reason.lower(), type(exc).__name__.lower()):
        return f"{reason}: {text}"
    return reason


def format_bytes(size: int | float) -> str:
    n = max(0.0, float(size or 0))
    if n < 1024:
        return f"{int(n)} Б"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} КБ"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.1f} МБ"
    return f"{n / 1024 ** 3:.2f} ГБ"


def initials_for(name: str, user_id: Any = "") -> str:
    parts = [p for p in (name or "").strip().split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    if parts and parts[0]:
        return parts[0][:2].upper()
    digits = "".join(ch for ch in str(user_id or "") if ch.isdigit())
    return (digits[-2:] if digits else "VK")[:2].upper()


def initials_avatar_pixmap(text: str, *, size: int = 56) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    path.addEllipse(0, 0, float(size), float(size))
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0, QColor(PALETTE["accent"]))
    grad.setColorAt(1, QColor(PALETTE["accent_press"]))
    p.fillPath(path, grad)
    font = QFont("Segoe UI", max(10, int(size * 0.32)))
    font.setWeight(QFont.Weight.DemiBold)
    p.setFont(font)
    p.setPen(QColor(PALETTE["white"]))
    p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, text)
    p.end()
    return pix


class ThemeSwatchButton(QPushButton):
    """Compact dark theme swatch: mini tile, accent circle/stripe and theme name."""

    def __init__(self, spec: ThemeSpec, parent: QWidget | None = None) -> None:
        super().__init__(t(f"theme.{spec.id}"), parent)
        self.theme_id = spec.id
        self.spec = spec
        self.setObjectName("ThemeSwatch")
        self.setCheckable(True)
        self.setFixedSize(120, 76)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_language()
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def _sync_language(self) -> None:
        label = t(f"theme.{self.spec.id}")
        self.setText(label)
        self.setToolTip(label)
        self.setAccessibleName(label)

    def refresh_language(self) -> None:
        self._sync_language()
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        outer = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        path = QPainterPath()
        path.addRoundedRect(outer, 11.0, 11.0)
        p.fillPath(path, QColor(self.spec.bg))
        border = QColor(self.spec.accent if self.isChecked() else self.spec.border)
        p.setPen(QPen(border, 2.2 if self.isChecked() else 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        inner = QRectF(outer.left() + 7.0, outer.top() + 6.0, outer.width() - 14.0, 30.0)
        inner_path = QPainterPath()
        inner_path.addRoundedRect(inner, 7.0, 7.0)
        p.fillPath(inner_path, QColor(self.spec.surface))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(self.spec.accent))
        p.drawEllipse(QRectF(inner.left() + 8.0, inner.top() + 8.0, 14.0, 14.0))
        p.setBrush(QColor(self.spec.accent_hover))
        p.drawRoundedRect(QRectF(inner.left() + 28.0, inner.top() + 11.0, inner.width() - 36.0, 8.0), 4.0, 4.0)

        font = QFont("Segoe UI", 9)
        font.setWeight(QFont.Weight.DemiBold if self.isChecked() else QFont.Weight.Medium)
        p.setFont(font)
        p.setPen(QColor(PALETTE["text"]))
        label_rect = QRectF(outer.left() + 5.0, outer.top() + 40.0, outer.width() - 10.0, 29.0)
        p.drawText(
            label_rect,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
            t(f"theme.{self.spec.id}"),
        )
        p.end()


class SettingsView(QWidget):
    login_requested = Signal(str)
    browser_login_requested = Signal()
    browser_login_cancel_requested = Signal()
    captcha_key_submitted = Signal(str)
    logout_requested = Signal()
    refresh_library_requested = Signal()
    clear_cache_requested = Signal()
    theme_selected = Signal(str)
    language_selected = Signal(str)
    background_path_selected = Signal(str)
    background_cleared = Signal()
    background_dimming_changed = Signal(int)
    background_autopause_changed = Signal(bool)
    equalizer_state_changed = Signal(bool, str, object)
    equalizer_preset_save_requested = Signal(str, object)
    equalizer_preset_delete_requested = Signal(str)
    layout_preset_selected = Signal(str)
    profile_changed = Signal(object)

    def __init__(self, host: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsView")
        self.host = host  # MainWindow (kept under a non-Qt name so QWidget.window() stays intact)
        self._profile_cache: dict[int, Any] = {}
        self._profile_inflight_token: str | None = None
        self._profile_req = 0
        self._profile_loading_uid: int | None = None
        self._profile_failed_token: str | None = None
        self._profile_expired_token: str | None = None
        self._profile_last_token: str | None = None
        self._profile_validated_token: str | None = None
        self._profile_task = None
        self._account_status_kind = "offline"
        self._avatar_url = ""
        self._cache_req = 0
        self._cache_last_ts = 0.0
        self._cache_confirm_pending = False
        self._captcha_req = 0
        self._captcha_open_url = ""
        self._auth_busy = False
        self._browser_waiting = False
        self._updating_autostart = False
        self._updating_background = False
        self._updating_language = False
        self.subtab = "general"
        self.background_path = ""
        self.background_dimming = 55
        self.background_autopause = True
        self.current_theme = current_theme_id()
        self._logout_confirm_active = False
        self._logout_confirm_remaining = 0
        self._logout_confirm_uid: int | None = None
        self._logout_confirm_timer = QTimer(self)
        self._logout_confirm_timer.setInterval(1000)
        self._logout_confirm_timer.timeout.connect(self._tick_logout_confirm)

        self._cache_confirm_timer = QTimer(self)
        self._cache_confirm_timer.setSingleShot(True)
        self._cache_confirm_timer.setInterval(5000)
        self._cache_confirm_timer.timeout.connect(self.reset_cache_confirmation)

        # Debounce rapid theme swatch clicks: only the last selected theme applies.
        self._pending_theme_id: str | None = None
        self._theme_debounce_timer = QTimer(self)
        self._theme_debounce_timer.setSingleShot(True)
        self._theme_debounce_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._theme_debounce_timer.setInterval(50)
        self._theme_debounce_timer.timeout.connect(self._emit_pending_theme)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("ContentScroll")
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)

        self.content = QWidget()
        self.content.setObjectName("SettingsContent")
        lay = QVBoxLayout(self.content)
        lay.setContentsMargins(28, 14, 28, BOTTOM_OVERLAY_CLEARANCE)
        lay.setSpacing(14)

        head = QVBoxLayout()
        head.setContentsMargins(0, 0, 0, 2)
        head.setSpacing(2)
        self.title_label = self._i18n_text(QLabel(t("settings.title")), "settings.title")
        self.title_label.setObjectName("SectionHeading")
        self.subtitle_label = self._i18n_text(QLabel(t("settings.subtitle")), "settings.subtitle")
        self.subtitle_label.setObjectName("Muted")
        head.addWidget(self.title_label)
        head.addWidget(self.subtitle_label)
        lay.addLayout(head)

        # Segmented island switcher for the three Settings sub-tabs.
        self.subtabs_island = QFrame(self.content)
        self.subtabs_island.setObjectName("SettingsSubTabsIsland")
        self.subtabs_island.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        sub_row = QHBoxLayout(self.subtabs_island)
        sub_row.setContentsMargins(0, 0, 0, 0)
        sub_row.setSpacing(4)
        self._subtab_group = QButtonGroup(self)
        self._subtab_group.setExclusive(True)
        self.subtab_buttons: dict[str, QPushButton] = {}
        for kind, key in (
            ("general", "settings.tab.general"),
            ("auth", "settings.tab.auth"),
            ("appearance", "settings.tab.appearance"),
        ):
            btn = self._i18n_text(QPushButton(t(key)), key)
            btn.setObjectName("SettingsSubTab")
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=kind: self.set_subtab(k))
            self._subtab_group.addButton(btn)
            sub_row.addWidget(btn, 0)
            self.subtab_buttons[kind] = btn
        lay.addWidget(self.subtabs_island, 0, Qt.AlignmentFlag.AlignLeft)

        self.subtabs = QStackedWidget(self.content)
        self.subtabs.setObjectName("SettingsSubTabsStack")
        self.subtabs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        # Page 0: «Общие» — language, autostart + cache card.
        self.general_page = QWidget()
        self.general_page.setObjectName("SettingsPage")
        general_lay = QVBoxLayout(self.general_page)
        general_lay.setContentsMargins(0, 0, 0, 0)
        general_lay.setSpacing(14)
        self.general_card = self._build_general_card()
        self.equalizer_card = EqualizerCard(self.content)
        self.equalizer_card.state_changed.connect(self.equalizer_state_changed.emit)
        self.equalizer_card.preset_save_requested.connect(self.equalizer_preset_save_requested.emit)
        self.equalizer_card.preset_delete_requested.connect(self.equalizer_preset_delete_requested.emit)
        self.cache_card = self._build_cache_card()
        general_lay.addWidget(self.general_card)
        general_lay.addWidget(self.equalizer_card)
        general_lay.addWidget(self.cache_card)
        general_lay.addStretch(1)
        self.subtabs.addWidget(self.general_page)

        # Page 1: «Авторизация» — VK account + auth card.
        self.auth_page = QWidget()
        self.auth_page.setObjectName("SettingsPage")
        auth_page_lay = QVBoxLayout(self.auth_page)
        auth_page_lay.setContentsMargins(0, 0, 0, 0)
        auth_page_lay.setSpacing(14)
        self.account_card = self._build_account_card()
        self.auth_card = self._build_auth_card()
        auth_page_lay.addWidget(self.account_card)
        auth_page_lay.addWidget(self.auth_card)
        auth_page_lay.addStretch(1)
        self.subtabs.addWidget(self.auth_page)

        # Page 2: «Внешний вид» — themes + background media card.
        self.appearance_page = QWidget()
        self.appearance_page.setObjectName("SettingsPage")
        appearance_lay = QVBoxLayout(self.appearance_page)
        appearance_lay.setContentsMargins(0, 0, 0, 0)
        appearance_lay.setSpacing(14)
        self.appearance_card = self._build_appearance_card()
        self.background_card = self._build_background_card()
        appearance_lay.addWidget(self.appearance_card)
        appearance_lay.addWidget(self.background_card)
        appearance_lay.addStretch(1)
        self.subtabs.addWidget(self.appearance_page)

        lay.addWidget(self.subtabs, 1)
        self.scroll.setWidget(self.content)
        install_smooth_wheel(self.scroll)
        outer.addWidget(self.scroll)
        self.set_subtab("general")

        cover_cache = getattr(self.host, "cover_cache", None)
        if cover_cache is not None:
            try:
                cover_cache.cover_ready.connect(self._on_cover_ready)
            except Exception:
                pass

        self.refresh_account_state()
        self.refresh_cache_info(force=True)

    # ------------------------------------------------------------------ helpers

    def _pool(self) -> QThreadPool:
        pool = getattr(self.host, "pool", None)
        return pool if pool is not None else QThreadPool.globalInstance()

    @staticmethod
    def _repolish(w: QWidget) -> None:
        style = w.style()
        style.unpolish(w)
        style.polish(w)

    @staticmethod
    def _i18n_text(widget: QWidget, key: str) -> QWidget:
        widget.setProperty("i18nKey", key)
        if hasattr(widget, "setText"):
            widget.setText(t(key))
        return widget

    @staticmethod
    def _i18n_tooltip(widget: QWidget, key: str) -> QWidget:
        widget.setProperty("i18nTooltipKey", key)
        widget.setToolTip(t(key))
        return widget

    @staticmethod
    def _i18n_placeholder(widget: QWidget, key: str) -> QWidget:
        widget.setProperty("i18nPlaceholderKey", key)
        if hasattr(widget, "setPlaceholderText"):
            widget.setPlaceholderText(t(key))
        return widget

    def _card(self, title_key: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("SettingsCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        box = QVBoxLayout(card)
        box.setContentsMargins(20, 16, 20, 18)
        box.setSpacing(12)
        title = self._i18n_text(QLabel(t(title_key)), title_key)
        title.setObjectName("SettingsCardTitle")
        box.addWidget(title)
        return card, box

    @staticmethod
    def _sub_box() -> tuple[QWidget, QVBoxLayout]:
        w = QWidget()
        w.setObjectName("SettingsSubBox")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        return w, lay

    # ------------------------------------------------------------ sub-tabs

    def set_subtab(self, kind: str) -> None:
        if kind not in ("general", "auth", "appearance"):
            kind = "general"
        if kind != "auth":
            self.cancel_logout_confirmation()
        self.subtab = kind
        index = {"general": 0, "auth": 1, "appearance": 2}[kind]
        self.subtabs.setCurrentIndex(index)
        for k, btn in self.subtab_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(k == kind)
            btn.blockSignals(False)
        self.update()

    def current_subtab(self) -> str:
        return self.subtab

    # ------------------------------------------------------------ general card

    def _build_general_card(self) -> QFrame:
        card, box = self._card("settings.general.title")

        self.language_title_label = self._i18n_text(
            QLabel(t("settings.language")), "settings.language"
        )
        self.language_title_label.setObjectName("SettingsPrimaryText")
        box.addWidget(self.language_title_label)
        self.language_hint_label = self._i18n_text(
            QLabel(t("settings.language.hint")), "settings.language.hint"
        )
        self.language_hint_label.setObjectName("Muted")
        self.language_hint_label.setWordWrap(True)
        box.addWidget(self.language_hint_label)

        lang_row = QHBoxLayout()
        lang_row.setContentsMargins(0, 0, 0, 0)
        lang_row.setSpacing(8)
        lang_island = QFrame(card)
        lang_island.setObjectName("SettingsSegmentedIsland")
        lang_island.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        lang_lay = QHBoxLayout(lang_island)
        lang_lay.setContentsMargins(0, 0, 0, 0)
        lang_lay.setSpacing(4)
        self._language_group = QButtonGroup(self)
        self._language_group.setExclusive(True)
        self.language_buttons: dict[str, QPushButton] = {}
        for lang_code in ("ru", "en"):
            btn = QPushButton(t(f"language.{lang_code}"))
            btn.setObjectName("SettingsSegmentedButton")
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, code=lang_code: self._on_language_clicked(code))
            self._language_group.addButton(btn)
            lang_lay.addWidget(btn, 0)
            self.language_buttons[lang_code] = btn
        lang_row.addWidget(lang_island, 0, Qt.AlignmentFlag.AlignLeft)
        lang_row.addStretch(1)
        box.addLayout(lang_row)
        self._set_language_checked(get_language())

        divider = QFrame()
        divider.setObjectName("CardDivider")
        divider.setFixedHeight(1)
        box.addWidget(divider)

        self.autostart_checkbox = self._i18n_text(
            QCheckBox(t("settings.autostart")), "settings.autostart"
        )
        self.autostart_checkbox.setObjectName("SettingsCheckBox")
        self.autostart_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self._i18n_tooltip(self.autostart_checkbox, "settings.autostart.tooltip")
        self.autostart_checkbox.toggled.connect(self._on_autostart_toggled)
        box.addWidget(self.autostart_checkbox)
        self.autostart_switch = self.autostart_checkbox

        self.autostart_note = QLabel("")
        self.autostart_note.setObjectName("Muted")
        self.autostart_note.setWordWrap(True)
        box.addWidget(self.autostart_note)
        self.refresh_autostart_state()
        return card

    def _set_language_checked(self, language: str | None) -> None:
        code = normalize_language(language)
        self._updating_language = True
        try:
            for key, btn in self.language_buttons.items():
                btn.blockSignals(True)
                btn.setChecked(key == code)
                btn.blockSignals(False)
        finally:
            self._updating_language = False

    def _on_language_clicked(self, code: str) -> None:
        if self._updating_language:
            return
        self._set_language_checked(code)
        self.language_selected.emit(normalize_language(code))

    # ---------------------------------------------------------- background card

    def _build_background_card(self) -> QFrame:
        card, box = self._card("background.title")

        self.background_hint_label = self._i18n_text(
            QLabel(t("background.hint")), "background.hint"
        )
        self.background_hint_label.setObjectName("Muted")
        self.background_hint_label.setWordWrap(True)
        box.addWidget(self.background_hint_label)

        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(8)
        self.background_name_label = QLabel(t("background.none"))
        self.background_name_label.setObjectName("SettingsValueText")
        self.background_name_label.setWordWrap(True)
        self.background_name_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        name_row.addWidget(self.background_name_label, 1)
        self.choose_background_btn = self._i18n_text(
            QPushButton(t("background.choose")), "background.choose"
        )
        self.choose_background_btn.setMinimumHeight(34)
        self.choose_background_btn.clicked.connect(self._choose_background_file)
        name_row.addWidget(self.choose_background_btn, 0)
        self.reset_background_btn = self._i18n_text(
            QPushButton(t("background.reset")), "background.reset"
        )
        self.reset_background_btn.setMinimumHeight(34)
        self.reset_background_btn.setEnabled(False)
        self.reset_background_btn.clicked.connect(self._reset_background)
        name_row.addWidget(self.reset_background_btn, 0)
        box.addLayout(name_row)

        dim_row = QHBoxLayout()
        dim_row.setContentsMargins(0, 0, 0, 0)
        dim_row.setSpacing(10)
        self.dimming_title_label = self._i18n_text(
            QLabel(t("background.dimming")), "background.dimming"
        )
        self.dimming_title_label.setObjectName("SettingsPrimaryText")
        dim_row.addWidget(self.dimming_title_label, 0)
        self.dimming_slider = DimmingSlider(card)
        self.dimming_slider.setMinimumWidth(180)
        self.dimming_slider.setValue(55)
        self.dimming_slider.valueChanged.connect(self._on_dimming_slider_changed)
        dim_row.addWidget(self.dimming_slider, 1)
        self.dimming_value_label = QLabel("55%")
        self.dimming_value_label.setObjectName("TimeLabel")
        self.dimming_value_label.setMinimumWidth(42)
        self.dimming_value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        dim_row.addWidget(self.dimming_value_label, 0)
        box.addLayout(dim_row)

        self.background_autopause_checkbox = self._i18n_text(
            QCheckBox(t("background.autopause")), "background.autopause"
        )
        self.background_autopause_checkbox.setObjectName("SettingsCheckBox")
        self.background_autopause_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.background_autopause_checkbox.setChecked(True)
        self.background_autopause_checkbox.toggled.connect(self._on_background_autopause_toggled)
        box.addWidget(self.background_autopause_checkbox)
        self._update_dimming_label(55)
        return card

    def _choose_background_file(self) -> None:
        start_dir = ""
        if self.background_path:
            try:
                start_dir = str(Path(self.background_path).parent)
            except Exception:
                start_dir = ""
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            t("background.dialog_title"),
            start_dir,
            t("background.filter"),
        )
        if selected:
            self.background_path_selected.emit(str(selected))

    def _reset_background(self) -> None:
        self.background_cleared.emit()

    def _update_dimming_label(self, value: int) -> None:
        self.dimming_value_label.setText(f"{snap_dimming(value)}%")

    def _on_dimming_slider_changed(self, value: int) -> None:
        snapped = snap_dimming(value)
        if snapped != value:
            self.dimming_slider.blockSignals(True)
            self.dimming_slider.setValue(snapped)
            self.dimming_slider.blockSignals(False)
        self._update_dimming_label(snapped)
        if self._updating_background:
            return
        self.background_dimming_changed.emit(snapped)

    def _on_background_autopause_toggled(self, checked: bool) -> None:
        self.background_autopause = bool(checked)
        if self._updating_background:
            return
        self.background_autopause_changed.emit(bool(checked))

    def set_background_path(self, path: str | None) -> None:
        self.background_path = str(path or "").strip()
        if self.background_path:
            p = Path(self.background_path)
            self.background_name_label.setText(p.name)
            self.background_name_label.setToolTip(str(p))
            self.reset_background_btn.setEnabled(True)
        else:
            self.background_name_label.setText(t("background.none"))
            self.background_name_label.setToolTip("")
            self.reset_background_btn.setEnabled(False)

    def set_background_dimming(self, value: int) -> None:
        snapped = snap_dimming(value)
        self.background_dimming = snapped
        self._updating_background = True
        try:
            self.dimming_slider.setValue(snapped)
            self._update_dimming_label(snapped)
        finally:
            self._updating_background = False

    def set_background_autopause(self, enabled: bool) -> None:
        value = bool(enabled)
        self.background_autopause = value
        self._updating_background = True
        try:
            self.background_autopause_checkbox.setChecked(value)
        finally:
            self._updating_background = False

    def set_background_state(self, path: str = "", dimming: int = 55, autopause: bool = True) -> None:
        self.set_background_path(path)
        self.set_background_dimming(dimming)
        self.set_background_autopause(autopause)

    # -------------------------------------------------------- appearance card

    def _build_appearance_card(self) -> QFrame:
        card, box = self._card("settings.appearance.title")

        self.appearance_hint_label = self._i18n_text(
            QLabel(t("settings.appearance.hint")), "settings.appearance.hint"
        )
        self.appearance_hint_label.setObjectName("Muted")
        self.appearance_hint_label.setWordWrap(True)
        box.addWidget(self.appearance_hint_label)

        self.layout_title_label = self._i18n_text(
            QLabel(t("layout.title")), "layout.title"
        )
        self.layout_title_label.setObjectName("SettingsPrimaryText")
        box.addWidget(self.layout_title_label)
        layout_row = QHBoxLayout()
        layout_row.setContentsMargins(0, 0, 0, 0)
        layout_row.setSpacing(8)
        layout_island = QFrame(card)
        layout_island.setObjectName("SettingsSegmentedIsland")
        layout_island.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        layout_island_lay = QHBoxLayout(layout_island)
        layout_island_lay.setContentsMargins(0, 0, 0, 0)
        layout_island_lay.setSpacing(4)
        self._layout_group = QButtonGroup(self)
        self._layout_group.setExclusive(True)
        self.layout_buttons: dict[str, QPushButton] = {}
        for preset_id, key in (
            (LAYOUT_ISLANDS, "layout.islands"),
            (LAYOUT_CLASSIC, "layout.meridius_classic"),
        ):
            btn = self._i18n_text(QPushButton(t(key)), key)
            btn.setObjectName("SettingsSegmentedButton")
            self._fit_segmented_button_width(btn, t(key))
            btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
            btn.setProperty("layoutPreset", preset_id)
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, pid=preset_id: self._on_layout_preset_clicked(pid))
            self._layout_group.addButton(btn)
            layout_island_lay.addWidget(btn, 0)
            self.layout_buttons[preset_id] = btn
        layout_row.addWidget(layout_island, 0, Qt.AlignmentFlag.AlignLeft)
        layout_row.addStretch(1)
        box.addLayout(layout_row)
        self._set_layout_preset_checked(current_layout_preset())

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self._theme_group = QButtonGroup(self)
        self._theme_group.setExclusive(True)
        self.theme_buttons: dict[str, ThemeSwatchButton] = {}
        for spec in theme_specs():
            btn = ThemeSwatchButton(spec, card)
            self._theme_group.addButton(btn)
            btn.clicked.connect(lambda _checked=False, tid=spec.id: self._on_theme_swatch_clicked(tid))
            row.addWidget(btn, 0)
            self.theme_buttons[spec.id] = btn
        row.addStretch(1)
        box.addLayout(row)
        self.theme_swatches = self.theme_buttons
        self._set_theme_checked(current_theme_id())
        return card

    def _on_theme_swatch_clicked(self, theme_id: str) -> None:
        tid = resolve_theme_id(theme_id)
        self._pending_theme_id = tid
        # Immediate visual select feedback; the actual QSS switch is debounced.
        self._set_theme_checked(tid)
        self._theme_debounce_timer.start(50)

    def _emit_pending_theme(self) -> None:
        tid = self._pending_theme_id
        self._pending_theme_id = None
        if tid:
            self.theme_selected.emit(tid)

    def _set_theme_checked(self, theme_id: str | None) -> None:
        current = resolve_theme_id(theme_id)
        self.current_theme = current
        self._theme_group.setExclusive(False)
        for tid, btn in self.theme_buttons.items():
            btn.setChecked(tid == current)
            btn.update()
        self._theme_group.setExclusive(True)

    def set_current_theme(self, theme_id: str | None) -> None:
        self._set_theme_checked(theme_id)
        self.update()

    @staticmethod
    def _fit_segmented_button_width(button: QPushButton, text: str) -> None:
        """Reserve enough width so a segmented label (e.g. «Meridus beta») stays on one line."""
        try:
            font = QFont(button.font())
            font.setPixelSize(13)  # matches QPushButton#SettingsSegmentedButton QSS
            font.setWeight(QFont.Weight.DemiBold)
            text_width = QFontMetrics(font).horizontalAdvance(str(text or ""))
            # QSS horizontal padding 2×14px + small safety margin for rounded focus/edges.
            button.setMinimumWidth(max(72, int(text_width) + 36))
        except Exception:
            pass

    def _set_layout_preset_checked(self, preset_id: str | None) -> None:
        current = LAYOUT_CLASSIC if str(preset_id or "") == LAYOUT_CLASSIC else LAYOUT_ISLANDS
        self._layout_group.setExclusive(False)
        for pid, btn in self.layout_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(pid == current)
            btn.blockSignals(False)
        self._layout_group.setExclusive(True)

    def _on_layout_preset_clicked(self, preset_id: str) -> None:
        self._set_layout_preset_checked(preset_id)
        self.layout_preset_selected.emit(preset_id)

    def set_current_layout_preset(self, preset_id: str | None) -> None:
        self._set_layout_preset_checked(preset_id)

    def capture_view_state(self) -> dict:
        """Snapshot the open Settings sub-tab and vertical scroll position."""
        scroll_value = 0
        try:
            scroll_value = int(self.scroll.verticalScrollBar().value())
        except Exception:
            pass
        return {"subtab": self.current_subtab(), "scroll": scroll_value}

    def restore_view_state(self, state: dict | None) -> None:
        """Restore Settings sub-tab and scroll without rebuilding any cards."""
        if not isinstance(state, dict):
            return
        try:
            subtab = str(state.get("subtab") or "")
            if subtab in ("general", "auth", "appearance") and subtab != self.current_subtab():
                self.set_subtab(subtab)
        except Exception:
            pass
        try:
            self.scroll.verticalScrollBar().setValue(int(state.get("scroll") or 0))
        except Exception:
            pass

    def refresh_theme(self) -> None:
        scroll_value = 0
        try:
            scroll_value = int(self.scroll.verticalScrollBar().value())
        except Exception:
            pass
        self._set_theme_checked(current_theme_id())
        self._set_layout_preset_checked(current_layout_preset())
        for btn in getattr(self, "layout_buttons", {}).values():
            try:
                btn.update()
            except Exception:
                pass
        try:
            self.equalizer_card.refresh_theme()
        except Exception:
            pass
        try:
            self.guest_avatar_label.setPixmap(initials_avatar_pixmap("VK", size=56))
            if not self._avatar_url and hasattr(self, "account_name_label"):
                name = self.account_name_label.text()
                if name and name not in ("id0", "VK"):
                    self.avatar_label.setPixmap(initials_avatar_pixmap(initials_for(name), size=56))
        except Exception:
            pass
        try:
            self.scroll.verticalScrollBar().setValue(scroll_value)
        except Exception:
            pass
        self.update()

    def refresh_language(self) -> None:
        for w in self.findChildren(QWidget):
            key = w.property("i18nKey")
            if key and hasattr(w, "setText"):
                try:
                    text = t(str(key))
                    w.setText(text)
                    if w in getattr(self, "layout_buttons", {}).values():
                        self._fit_segmented_button_width(w, text)
                except Exception:
                    pass
            tooltip_key = w.property("i18nTooltipKey")
            if tooltip_key:
                try:
                    w.setToolTip(t(str(tooltip_key)))
                except Exception:
                    pass
            placeholder_key = w.property("i18nPlaceholderKey")
            if placeholder_key and hasattr(w, "setPlaceholderText"):
                try:
                    w.setPlaceholderText(t(str(placeholder_key)))
                except Exception:
                    pass
        self._set_language_checked(get_language())
        for btn in getattr(self, "theme_buttons", {}).values():
            try:
                btn.refresh_language()
            except Exception:
                pass
        self._set_logout_confirm_ui(self._logout_confirm_active, remaining=self._logout_confirm_remaining)
        self._update_token_mask_label()
        visible = self.token_edit.echoMode() == QLineEdit.EchoMode.Normal
        self.toggle_token_btn.setText(t("auth.hide") if visible else t("auth.show"))
        if self._cache_confirm_pending:
            self.clear_cache_card_btn.setText(t("cache.confirm"))
        if not self.background_path:
            self.background_name_label.setText(t("background.none"))
        self.refresh_autostart_state()
        self._apply_account_status_text()
        self.account_guest_title.setText(t("account.guest_title"))
        try:
            self.equalizer_card.refresh_language()
        except Exception:
            pass
        self.update()

    def refresh_autostart_state(self) -> None:
        enabled = bool(is_autostart_enabled())
        self._updating_autostart = True
        try:
            self.autostart_checkbox.setChecked(enabled)
        finally:
            self._updating_autostart = False
        note_key = "settings.autostart.note_on" if enabled else "settings.autostart.note_off"
        self.autostart_note.setProperty("i18nKey", note_key)
        self.autostart_note.setText(t(note_key))

    def _on_autostart_toggled(self, checked: bool) -> None:
        if self._updating_autostart:
            return
        set_autostart(bool(checked))
        actual = bool(is_autostart_enabled())
        self._updating_autostart = True
        try:
            self.autostart_checkbox.setChecked(actual)
        finally:
            self._updating_autostart = False
        if actual == bool(checked):
            note_key = "settings.autostart.note_on" if actual else "settings.autostart.note_off"
            self.autostart_note.setProperty("i18nKey", note_key)
            self.autostart_note.setText(t(note_key))
        else:
            self.autostart_note.setProperty("i18nKey", "settings.autostart.error")
            self.autostart_note.setText(t("settings.autostart.error"))

    # ----------------------------------------------------------- account card

    def _build_account_card(self) -> QFrame:
        card, box = self._card("account.title")

        # Move badge into a header row with the card title.
        title_widget = box.takeAt(0).widget()
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        header.addWidget(title_widget)
        header.addStretch(1)
        self.account_status_label = QLabel(t("account.offline"))
        self.account_status_label.setObjectName("AccountBadge")
        self.account_status_label.setProperty("state", "offline")
        header.addWidget(self.account_status_label)
        box.insertLayout(0, header)

        # Connected view.
        self.account_connected_box, conn_lay = self._sub_box()
        id_row = QHBoxLayout()
        id_row.setContentsMargins(0, 0, 0, 0)
        id_row.setSpacing(14)

        self.avatar_label = QLabel()
        self.avatar_label.setObjectName("AccountAvatar")
        self.avatar_label.setFixedSize(56, 56)
        self.avatar_label.setPixmap(initials_avatar_pixmap("VK", size=56))
        id_row.addWidget(self.avatar_label, 0, Qt.AlignmentFlag.AlignVCenter)

        name_col = QVBoxLayout()
        name_col.setContentsMargins(0, 0, 0, 0)
        name_col.setSpacing(3)
        self.account_name_label = QLabel("VK")
        self.account_name_label.setObjectName("SettingsPrimaryText")
        self.account_id_label = QLabel("")
        self.account_id_label.setObjectName("Muted")
        self.account_id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        name_col.addWidget(self.account_name_label)
        name_col.addWidget(self.account_id_label)
        id_row.addLayout(name_col, 1)
        conn_lay.addLayout(id_row)

        conn_btns = QHBoxLayout()
        conn_btns.setContentsMargins(0, 2, 0, 0)
        conn_btns.setSpacing(8)
        self.refresh_library_btn = self._i18n_text(
            QPushButton(t("account.refresh_library")), "account.refresh_library"
        )
        self.refresh_library_btn.setObjectName("AccentButton")
        self.refresh_library_btn.clicked.connect(self.refresh_library_requested)
        self.logout_btn = QPushButton(t("account.logout"))
        self.logout_btn.setObjectName("SettingsDangerButton")
        self.logout_btn.setMinimumWidth(190)
        self.logout_btn.setProperty("confirm", False)
        self.logout_btn.clicked.connect(self._on_logout_clicked)
        conn_btns.addWidget(self.refresh_library_btn, 0)
        conn_btns.addWidget(self.logout_btn, 0)
        conn_btns.addStretch(1)
        conn_lay.addLayout(conn_btns)
        box.addWidget(self.account_connected_box)

        # Guest view.
        self.account_guest_box, guest_lay = self._sub_box()
        guest_row = QHBoxLayout()
        guest_row.setContentsMargins(0, 0, 0, 0)
        guest_row.setSpacing(14)
        self.guest_avatar_label = QLabel()
        self.guest_avatar_label.setObjectName("AccountAvatar")
        self.guest_avatar_label.setFixedSize(56, 56)
        self.guest_avatar_label.setPixmap(initials_avatar_pixmap("VK", size=56))
        guest_row.addWidget(self.guest_avatar_label, 0, Qt.AlignmentFlag.AlignTop)

        guest_text_col = QVBoxLayout()
        guest_text_col.setContentsMargins(0, 0, 0, 0)
        guest_text_col.setSpacing(5)
        self.account_guest_title = self._i18n_text(
            QLabel(t("account.guest_title")), "account.guest_title"
        )
        self.account_guest_title.setObjectName("SettingsPrimaryText")
        self.account_guest_hint = self._i18n_text(
            QLabel(t("account.guest_hint")), "account.guest_hint"
        )
        self.account_guest_hint.setObjectName("Muted")
        self.account_guest_hint.setWordWrap(True)
        guest_text_col.addWidget(self.account_guest_title)
        guest_text_col.addWidget(self.account_guest_hint)
        guest_row.addLayout(guest_text_col, 1)
        guest_lay.addLayout(guest_row)

        self.go_to_login_btn = self._i18n_text(
            QPushButton(t("account.go_login")), "account.go_login"
        )
        self.go_to_login_btn.clicked.connect(self.focus_token_input)
        guest_lay.addWidget(self.go_to_login_btn, 0, Qt.AlignmentFlag.AlignLeft)
        box.addWidget(self.account_guest_box)

        return card

    # ------------------------------------------------------------- auth card

    def _build_auth_card(self) -> QFrame:
        card, box = self._card("auth.title")

        self.browser_login_btn = self._i18n_text(
            QPushButton(t("auth.browser_login")), "auth.browser_login"
        )
        self.browser_login_btn.setObjectName("AuthPrimaryButton")
        self.browser_login_btn.setFixedHeight(38)
        self.browser_login_btn.setMinimumWidth(190)
        self.browser_login_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._i18n_tooltip(self.browser_login_btn, "auth.browser_tooltip")
        self.browser_login_btn.clicked.connect(self.browser_login_requested.emit)
        box.addWidget(self.browser_login_btn, 0, Qt.AlignmentFlag.AlignLeft)

        browser_hint = self._i18n_text(
            QLabel(t("auth.browser_hint")), "auth.browser_hint"
        )
        browser_hint.setObjectName("Muted")
        browser_hint.setWordWrap(True)
        box.addWidget(browser_hint)

        self.browser_diag_label = QLabel("")
        self.browser_diag_label.setObjectName("Muted")
        self.browser_diag_label.setWordWrap(True)
        self.browser_diag_label.setVisible(False)
        box.addWidget(self.browser_diag_label)

        divider = QFrame()
        divider.setObjectName("CardDivider")
        divider.setFixedHeight(1)
        box.addWidget(divider)

        sub = self._i18n_text(QLabel(t("auth.token_sub")), "auth.token_sub")
        sub.setObjectName("SectionSubheading")
        box.addWidget(sub)

        self.token_mask_label = QLabel(t("auth.token_mask"))
        self.token_mask_label.setObjectName("Muted")
        box.addWidget(self.token_mask_label)

        hint = self._i18n_text(QLabel(t("auth.token_hint")), "auth.token_hint")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        box.addWidget(hint)

        token_row = QHBoxLayout()
        token_row.setContentsMargins(0, 0, 0, 0)
        token_row.setSpacing(8)
        self.token_edit = self._i18n_placeholder(QLineEdit(), "auth.token_placeholder")
        self.token_edit.setObjectName("SettingsTokenEdit")
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setMinimumHeight(36)
        self.token_edit.returnPressed.connect(self._emit_login_from_token)
        token_row.addWidget(self.token_edit, 1)

        self.toggle_token_btn = QPushButton(t("auth.show"))
        self.toggle_token_btn.setMinimumHeight(36)
        self.toggle_token_btn.clicked.connect(self._toggle_token_echo)
        token_row.addWidget(self.toggle_token_btn, 0)
        box.addLayout(token_row)

        login_row = QHBoxLayout()
        login_row.setContentsMargins(0, 0, 0, 0)
        login_row.setSpacing(8)
        self.login_btn = self._i18n_text(
            QPushButton(t("auth.login")), "auth.login"
        )
        self.login_btn.setObjectName("AccentButton")
        self.login_btn.setMinimumHeight(36)
        self.login_btn.setMinimumWidth(190)
        self.login_btn.clicked.connect(self._emit_login_from_token)
        login_row.addWidget(self.login_btn, 0)
        login_row.addStretch(1)
        box.addLayout(login_row)

        self.token_edit.textChanged.connect(lambda _t: self._update_token_mask_label())

        self.auth_status_label = QLabel()
        self.auth_status_label.setObjectName("SettingsStatus")
        self.auth_status_label.setWordWrap(True)
        self.set_auth_status("info", t("auth.status.default"))

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        status_row.addWidget(self.auth_status_label, 1)
        self.browser_cancel_btn = self._i18n_text(
            QPushButton(t("auth.browser_cancel")), "auth.browser_cancel"
        )
        self.browser_cancel_btn.setMinimumHeight(34)
        self.browser_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._i18n_tooltip(self.browser_cancel_btn, "auth.browser_cancel_tooltip")
        self.browser_cancel_btn.clicked.connect(self.browser_login_cancel_requested.emit)
        self.browser_cancel_btn.setVisible(False)
        status_row.addWidget(self.browser_cancel_btn, 0, Qt.AlignmentFlag.AlignTop)
        box.addLayout(status_row)

        self.captcha_box, cap_lay = self._sub_box()
        self.captcha_image_label = QLabel(t("auth.captcha_loading"))
        self.captcha_image_label.setObjectName("CaptchaImage")
        self.captcha_image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.captcha_image_label.setMinimumSize(160, 70)
        self.captcha_image_label.setMaximumHeight(110)
        cap_lay.addWidget(self.captcha_image_label, 0, Qt.AlignmentFlag.AlignLeft)
        self.captcha_hint_label = self._i18n_text(
            QLabel(t("auth.captcha_hint")), "auth.captcha_hint"
        )
        self.captcha_hint_label.setObjectName("Muted")
        self.captcha_hint_label.setWordWrap(True)
        cap_lay.addWidget(self.captcha_hint_label)

        cap_input_row = QHBoxLayout()
        cap_input_row.setContentsMargins(0, 0, 0, 0)
        cap_input_row.setSpacing(8)
        self.captcha_input = self._i18n_placeholder(QLineEdit(), "auth.captcha_placeholder")
        self.captcha_input.setObjectName("CaptchaInput")
        self.captcha_input.setMinimumHeight(36)
        self.captcha_input.setMaximumWidth(220)
        self.captcha_input.returnPressed.connect(self._emit_captcha_key)
        cap_input_row.addWidget(self.captcha_input, 0)

        self.captcha_submit_btn = self._i18n_text(
            QPushButton(t("auth.captcha_submit")), "auth.captcha_submit"
        )
        self.captcha_submit_btn.setObjectName("AccentButton")
        self.captcha_submit_btn.setMinimumHeight(36)
        self.captcha_submit_btn.clicked.connect(self._emit_captcha_key)
        cap_input_row.addWidget(self.captcha_submit_btn, 0)
        cap_input_row.addStretch(1)
        cap_lay.addLayout(cap_input_row)

        cap_btns = QHBoxLayout()
        cap_btns.setContentsMargins(0, 0, 0, 0)
        cap_btns.setSpacing(8)
        self.captcha_open_btn = self._i18n_text(
            QPushButton(t("auth.captcha_open")), "auth.captcha_open"
        )
        self.captcha_open_btn.clicked.connect(self._open_captcha_url)
        cap_btns.addWidget(self.captcha_open_btn, 0)
        cap_btns.addStretch(1)
        cap_lay.addLayout(cap_btns)
        self.captcha_box.setVisible(False)
        box.addWidget(self.captcha_box)

        self._refresh_auth_controls()
        return card

    # ------------------------------------------------------------ cache card

    def _build_cache_card(self) -> QFrame:
        card, box = self._card("cache.title")

        path_row = QHBoxLayout()
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.setSpacing(8)
        path_title = self._i18n_text(QLabel(t("cache.path")), "cache.path")
        path_title.setObjectName("Muted")
        path_row.addWidget(path_title, 0)
        self.cache_path_label = QLabel("—")
        self.cache_path_label.setObjectName("SettingsValueText")
        self.cache_path_label.setWordWrap(True)
        self.cache_path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        path_row.addWidget(self.cache_path_label, 1)
        self.open_cache_folder_btn = self._i18n_text(
            QPushButton(t("cache.open")), "cache.open"
        )
        self.open_cache_folder_btn.setMinimumHeight(30)
        self.open_cache_folder_btn.clicked.connect(self._open_cache_folder)
        path_row.addWidget(self.open_cache_folder_btn, 0, Qt.AlignmentFlag.AlignTop)
        box.addLayout(path_row)

        size_row = QHBoxLayout()
        size_row.setContentsMargins(0, 0, 0, 0)
        size_row.setSpacing(8)
        size_title = self._i18n_text(QLabel(t("cache.size")), "cache.size")
        size_title.setObjectName("Muted")
        size_row.addWidget(size_title, 0)
        self.cache_size_label = QLabel(t("cache.calculating"))
        self.cache_size_label.setObjectName("SettingsPrimaryText")
        self.cache_size_label.setWordWrap(True)
        size_row.addWidget(self.cache_size_label, 1)
        box.addLayout(size_row)

        cache_btns = QHBoxLayout()
        cache_btns.setContentsMargins(0, 0, 0, 0)
        cache_btns.setSpacing(8)
        self.clear_cache_card_btn = self._i18n_text(
            QPushButton(t("cache.clear")), "cache.clear"
        )
        self.clear_cache_card_btn.setObjectName("SettingsDangerButton")
        self.clear_cache_card_btn.setMinimumHeight(34)
        self.clear_cache_card_btn.clicked.connect(lambda: self.request_clear_cache())
        self.refresh_cache_btn = self._i18n_text(
            QPushButton(t("cache.refresh")), "cache.refresh"
        )
        self.refresh_cache_btn.setMinimumHeight(34)
        self.refresh_cache_btn.clicked.connect(lambda: self.refresh_cache_info(force=True))
        cache_btns.addWidget(self.clear_cache_card_btn, 0)
        cache_btns.addWidget(self.refresh_cache_btn, 0)
        cache_btns.addStretch(1)
        box.addLayout(cache_btns)

        self.cache_status_label = QLabel()
        self.cache_status_label.setObjectName("SettingsStatus")
        self.cache_status_label.setWordWrap(True)
        self.cache_status_label.setText(t("cache.status_default"))
        self.cache_status_label.setProperty("kind", "info")
        box.addWidget(self.cache_status_label)

        return card

    # ----------------------------------------------------------- public API

    def set_equalizer_state(
        self, enabled: bool, preset: str, bands: list[int] | tuple[int, ...] | None
    ) -> None:
        self.equalizer_card.set_state(enabled, preset, bands)

    def set_equalizer_user_presets(self, presets: object) -> None:
        self.equalizer_card.set_user_presets(presets)

    def set_auth_status(self, kind: str, text: str, *, token: str = "") -> None:
        safe = sanitize_sensitive(text, token)
        self.auth_status_label.setText(safe)
        self.auth_status_label.setProperty("kind", kind if kind in ("info", "ok", "warn", "error") else "info")
        self._repolish(self.auth_status_label)

    def set_cache_status(self, kind: str, text: str) -> None:
        self.cache_status_label.setText(sanitize_sensitive(text))
        self.cache_status_label.setProperty("kind", kind if kind in ("info", "ok", "warn", "error") else "info")
        self._repolish(self.cache_status_label)

    def set_auth_busy(self, busy: bool, text: str | None = None) -> None:
        self._auth_busy = bool(busy)
        self._refresh_auth_controls()
        if self._auth_busy and text:
            self.set_auth_status("info", text)

    def set_browser_diag(self, text: str | None) -> None:
        """Short safe diagnostic line under «Войти через сайт» (no cookie/token values)."""
        clean = sanitize_sensitive(str(text or ""))
        self.browser_diag_label.setText(clean)
        self.browser_diag_label.setVisible(bool(clean))

    def set_browser_waiting(self, waiting: bool, text: str | None = None) -> None:
        """Show/hide waiting status + «Отмена» while browser cookies are imported/polled."""
        self._browser_waiting = bool(waiting)
        self._refresh_auth_controls()
        if self._browser_waiting:
            self.set_auth_status(
                "info",
                text or "Войдите на открывшемся сайте vk.ru — приложение подключится автоматически",
            )

    def _refresh_auth_controls(self) -> None:
        busy = bool(getattr(self, "_auth_busy", False))
        waiting = bool(getattr(self, "_browser_waiting", False))
        if hasattr(self, "login_btn"):
            self.login_btn.setEnabled(not busy)
        if hasattr(self, "toggle_token_btn"):
            self.toggle_token_btn.setEnabled(True)
        if hasattr(self, "browser_login_btn"):
            self.browser_login_btn.setEnabled(not busy and not waiting)
        if hasattr(self, "browser_cancel_btn"):
            self.browser_cancel_btn.setVisible(waiting)
            self.browser_cancel_btn.setEnabled(waiting)
        if hasattr(self, "captcha_submit_btn"):
            self.captcha_submit_btn.setEnabled(not busy)

    def _current_account_uid(self) -> int | None:
        client = getattr(self.host, "vk_client", None)
        if client is None:
            return None
        try:
            return int(getattr(getattr(client, "session", None), "user_id", 0) or 0) or None
        except (TypeError, ValueError):
            return None

    def _set_logout_confirm_ui(self, active: bool, *, remaining: int = 0) -> None:
        text = t("account.logout_confirm").format(n=remaining) if active else t("account.logout")
        self.logout_btn.setText(text)
        self.logout_btn.setProperty("confirm", bool(active))
        self._repolish(self.logout_btn)

    def _start_logout_confirm(self) -> None:
        self._logout_confirm_active = True
        self._logout_confirm_remaining = 5
        self._logout_confirm_uid = self._current_account_uid()
        self._set_logout_confirm_ui(True, remaining=self._logout_confirm_remaining)
        self._logout_confirm_timer.start()

    def _tick_logout_confirm(self) -> None:
        if not self._logout_confirm_active:
            self._logout_confirm_timer.stop()
            return
        self._logout_confirm_remaining = max(0, int(self._logout_confirm_remaining) - 1)
        if self._logout_confirm_remaining <= 0:
            self.cancel_logout_confirmation()
            return
        self._set_logout_confirm_ui(True, remaining=self._logout_confirm_remaining)

    def cancel_logout_confirmation(self) -> None:
        """Stop the 5s confirmation countdown and restore the normal logout button."""
        self._logout_confirm_timer.stop()
        was_active = self._logout_confirm_active or self.logout_btn.property("confirm")
        self._logout_confirm_active = False
        self._logout_confirm_remaining = 0
        self._logout_confirm_uid = None
        if was_active or self.logout_btn.text() != t("account.logout"):
            self._set_logout_confirm_ui(False)

    reset_logout_confirmation = cancel_logout_confirmation

    def _on_logout_clicked(self) -> None:
        if self._logout_confirm_active:
            self.cancel_logout_confirmation()
            self.logout_requested.emit()
            return
        self._start_logout_confirm()

    @staticmethod
    def _account_status_key(kind: str) -> str:
        return {
            "connected": "account.connected",
            "expired": "account.expired",
            "refresh_failed": "account.refresh_failed",
            "offline": "account.offline",
        }.get(str(kind or ""), "account.offline")

    def _apply_account_status_text(self) -> None:
        text = t(self._account_status_key(self._account_status_kind))
        if self.account_status_label.text() != text:
            self.account_status_label.setText(text)

    def _set_account_status(self, kind: str) -> None:
        self._account_status_kind = str(kind or "offline")
        self.account_status_label.setText(t(self._account_status_key(self._account_status_kind)))
        state = "connected" if self._account_status_kind == "connected" else "offline"
        if self.account_status_label.property("state") != state:
            self.account_status_label.setProperty("state", state)
            self._repolish(self.account_status_label)
        if self._account_status_kind not in ("expired", "refresh_failed"):
            try:
                self.account_status_label.setToolTip("")
            except RuntimeError:
                pass

    def _persist_profile_cache(self, profile: Any, *, avatar_path: str | None = None) -> None:
        if profile is None:
            return
        try:
            uid = positive_user_id(getattr(profile, "user_id", None))
            if uid is None:
                return
            screen = str(getattr(profile, "screen_name", None) or getattr(profile, "domain", None) or "").strip()
            photo = str(getattr(profile, "photo_url", None) or "").strip()
            local_avatar = str(avatar_path or getattr(profile, "avatar_path", None) or "").strip()
            if not local_avatar and photo:
                cc = getattr(self.host, "cover_cache", None)
                disk = getattr(cc, "disk_path", None) if cc is not None else None
                if callable(disk):
                    try:
                        p = disk(photo)
                        if p is not None and Path(p).is_file():
                            local_avatar = str(p)
                    except Exception:
                        pass
            record = {
                "user_id": uid,
                "first_name": str(getattr(profile, "first_name", "") or ""),
                "last_name": str(getattr(profile, "last_name", "") or ""),
                "screen_name": screen,
                "domain": screen,
                "photo_url": photo,
                "avatar_path": local_avatar,
            }
            state_repo = getattr(self.host, "state_repo", None)
            if state_repo is not None:
                existing = None
                try:
                    existing = state_repo.get_app_setting("vk_profile_cache", None)
                except Exception:
                    existing = None
                old_profiles = (
                    dict(existing["profiles"])
                    if isinstance(existing, dict) and isinstance(existing.get("profiles"), dict)
                    else {}
                )
                if (
                    isinstance(existing, dict)
                    and set(old_profiles.keys()) == {str(uid)}
                    and old_profiles.get(str(uid)) == record
                    and all(existing.get(k) == v for k, v in record.items())
                ):
                    return  # unchanged -> avoid needless SQLite writes on tab switches
                # Single active VK account: keep only the current real profile record,
                # dropping legacy/wrong cached ids (100/270291/etc.).
                profiles: dict[str, Any] = {str(uid): record}
                payload = dict(record)
                payload["profiles"] = profiles
                state_repo.set_app_setting("vk_profile_cache", payload)
        except Exception:
            log.debug("Не удалось сохранить кэш профиля VK", exc_info=True)

    def _load_persisted_profile(self, uid: int) -> Any | None:
        uid = positive_user_id(uid) or 0
        if uid <= 0:
            return None
        try:
            state_repo = getattr(self.host, "state_repo", None)
            if state_repo is None:
                return None
            raw = state_repo.get_app_setting("vk_profile_cache", None)
        except Exception:
            return None
        if not isinstance(raw, dict):
            return None
        rec: Any = raw
        if str(rec.get("user_id", "")) != str(uid):
            profiles = rec.get("profiles")
            rec = profiles.get(str(uid)) if isinstance(profiles, dict) else None
        if not isinstance(rec, dict):
            return None
        rec_uid = positive_user_id(rec.get("user_id")) or uid
        if rec_uid <= 0 or is_stale_profile_record(rec_uid, rec):
            return None
        screen = str(rec.get("screen_name") or rec.get("domain") or "").strip() or None
        return UserProfile(
            user_id=rec_uid,
            first_name=str(rec.get("first_name") or ""),
            last_name=str(rec.get("last_name") or ""),
            domain=screen,
            photo_url=str(rec.get("photo_url") or "").strip() or None,
            screen_name=screen,
            avatar_path=str(rec.get("avatar_path") or "").strip() or None,
        )

    def mark_profile_validated(self, profile: Any, *, token_key: str = "") -> None:
        """Remember a profile that was just validated during login (skip immediate refetch)."""
        if profile is None:
            return
        uid = positive_user_id(getattr(profile, "user_id", None))
        if uid is not None:
            self._profile_cache[uid] = profile
            self._profile_failed_token = None
            self._profile_expired_token = None
            self._profile_validated_token = str(token_key or "") or None
        else:
            self._profile_validated_token = None

    def _clear_profile_loading(self, uid: int | None) -> None:
        if self._profile_loading_uid != uid:
            return
        self._profile_loading_uid = None
        if uid is None and self._account_status_kind in ("connected", "refresh_failed", "expired"):
            # Success/error handlers already set real labels/status; just clear marker.
            return
        safe_uid = positive_user_id(uid)
        if safe_uid is not None and self._profile_cache.get(safe_uid) is not None:
            return
        try:
            current = self._current_account_uid()
            if current and safe_uid is not None and int(current) != int(safe_uid):
                return
            if safe_uid is not None:
                self.account_name_label.setText(f"id{safe_uid}")
                self.account_id_label.setText(f"user_id: {safe_uid} (id{safe_uid})")
                self.avatar_label.setPixmap(initials_avatar_pixmap(initials_for("", safe_uid), size=56))
            else:
                self.account_name_label.setText("VK")
                self.account_id_label.setText("")
                self.avatar_label.setPixmap(initials_avatar_pixmap("VK", size=56))
        except RuntimeError:
            pass

    def _handle_profile_error(self, uid: int | None, token_key: str, exc: BaseException) -> None:
        safe_uid = positive_user_id(uid)
        cached = self._profile_cache.get(safe_uid) if safe_uid is not None else None
        code = int(getattr(exc, "code", 0) or 0)
        expired = isinstance(exc, VkAuthError) and code == 5
        detail = profile_error_detail(exc)
        self._profile_failed_token = token_key
        if expired:
            self._profile_expired_token = token_key
        self._clear_profile_loading(uid)
        self._set_account_status("expired" if expired else "refresh_failed")
        try:
            self.account_status_label.setToolTip(detail)
        except RuntimeError:
            pass
        log.warning(
            "VK profile load failed: uid=%s code=%s kind=%s cached=%s reason=%s",
            uid,
            code,
            type(exc).__name__,
            cached is not None,
            detail,
        )

    def _avatar_pixmap_for(self, profile: Any, *, size: int = 56) -> QPixmap | None:
        uid = int(getattr(profile, "user_id", 0) or 0)
        photo_url = str(getattr(profile, "photo_url", None) or "").strip()
        avatar_path = str(getattr(profile, "avatar_path", None) or "").strip()
        cover_cache = getattr(self.host, "cover_cache", None)
        if cover_cache is None:
            return None
        radius = size // 2
        if photo_url:
            cached_fn = getattr(cover_cache, "cached_pixmap", None)
            if callable(cached_fn):
                try:
                    pix = cached_fn(photo_url, size=size, radius=radius, seed=f"avatar_{uid}")
                    if pix is not None and not pix.isNull():
                        return pix
                except Exception:
                    pass
        if avatar_path:
            file_fn = getattr(cover_cache, "pixmap_from_file", None)
            if callable(file_fn):
                try:
                    pix = file_fn(avatar_path, size=size, radius=radius)
                    if pix is not None and not pix.isNull():
                        return pix
                except Exception:
                    pass
        if photo_url:
            try:
                return cover_cache.get(photo_url, size=size, radius=radius, seed=f"avatar_{uid}")
            except Exception:
                pass
        return None

    def _sanitize_profile_cache(self) -> None:
        """Remove legacy placeholder ids (0/100) from the local SQLite profile cache."""
        try:
            state_repo = getattr(self.host, "state_repo", None)
            if state_repo is None:
                return
            raw = state_repo.get_app_setting("vk_profile_cache", None)
            if not isinstance(raw, dict):
                return
            changed = False
            top_uid = raw.get("user_id")
            top_present = top_uid not in (None, "")
            top_stale = top_present and is_stale_profile_record(top_uid, raw)
            if top_stale:
                changed = True
            profiles = raw.get("profiles")
            clean_profiles: dict[str, Any] = {}
            if isinstance(profiles, dict):
                for key, rec in profiles.items():
                    if is_stale_profile_record(key, rec):
                        changed = True
                        continue
                    clean_profiles[str(key)] = rec
            if not changed:
                return
            payload: dict[str, Any] = {"profiles": clean_profiles}
            if clean_profiles and (not top_present or top_stale):
                last_rec = next(reversed(clean_profiles.values()))
                if isinstance(last_rec, dict):
                    payload = dict(last_rec)
                    payload["profiles"] = clean_profiles
            state_repo.set_app_setting("vk_profile_cache", payload)
            log.info("VK profile cache: удалены устаревшие/placeholder записи профиля")
        except Exception:
            log.debug("Не удалось очистить устаревший кэш профиля VK", exc_info=True)

    def refresh_account_state(self, *, force_profile: bool = False) -> None:
        self._sanitize_profile_cache()
        client = getattr(self.host, "vk_client", None)
        if self._logout_confirm_active:
            uid = self._current_account_uid()
            if client is None or uid != self._logout_confirm_uid:
                self.cancel_logout_confirmation()
        self._update_token_mask_label()
        if client is None:
            self._profile_req += 1
            self._profile_inflight_token = None
            self._profile_loading_uid = None
            self._profile_failed_token = None
            self._profile_expired_token = None
            self._profile_last_token = None
            self._profile_validated_token = None
            self._profile_task = None
            self._avatar_url = ""
            self.account_connected_box.setVisible(False)
            self.account_guest_box.setVisible(True)
            self._set_account_status("offline")
            self._update_token_mask_label()
            self.profile_changed.emit(None)
            return

        session = client.session
        uid = positive_user_id(getattr(session, "user_id", None))
        token_key = str(getattr(session, "access_token", "") or "")
        token_changed = token_key != self._profile_last_token
        if token_changed:
            self._profile_last_token = token_key
            self._profile_failed_token = None
            self._profile_expired_token = None
            self._profile_loading_uid = None
            self._profile_inflight_token = None
            self._profile_req += 1
            if self._profile_validated_token != token_key:
                self._profile_validated_token = None
            self._set_account_status("connected")
        self.account_guest_box.setVisible(False)
        self.account_connected_box.setVisible(True)
        if not token_changed and self._account_status_kind not in ("expired", "refresh_failed"):
            self._set_account_status("connected")

        cached = self._profile_cache.get(uid) if uid is not None else None
        if cached is None and uid is not None:
            cached = self._load_persisted_profile(uid)
            if cached is not None:
                self._profile_cache[uid] = cached
        auto_blocked = bool(
            token_key
            and (
                self._profile_failed_token == token_key
                or self._profile_expired_token == token_key
            )
        )
        inflight_same = (
            self._profile_inflight_token == token_key
            and self._profile_loading_uid == uid
        )
        if cached is not None:
            # Stale-while-revalidate: show saved name/avatar immediately, never
            # flash back to "id… loading profile".
            self.set_profile(cached)
        elif not token_key or auto_blocked:
            # Known expired/failed token: do not leave the loading caption stuck.
            self._profile_loading_uid = None
            placeholder_name = f"id{uid}" if uid is not None else "VK"
            placeholder_id = f"user_id: {uid} (id{uid})" if uid is not None else ""
            self.account_name_label.setText(placeholder_name)
            self.account_id_label.setText(placeholder_id)
            self.avatar_label.setPixmap(
                initials_avatar_pixmap(initials_for("", uid) if uid is not None else "VK", size=56)
            )
            self.profile_changed.emit(UserProfile(user_id=uid))
        else:
            self.account_name_label.setText(f"id{uid}" if uid is not None else "VK")
            loading_text = t("account.loading_profile").format(uid=uid) if uid is not None else ""
            self.account_id_label.setText(loading_text)
            self.avatar_label.setPixmap(
                initials_avatar_pixmap(initials_for("", uid) if uid is not None else "VK", size=56)
            )
            # Classic sidebar must not keep a previous account's name/avatar
            # while the new profile is loading (or if loading fails).
            self.profile_changed.emit(UserProfile(user_id=uid))
        self._update_token_mask_label()

        if not token_key:
            self._profile_failed_token = token_key
            self._profile_expired_token = token_key
            self._clear_profile_loading(uid)
            self._set_account_status("expired")
            return
        if force_profile:
            # Explicit retry (e.g. «Обновить библиотеку») also retries after errors.
            need_fetch = True
        elif auto_blocked or inflight_same:
            need_fetch = False
        elif self._profile_validated_token == token_key and cached is not None:
            need_fetch = False
        else:
            # No cache yet, token just changed, or cached profile not yet
            # revalidated in this session -> fetch once in the background.
            need_fetch = True
        if need_fetch:
            self._load_profile_async(client, uid, token_key, force=force_profile)

    def set_profile(self, profile: Any) -> None:
        uid = positive_user_id(getattr(profile, "user_id", None))
        if self._logout_confirm_active and self._logout_confirm_uid not in (None, uid):
            self.cancel_logout_confirmation()
        if uid is not None:
            self._profile_cache[uid] = profile
        name = str(getattr(profile, "display_name", "") or ("VK" if uid is None else f"id{uid}"))
        domain = getattr(profile, "domain", None) or getattr(profile, "screen_name", None)
        self.account_name_label.setText(name)
        id_line = f"user_id: {uid} (id{uid})" if uid is not None else ""
        if domain:
            id_part = f"vk.com/{domain}"
            id_line = f"{id_line}  ·  {id_part}" if id_line else id_part
        self.account_id_label.setText(id_line)
        try:
            self.account_status_label.setToolTip("")
        except RuntimeError:
            pass

        photo_url = str(getattr(profile, "photo_url", None) or "").strip()
        pix = self._avatar_pixmap_for(profile, size=56)
        if pix is not None and not pix.isNull():
            self._avatar_url = photo_url
            self.avatar_label.setPixmap(pix)
        else:
            self._avatar_url = ""
            self.avatar_label.setPixmap(initials_avatar_pixmap(initials_for(name, uid), size=56))
        self._persist_profile_cache(profile)
        self.profile_changed.emit(profile)

    def refresh_cache_info(self, *, force: bool = False) -> None:
        import time

        now = time.monotonic()
        if not force and (now - self._cache_last_ts) < 2.0:
            return
        self._cache_last_ts = now

        cs = getattr(self.host, "cache_service", None)
        if cs is None:
            fallback = default_data_dir() / "cache"
            self.cache_path_label.setText(str(fallback))
            self.cache_size_label.setText(t("cache.not_connected"))
            return

        cache_dir = self._cache_dir_for(cs)
        self.cache_path_label.setText(str(cache_dir))
        self.cache_path_label.setToolTip(str(cache_dir))
        self.cache_size_label.setText(t("cache.counting"))

        self._cache_req += 1
        req = self._cache_req

        def work():
            total = 0
            try:
                if cache_dir.is_dir():
                    for p in cache_dir.rglob("*"):
                        try:
                            if p.is_file():
                                total += p.stat().st_size
                        except OSError:
                            continue
            except Exception:
                pass
            count = 0
            try:
                count = len(cs.tracks_repo.list_cached())
            except Exception:
                count = 0
            limit = int(getattr(cs, "limit_bytes", 0) or 0)
            return total, count, limit

        def on_ok(res) -> None:
            if req != self._cache_req:
                return
            total, count, limit = res
            limit_txt = f"{t('cache.of')}{format_bytes(limit)}" if limit > 0 else ""
            self.cache_size_label.setText(
                f"{format_bytes(total)}{limit_txt}{t('cache.cached_tracks').format(n=count)}"
            )

        def on_err(_msg: str) -> None:
            if req == self._cache_req:
                self.cache_size_label.setText(t("cache.failed"))

        run_task(self._pool(), work, on_result=on_ok, on_error=on_err)

    def request_clear_cache(self, *, skip_confirm: bool = False) -> None:
        cs = getattr(self.host, "cache_service", None)
        if cs is None:
            self.set_cache_status("warn", "Кэш-сервис недоступен в этом режиме.")
            return
        if skip_confirm or self._cache_confirm_pending:
            self.reset_cache_confirmation()
            self.clear_cache_requested.emit()
            return
        self._cache_confirm_pending = True
        self.clear_cache_card_btn.setText(t("cache.confirm"))
        self.set_cache_status(
            "warn",
            "Повторно нажмите «Подтвердить очистку» в течение 5 секунд, чтобы удалить кэшированные аудиофайлы "
            "(текущий играющий трек останется).",
        )
        self._cache_confirm_timer.start()

    def reset_cache_confirmation(self) -> None:
        self._cache_confirm_pending = False
        self._cache_confirm_timer.stop()
        self.clear_cache_card_btn.setText(t("cache.clear"))

    def show_captcha_challenge(self, challenge: Any) -> None:
        self.captcha_input.clear()
        img_url = str(getattr(challenge, "img_url", "") or "")
        redirect_url = getattr(challenge, "redirect_url", None)
        self._captcha_open_url = str(redirect_url or img_url or "")
        self.captcha_open_btn.setEnabled(bool(self._captcha_open_url))
        self.captcha_box.setVisible(True)
        self.captcha_image_label.setPixmap(QPixmap())
        self.captcha_image_label.setText("Загрузка картинки капчи…")
        if not img_url:
            self.captcha_image_label.setText("Картинка капчи не предоставлена — откройте проверку в браузере")
            return

        self._captcha_req += 1
        req = self._captcha_req

        def work() -> bytes:
            from app.http_pool import shared_http_client

            resp = shared_http_client().get(img_url, timeout=12.0, follow_redirects=True)
            resp.raise_for_status()
            return resp.content

        def on_ok(data: bytes) -> None:
            if req != self._captcha_req:
                return
            pix = QPixmap()
            pix.loadFromData(data)
            if pix.isNull():
                self.captcha_image_label.setText("Не удалось отрисовать капчу — откройте её по кнопке ниже")
                return
            self.captcha_image_label.setText("")
            self.captcha_image_label.setPixmap(
                pix.scaled(260, 96, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )

        def on_err(_msg: str) -> None:
            if req == self._captcha_req:
                self.captcha_image_label.setText("Не удалось загрузить картинку — нажмите «Открыть проверку VK»")

        run_task(self._pool(), work, on_result=on_ok, on_error=on_err)

    def hide_captcha_challenge(self) -> None:
        self._captcha_req += 1
        self.captcha_input.clear()
        self.captcha_box.setVisible(False)

    def reset_token_fields(self) -> None:
        self.token_edit.blockSignals(True)
        self.token_edit.clear()
        self.token_edit.blockSignals(False)
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.toggle_token_btn.setText(t("auth.show"))
        self._update_token_mask_label()

    def _emit_captcha_key(self) -> None:
        key = self.captcha_input.text().strip()
        if not key:
            self.set_auth_status("warn", "Введите символы с картинки капчи.")
            self.captcha_input.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.captcha_key_submitted.emit(key)

    def focus_token_input(self) -> None:
        self.set_subtab("auth")
        self.scroll.ensureWidgetVisible(self.auth_card, 0, 30)
        self.token_edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self.refresh_account_state()
        self.refresh_cache_info()
        self.refresh_autostart_state()
        self._set_theme_checked(current_theme_id())
        self._set_language_checked(get_language())

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self.cancel_logout_confirmation()
        # Browser login is owned by MainWindow (loopback server + 180s timeout),
        # so leaving the tab does not cancel it; the cancel button does.
        super().hideEvent(event)

    # ---------------------------------------------------------------- internals

    @staticmethod
    def _cache_dir_for(cs: Any) -> Path:
        downloads = getattr(cs, "downloads", None)
        audio_dir = getattr(downloads, "audio_dir", None)
        if audio_dir:
            return Path(audio_dir).parent
        return Path(getattr(cs, "data_dir", default_data_dir())) / "cache"

    def _load_profile_async(self, client: Any, uid: int | None, token_key: str, *, force: bool = False) -> None:
        if not token_key:
            self._handle_profile_error(uid, token_key, VkAuthError(code=5, message="Пустой токен", method="users.get"))
            return
        self._profile_inflight_token = token_key
        self._profile_loading_uid = uid
        self._profile_failed_token = None
        self._profile_expired_token = None
        self._profile_req += 1
        req = self._profile_req

        def work():
            try:
                getter = getattr(client, "get_current_profile", None)
                if callable(getter):
                    return ("ok", getter())
                return ("ok", client.get_profile())
            except Exception as e:
                return ("error", e)

        def _is_current() -> bool:
            return req == self._profile_req and getattr(self.host, "vk_client", None) is client

        def on_ok(payload) -> None:
            try:
                if not _is_current():
                    return
                self._profile_inflight_token = None
                self._profile_task = None
                status, value = payload if isinstance(payload, tuple) and len(payload) == 2 else ("error", payload)
                if status == "ok" and value is not None:
                    profile_uid = positive_user_id(getattr(value, "user_id", None))
                    if profile_uid is None:
                        self._handle_profile_error(uid, token_key, ValueError("empty_response"))
                        return
                    self._profile_cache[profile_uid] = value
                    self._profile_failed_token = None
                    self._profile_expired_token = None
                    self._profile_loading_uid = None
                    self._profile_validated_token = token_key
                    self.set_profile(value)
                    self._set_account_status("connected")
                    log.info(
                        "VK profile loaded: uid=%s screen_name=%s photo=%s",
                        profile_uid,
                        bool(getattr(value, "screen_name", None) or getattr(value, "domain", None)),
                        bool(getattr(value, "photo_url", None)),
                    )
                else:
                    self._handle_profile_error(uid, token_key, value)
            finally:
                # The loading caption must never remain stuck, even on stale/error.
                if req == self._profile_req and getattr(self.host, "vk_client", None) is client:
                    self._clear_profile_loading(uid)

        def on_err(err) -> None:
            try:
                if not _is_current():
                    return
                self._profile_inflight_token = None
                self._profile_task = None
                self._handle_profile_error(uid, token_key, err)
            finally:
                if req == self._profile_req and getattr(self.host, "vk_client", None) is client:
                    self._clear_profile_loading(uid)

        self._profile_task = run_task(self._pool(), work, on_result=on_ok, on_error_obj=on_err)

    def _on_cover_ready(self, url: str) -> None:
        if url and url == self._avatar_url and getattr(self.host, "vk_client", None) is not None:
            try:
                cover_cache = self.host.cover_cache
                pix = None
                cached_fn = getattr(cover_cache, "cached_pixmap", None)
                if callable(cached_fn):
                    pix = cached_fn(url, size=56, radius=28, seed="avatar")
                if pix is None or pix.isNull():
                    pix = cover_cache.get(url, size=56, radius=28, seed="avatar")
                self.avatar_label.setPixmap(pix)
                # Persist the local cached avatar file for instant startup next time.
                uid = self._current_account_uid()
                profile = self._profile_cache.get(int(uid)) if uid else None
                if profile is not None:
                    self._persist_profile_cache(profile)
            except RuntimeError:
                pass

    def _update_token_mask_label(self) -> None:
        raw = self.token_edit.text().strip()
        if raw:
            self.token_mask_label.setText(t("auth.token_mask_input") + mask_token(raw))
            return
        client = getattr(self.host, "vk_client", None)
        if client is not None:
            token = getattr(client.session, "access_token", "")
            self.token_mask_label.setText(t("auth.token_mask_active") + mask_token(token))
        else:
            self.token_mask_label.setText(t("auth.token_mask"))

    def _toggle_token_echo(self) -> None:
        visible = self.token_edit.echoMode() == QLineEdit.EchoMode.Normal
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password if visible else QLineEdit.EchoMode.Normal)
        self.toggle_token_btn.setText(t("auth.hide") if not visible else t("auth.show"))

    def _emit_login_from_token(self) -> None:
        raw = self.token_edit.text().strip()
        if not raw:
            self.set_auth_status("warn", "Вставьте access token или полную ссылку после входа VK.")
            self.focus_token_input()
            return
        self.login_requested.emit(raw)

    def show_oauth_error(self, payload: Any) -> None:
        """Show a friendly inline VK ID error instead of raw JSON."""
        if isinstance(payload, dict):
            err = payload.get("error")
            desc = payload.get("error_description") or payload.get("error_msg") or ""
            if isinstance(err, dict):
                desc = err.get("error_description") or err.get("message") or desc
                err = err.get("error") or err.get("code") or ""
            msg = friendly_oauth_error(err, desc)
        else:
            text = str(payload or "")
            parsed = oauth_error_from_text(text)
            if parsed is not None:
                msg = friendly_oauth_error(*parsed)
            else:
                try:
                    data = json.loads(text) if text.strip().startswith("{") else None
                except Exception:
                    data = None
                if isinstance(data, dict) and ("error" in data or "error_description" in data):
                    msg = friendly_oauth_error(data.get("error"), data.get("error_description"))
                else:
                    msg = friendly_oauth_error("", text)
        self.set_auth_status("error", msg)

    def _open_captcha_url(self) -> None:
        url = self._captcha_open_url
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def _open_cache_folder(self) -> None:
        cs = getattr(self.host, "cache_service", None)
        folder = self._cache_dir_for(cs) if cs is not None else (default_data_dir() / "cache")
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
