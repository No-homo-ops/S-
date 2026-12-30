"""VK-style playlist / album preview modal over a dimmed main window."""
from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.ui.theme import PALETTE, ElidedLabel, cover_pixmap, icon
from app.ui.ui_animations import GOVERNOR, animation_frame_ms, install_smooth_wheel

CARD_WIDTH = 540
CARD_RADIUS = 18
CLOSE_SIZE = 32
INITIAL_TRACKS = 5
MAX_VISIBLE_ROWS = 6
ROW_HEIGHT = 52
NEUTRAL_HEADER = "#263547"
ACTION_ICON_COLOR = "#141414"
CARD_BG = "#222224"
CARD_BORDER = "#333333"

_MONTHS_GEN = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def format_duration(sec: Any) -> str:
    try:
        total = max(0, int(sec or 0))
    except (TypeError, ValueError):
        total = 0
    return f"{total // 60}:{total % 60:02d}"


def plural_ru(n: Any, one: str, few: str, many: str) -> str:
    try:
        value = abs(int(n))
    except (TypeError, ValueError):
        value = 0
    tail = value % 100
    if 11 <= tail <= 19:
        return many
    tail %= 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def format_short_count(value: Any) -> str:
    """VK-style compact count: 15774 -> '15,8K', 1457348 -> '1,5M'."""
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return "0"
    for limit, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= limit:
            text = f"{n / limit:.1f}"
            if text.endswith(".0"):
                text = text[:-2]
            return text.replace(".", ",") + suffix
    return str(n)


def format_plays_text(plays: Any) -> str:
    try:
        n = int(plays or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    short = format_short_count(n)
    if short and short[-1] in "KMB":
        word = "прослушиваний"
    else:
        word = plural_ru(n, "прослушивание", "прослушивания", "прослушиваний")
    return f"{short} {word}"


def format_total_duration(seconds: Any) -> str:
    """Total playlist duration: '34 минуты', '1 час 5 минут'."""
    try:
        sec = float(seconds or 0)
    except (TypeError, ValueError):
        sec = 0.0
    if sec <= 0:
        return ""
    minutes = max(1, int(round(sec / 60.0)))
    hours, mins = divmod(minutes, 60)
    if hours:
        text = f"{hours} {plural_ru(hours, 'час', 'часа', 'часов')}"
        if mins:
            text += f" {mins} {plural_ru(mins, 'минута', 'минуты', 'минут')}"
        return text
    return f"{mins} {plural_ru(mins, 'минута', 'минуты', 'минут')}"


def _to_local_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value))
        except (ValueError, OSError, OverflowError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        try:
            return datetime.fromtimestamp(int(text))
        except (ValueError, OSError, OverflowError):
            return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def _format_vk_datetime(value: Any) -> str:
    """VK human date: '16 июня 2020 22:42' (local time)."""
    dt = _to_local_datetime(value)
    if dt is None:
        if value in (None, ""):
            return ""
        return str(value).strip()[:32]
    return f"{dt.day} {_MONTHS_GEN[dt.month - 1]} {dt.year} {dt:%H:%M}"


def _format_stat_date(value: Any) -> str:
    dt = _to_local_datetime(value)
    if dt is not None:
        return dt.strftime("%d.%m.%Y")
    if value in (None, ""):
        return ""
    return str(value).strip()[:32]


def is_album_payload(payload: dict) -> bool:
    kind = str(payload.get("kind") or "").strip().lower()
    album_type = str(payload.get("album_type") or "").strip().lower()
    return kind in ("album", "release", "single", "ep") or album_type in (
        "main_only", "album", "single", "ep", "compilation",
    )


def _genre_text(payload: dict) -> str:
    genre = payload.get("genre") or payload.get("genres")
    if isinstance(genre, dict):
        return str(genre.get("name") or genre.get("title") or "").strip()
    if isinstance(genre, (list, tuple)):
        parts = []
        for g in genre:
            if isinstance(g, dict):
                g = g.get("name") or g.get("title") or ""
            if str(g).strip():
                parts.append(str(g).strip())
        return ", ".join(parts)
    return str(genre or "").strip()


def format_playlist_meta(payload: dict) -> str:
    """VK header metadata line.

    Playlist: 'Плейлист · обновлён 16 июня 2020 22:42'
    Album:    'Альбом · Рок · 2024'
    """
    if is_album_payload(payload):
        parts = ["Альбом"]
        genre = _genre_text(payload)
        if genre:
            parts.append(genre)
        year = payload.get("year") or payload.get("release_year")
        if year not in (None, ""):
            parts.append(str(year))
        return " · ".join(parts)
    parts = ["Плейлист"]
    updated = None
    for key in ("updated_at", "update_time", "updated", "update_date"):
        if payload.get(key) not in (None, ""):
            updated = payload.get(key)
            break
    date_text = _format_vk_datetime(updated)
    if date_text:
        parts.append(f"обновлён {date_text}")
    return " · ".join(parts)


def dominant_header_color(pixmap: QPixmap | None) -> QColor:
    """Darkened dominant color from cover art for readable white header text."""
    neutral = QColor(PALETTE["accent_soft"])
    if pixmap is None or pixmap.isNull():
        return neutral
    img = pixmap.toImage().convertToFormat(QImage.Format.Format_RGB32)
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return neutral
    step = max(1, min(w, h) // 14)
    sr = sg = sb = 0.0
    weight = 0.0
    for y in range(0, h, step):
        for x in range(0, w, step):
            c = img.pixelColor(x, y)
            # Ignore transparent / near-black / near-white pixels and weight saturated colors.
            if c.alpha() < 40:
                continue
            r, g, b = c.red(), c.green(), c.blue()
            mx, mn = max(r, g, b), min(r, g, b)
            if mx < 22 or mn > 238:
                continue
            sat = (mx - mn) / float(mx or 1)
            wgt = 0.25 + sat
            sr += r * wgt
            sg += g * wgt
            sb += b * wgt
            weight += wgt
    if weight <= 0:
        return neutral
    avg = QColor(int(sr / weight), int(sg / weight), int(sb / weight))
    hh, ss, vv, _ = avg.getHsv()
    if hh < 0:
        return neutral
    if ss < 28:
        # Nearly grey cover: softly mix with the VK neutral blue header.
        r = int(avg.red() * 0.35 + neutral.red() * 0.65)
        g = int(avg.green() * 0.35 + neutral.green() * 0.65)
        b = int(avg.blue() * 0.35 + neutral.blue() * 0.65)
        tinted = QColor(r, g, b)
        hh, ss, vv, _ = tinted.getHsv()
    sat = max(55, min(230, int(ss * 1.05)))
    val = max(48, min(92, int(vv * 0.55)))
    out = QColor()
    out.setHsv(hh, sat, val)
    return out


# --------------------------------------------------------------------- painting helpers


class _CardFrame(QFrame):
    """Card shell painted with QPainter: clipped rounded corners + 1px border.

    Everything (colored header + #222224 body) is painted inside a single
    QPainterPath.addRoundedRect clip, so the tinted header follows the rounded
    top corners pixel-perfectly and the outer corners stay fully transparent
    over the dimmed overlay (no #141414/black squares).
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PlaylistPreviewCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self._header: _HeaderFrame | None = None

    def set_header(self, header: "_HeaderFrame") -> None:
        self._header = header

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt API)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        card_path = QPainterPath()
        card_path.addRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), float(CARD_RADIUS), float(CARD_RADIUS))
        p.save()
        p.setClipPath(card_path)
        p.fillRect(rect, QColor(PALETTE["surface"]))
        header = self._header
        if header is not None and not header.isHidden():
            h = min(int(header.geometry().bottom()) + 1, self.height())
            if h > 0:
                header_rect = QRectF(0.0, 0.0, float(self.width()), float(h))
                color = header.color
                grad = QLinearGradient(header_rect.left(), header_rect.top(), header_rect.right(), header_rect.bottom())
                grad.setColorAt(0.0, color.lighter(118))
                grad.setColorAt(0.55, color)
                grad.setColorAt(1.0, color.darker(118))
                p.fillRect(header_rect, grad)
        p.restore()
        p.setPen(QPen(QColor(PALETTE["border"]), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(card_path)
        p.end()


class _HeaderFrame(QFrame):
    """Transparent header container; its tinted background is painted by _CardFrame."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PlaylistPreviewHeader")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)
        self._color = QColor(PALETTE["accent_soft"])

    def set_color(self, color: QColor) -> None:
        self._color = QColor(color)
        parent = self.parentWidget()
        if parent is not None:
            parent.update()
        self.update()

    @property
    def color(self) -> QColor:
        return QColor(self._color)


class _CoverLabel(QLabel):
    """Rounded cover with crisp QPainter clip, soft inner border and optional equalizer."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        size: int = 40,
        radius: int = 8,
        border: bool = False,
        source_url: str | None = None,
        eq_bars: bool = False,
    ) -> None:
        super().__init__(parent)
        self._radius = float(radius)
        self._border = bool(border)
        self._eq_bars = bool(eq_bars)
        self._eq_visible = False
        self._eq_phase = 0.0
        self.cover_url = source_url
        self.setObjectName("PlaylistPreviewCover" if size > 64 else "PlaylistPreviewTrackCover")
        self.setFixedSize(size, size)
        self.setScaledContents(False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAutoFillBackground(False)
        self.setStyleSheet("background: transparent; border: none;")

    def set_cover(self, pixmap: QPixmap | None, url: str | None = None) -> None:
        self.cover_url = url
        if pixmap is not None and not pixmap.isNull():
            self.setPixmap(pixmap)
        else:
            self.clear()
        self.update()

    def set_eq_state(self, visible: bool) -> None:
        visible = bool(visible and self._eq_bars)
        if self._eq_visible != visible:
            self._eq_visible = visible
            self.update()

    def set_eq_phase(self, phase: float) -> None:
        if self._eq_visible:
            self._eq_phase = float(phase)
            self.update()

    @property
    def eq_visible(self) -> bool:
        return self._eq_visible

    def _paint_eq(self, p: QPainter, rect: QRectF) -> None:
        bars = 3
        bar_w = 3.0
        gap = 2.0
        total_w = bars * bar_w + (bars - 1) * gap
        x0 = rect.center().x() - total_w / 2.0
        base_y = rect.bottom() - 7.0
        min_h = 3.5
        max_h = 13.0
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#FFFFFF"))
        for i in range(bars):
            phase = self._eq_phase + i * 1.15
            frac = 0.5 + 0.5 * math.sin(phase)
            frac2 = 0.5 + 0.5 * math.sin(phase * 0.63 + 1.7)
            level = max(0.12, min(1.0, 0.65 * frac + 0.35 * frac2))
            h = min_h + (max_h - min_h) * level
            bar = QRectF(x0 + i * (bar_w + gap), base_y - h, bar_w, h)
            p.drawRoundedRect(bar, bar_w / 2.0, bar_w / 2.0)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt API)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(self.rect())
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)
        p.save()
        p.setClipPath(path)
        pix = self.pixmap()
        if pix is not None and not pix.isNull():
            p.drawPixmap(self.rect(), pix)
        else:
            p.fillRect(self.rect(), QColor("#2F2F33"))
        if self._eq_visible:
            grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
            grad.setColorAt(0.38, QColor(0, 0, 0, 0))
            grad.setColorAt(1.0, QColor(0, 0, 0, 120))
            p.fillRect(rect, grad)
            self._paint_eq(p, rect)
        p.restore()
        if self._border:
            p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            inner = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
            bpath = QPainterPath()
            r = max(1.0, self._radius - 0.5)
            bpath.addRoundedRect(inner, r, r)
            p.drawPath(bpath)
        p.end()


class _AvatarLabel(QWidget):
    """18x18 round owner avatar (photo or initial fallback)."""

    def __init__(self, parent: QWidget | None = None, *, size: int = 18) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._initial = ""
        self.setObjectName("PlaylistPreviewAvatar")
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.setAutoFillBackground(False)
        self.setStyleSheet("background: transparent; border: none;")

    def set_name(self, name: str) -> None:
        text = str(name or "").strip()
        self._initial = text[:1].upper() if text else ""
        self.update()

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt API)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(self.rect())
        path = QPainterPath()
        path.addEllipse(rect)
        p.save()
        p.setClipPath(path)
        if self._pixmap is not None:
            p.drawPixmap(self.rect(), self._pixmap)
        else:
            p.fillRect(self.rect(), QColor(255, 255, 255, 58))
            if self._initial:
                font = QFont(self.font())
                font.setPixelSize(max(8, int(self.height() * 0.56)))
                font.setWeight(QFont.Weight.DemiBold)
                p.setFont(font)
                p.setPen(QColor("#FFFFFF"))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._initial)
        p.restore()
        p.setPen(QPen(QColor(255, 255, 255, 46), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        p.end()


class _TrackRow(QFrame):
    clicked = Signal(int)

    def __init__(
        self,
        index: int,
        row: dict,
        cover: QPixmap | None,
        parent: QWidget | None = None,
        *,
        cover_url: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.index = int(index)
        self.row = row
        self.track_id = str(row.get("id") or "")
        self._is_now_playing = False
        self.setObjectName("PlaylistPreviewTrackRow")
        self.setProperty("nowPlaying", False)
        self.setFixedHeight(ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 10, 6)
        lay.setSpacing(10)

        self.cover_label = _CoverLabel(self, size=40, radius=8, border=False, source_url=cover_url, eq_bars=True)
        self.cover_label.set_cover(cover, cover_url)
        lay.addWidget(self.cover_label, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)
        self.title_label = ElidedLabel(str(row.get("title") or "Без названия"), self)
        self.title_label.setObjectName("PlaylistPreviewTrackTitle")
        self.artist_label = ElidedLabel(str(row.get("artist") or "Неизвестный исполнитель"), self)
        self.artist_label.setObjectName("PlaylistPreviewTrackArtist")
        text_col.addWidget(self.title_label)
        text_col.addWidget(self.artist_label)
        lay.addLayout(text_col, 1)

        self.duration_label = QLabel(format_duration(row.get("duration_sec")), self)
        self.duration_label.setObjectName("PlaylistPreviewTrackDuration")
        self.duration_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.duration_label.setFixedWidth(48)
        lay.addWidget(self.duration_label, 0, Qt.AlignmentFlag.AlignVCenter)

    @property
    def is_now_playing(self) -> bool:
        return self._is_now_playing

    def set_now_playing(self, active: bool, phase: float | None = None) -> None:
        active = bool(active)
        if phase is not None and active:
            self.cover_label.set_eq_phase(phase)
        self.cover_label.set_eq_state(active)
        if self._is_now_playing != active:
            self._is_now_playing = active
            self.setProperty("nowPlaying", active)
            try:
                for widget in (self, self.title_label, self.artist_label, self.duration_label):
                    widget.style().unpolish(widget)
                    widget.style().polish(widget)
                    widget.update()
            except Exception:
                pass
            self.update()

    def set_eq_phase(self, phase: float) -> None:
        if self._is_now_playing:
            self.cover_label.set_eq_phase(phase)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.index)
        super().mouseReleaseEvent(event)


class PlaylistPreviewDialog(QDialog):
    """Centered modal playlist/album card over the dimmed MainWindow."""

    play_requested = Signal(bool)          # shuffle
    library_toggle_requested = Signal()
    queue_requested = Signal()
    track_activated = Signal(int)          # index in self.tracks

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        payload: dict | None = None,
        tracks: list[dict] | None = None,
        in_library: bool = False,
        cover_cache: Any = None,
        playback: Any = None,
    ) -> None:
        super().__init__(parent)
        self.payload = dict(payload or {})
        self._cover_cache = cover_cache
        self._playback = playback
        self._in_library = bool(in_library) or self._detect_own_playlist()
        self._library_busy = False
        self._library_icon_name = "check" if self._in_library else "add"
        self._show_all = False
        self._loading = False
        self._row_widgets: list[_TrackRow] = []
        self._cover_signal_connected = False
        self._connected_playback_signals: list[Any] = []
        self._playback_signals_connected = False
        self._active_context = False
        self._is_playing = False
        self._current_track_id: str | None = None
        self._play_icon_name = "play"
        self._eq_phase = 0.0
        self._album_author_locked = self._detect_album_author()
        self._owner_name = str(self.payload.get("owner_name") or self.payload.get("owner_title") or "").strip()
        self._owner_photo_url = self._payload_owner_photo()
        self.playlist_context = self._context_from_payload(self.payload)
        self.playlist_context_key = (
            f"{self.playlist_context[0]}_{self.playlist_context[1]}" if self.playlist_context else None
        )
        self.tracks: list[dict] = [
            dict(r) for r in (tracks or self.payload.get("rows") or self.payload.get("tracks") or []) if isinstance(r, dict)
        ]

        self.setObjectName("PlaylistPreviewDialog")
        self.setWindowTitle(str(self.payload.get("title") or "Плейлист"))
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setModal(True)

        self.card = _CardFrame(self)
        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(0)

        # ------------------------------------------------------------- header
        self.header = _HeaderFrame(self.card)
        self.card.set_header(self.header)
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(20, 20, 20, 20)
        hl.setSpacing(16)

        self.cover_label = _CoverLabel(self.header, size=136, radius=12, border=True)
        self.cover_label.set_cover(
            self._cover_pixmap(self._cover_url(self.payload), 136, 12, self._seed()),
            self._cover_url(self.payload),
        )
        hl.addWidget(self.cover_label, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(5)

        self.title_label = ElidedLabel(str(self.payload.get("title") or "Плейлист"), self.header)
        self.title_label.setObjectName("PlaylistPreviewTitle")
        self.title_label.setToolTip(str(self.payload.get("title") or ""))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        text_col.addWidget(self.title_label)

        author_row = QHBoxLayout()
        author_row.setContentsMargins(0, 0, 0, 0)
        author_row.setSpacing(6)
        self.avatar_label = _AvatarLabel(self.header, size=18)
        self.author_label = ElidedLabel(self._initial_author(), self.header)
        self.author_label.setObjectName("PlaylistPreviewAuthor")
        self.author_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        author_row.addWidget(self.avatar_label, 0, Qt.AlignmentFlag.AlignVCenter)
        author_row.addWidget(self.author_label, 1, Qt.AlignmentFlag.AlignVCenter)
        text_col.addLayout(author_row)

        self.meta_label = QLabel("", self.header)
        self.meta_label.setObjectName("PlaylistPreviewMeta")
        self.meta_label.setText(format_playlist_meta(self.payload))
        text_col.addWidget(self.meta_label)
        top_row.addLayout(text_col, 1)

        self.share_btn = self._header_icon_button("share", "Поделиться ссылкой")
        self.copy_btn = self._header_icon_button("content_copy", "Скопировать ссылку")
        self.menu_btn = self._header_icon_button("more_horiz", "Меню")
        self.share_btn.clicked.connect(self.copy_link)
        self.copy_btn.clicked.connect(self.copy_link)
        self.menu_btn.clicked.connect(self._open_menu)
        self.share_btn.setProperty("role", "share")
        self.copy_btn.setProperty("role", "copy")
        self.menu_btn.setProperty("role", "menu")
        top_row.addWidget(self.share_btn, 0, Qt.AlignmentFlag.AlignTop)
        top_row.addWidget(self.copy_btn, 0, Qt.AlignmentFlag.AlignTop)
        top_row.addWidget(self.menu_btn, 0, Qt.AlignmentFlag.AlignTop)
        right.addLayout(top_row)
        right.addSpacing(8)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        self.play_btn = self._action_button("play", "Воспроизвести")
        self.shuffle_btn = self._action_button("shuffle", "Перемешать")
        self.library_btn = self._action_button(
            "check" if self._in_library else "add",
            "Убрать из библиотеки" if self._in_library else "Добавить в библиотеку",
        )
        self.queue_btn = self._action_button("queue_music", "Добавить в очередь")
        self.play_btn.clicked.connect(self._on_play_clicked)
        self.shuffle_btn.clicked.connect(lambda: self.play_requested.emit(True))
        self.library_btn.clicked.connect(self._on_library_clicked)
        self.queue_btn.clicked.connect(self.queue_requested.emit)
        for b in (self.play_btn, self.shuffle_btn, self.library_btn, self.queue_btn):
            actions.addWidget(b, 1, Qt.AlignmentFlag.AlignVCenter)
        right.addLayout(actions)
        right.addStretch(1)
        hl.addLayout(right, 1)

        card_lay.addWidget(self.header)

        # --------------------------------------------------------------- body
        self.body = QFrame(self.card)
        self.body.setObjectName("PlaylistPreviewBody")
        self.body.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.body.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.body.setAutoFillBackground(False)
        bl = QVBoxLayout(self.body)
        bl.setContentsMargins(20, 14, 20, 18)
        bl.setSpacing(4)

        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 0)
        head_row.setSpacing(8)
        self.tracks_title = QLabel("Треки", self.body)
        self.tracks_title.setObjectName("PlaylistPreviewSectionTitle")
        self.count_label = QLabel("", self.body)
        self.count_label.setObjectName("PlaylistPreviewCount")
        head_row.addWidget(self.tracks_title, 0, Qt.AlignmentFlag.AlignVCenter)
        head_row.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        head_row.addStretch(1)
        bl.addLayout(head_row)

        self.stats_label = QLabel("", self.body)
        self.stats_label.setObjectName("PlaylistPreviewStats")
        self.stats_label.setWordWrap(True)
        self.stats_label.setVisible(False)
        bl.addWidget(self.stats_label)
        bl.addSpacing(6)

        self.list_scroll = QScrollArea(self.body)
        self.list_scroll.setObjectName("PlaylistPreviewScroll")
        self.list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.list_scroll.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.list_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.list_scroll.viewport().setAutoFillBackground(False)
        self.list_scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.list_scroll.viewport().setStyleSheet("background: transparent; border: none;")
        self.list_content = QWidget()
        self.list_content.setObjectName("PlaylistPreviewList")
        self.list_content.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.list_content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.list_content.setAutoFillBackground(False)
        self.list_content.setStyleSheet("background: transparent; border: none;")
        self.list_layout = QVBoxLayout(self.list_content)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(0)
        self.list_scroll.setWidget(self.list_content)
        install_smooth_wheel(self.list_scroll)
        self.list_scroll.setFixedHeight(INITIAL_TRACKS * ROW_HEIGHT)
        bl.addWidget(self.list_scroll)

        self.show_all_btn = QPushButton("Показать все", self.body)
        self.show_all_btn.setObjectName("PlaylistPreviewShowAll")
        self.show_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.show_all_btn.setFlat(True)
        self.show_all_btn.clicked.connect(self._show_all_tracks)
        show_row = QHBoxLayout()
        show_row.setContentsMargins(0, 0, 0, 0)
        show_row.addStretch(1)
        show_row.addWidget(self.show_all_btn, 0, Qt.AlignmentFlag.AlignCenter)
        show_row.addStretch(1)
        bl.addLayout(show_row)
        self._show_all_row = show_row

        card_lay.addWidget(self.body, 1)

        self.close_btn = QPushButton("×", self)
        self.close_btn.setObjectName("PlaylistPreviewClose")
        self.close_btn.setFixedSize(CLOSE_SIZE, CLOSE_SIZE)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Закрыть")
        self.close_btn.setAccessibleName("Закрыть")
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.clicked.connect(self.reject)

        self._eq_timer = QTimer(self)
        self._eq_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._eq_timer.setInterval(animation_frame_ms())
        self._eq_timer.timeout.connect(self._on_eq_tick)
        self._eq_last_tick = 0.0

        self._update_avatar()
        self._refresh_library_button()
        self._refresh_play_button()
        self._refresh_stats()
        self._rebuild_tracks()
        if self._cover_cache is not None and hasattr(self._cover_cache, "cover_ready"):
            try:
                self._cover_cache.cover_ready.connect(self._on_cover_ready)
                self._cover_signal_connected = True
            except Exception:
                self._cover_signal_connected = False
        self._connect_playback()
        if parent is not None:
            parent.installEventFilter(self)

    # ------------------------------------------------------------ ownership

    def _host_user_id(self) -> int:
        host = self.parentWidget()
        client = getattr(host, "vk_client", None) if host is not None else None
        try:
            return int(getattr(getattr(client, "session", None), "user_id", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _detect_own_playlist(self) -> bool:
        owner = self.payload.get("owner_id")
        uid = self._host_user_id()
        try:
            if owner in (None, "") or not uid or int(owner) != uid:
                return False
        except (TypeError, ValueError):
            return False
        # A followed foreign playlist is stored as a copy owned by the user with
        # `original` pointing to the source; that one can be un-followed.
        return not bool(
            self.payload.get("original_owner_id")
            or self.payload.get("original_playlist_id")
            or self.payload.get("is_following")
        )

    def _detect_album_author(self) -> bool:
        return bool(is_album_payload(self.payload) and str(self.payload.get("author") or "").strip())

    # -------------------------------------------------------------- playback sync

    def _connect_playback(self) -> None:
        pb = self._playback
        if pb is None:
            return
        for sig_name in ("track_changed", "playing_changed", "queue_changed", "playlist_context_changed"):
            sig = getattr(pb, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(self._on_playback_signal)
                    self._connected_playback_signals.append(sig)
                except Exception:
                    pass
        self._playback_signals_connected = bool(self._connected_playback_signals)

    def _disconnect_playback(self) -> None:
        for sig in self._connected_playback_signals:
            try:
                sig.disconnect(self._on_playback_signal)
            except Exception:
                pass
        self._connected_playback_signals = []
        self._playback_signals_connected = False

    def _on_playback_signal(self, *_args) -> None:
        self._sync_playback_state()

    def _playback_is_playing(self) -> bool:
        pb = self._playback
        if pb is None:
            return False
        try:
            value = getattr(pb, "is_playing", False)
            return bool(value() if callable(value) else value)
        except Exception:
            return False

    def _context_active(self) -> bool:
        pb = self._playback
        if pb is None or not self.playlist_context_key:
            return False
        try:
            key = getattr(pb, "current_context_playlist_key", None)
            return bool(key and str(key) == self.playlist_context_key)
        except Exception:
            return False

    def _refresh_play_button(self) -> None:
        is_pause = bool(self._active_context and self._is_playing)
        icon_name = "pause" if is_pause else "play"
        if self._play_icon_name != icon_name:
            self._play_icon_name = icon_name
            self.play_btn.setIcon(icon(icon_name, 20, PALETTE["bg"]))
        tip = "Пауза" if is_pause else "Воспроизвести"
        self.play_btn.setToolTip(tip)
        self.play_btn.setAccessibleName(tip)
        self.play_btn.setProperty("state", "pause" if is_pause else "play")

    def _apply_now_playing_state(self) -> None:
        any_visible_current = False
        for row in self._row_widgets:
            is_current = bool(
                self._active_context
                and self._current_track_id
                and row.track_id
                and row.track_id == self._current_track_id
            )
            row.set_now_playing(is_current, self._eq_phase)
            if is_current:
                any_visible_current = True
        if any_visible_current and self._is_playing:
            if not self._eq_timer.isActive():
                frame_ms = animation_frame_ms()
                self._eq_timer.setInterval(frame_ms)
                self._eq_last_tick = time.perf_counter() - frame_ms / 1000.0
                self._eq_timer.start()
        elif self._eq_timer.isActive():
            self._eq_timer.stop()
            self._eq_last_tick = 0.0

    def _on_eq_tick(self) -> None:
        if GOVERNOR.suspended:
            self._eq_timer.stop()
            self._eq_last_tick = 0.0
            return
        now = time.perf_counter()
        last = self._eq_last_tick if self._eq_last_tick > 0.0 else (now - self._eq_timer.interval() / 1000.0)
        dt = max(0.0, min(0.1, now - last))
        self._eq_last_tick = now
        # Preserve previous visual pace (0.28 rad / 33ms) at native refresh rate.
        self._eq_phase = (self._eq_phase + dt * (0.28 / 0.033)) % 6283.185
        for row in self._row_widgets:
            if row.is_now_playing:
                row.set_eq_phase(self._eq_phase)

    def _sync_playback_state(self) -> None:
        active = self._context_active()
        playing = False
        current_id: str | None = None
        if active:
            playing = self._playback_is_playing()
            try:
                queue = getattr(self._playback, "queue", None)
                current = getattr(queue, "current", None) if queue is not None else None
                current_id = str(getattr(current, "track_id", "") or "") or None
            except Exception:
                current_id = None
        self._active_context = active
        self._is_playing = bool(playing) if active else False
        self._current_track_id = current_id if active else None
        self._refresh_play_button()
        self._apply_now_playing_state()

    def _on_play_clicked(self) -> None:
        pb = self._playback
        if pb is not None and self._context_active():
            has_current = False
            try:
                queue = getattr(pb, "queue", None)
                has_current = bool(getattr(queue, "current", None) is not None)
            except Exception:
                has_current = False
            if has_current:
                try:
                    # Active playlist context: toggle pause / resume from the current
                    # position instead of restarting the playlist from track 1.
                    pb.toggle_pause()
                    self._sync_playback_state()
                    return
                except Exception:
                    pass
        self.play_requested.emit(False)

    def _on_library_clicked(self) -> None:
        if self._library_busy:
            return
        if self._detect_own_playlist():
            self.set_in_library(True)
            return
        self.library_toggle_requested.emit()

    # ---------------------------------------------------------------- covers

    def _on_cover_ready(self, url: str) -> None:
        if not url or not self.isVisible():
            return
        try:
            playlist_cover = self._cover_url(self.payload)
            if url == playlist_cover:
                pix = self._cover_cache.get(url, size=136, radius=12, seed=self._seed())
                if pix is not None and not pix.isNull():
                    self.cover_label.set_cover(pix, url)
                    self._refresh_header_color()
            if self._owner_photo_url and url == self._owner_photo_url:
                pix = self._cover_cache.get(url, size=18, radius=9, seed=f"avatar_{self._author_owner_id()}")
                if pix is not None and not pix.isNull():
                    self.avatar_label.set_pixmap(pix)
            for tr in self._row_widgets:
                if not tr.cover_label.cover_url or tr.cover_label.cover_url != url:
                    continue
                seed = str(tr.row.get("id") or tr.row.get("title") or tr.index)
                pix = self._cover_cache.get(url, size=40, radius=8, seed=seed)
                if pix is not None and not pix.isNull():
                    tr.cover_label.set_cover(pix, url)
        except RuntimeError:
            pass

    def done(self, result: int) -> None:
        self._eq_timer.stop()
        self._disconnect_playback()
        if self._cover_signal_connected and self._cover_cache is not None:
            try:
                self._cover_cache.cover_ready.disconnect(self._on_cover_ready)
            except Exception:
                pass
            self._cover_signal_connected = False
        super().done(result)

    # -------------------------------------------------------------- header data

    def _seed(self) -> str:
        return str(self.payload.get("id") or self.payload.get("title") or "playlist")

    @staticmethod
    def _cover_url(payload: dict) -> str | None:
        for key in ("cover_url", "photo", "cover"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    def _payload_owner_photo(self) -> str | None:
        for key in ("owner_photo", "owner_photo_url", "owner_avatar", "author_photo"):
            val = self.payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    def _owner_id(self) -> int:
        try:
            return int(self.payload.get("owner_id") or 0)
        except (TypeError, ValueError):
            return 0

    def _author_owner_id(self) -> int:
        """Owner whose name/avatar represents the author (source owner for followed copies)."""
        original = self.payload.get("original_owner_id")
        if original not in (None, ""):
            try:
                return int(original)
            except (TypeError, ValueError):
                pass
        return self._owner_id()

    def _owner_user_id(self) -> int:
        return self._host_user_id()

    def _initial_author(self) -> str:
        if self._album_author_locked:
            return str(self.payload.get("author") or "").strip()
        for key in ("owner_name", "owner_title", "author", "artist", "creator"):
            val = self.payload.get(key)
            if isinstance(val, str) and val.strip() and not val.strip().isdigit():
                text = val.strip()
                if "треков" not in text.lower() and "плейлист vk" not in text.lower():
                    return text
        # Current user's profile from the Settings cache (never the placeholder "Вы").
        uid = self._author_owner_id()
        host = self.parentWidget()
        cache = getattr(getattr(host, "settings_view", None), "_profile_cache", None)
        if isinstance(cache, dict) and uid:
            cached = cache.get(uid)
            if cached is not None:
                name = str(getattr(cached, "display_name", "") or "").strip()
                if name:
                    return name
        if uid and uid == self._owner_user_id() and uid == self._owner_id():
            return f"id{uid}"
        return "VK Музыка"

    def _author_text(self) -> str:
        return self._initial_author()

    def _meta_text(self) -> str:
        return format_playlist_meta(self.payload)

    def _refresh_stats(self) -> None:
        parts: list[str] = []
        plays = None
        for key in ("plays", "play_count", "listens", "listeners"):
            if self.payload.get(key) not in (None, ""):
                plays = self.payload.get(key)
                break
        plays_text = format_plays_text(plays)
        if plays_text:
            parts.append(plays_text)
        total_sec = 0.0
        for row in self.tracks:
            try:
                total_sec += max(0, float(row.get("duration_sec") or row.get("duration") or 0))
            except (TypeError, ValueError):
                continue
        dur_text = format_total_duration(total_sec)
        if dur_text:
            parts.append(dur_text)
        text = " · ".join(parts)
        self.stats_label.setText(text)
        self.stats_label.setVisible(bool(text))

    def _cover_pixmap(self, url: str | None, size: int, radius: int, seed: str) -> QPixmap:
        pix: QPixmap | None = None
        if url and self._cover_cache is not None:
            try:
                pix = self._cover_cache.get(url, size=size, radius=radius, seed=seed)
            except Exception:
                pix = None
        if pix is None or pix.isNull():
            pix = cover_pixmap(size, seed, radius=radius)
        return pix

    def _header_color(self) -> QColor:
        cover_url = self._cover_url(self.payload)
        if not cover_url:
            return QColor(PALETTE["accent_soft"])
        try:
            return dominant_header_color(self.cover_label.pixmap())
        except Exception:
            return QColor(PALETTE["accent_soft"])

    def _refresh_header_color(self) -> None:
        self.header.set_color(self._header_color())

    def _update_avatar(self) -> None:
        display = self.author_label.text() if hasattr(self, "author_label") else ""
        self.avatar_label.set_name(display or self._owner_name)
        photo = self._owner_photo_url
        if photo and self._cover_cache is not None:
            try:
                pix = self._cover_cache.get(photo, size=18, radius=9, seed=f"avatar_{self._author_owner_id()}")
                if pix is not None and not pix.isNull():
                    self.avatar_label.set_pixmap(pix)
                    return
            except Exception:
                pass
        self.avatar_label.set_pixmap(None)

    def set_owner(self, name: str | None = None, photo_url: str | None = None) -> None:
        """Update owner name/avatar from VK profile/community response."""
        new_name = str(name or "").strip()
        new_photo = str(photo_url or "").strip() or None
        if new_name and not self._album_author_locked:
            self._owner_name = new_name
            if self.author_label.text() != new_name:
                self.author_label.setText(new_name)
        elif new_name and not self._owner_name:
            self._owner_name = new_name
        if new_photo:
            self._owner_photo_url = new_photo
        self.avatar_label.set_name(self.author_label.text() or self._owner_name)
        self._update_avatar()

    @property
    def owner_name(self) -> str:
        return self._owner_name

    @property
    def owner_photo_url(self) -> str | None:
        return self._owner_photo_url

    # ----------------------------------------------------------------- header UI

    def _header_icon_button(self, icon_name: str, tooltip: str) -> QPushButton:
        btn = QPushButton(self.header)
        btn.setObjectName("PlaylistPreviewHeaderIcon")
        btn.setIcon(icon(icon_name, 16, PALETTE["text"]))
        btn.setIconSize(QPixmap(16, 16).size())
        btn.setFixedSize(30, 30)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return btn

    def _action_button(self, icon_name: str, tooltip: str) -> QPushButton:
        btn = QPushButton(self.header)
        btn.setObjectName("PlaylistPreviewAction")
        btn.setIcon(icon(icon_name, 20, PALETTE["bg"]))
        btn.setIconSize(QPixmap(20, 20).size())
        btn.setFixedHeight(38)
        btn.setMinimumWidth(48)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return btn

    def _refresh_library_button(self) -> None:
        name = "check" if self._in_library else "add"
        self._library_icon_name = name
        self.library_btn.setIcon(icon(name, 20, PALETTE["bg"]))
        if self._detect_own_playlist():
            tip = "Ваш плейлист — уже в библиотеке"
        else:
            tip = "Убрать из библиотеки" if self._in_library else "Добавить в библиотеку"
        self.library_btn.setToolTip(tip)
        self.library_btn.setAccessibleName(tip)
        self.library_btn.setProperty("libraryState", name)

    def set_in_library(self, in_library: bool) -> None:
        self._in_library = bool(in_library) or self._detect_own_playlist()
        self._refresh_library_button()

    def set_library_busy(self, busy: bool) -> None:
        self._library_busy = bool(busy)
        self.library_btn.setEnabled(not self._library_busy)

    @property
    def in_library(self) -> bool:
        return self._in_library

    @property
    def library_icon_name(self) -> str:
        return self._library_icon_name

    @property
    def is_own_playlist(self) -> bool:
        return self._detect_own_playlist()

    def link(self) -> str:
        for key in ("url", "link", "web_url"):
            val = self.payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        owner = self.payload.get("owner_id")
        playlist_id = self.payload.get("vk_playlist_id") or self.payload.get("playlist_id")
        if owner not in (None, "") and playlist_id not in (None, ""):
            section = "album" if is_album_payload(self.payload) else "playlist"
            return f"https://vk.com/music/{section}/{owner}_{playlist_id}"
        return "https://vk.com/music"

    def copy_link(self) -> None:
        url = self.link()
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(url)
        self.copy_btn.setToolTip("Ссылка скопирована")
        self.share_btn.setToolTip("Ссылка скопирована")
        self.statusTip = url

    def _open_menu(self) -> None:
        menu = QMenu(self)
        act_copy = menu.addAction("Скопировать ссылку")
        act_queue = menu.addAction("Добавить в очередь")
        act_play = menu.addAction("Воспроизвести")
        chosen = menu.exec(self.menu_btn.mapToGlobal(QPoint(0, self.menu_btn.height())))
        if chosen == act_copy:
            self.copy_link()
        elif chosen == act_queue:
            self.queue_requested.emit()
        elif chosen == act_play:
            self.play_requested.emit(False)

    # -------------------------------------------------------------- body/tracks

    def set_loading(self, loading: bool) -> None:
        self._loading = bool(loading)
        if not self.tracks:
            self._rebuild_tracks()

    def set_tracks(self, rows: list[dict]) -> None:
        self._loading = False
        self.tracks = [dict(r) for r in (rows or []) if isinstance(r, dict)]
        self._rebuild_tracks()

    def _clear_list_layout(self) -> None:
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    @staticmethod
    def _track_cover_url(row: dict, playlist_cover_url: str | None) -> str | None:
        """Real track cover, falling back to the playlist cover (no gray note)."""
        for key in ("cover_url", "photo", "cover"):
            val = row.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return playlist_cover_url

    def _rebuild_tracks(self) -> None:
        self._clear_list_layout()
        self._row_widgets = []
        total = len(self.tracks)
        self.count_label.setText(str(total) if total else "")
        self.count_label.setVisible(bool(total))
        self.show_all_btn.setText("Показать все")
        self.show_all_btn.setVisible(total > INITIAL_TRACKS and not self._show_all)
        playlist_cover_url = self._cover_url(self.payload)
        if not total:
            status = QLabel("Загрузка треков…" if self._loading else "Треки недоступны", self.list_content)
            status.setObjectName("PlaylistPreviewEmpty")
            status.setAlignment(Qt.AlignmentFlag.AlignCenter)
            status.setFixedHeight(72)
            self.list_layout.addWidget(status)
            self.list_layout.addStretch(1)
            self.list_scroll.setFixedHeight(72)
        else:
            visible = self.tracks if self._show_all else self.tracks[:INITIAL_TRACKS]
            for index, row in enumerate(visible):
                cover_url = self._track_cover_url(row, playlist_cover_url)
                seed = str(row.get("id") or row.get("title") or index)
                cover = self._cover_pixmap(cover_url, 40, 8, seed)
                tr = _TrackRow(index, row, cover, self.list_content, cover_url=cover_url)
                tr.clicked.connect(self._on_track_clicked)
                self._row_widgets.append(tr)
                self.list_layout.addWidget(tr)
            self.list_layout.addStretch(1)
            rows_shown = len(visible)
            max_rows = max(INITIAL_TRACKS, MAX_VISIBLE_ROWS) if self._show_all else INITIAL_TRACKS
            self.list_scroll.setFixedHeight(max(52, min(rows_shown, max_rows) * ROW_HEIGHT))
        self._refresh_stats()
        self._refresh_header_color()
        self.card.layout().activate()
        self._position_card()
        self._sync_playback_state()

    def _show_all_tracks(self) -> None:
        self._show_all = True
        self._rebuild_tracks()

    def _on_track_clicked(self, index: int) -> None:
        if 0 <= index < len(self.tracks):
            self.track_activated.emit(index)

    @staticmethod
    def _context_from_payload(payload: dict) -> tuple[int, int] | None:
        owner = payload.get("owner_id")
        vk_id = payload.get("vk_playlist_id") or payload.get("playlist_id")
        try:
            if owner not in (None, "") and vk_id not in (None, ""):
                return int(owner), int(vk_id)
        except (TypeError, ValueError):
            pass
        pid = str(payload.get("id") or "").strip()
        if pid and "_" in pid and not pid.startswith(("vkpl_", "vkb_", "smart_")):
            a, b = pid.split("_", 1)
            try:
                return int(a), int(b)
            except (TypeError, ValueError):
                return None
        return None

    # ------------------------------------------------------------ overlay window

    def _host_widget(self) -> QWidget | None:
        parent = self.parentWidget()
        if parent is None:
            return None
        try:
            central = parent.centralWidget()  # QMainWindow
        except Exception:
            central = None
        return central or parent

    def _sync_overlay_geometry(self) -> None:
        host = self._host_widget()
        if host is None:
            return
        top_left = host.mapToGlobal(QPoint(0, 0))
        self.setGeometry(QRect(top_left, host.size()))

    def _position_card(self) -> None:
        w = max(1, self.width())
        h = max(1, self.height())
        card_w = min(CARD_WIDTH, max(340, w - 96))
        self.card.setFixedWidth(card_w)
        # Four action buttons share the right column width equally (same px width).
        available = card_w - 40 - 136 - 16  # header margins, cover, spacing
        btn_w = max(44, (available - 3 * 6) // 4)
        for btn in (self.play_btn, self.shuffle_btn, self.library_btn, self.queue_btn):
            btn.setFixedWidth(btn_w)
        lay = self.card.layout()
        if lay is not None:
            lay.activate()
        card_h = max(200, self.card.sizeHint().height())
        max_h = max(200, h - 24)
        if card_h > max_h:
            card_h = max_h
        x = max(0, (w - card_w) // 2)
        y = max(12, (h - card_h) // 2)
        self.card.setGeometry(x, y, card_w, card_h)
        self.close_btn.move(min(w - CLOSE_SIZE - 6, x + card_w + 10), max(8, y))
        self.card.raise_()
        self.close_btn.raise_()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._sync_overlay_geometry()
        super().showEvent(event)
        self._refresh_header_color()
        self._position_card()
        QTimer.singleShot(0, self._position_card)
        self._sync_playback_state()
        self.raise_()
        self.activateWindow()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._eq_timer.stop()
        self._eq_last_tick = 0.0
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._position_card()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt API)
        if obj is self.parentWidget() and event.type() in (
            QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.WindowStateChange,
        ):
            self._sync_overlay_geometry()
            QTimer.singleShot(0, self._position_card)
        return super().eventFilter(obj, event)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt API)
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 150))
        p.end()

    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if not self.card.geometry().contains(pos) and not self.close_btn.geometry().contains(pos):
                self.reject()
                return
        super().mousePressEvent(event)
