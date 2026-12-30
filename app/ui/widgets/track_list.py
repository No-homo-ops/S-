"""Dense VK-style track list with Material You action icons & library checkmarks (52px rows)."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QMenu, QStyle, QStyledItemDelegate

from app.services.library_service import stable_track_key
from app.ui.theme import (
    PALETTE,
    TRACK_COVER_RADIUS,
    TRACK_COVER_SIZE,
    cover_pixmap,
    icon_pixmap,
    is_background_active,
)
from app.ui.ui_animations import RowActionPopAnimator, install_smooth_wheel


ROW_HEIGHT = 52
COVER_SIZE = TRACK_COVER_SIZE
COVER_RADIUS = TRACK_COVER_RADIUS
COVER_X = 12
COVER_Y = 6
TEXT_X = 62
ACTION_SIZE = 30
ACTION_RADIUS = 10.0
ACTION_ICON_PX = 18
ACTION_GAP = 6


def _format_duration(sec: int) -> str:
    sec = max(0, int(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


def _row_pop_key(row: dict) -> str:
    return stable_track_key(row) or f"{row.get('artist', '')}|{row.get('title', '')}"


class TrackRowDelegate(QStyledItemDelegate):
    def __init__(self, widget: QListWidget):
        super().__init__(widget)
        self._widget = widget
        self._current_track_id: str | None = None
        self._playing: bool = False
        self._eq_heights: list[float] = [0.42, 0.82, 0.56]
        # Cached row fonts/metrics: never recreated inside paintEvent.
        self._title_font = QFont("Segoe UI", 10)
        self._title_bold_font = QFont("Segoe UI", 10)
        self._title_bold_font.setBold(True)
        self._artist_font = QFont("Segoe UI", 9)
        self._duration_font = QFont("Segoe UI", 9)
        self._title_fm = QFontMetrics(self._title_font)
        self._title_bold_fm = QFontMetrics(self._title_bold_font)
        self._artist_fm = QFontMetrics(self._artist_font)

    def set_state(self, track_id: str | None, playing: bool) -> None:
        if track_id != self._current_track_id:
            self._eq_heights = [0.42, 0.82, 0.56]
        self._current_track_id = track_id
        self._playing = playing

    def set_equalizer_heights(self, heights: list[float]) -> None:
        if len(heights) >= 3:
            self._eq_heights = [
                max(0.08, min(1.0, float(heights[0]))),
                max(0.08, min(1.0, float(heights[1]))),
                max(0.08, min(1.0, float(heights[2]))),
            ]

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 (Qt API)
        return QSize(option.rect.width(), ROW_HEIGHT)

    def _is_current(self, index) -> bool:
        row = index.data(Qt.ItemDataRole.UserRole) or {}
        return bool(self._current_track_id and row.get("id") == self._current_track_id)

    def _cover_rect(self, rect: QRect) -> QRect:
        return QRect(rect.left() + COVER_X, rect.top() + COVER_Y, COVER_SIZE, COVER_SIZE)

    def _action_rects(self, rect: QRect) -> dict[str, QRect]:
        width = 3 * ACTION_SIZE + 2 * ACTION_GAP
        left = rect.right() - width - 12
        y = rect.top() + (ROW_HEIGHT - ACTION_SIZE) // 2
        return {
            name: QRect(left + i * (ACTION_SIZE + ACTION_GAP), y, ACTION_SIZE, ACTION_SIZE)
            for i, name in enumerate(("plus", "download", "dots"))
        }

    def _idle_check_rect(self, rect: QRect, *, has_cache: bool = False) -> QRect:
        # Subtle persistent library badge to the left of the duration when not
        # hovered, clickable directly if the user clicks the checkmark right away.
        # The cache state no longer reserves a slot in the row UI.
        _ = has_cache
        right_offset = 88
        y = rect.top() + (ROW_HEIGHT - 24) // 2
        return QRect(rect.right() - right_offset, y, 24, 24)

    def button_at(self, pos: QPoint, rect: QRect, hover: bool, row: dict | None = None) -> str | None:
        if self._cover_rect(rect).contains(pos):
            return "cover"
        if hover:
            for name, r in self._action_rects(rect).items():
                if r.contains(pos):
                    return name
        elif row is not None and self._is_in_library(row):
            if self._idle_check_rect(rect).contains(pos):
                return "plus"
        return None

    def _is_in_library(self, row: dict) -> bool:
        checker = getattr(self._widget, "is_row_in_library", None)
        if callable(checker):
            return bool(checker(row))
        return row.get("source") in ("library", "local") or bool(row.get("in_library"))

    def _draw_equalizer(self, painter: QPainter, cover_rect: QRect) -> None:
        bar_w = 3.5
        gap = 3.0
        total_w = 3 * bar_w + 2 * gap
        left = cover_rect.center().x() - total_w / 2.0
        bottom = cover_rect.bottom() - 10.0
        max_h = 19.0
        min_h = 4.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PALETTE["accent"]))
        for i, h in enumerate(self._eq_heights):
            bh = min_h + h * (max_h - min_h)
            x = left + i * (bar_w + gap)
            painter.drawRoundedRect(int(round(x)), int(round(bottom - bh)), int(bar_w), int(round(bh)), 1.5, 1.5)

    @staticmethod
    def _draw_centered_pixmap(painter: QPainter, target_rect: QRect, pix, *, scale: float = 1.0) -> None:
        dpr = max(1.0, float(pix.devicePixelRatio() or 1.0))
        lw = pix.width() / dpr
        lh = pix.height() / dpr
        cx = target_rect.left() + target_rect.width() / 2.0
        cy = target_rect.top() + target_rect.height() / 2.0
        if abs(scale - 1.0) > 0.01:
            painter.save()
            painter.translate(cx, cy)
            painter.scale(scale, scale)
            painter.drawPixmap(QPoint(int(round(-lw / 2.0)), int(round(-lh / 2.0))), pix)
            painter.restore()
        else:
            painter.drawPixmap(int(round(cx - lw / 2.0)), int(round(cy - lh / 2.0)), pix)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802 (Qt API)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        row = index.data(Qt.ItemDataRole.UserRole) or {}
        rect = option.rect
        hover = index.row() == getattr(self._widget, "hover_row", -1)
        hover_button = getattr(self._widget, "hover_button", None)
        is_current = self._is_current(index)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        in_lib = self._is_in_library(row)
        pop_scale = getattr(self._widget, "pop_scale_for_row", lambda _r: 1.0)(row)

        bg_key = (
            "surface_active"
            if (is_current or selected)
            else ("surface_hover" if hover else "surface")
        )
        row_color = QColor(PALETTE[bg_key])
        if is_background_active():
            row_color.setAlphaF(0.86 if (is_current or selected) else (0.82 if hover else 0.76))
        painter.fillRect(rect, row_color)

        # Cover + equalizer / Play-Pause overlay
        cover_rect = self._cover_rect(rect)
        if hasattr(self._widget, "cover_for"):
            cover = self._widget.cover_for(row)
        else:
            cover = cover_pixmap(COVER_SIZE, str(row.get("id") or row.get("title") or "track"), radius=COVER_RADIUS)
        painter.drawPixmap(cover_rect, cover)
        if is_current and not hover:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(PALETTE["overlay_hover"]))
            painter.drawRoundedRect(cover_rect, COVER_RADIUS, COVER_RADIUS)
            self._draw_equalizer(painter, cover_rect)
        elif hover:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(PALETTE["overlay_hover"]))
            painter.drawRoundedRect(cover_rect, COVER_RADIUS, COVER_RADIUS)
            glyph = "pause" if (is_current and self._playing) else "play"
            pix = icon_pixmap(glyph, 18, PALETTE["white"])
            self._draw_centered_pixmap(painter, cover_rect, pix)

        idle_right = 96 if in_lib else 72
        right_zone = 122 if hover else idle_right
        text_width = max(0, rect.right() - 12 - right_zone - (rect.left() + TEXT_X))

        title_font = self._title_bold_font if is_current else self._title_font
        title_fm = self._title_bold_fm if is_current else self._title_fm
        title = str(row.get("title") or "Без названия")
        painter.setFont(title_font)
        painter.setPen(QColor(PALETTE["accent"] if is_current else PALETTE["text"]))
        title_elided = title_fm.elidedText(title, Qt.TextElideMode.ElideRight, text_width)
        painter.drawText(
            rect.left() + TEXT_X,
            rect.top() + 8,
            text_width,
            20,
            Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            title_elided,
        )

        artist_font = self._artist_font
        artist = str(row.get("artist") or "Неизвестный исполнитель")
        painter.setFont(artist_font)
        painter.setPen(QColor(PALETTE["muted"]))
        artist_elided = self._artist_fm.elidedText(artist, Qt.TextElideMode.ElideRight, text_width)
        painter.drawText(
            rect.left() + TEXT_X,
            rect.top() + 27,
            text_width,
            18,
            Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            artist_elided,
        )

        if hover:
            actions = self._action_rects(rect)
            for name, btn_rect in actions.items():
                is_hot = hover_button == name
                if name == "plus":
                    if in_lib:
                        pill_bg = QColor(PALETTE["check_bg_hover"] if is_hot else PALETTE["check_bg"])
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(pill_bg)
                        painter.drawRoundedRect(QRectF(btn_rect), ACTION_RADIUS, ACTION_RADIUS)
                        pix = icon_pixmap("check", ACTION_ICON_PX, PALETTE["check_accent"])
                    else:
                        pill_bg = QColor(PALETTE["accent_hover"] if is_hot else PALETTE["plus_bg"])
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(pill_bg)
                        painter.drawRoundedRect(QRectF(btn_rect), ACTION_RADIUS, ACTION_RADIUS)
                        fg = PALETTE["white"] if is_hot else PALETTE["accent"]
                        pix = icon_pixmap("add", ACTION_ICON_PX, fg)
                    self._draw_centered_pixmap(painter, btn_rect, pix, scale=pop_scale)
                elif name == "download":
                    if is_hot:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor(PALETTE["accent_hover"]))
                        painter.drawRoundedRect(QRectF(btn_rect), ACTION_RADIUS, ACTION_RADIUS)
                    dl_color = PALETTE["white"] if is_hot else PALETTE["icon_idle"]
                    pix = icon_pixmap("download", ACTION_ICON_PX, dl_color)
                    self._draw_centered_pixmap(painter, btn_rect, pix)
                else:  # "dots" -> more_horiz
                    if is_hot:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor(PALETTE["icon_active_bg"]))
                        painter.drawRoundedRect(QRectF(btn_rect), ACTION_RADIUS, ACTION_RADIUS)
                    dots_color = PALETTE["icon_hover"] if is_hot else PALETTE["icon_idle"]
                    pix = icon_pixmap("more_horiz", ACTION_ICON_PX, dots_color)
                    self._draw_centered_pixmap(painter, btn_rect, pix)
        else:
            dur_rect = QRect(rect.right() - 62, rect.top(), 48, ROW_HEIGHT)
            if in_lib:
                chk_rect = self._idle_check_rect(rect)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(PALETTE["check_bg"]))
                painter.drawRoundedRect(QRectF(chk_rect), 8.0, 8.0)
                chk_pix = icon_pixmap("check", 15, PALETTE["check_accent"])
                self._draw_centered_pixmap(painter, chk_rect, chk_pix, scale=pop_scale)
            painter.setFont(self._duration_font)
            painter.setPen(QColor(PALETTE["muted"]))
            painter.drawText(
                dur_rect,
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                _format_duration(row.get("duration_sec") or 0),
            )
        painter.restore()


class TrackListWidget(QListWidget):
    track_activated = Signal(int)         # index
    play_next_requested = Signal(int)
    add_to_queue_requested = Signal(int)
    library_toggle_requested = Signal(int)
    download_requested = Signal(int)
    play_toggle_requested = Signal()

    def __init__(
        self,
        parent=None,
        *,
        cover_provider: Callable[[dict], object] | None = None,
        library_checker: Callable[[dict], bool] | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("TrackList")
        self.hover_row = -1
        self.hover_button: str | None = None
        self._cover_provider = cover_provider
        self._library_checker = library_checker
        self._id_to_row: dict[str, int] = {}
        self._render_sig: list[tuple] = []
        self._current_track_id: str | None = None
        self._playing: bool = False
        self._eq_animator = None
        self._bottom_clearance = 0
        self._geom_busy = False
        self._pop_animator = RowActionPopAnimator(self._on_pop_frame, self)
        self._delegate = TrackRowDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setSpacing(0)
        self.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.viewport().setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.itemDoubleClicked.connect(self._on_double_click)
        self.customContextMenuRequested.connect(self._menu)
        install_smooth_wheel(self)

    def refresh_theme(self) -> None:
        self.viewport().update()
        self.update()

    def set_bottom_clearance(self, pixels: int) -> None:
        """Reserve extra scrollable space below the last row.

        Used for the main track list so its final row can scroll completely
        above the floating bottom player overlay instead of ending underneath it.
        """
        self._bottom_clearance = max(0, int(pixels))
        if self._bottom_clearance > 0:
            self.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.updateGeometries()
        self.viewport().update()

    def updateGeometries(self) -> None:  # noqa: N802 (Qt API)
        if self._geom_busy:
            return
        self._geom_busy = True
        try:
            super().updateGeometries()
            if self._bottom_clearance > 0 and self.count() > 0:
                bar = self.verticalScrollBar()
                if bar is not None:
                    row_h = self.sizeHintForRow(0)
                    if row_h <= 0:
                        row_h = ROW_HEIGHT
                    content_h = self.count() * row_h
                    maximum = max(0, content_h + self._bottom_clearance - self.viewport().height())
                    if bar.maximum() != maximum:
                        bar.setRange(bar.minimum(), maximum)
        finally:
            self._geom_busy = False

    def set_cover_provider(self, provider: Callable[[dict], object] | None) -> None:
        self._cover_provider = provider

    def set_library_checker(self, checker: Callable[[dict], bool] | None) -> None:
        self._library_checker = checker
        self.viewport().update()

    def is_row_in_library(self, row: dict) -> bool:
        if self._library_checker is not None:
            try:
                return bool(self._library_checker(row))
            except Exception:
                pass
        return row.get("source") in ("library", "local") or bool(row.get("in_library"))

    def pop_scale_for_row(self, row: dict) -> float:
        return self._pop_animator.scale_for(_row_pop_key(row))

    def trigger_library_pop(self, row: dict) -> None:
        self._pop_animator.trigger(_row_pop_key(row))

    def _on_pop_frame(self, _key: str) -> None:
        if self.isVisible():
            self.viewport().update()

    def cover_for(self, row: dict):
        if self._cover_provider is not None:
            try:
                return self._cover_provider(row)
            except Exception:
                pass
        return cover_pixmap(COVER_SIZE, str(row.get("id") or row.get("title") or "track"), radius=COVER_RADIUS)

    def set_grid_mode(self, rows_count: int) -> None:
        """Fixed-size N-row grid without internal scrollbars (for 2-column grids)."""
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(max(1, int(rows_count)) * ROW_HEIGHT + 4)

    def set_equalizer_animator(self, animator) -> None:
        self._eq_animator = animator
        animator.register(self)
        animator.refresh()

    def index_of_track(self, track_id: str | None) -> int:
        if not track_id:
            return -1
        return self._id_to_row.get(str(track_id), -1)

    def row_at(self, index: int) -> dict | None:
        if 0 <= index < self.count():
            item = self.item(index)
            if item is not None:
                return item.data(Qt.ItemDataRole.UserRole) or {}
        return None

    def current_rows(self) -> list[dict]:
        return [self.item(i).data(Qt.ItemDataRole.UserRole) or {} for i in range(self.count())]

    @staticmethod
    def _row_render_key(row: dict) -> tuple:
        """Fields that affect what the delegate paints (and row data identity)."""
        try:
            duration = int(row.get("duration_sec") or 0)
        except (TypeError, ValueError):
            duration = 0
        return (
            str(row.get("id") or ""),
            str(row.get("title") or ""),
            str(row.get("artist") or ""),
            duration,
            str(row.get("cover_url") or ""),
            str(row.get("source") or ""),
            str(row.get("local_audio_path") or ""),
            1 if row.get("in_library") else 0,
        )

    def set_tracks(self, rows: list[dict]) -> None:
        rows = list(rows or [])
        new_sig = [self._row_render_key(r) for r in rows]
        # Same visible content (e.g. local SQLite snapshot then identical remote
        # refresh): keep existing items, selection and scroll position untouched.
        if new_sig == self._render_sig and self.count() == len(rows):
            changed = False
            for i, row in enumerate(rows):
                item = self.item(i)
                if item is None:
                    continue
                if item.data(Qt.ItemDataRole.UserRole) != row:
                    item.setData(Qt.ItemDataRole.UserRole, row)
                    changed = True
            if changed:
                self.viewport().update()
            self._sync_eq_animator()
            return
        # Block intermediate repaints while inserting the whole batch.
        self.setUpdatesEnabled(False)
        try:
            self.clear()
            self._id_to_row = {}
            for i, row in enumerate(rows):
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, row)
                item.setSizeHint(QSize(0, ROW_HEIGHT))
                self.addItem(item)
                rid = row.get("id")
                if rid and str(rid) not in self._id_to_row:
                    self._id_to_row[str(rid)] = i
            self._render_sig = new_sig
            self.hover_row = -1
            self.hover_button = None
        finally:
            self.setUpdatesEnabled(True)
        self._sync_eq_animator()

    def set_playing_track(self, track_id: str | None, playing: bool) -> None:
        old_id = self._current_track_id
        self._current_track_id = track_id
        self._playing = bool(playing)
        self._delegate.set_state(track_id, playing)
        # Repaint only the previous and new active rows (never the whole list).
        updated = False
        seen: set[str] = set()
        for tid in (old_id, track_id):
            if not tid or str(tid) in seen:
                continue
            seen.add(str(tid))
            row_idx = self._id_to_row.get(str(tid), -1)
            if 0 <= row_idx < self.count():
                item = self.item(row_idx)
                if item is not None:
                    rect = self.visualItemRect(item)
                    if rect.isValid() and not rect.isNull():
                        self.viewport().update(rect)
                        updated = True
        if not updated:
            self.viewport().update()
        self._sync_eq_animator()

    def _sync_eq_animator(self) -> None:
        if self._eq_animator is not None:
            self._eq_animator.refresh()

    def _tooltip_for_button(self, row: dict | None, button: str | None) -> str:
        if not row or not button:
            return ""
        if button == "plus":
            return "В вашей музыке" if self.is_row_in_library(row) else "Добавить в Мою музыку"
        if button == "download":
            local = row.get("local_audio_path")
            cached = bool(local) and Path(local).is_file()
            return "Сохранено в кэше" if cached else "Скачать в кэш"
        if button == "dots":
            return "Действия с треком"
        return ""

    def update_hover(self, row: int, button: str | None) -> None:
        if row != self.hover_row or button != self.hover_button:
            self.hover_row = row
            self.hover_button = button
            row_dict = self.row_at(row) if row >= 0 else None
            self.viewport().setToolTip(self._tooltip_for_button(row_dict, button))
            self.viewport().update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        row = idx.row()
        row_dict = self.row_at(row) if row >= 0 else None
        button = (
            self._delegate.button_at(pos, self.visualRect(idx), row == self.hover_row or row >= 0, row_dict)
            if row >= 0
            else None
        )
        self.update_hover(row, button)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                rect = self.visualRect(idx)
                row_idx = idx.row()
                row_dict = self.row_at(row_idx)
                button = self._delegate.button_at(pos, rect, True, row_dict)
                if button:
                    if button == "cover":
                        if self._delegate._is_current(idx):
                            self.play_toggle_requested.emit()
                        else:
                            self.track_activated.emit(row_idx)
                    elif button == "plus":
                        if row_dict is not None:
                            self.trigger_library_pop(row_dict)
                        self.library_toggle_requested.emit(row_idx)
                    elif button == "download":
                        self.download_requested.emit(row_idx)
                    elif button == "dots":
                        self._menu_at(row_idx, self.viewport().mapToGlobal(pos))
                    return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 (Qt API)
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if idx.isValid():
            btn = self._delegate.button_at(pos, self.visualRect(idx), True, self.row_at(idx.row()))
            if btn in ("cover", "plus", "download", "dots"):
                return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self.update_hover(-1, None)
        super().leaveEvent(event)

    def _on_double_click(self, item: QListWidgetItem) -> None:
        self.track_activated.emit(self.row(item))

    def _menu(self, pos) -> None:
        item = self.itemAt(pos)
        if item:
            self._menu_at(self.row(item), self.viewport().mapToGlobal(pos))

    def _menu_at(self, idx: int, global_pos) -> None:
        row = self.item(idx).data(Qt.ItemDataRole.UserRole) or {}
        in_lib = self.is_row_in_library(row)
        menu = QMenu(self)
        act_play = menu.addAction("Воспроизвести")
        act_lib = menu.addAction("Удалить из Моей музыки" if in_lib else "Добавить в Мою музыку")
        menu.addSeparator()
        act_next = menu.addAction("Играть следующим")
        act_end = menu.addAction("Добавить в конец очереди")
        act_download = menu.addAction("Скачать в кэш")
        act_download.setEnabled(bool(row.get("url")) or bool(row.get("id")))
        chosen = menu.exec(global_pos)
        if chosen == act_play:
            self.track_activated.emit(idx)
        elif chosen == act_lib:
            self.trigger_library_pop(row)
            self.library_toggle_requested.emit(idx)
        elif chosen == act_next:
            self.play_next_requested.emit(idx)
        elif chosen == act_end:
            self.add_to_queue_requested.emit(idx)
        elif chosen == act_download:
            self.download_requested.emit(idx)
