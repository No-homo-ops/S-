"""Active palette, runtime theme application, monochrome icons and cover placeholders.

Palettes live in app/ui/ui_themes.py; styles/theme.qss is a token template
rendered by ui_themes.theme_qss(theme_id).
"""
from __future__ import annotations

import hashlib
import logging
import time
from functools import lru_cache

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QLinearGradient, QPainter, QPainterPath, QPalette, QPixmap
from PySide6.QtWidgets import QLabel, QWidget

from app.ui import ui_icons
from app.ui.ui_icons import render_icon, render_icon_pixmap
from app.ui.ui_themes import (
    DEFAULT_THEME_ID,
    LAYOUT_ISLANDS,
    THEME_ORDER,
    THEME_SPECS,
    THEMES,
    normalize_layout_preset,
    palette_for,
    resolve_theme_id,
    theme_qss,
)

log = logging.getLogger(__name__)

# Shared mini track cover geometry (main track rows + classic bottom bar).
TRACK_COVER_SIZE = 40
TRACK_COVER_RADIUS = 6

# Shared mutable mapping: widgets import this dict and read current colors at
# paint time; switching a theme updates it in place.
PALETTE: dict[str, str] = palette_for(DEFAULT_THEME_ID)
_CURRENT_THEME_ID = DEFAULT_THEME_ID
_CURRENT_LAYOUT_PRESET = LAYOUT_ISLANDS
_BACKGROUND_ACTIVE = False

# Subtle, low-contrast cover tints; only a handful of pixmaps are generated.
COVER_PALETTES = [
    ("#24354A", "#1A2433"),
    ("#2A3142", "#1C202C"),
    ("#233C40", "#18282B"),
    ("#3A2F42", "#261F2D"),
    ("#3D342A", "#29231D"),
    ("#2B3350", "#1D2235"),
]


def current_theme_id() -> str:
    return _CURRENT_THEME_ID


def current_layout_preset() -> str:
    return _CURRENT_LAYOUT_PRESET


def is_background_active() -> bool:
    return _BACKGROUND_ACTIVE


def set_theme_palette(theme_id: str | None, *, layout_preset: str | None = None) -> str:
    """Update the shared PALETTE + ui_icons colors; returns the resolved theme id."""
    global _CURRENT_THEME_ID, _CURRENT_LAYOUT_PRESET
    resolved = resolve_theme_id(theme_id)
    layout = normalize_layout_preset(
        _CURRENT_LAYOUT_PRESET if layout_preset is None else layout_preset
    )
    palette = palette_for(resolved, layout_preset=layout)
    PALETTE.clear()
    PALETTE.update(palette)
    ui_icons.set_icon_colors(
        idle=PALETTE["icon_idle"],
        hover=PALETTE["icon_hover"],
        active=PALETTE["icon_active"],
        active_bg=PALETTE["icon_active_bg"],
    )
    _CURRENT_THEME_ID = resolved
    _CURRENT_LAYOUT_PRESET = layout
    return resolved


def refresh_widgets_theme(app, *, root=None, timings: dict | None = None) -> None:
    """Refresh only custom-painted widgets that opt in via ``refresh_theme()``.

    Every theme-aware custom painter (sliders, play/pause/search/mix buttons,
    equalizer chart, classic chrome, mini covers, track/list views) exposes
    ``refresh_theme``.  Plain QSS-styled widgets inherit the root stylesheet
    automatically, so we intentionally avoid walking the full tree with
    ``update()`` / viewport repaints or any unpolish/polish calls.
    """
    t0 = time.perf_counter()
    widgets: list = []
    if root is not None:
        try:
            from PySide6.QtWidgets import QWidget
            widgets = [root, *root.findChildren(QWidget)]
        except Exception:
            widgets = []
    if not widgets and app is not None:
        try:
            widgets = list(app.allWidgets())
        except Exception:
            widgets = []
    refreshed = 0
    for w in widgets:
        refresh = getattr(w, "refresh_theme", None)
        if not callable(refresh):
            continue
        refreshed += 1
        try:
            refresh()
        except Exception:
            log.debug("refresh_theme failed for %s", type(w).__name__, exc_info=True)
        try:
            w.update()
        except Exception:
            pass
    if isinstance(timings, dict):
        timings["custom_widgets"] = refreshed
        timings["widgets_ms"] = (time.perf_counter() - t0) * 1000.0


_LAST_APPLIED_QSS: str | None = None


def _apply_qss_once(app, qss: str, target_window=None) -> bool:
    """Apply QSS once on the root window (or application); skip identical strings.

    All child widgets inherit the single root stylesheet, so no child
    setStyleSheet calls and no recursive unpolish/polish loops are needed.
    """
    global _LAST_APPLIED_QSS
    target = target_window if (target_window is not None and hasattr(target_window, "setStyleSheet")) else app
    if target is None:
        return False
    current: str | None = None
    try:
        style_sheet = getattr(target, "styleSheet", None)
        if callable(style_sheet):
            current = str(style_sheet() or "")
    except Exception:
        current = None
    if current is not None and current == qss:
        _LAST_APPLIED_QSS = qss
        return False
    if current is None and _LAST_APPLIED_QSS == qss:
        return False
    try:
        target.setStyleSheet(qss)
    except Exception:
        log.warning("Не удалось применить QSS темы", exc_info=True)
        return False
    _LAST_APPLIED_QSS = qss
    return True


def apply_theme(
    app,
    theme_id: str | None = None,
    *,
    background_active: bool = False,
    layout_preset: str | None = None,
    target_window=None,
    timings: dict | None = None,
) -> str:
    """Apply a palette + cached QSS once on the root window; update custom painters."""
    global _BACKGROUND_ACTIVE
    t_all = time.perf_counter()
    t_pal = time.perf_counter()
    resolved = set_theme_palette(theme_id, layout_preset=layout_preset)
    palette_ms = (time.perf_counter() - t_pal) * 1000.0
    layout = _CURRENT_LAYOUT_PRESET
    _BACKGROUND_ACTIVE = bool(background_active)
    if app is not None or target_window is not None:
        t_qss = time.perf_counter()
        qss = theme_qss(
            resolved,
            background_active=bool(background_active),
            layout_preset=layout,
        )
        qss_ms = (time.perf_counter() - t_qss) * 1000.0
        t_set = time.perf_counter()
        _apply_qss_once(app, qss, target_window=target_window)
        set_ms = (time.perf_counter() - t_set) * 1000.0
        t_widgets = time.perf_counter()
        refresh_target = app
        if refresh_target is None and target_window is not None:
            try:
                from PySide6.QtWidgets import QApplication
                refresh_target = QApplication.instance()
            except Exception:
                refresh_target = None
        refresh_widgets_theme(refresh_target, root=target_window, timings=timings)
        widgets_ms = (time.perf_counter() - t_widgets) * 1000.0
        if isinstance(timings, dict):
            timings.setdefault("widgets_ms", widgets_ms)
            timings.update({
                "palette_ms": palette_ms,
                "qss_ms": qss_ms,
                "setStyleSheet_ms": set_ms,
            })
    if isinstance(timings, dict):
        timings["theme_apply_total_ms"] = (time.perf_counter() - t_all) * 1000.0
    return resolved


def icon_pixmap(name: str, size: int = 20, color: str | None = None, *, dpr: float | None = None) -> QPixmap:
    return render_icon_pixmap(
        name,
        size=size,
        color=color or PALETTE["icon_idle"],
        dpr=dpr,
    )


def icon(name: str, size: int = 20, color: str | None = None) -> QIcon:
    return render_icon(name, size=size, color=color or PALETTE["icon_idle"])


@lru_cache(maxsize=256)
def cover_pixmap(size: int, seed: str, radius: int | None = None) -> QPixmap:
    digest = hashlib.blake2b(seed.encode("utf-8"), digest_size=2).digest()
    variant = int.from_bytes(digest, "big") % len(COVER_PALETTES)
    top, bottom = COVER_PALETTES[variant]
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    r = max(4, size * 0.15) if radius is None else float(radius)
    path.addRoundedRect(0, 0, size, size, r, r)
    p.setClipPath(path)
    grad = QLinearGradient(0, 0, size, size)
    grad.setColorAt(0, QColor(top))
    grad.setColorAt(1, QColor(bottom))
    p.fillRect(0, 0, size, size, grad)
    note = icon_pixmap("music", max(12, int(size * 0.42)), PALETTE["muted_alt"])
    p.drawPixmap((size - note.width()) // 2, (size - note.height()) // 2, note)
    p.end()
    return pix


def make_circular_pixmap(source_pixmap: QPixmap, size: int, dpr: float = 1.0) -> QPixmap:
    """Return a high-DPI circular avatar pixmap cropped 1:1 from its source.

    The output is a transparent ``QPixmap(round(size * dpr))`` with an elliptical
    clip path; the source is center-cropped square with
    ``KeepAspectRatioByExpanding`` and painted into ``QRectF(0, 0, size, size)``.
    """
    size = max(1, int(size))
    try:
        ratio = max(0.5, float(dpr or 1.0))
    except (TypeError, ValueError):
        ratio = 1.0
    px = max(1, int(round(size * ratio)))
    out = QPixmap(px, px)
    out.fill(Qt.GlobalColor.transparent)
    out.setDevicePixelRatio(ratio)
    if source_pixmap is None or source_pixmap.isNull():
        return out
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    path = QPainterPath()
    path.addEllipse(0, 0, size, size)
    painter.setClipPath(path)
    scaled = source_pixmap.scaled(
        QSize(px, px),
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    if scaled.width() < px or scaled.height() < px:
        scaled = source_pixmap.scaled(
            px,
            px,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
    sx = max(0, (scaled.width() - px) // 2)
    sy = max(0, (scaled.height() - px) // 2)
    cropped = scaled.copy(sx, sy, px, px)
    try:
        cropped.setDevicePixelRatio(1.0)
    except Exception:
        pass
    painter.drawPixmap(QRectF(0.0, 0.0, float(size), float(size)), cropped, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    return out


def make_widget_background_opaque(widget: QWidget | None, color: str) -> None:
    """Force a solid opaque background on a widget (palette + autofill + styled bg).

    The previous state is stored on the widget so ``restore_widget_background``
    can return it to the default translucent islands look when switching presets.
    """
    if widget is None:
        return
    try:
        if not hasattr(widget, "_pre_opaque_bg_state"):
            widget._pre_opaque_bg_state = (
                bool(widget.autoFillBackground()),
                bool(widget.testAttribute(Qt.WidgetAttribute.WA_StyledBackground)),
                QPalette(widget.palette()),
            )
        widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        widget.setAutoFillBackground(True)
        pal = widget.palette()
        bg = QColor(color)
        bg.setAlpha(255)
        pal.setColor(QPalette.ColorRole.Window, bg)
        pal.setColor(QPalette.ColorRole.Base, bg)
        pal.setColor(QPalette.ColorRole.Button, bg)
        widget.setPalette(pal)
    except Exception:
        pass


def restore_widget_background(widget: QWidget | None) -> None:
    """Undo ``make_widget_background_opaque`` restoring the original widget state."""
    if widget is None:
        return
    try:
        state = getattr(widget, "_pre_opaque_bg_state", None)
        if state is None:
            return
        auto_fill, styled_bg, palette = state
        widget.setAutoFillBackground(bool(auto_fill))
        widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, bool(styled_bg))
        widget.setPalette(palette)
        delattr(widget, "_pre_opaque_bg_state")
    except Exception:
        pass


class ElidedLabel(QLabel):
    """QLabel that truncates long text with '...' instead of stretching layouts."""

    def __init__(self, text: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self._full_text = text
        super().setText(text)
        self.setMinimumWidth(0)

    def setText(self, text: str) -> None:  # noqa: N802 (Qt API)
        self._full_text = text or ""
        self._elide()

    def full_text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        hint = super().sizeHint()
        return QSize(min(hint.width(), 120), hint.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        hint = super().minimumSizeHint()
        return QSize(min(hint.width(), 80), hint.height())

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, max(0, self.width()))
        if elided != self.text():
            super().setText(elided)
