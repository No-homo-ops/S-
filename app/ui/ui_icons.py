"""Material Symbols Rounded vector SVG icons rendered via QSvgRenderer.

All SVG templates live in memory (zero network requests), use a 24x24 viewBox
with 2px rounded strokes / soft rounded corners, and render at physical pixels
(`size * devicePixelRatio`) so icons stay crisp at 100%/125%/150%/200% Windows
DPI scaling without clipping.
"""
from __future__ import annotations

from functools import lru_cache
import math
import os
from pathlib import Path
import tempfile
import threading

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


ICON_COLOR_IDLE = "#C4C7C5"
ICON_COLOR_HOVER = "#E1E3E6"
ICON_COLOR_ACTIVE = "#2688EB"
ICON_BG_ACTIVE = "#263547"


def set_icon_colors(
    *,
    idle: str | None = None,
    hover: str | None = None,
    active: str | None = None,
    active_bg: str | None = None,
) -> None:
    """Update active theme icon colors (used by render defaults and new icons)."""
    global ICON_COLOR_IDLE, ICON_COLOR_HOVER, ICON_COLOR_ACTIVE, ICON_BG_ACTIVE
    if idle:
        ICON_COLOR_IDLE = str(idle)
    if hover:
        ICON_COLOR_HOVER = str(hover)
    if active:
        ICON_COLOR_ACTIVE = str(active)
    if active_bg:
        ICON_BG_ACTIVE = str(active_bg)

def _build_settings_svg_body() -> str:
    """Build a perfectly 6-fold symmetric rounded gear for the `settings` icon.

    Six identical teeth sit at k * 60 degrees around the exact centre (12, 12):
    outer radius 9.5, root (valley) radius 7.0, and rounded tip/valley arcs.
    The central hole is a separate concentric circle r=3.1. No hand-tuned
    asymmetric curves or offset arcs are involved.
    """
    cx = cy = 12.0
    outer_r = 9.5
    root_r = 7.0
    teeth = 6
    step = 360.0 / teeth
    tip_half = 8.5
    root_half = 17.5

    def polar(radius: float, angle_deg: float) -> tuple[float, float]:
        angle = math.radians(angle_deg)
        return cx + radius * math.cos(angle), cy + radius * math.sin(angle)

    def fmt(value: float) -> str:
        text = f"{value:.3f}".rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text

    commands: list[str] = []
    start_x, start_y = polar(root_r, -90.0 - root_half)
    commands.append(f"M{fmt(start_x)} {fmt(start_y)}")
    for k in range(teeth):
        base = -90.0 + k * step
        tip_start = polar(outer_r, base - tip_half)
        tip_end = polar(outer_r, base + tip_half)
        root_end = polar(root_r, base + root_half)
        valley_end = polar(root_r, base + step - root_half)
        commands.append(f"L{fmt(tip_start[0])} {fmt(tip_start[1])}")
        commands.append(
            f"A{fmt(outer_r)} {fmt(outer_r)} 0 0 1 {fmt(tip_end[0])} {fmt(tip_end[1])}"
        )
        commands.append(f"L{fmt(root_end[0])} {fmt(root_end[1])}")
        commands.append(
            f"A{fmt(root_r)} {fmt(root_r)} 0 0 1 {fmt(valley_end[0])} {fmt(valley_end[1])}"
        )
    commands.append("Z")
    path_d = " ".join(commands)
    return (
        f'<path d="{path_d}" fill="none" stroke="{{color}}" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<circle cx="12" cy="12" r="3.1" fill="none" stroke="{color}" stroke-width="1.8"/>'
    )


# Material Symbols Rounded — 24x24 viewBox, 2px stroke, round caps & joins,
# generous internal padding (>= 2.5px from edges) so nothing clips at 20-22px.
_SVG_BODIES: dict[str, str] = {
    # Transport: rounded bar + soft-cornered play wedge
    "skip_previous": (
        '<line x1="6.2" y1="6.2" x2="6.2" y2="17.8" stroke="{color}" stroke-width="2.1" stroke-linecap="round"/>'
        '<path d="M17.3 6.85C17.3 6.05 16.42 5.57 15.75 6.01L10.05 9.76C9.43 10.17 9.43 11.08 10.05 11.49'
        'L15.75 15.24" fill="none" opacity="0"/>'
        '<path d="M16.9 6.65C17.65 6.16 18.6 6.7 18.6 7.58V16.42C18.6 17.3 17.65 17.84 16.9 17.35'
        'L10.25 12.93C9.58 12.49 9.58 11.51 10.25 11.07L16.9 6.65Z" fill="{color}"/>'
    ),
    "skip_next": (
        '<line x1="17.8" y1="6.2" x2="17.8" y2="17.8" stroke="{color}" stroke-width="2.1" stroke-linecap="round"/>'
        '<path d="M7.1 6.65C6.35 6.16 5.4 6.7 5.4 7.58V16.42C5.4 17.3 6.35 17.84 7.1 17.35'
        'L13.75 12.93C14.42 12.49 14.42 11.51 13.75 11.07L7.1 6.65Z" fill="{color}"/>'
    ),
    "play": (
        '<path d="M8.1 5.85C7.3 5.35 6.25 5.92 6.25 6.86V17.14C6.25 18.08 7.3 18.65 8.1 18.15'
        'L18.05 13.01C18.82 12.54 18.82 11.46 18.05 10.99L8.1 5.85Z" fill="{color}"/>'
    ),
    "pause": (
        '<rect x="6.5" y="5.5" width="4.0" height="13.0" rx="2.0" fill="{color}"/>'
        '<rect x="13.5" y="5.5" width="4.0" height="13.0" rx="2.0" fill="{color}"/>'
    ),
    # Shuffle: smooth crossing S-curves + rounded arrowheads
    "shuffle": (
        '<path d="M16.5 4.5L19.5 7.5L16.5 10.5" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M4.5 7.5H7.4C9.1 7.5 10.3 8.3 11.5 10.1L12.7 11.9'
        'M19.5 7.5H16.4C14.9 7.5 13.8 8.2 12.8 9.6" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M16.5 13.5L19.5 16.5L16.5 19.5" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M4.5 16.5H7.4C9.1 16.5 10.3 15.7 11.5 13.9L14.2 9.9'
        'M13.6 14.3C14.5 15.8 15.4 16.5 16.8 16.5H19.5" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    # Repeat: two clean rounded loop arrows (top right-going, bottom left-going)
    "repeat": (
        '<path d="M16.5 3.8L19.3 6.6L16.5 9.4" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M4.8 11.0V9.4C4.8 7.85 6.05 6.6 7.6 6.6H19.0" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M7.5 14.6L4.7 17.4L7.5 20.2" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M19.2 13.0V14.6C19.2 16.15 17.95 17.4 16.4 17.4H5.0" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    # Repeat One: same crisp rounded loop arrows with a bold legible "1" centered inside
    "repeat_one": (
        '<path d="M16.8 3.6L19.5 6.3L16.8 9.0" fill="none" stroke="{color}" stroke-width="1.95" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M4.6 10.6V9.1C4.6 7.55 5.85 6.3 7.4 6.3H19.2" fill="none" stroke="{color}" '
        'stroke-width="1.95" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M7.2 15.0L4.5 17.7L7.2 20.4" fill="none" stroke="{color}" stroke-width="1.95" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M19.4 13.4V14.9C19.4 16.45 18.15 17.7 16.6 17.7H4.8" fill="none" stroke="{color}" '
        'stroke-width="1.95" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M10.8 10.4L12.35 9.3V14.8" fill="none" stroke="{color}" stroke-width="2.05" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    # Equalizer: rounded Material Symbols vertical bars of different heights
    "equalizer": (
        '<line x1="5.2" y1="13.5" x2="5.2" y2="18.6" stroke="{color}" stroke-width="2.4" stroke-linecap="round"/>'
        '<line x1="9.75" y1="9.2" x2="9.75" y2="18.6" stroke="{color}" stroke-width="2.4" stroke-linecap="round"/>'
        '<line x1="14.25" y1="5.4" x2="14.25" y2="18.6" stroke="{color}" stroke-width="2.4" stroke-linecap="round"/>'
        '<line x1="18.8" y1="11.3" x2="18.8" y2="18.6" stroke="{color}" stroke-width="2.4" stroke-linecap="round"/>'
    ),
    # Lyrics: Material You speech/lyric card with text lines & small musical note
    "lyrics": (
        '<path d="M6.5 5.2H14.2C15.75 5.2 17.0 6.45 17.0 8.0V13.8C17.0 15.35 15.75 16.6 14.2 16.6'
        'H9.2L5.6 19.2V16.2C4.55 15.75 3.8 14.7 3.8 13.5V7.9C3.8 6.4 5.0 5.2 6.5 5.2Z" '
        'fill="none" stroke="{color}" stroke-width="1.95" stroke-linecap="round" stroke-linejoin="round"/>'
        '<line x1="7.3" y1="9.2" x2="13.2" y2="9.2" stroke="{color}" stroke-width="1.9" stroke-linecap="round"/>'
        '<line x1="7.3" y1="12.5" x2="11.4" y2="12.5" stroke="{color}" stroke-width="1.9" stroke-linecap="round"/>'
        '<circle cx="18.4" cy="17.2" r="1.75" fill="{color}"/>'
        '<path d="M20.0 17.2V10.4L21.6 11.1" fill="none" stroke="{color}" stroke-width="1.85" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    # Queue music: 3 rounded list lines + beamed quarter note on right
    "queue_music": (
        '<line x1="4.5" y1="7.0" x2="14.5" y2="7.0" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<line x1="4.5" y1="11.5" x2="14.5" y2="11.5" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<line x1="4.5" y1="16.0" x2="10.8" y2="16.0" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<circle cx="16.3" cy="17.0" r="2.2" fill="{color}"/>'
        '<path d="M18.3 17.0V8.2L20.6 9.0" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    # Volume family
    "volume_up": (
        '<path d="M4.5 9.8V14.2C4.5 14.9 5.05 15.45 5.75 15.45H8.3L12.15 18.6'
        'C12.95 19.25 14.1 18.68 14.1 17.65V6.35C14.1 5.32 12.95 4.75 12.15 5.4L8.3 8.55H5.75'
        'C5.05 8.55 4.5 9.1 4.5 9.8Z" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round"/>'
        '<path d="M16.8 9.3C17.85 10.75 17.85 13.25 16.8 14.7" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round"/>'
        '<path d="M19.2 6.9C21.1 9.85 21.1 14.15 19.2 17.1" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round"/>'
    ),
    "volume_down": (
        '<path d="M5.2 9.8V14.2C5.2 14.9 5.75 15.45 6.45 15.45H9.0L12.85 18.6'
        'C13.65 19.25 14.8 18.68 14.8 17.65V6.35C14.8 5.32 13.65 4.75 12.85 5.4L9.0 8.55H6.45'
        'C5.75 8.55 5.2 9.1 5.2 9.8Z" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round"/>'
        '<path d="M17.7 9.3C18.85 10.8 18.85 13.2 17.7 14.7" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round"/>'
    ),
    "volume_off": (
        '<path d="M4.5 9.8V14.2C4.5 14.9 5.05 15.45 5.75 15.45H8.3L12.15 18.6'
        'C12.95 19.25 14.1 18.68 14.1 17.65V6.35C14.1 5.32 12.95 4.75 12.15 5.4L8.3 8.55H5.75'
        'C5.05 8.55 4.5 9.1 4.5 9.8Z" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round"/>'
        '<line x1="16.9" y1="9.7" x2="20.7" y2="14.3" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<line x1="20.7" y1="9.7" x2="16.9" y2="14.3" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
    ),
    # Row & general actions
    "add": (
        '<line x1="12" y1="5.5" x2="12" y2="18.5" stroke="{color}" stroke-width="2.15" stroke-linecap="round"/>'
        '<line x1="5.5" y1="12" x2="18.5" y2="12" stroke="{color}" stroke-width="2.15" stroke-linecap="round"/>'
    ),
    "check": (
        '<path d="M5.6 12.4L9.8 16.6L18.6 7.6" fill="none" stroke="{color}" stroke-width="2.25" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "download": (
        '<path d="M12 4.8V14.6" fill="none" stroke="{color}" stroke-width="2.05" stroke-linecap="round"/>'
        '<path d="M8.0 11.1L12 15.1L16.0 11.1" fill="none" stroke="{color}" stroke-width="2.05" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M5.5 18.8H18.5" fill="none" stroke="{color}" stroke-width="2.05" stroke-linecap="round"/>'
    ),
    "download_done": (
        '<path d="M6.4 11.3L10.2 15.1L17.8 7.3" fill="none" stroke="{color}" stroke-width="2.1" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M5.5 18.8H18.5" fill="none" stroke="{color}" stroke-width="2.05" stroke-linecap="round"/>'
    ),
    "more_horiz": (
        '<circle cx="6.2" cy="12" r="1.75" fill="{color}"/>'
        '<circle cx="12.0" cy="12" r="1.75" fill="{color}"/>'
        '<circle cx="17.8" cy="12" r="1.75" fill="{color}"/>'
    ),
    "share": (
        '<circle cx="18.0" cy="5.6" r="2.5" fill="{color}"/>'
        '<circle cx="6.0" cy="12.0" r="2.5" fill="{color}"/>'
        '<circle cx="18.0" cy="18.4" r="2.5" fill="{color}"/>'
        '<line x1="8.2" y1="10.8" x2="15.8" y2="6.8" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<line x1="8.2" y1="13.2" x2="15.8" y2="17.2" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
    ),
    "content_copy": (
        '<rect x="8.6" y="8.6" width="10.9" height="10.9" rx="2.1" fill="none" stroke="{color}" stroke-width="2"/>'
        '<path d="M15.6 8.6V6.6C15.6 5.5 14.7 4.6 13.6 4.6H6.6C5.5 4.6 4.6 5.5 4.6 6.6V13.6'
        'C4.6 14.7 5.5 15.6 6.6 15.6H8.6" fill="none" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
    ),
    "close": (
        '<line x1="6.8" y1="6.8" x2="17.2" y2="17.2" stroke="{color}" stroke-width="2.05" stroke-linecap="round"/>'
        '<line x1="17.2" y1="6.8" x2="6.8" y2="17.2" stroke="{color}" stroke-width="2.05" stroke-linecap="round"/>'
    ),
    # Supporting icons used across search, carousels & cover placeholders
    "search": (
        '<circle cx="10.8" cy="10.8" r="5.6" fill="none" stroke="{color}" stroke-width="2"/>'
        '<line x1="15.0" y1="15.0" x2="19.2" y2="19.2" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
    ),
    "chevron_left": (
        '<path d="M14.6 6.2L8.8 12.0L14.6 17.8" fill="none" stroke="{color}" stroke-width="2.2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "chevron_right": (
        '<path d="M9.4 6.2L15.2 12.0L9.4 17.8" fill="none" stroke="{color}" stroke-width="2.2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "music": (
        '<circle cx="8.6" cy="16.8" r="2.6" fill="{color}"/>'
        '<circle cx="16.8" cy="15.2" r="2.6" fill="{color}"/>'
        '<path d="M11.0 16.8V7.4L19.2 5.8V15.2" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "home": (
        '<path d="M4.4 10.6L12 4.3L19.6 10.6V18.6C19.6 19.4 19.0 20 18.2 20H14.4V14.4H9.6V20H5.8'
        'C5.0 20 4.4 19.4 4.4 18.6Z" fill="none" stroke="{color}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "explore": (
        '<circle cx="12" cy="12" r="8.2" fill="none" stroke="{color}" stroke-width="2"/>'
        '<path d="M15.4 8.6L13.5 13.5L8.6 15.4L10.5 10.5Z" fill="none" stroke="{color}" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "more_vert": (
        '<circle cx="12" cy="5.6" r="1.9" fill="{color}"/>'
        '<circle cx="12" cy="12" r="1.9" fill="{color}"/>'
        '<circle cx="12" cy="18.4" r="1.9" fill="{color}"/>'
    ),
    "settings": _build_settings_svg_body(),
    # Tune / mixer sliders (used by the «Настроить» button and Mix settings dialog)
    "tune": (
        '<line x1="4.5" y1="7.0" x2="19.5" y2="7.0" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<line x1="4.5" y1="12.0" x2="19.5" y2="12.0" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<line x1="4.5" y1="17.0" x2="19.5" y2="17.0" stroke="{color}" stroke-width="2" stroke-linecap="round"/>'
        '<circle cx="9.0" cy="7.0" r="2.35" fill="{color}"/>'
        '<circle cx="15.0" cy="12.0" r="2.35" fill="{color}"/>'
        '<circle cx="10.5" cy="17.0" r="2.35" fill="{color}"/>'
    ),
}

# Backwards-compatible aliases used in existing widgets/tests.
_ALIASES: dict[str, str] = {
    "prev": "skip_previous",
    "next": "skip_next",
    "queue": "queue_music",
    "volume": "volume_up",
    "plus": "add",
    "dots": "more_horiz",
    "clear": "close",
    "cache": "download_done",
    "copy": "content_copy",
}


def resolve_icon_name(name: str) -> str:
    canonical = _ALIASES.get(name, name)
    return canonical if canonical in _SVG_BODIES else "music"


def svg_source(name: str, color: str | None = None) -> str:
    body = _SVG_BODIES[resolve_icon_name(name)].format(color=color or ICON_COLOR_IDLE)
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{body}</svg>'


def _effective_dpr(dpr: float | None = None) -> float:
    if dpr is not None and dpr > 0:
        return round(float(dpr), 2)
    app = QGuiApplication.instance()
    if app is not None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            ratio = float(screen.devicePixelRatio() or 1.0)
            if ratio > 0:
                return round(ratio, 2)
    return 1.0


def _normalize_icon_color(color: str | None) -> str:
    """Normalize a theme color into a stable lowercase hex cache key."""
    raw = str(color or ICON_COLOR_IDLE).strip()
    parsed = QColor(raw)
    if parsed.isValid():
        if parsed.alpha() >= 255:
            return parsed.name(QColor.NameFormat.HexRgb).lower()
        return parsed.name(QColor.NameFormat.HexArgb).lower()
    return raw.lower()


@lru_cache(maxsize=1024)
def _render_cached(icon_name: str, size: int, dpr_key: int, color_hex: str) -> QPixmap:
    """Render/cache an icon pixmap by (icon_name, size, dpr, color_hex)."""
    dpr = max(1.0, dpr_key / 100.0)
    logical = max(1, int(size))
    # Integer physical pixel grid: 20 logical px at 125% -> 25x25, at 150% -> 30x30.
    px = max(1, int(round(logical * dpr)))
    pix = QPixmap(px, px)
    pix.fill(Qt.GlobalColor.transparent)

    xml = svg_source(icon_name, color_hex).encode("utf-8")
    renderer = QSvgRenderer(QByteArray(xml))
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    # Draw into the full integer pixel grid before tagging the devicePixelRatio,
    # so the vector never lands on fractional pixels on 125%/150% Windows DPI.
    renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
    painter.end()
    pix.setDevicePixelRatio(dpr)
    return pix


def render_icon_pixmap(
    name: str,
    size: int = 20,
    color: str | None = None,
    *,
    dpr: float | None = None,
) -> QPixmap:
    """Render an SVG icon into a crisp DPR-aware QPixmap of logical `size x size`."""
    canonical = resolve_icon_name(name)
    ratio = _effective_dpr(dpr)
    return _render_cached(
        canonical,
        max(8, int(size)),
        int(round(ratio * 100)),
        _normalize_icon_color(color),
    )


@lru_cache(maxsize=512)
def _render_icon_cached(canonical: str, size: int, color_hex: str, dpr_key: int) -> QIcon:
    logical = max(8, int(size))
    ratio = max(1.0, dpr_key / 100.0)
    ic = QIcon()
    ratios = {1.0, ratio, 2.0}
    for r in sorted(ratios):
        ic.addPixmap(_render_cached(canonical, logical, int(round(r * 100)), color_hex))
    return ic


def render_icon(name: str, size: int = 20, color: str | None = None) -> QIcon:
    """Build a multi-DPI QIcon (1x, current DPR, and 2x) so buttons stay sharp on any monitor."""
    canonical = resolve_icon_name(name)
    logical = max(8, int(size))
    color_hex = _normalize_icon_color(color)
    ratio = _effective_dpr()
    return _render_icon_cached(canonical, logical, color_hex, int(round(ratio * 100)))


# Keep cache_info()/cache_clear() available on the public helper for introspection/tests.
render_icon.cache_info = _render_icon_cached.cache_info
render_icon.cache_clear = _render_icon_cached.cache_clear


def clear_icon_cache(name: str | None = None) -> None:
    """Drop in-memory rendered icon bitmaps so updated SVG geometry applies immediately.

    ``name`` is accepted for call-site clarity (e.g. ``clear_icon_cache("settings")``);
    the shared lru caches are flushed because bitmaps are keyed by name/size/dpr/color.
    """
    if name is not None:
        resolve_icon_name(name)
    _render_cached.cache_clear()
    _render_icon_cached.cache_clear()


# Make sure no previously rendered gear bitmap can survive after this geometry update.
clear_icon_cache("settings")


def volume_icon_name(volume: int, *, muted: bool = False) -> str:
    if muted or int(volume) <= 0:
        return "volume_off"
    if int(volume) < 50:
        return "volume_down"
    return "volume_up"


def available_icons() -> tuple[str, ...]:
    return tuple(_SVG_BODIES.keys())


# Checked QCheckBox indicator: a crisp Material Symbols Rounded checkmark on a
# transparent 24x24 canvas.  It is written to a small theme-keyed SVG cache so
# QSS can reference it with a normalized forward-slash path on Windows.
CHECKMARK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">'
    '<path d="M5.2 12.6 L9.6 17.0 L18.8 7.4" fill="none" stroke="#FFFFFF" '
    'stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)


_CHECKMARK_LOCK = threading.RLock()
_CHECKMARK_ASYNC_SCHEDULED: set[tuple[str, str]] = set()


def _checkmark_target(theme_id: str | None) -> tuple[str, Path, Path]:
    safe_theme = "".join(ch for ch in str(theme_id or "default") if ch.isalnum() or ch in ("_", "-")) or "default"
    cache_dir = Path(tempfile.gettempdir()) / "VKMusicDesktop" / "qss"
    return safe_theme, cache_dir, cache_dir / f"checkbox_check_{safe_theme}.svg"


def checkmark_svg_path(theme_id: str | None = None) -> Path:
    """Return the cached checkmark SVG path for the active theme.

    The filename is keyed by theme id so a theme switch can never reuse a stale
    QSS image cache entry.  The file is rewritten atomically only when content
    actually differs.
    """
    safe_theme, cache_dir, target = _checkmark_target(theme_id)
    with _CHECKMARK_LOCK:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or target.read_text(encoding="utf-8") != CHECKMARK_SVG:
                tmp = cache_dir / f".checkbox_check_{safe_theme}.{os.getpid()}.tmp"
                tmp.write_text(CHECKMARK_SVG, encoding="utf-8")
                tmp.replace(target)
            return target
        except OSError:
            # If the cache directory is read-only, fall back to the system temp root.
            fallback = Path(tempfile.gettempdir()) / f"vkm_checkbox_check_{safe_theme}.svg"
            try:
                if not fallback.is_file() or fallback.read_text(encoding="utf-8") != CHECKMARK_SVG:
                    fallback.write_text(CHECKMARK_SVG, encoding="utf-8")
            except OSError:
                pass
            return fallback


def checkmark_svg_url(theme_id: str | None = None) -> str:
    """Normalized forward-slash path suitable for QSS ``image: url(...)``."""
    return checkmark_svg_path(theme_id).resolve().as_posix()


def checkmark_svg_url_async(theme_id: str | None = None) -> str:
    """Return the QSS URL immediately while (re)writing the SVG on a daemon thread.

    Used by theme_qss so a swatch click never blocks the GUI on temp-file I/O.
    """
    safe_theme, _cache_dir, target = _checkmark_target(theme_id)
    key = (str(target.parent), safe_theme)
    if key not in _CHECKMARK_ASYNC_SCHEDULED:
        _CHECKMARK_ASYNC_SCHEDULED.add(key)

        def _write() -> None:
            try:
                checkmark_svg_path(safe_theme)
            except Exception:
                pass

        threading.Thread(target=_write, name="checkmark-svg-cache", daemon=True).start()
    return target.resolve().as_posix()
