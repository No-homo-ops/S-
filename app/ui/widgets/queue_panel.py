from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from app.player.queue import QueueItem
from app.services.library_service import stable_track_key
from app.ui.theme import PALETTE, icon_pixmap, is_background_active
from app.ui.ui_animations import RowActionPopAnimator, install_smooth_wheel


QUEUE_ROW_HEIGHT = 40
QUEUE_BTN_SIZE = 26
QUEUE_BTN_RADIUS = 10.0

ROLE_TRACK_ID = Qt.ItemDataRole.UserRole
ROLE_ITEM_DICT = Qt.ItemDataRole.UserRole + 1
ROLE_IS_CURRENT = Qt.ItemDataRole.UserRole + 2


class _QueueRowDelegate(QStyledItemDelegate):
    def __init__(self, widget: "QueueListWidget"):
        super().__init__(widget)
        self._widget = widget
        self._title_font = QFont("Segoe UI", 9)
        self._title_bold_font = QFont("Segoe UI", 9)
        self._title_bold_font.setBold(True)
        self._artist_font = QFont("Segoe UI", 8)
        self._title_fm = QFontMetrics(self._title_font)
        self._title_bold_fm = QFontMetrics(self._title_bold_font)
        self._artist_fm = QFontMetrics(self._artist_font)

    def sizeHint(self, option, _index) -> QSize:  # noqa: N802 (Qt API)
        # Never advertise a content-derived width: the queue list stretches its
        # rows to viewport width with no horizontal scrollbar.
        return QSize(0, QUEUE_ROW_HEIGHT)

    @staticmethod
    def btn_rect(rect: QRect) -> QRect:
        y = rect.top() + (QUEUE_ROW_HEIGHT - QUEUE_BTN_SIZE) // 2
        return QRect(rect.right() - QUEUE_BTN_SIZE - 6, y, QUEUE_BTN_SIZE, QUEUE_BTN_SIZE)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802 (Qt API)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect
        row_dict = index.data(ROLE_ITEM_DICT) or {}
        is_current = bool(index.data(ROLE_IS_CURRENT))
        hover = index.row() == self._widget.hover_row
        show_library_button = bool(getattr(self._widget, "show_library_button", True))
        hover_btn = hover and self._widget.hover_on_button and show_library_button
        selected = bool(option.state & QStyle.StateFlag.State_Selected)

        bg_key = (
            "surface_active"
            if (is_current or selected)
            else ("surface_hover" if hover else "surface")
        )
        row_color = QColor(PALETTE[bg_key])
        if is_background_active():
            row_color.setAlphaF(0.86 if (is_current or selected) else (0.82 if hover else 0.76))
        painter.fillRect(rect, row_color)

        in_lib = self._widget.is_row_in_library(row_dict) if show_library_button else False
        show_btn = show_library_button and (in_lib or hover)
        text_right = (rect.right() - 8) if not show_btn else (self.btn_rect(rect).left() - 6)
        text_left = rect.left() + 10

        if is_current:
            play_pix = icon_pixmap("play", 14, PALETTE["accent"])
            dpr = max(1.0, float(play_pix.devicePixelRatio() or 1.0))
            lh = play_pix.height() / dpr
            painter.drawPixmap(text_left, int(round(rect.center().y() - lh / 2.0)), play_pix)
            text_left += 18

        text_w = max(0, text_right - text_left)
        title = str(row_dict.get("title") or "Без названия")
        artist = str(row_dict.get("artist") or "")

        t_font = self._title_bold_font if is_current else self._title_font
        t_fm = self._title_bold_fm if is_current else self._title_fm
        painter.setFont(t_font)
        painter.setPen(QColor(PALETTE["accent"] if is_current else PALETTE["text"]))
        t_elided = t_fm.elidedText(title, Qt.TextElideMode.ElideRight, text_w)
        painter.drawText(text_left, rect.top() + 3, text_w, 18, Qt.AlignmentFlag.AlignVCenter, t_elided)

        a_font = self._artist_font
        painter.setFont(a_font)
        painter.setPen(QColor(PALETTE["muted"]))
        a_elided = self._artist_fm.elidedText(artist, Qt.TextElideMode.ElideRight, text_w)
        painter.drawText(text_left, rect.top() + 20, text_w, 16, Qt.AlignmentFlag.AlignVCenter, a_elided)

        if show_btn:
            b_rect = self.btn_rect(rect)
            scale = self._widget.pop_scale_for_row(row_dict)
            if in_lib:
                pill_bg = QColor(PALETTE["check_bg_hover"] if hover_btn else PALETTE["check_bg"])
                pix = icon_pixmap("check", 15, PALETTE["check_accent"])
            else:
                pill_bg = QColor(PALETTE["accent_hover"] if hover_btn else PALETTE["plus_bg"])
                pix = icon_pixmap("add", 15, PALETTE["white"] if hover_btn else PALETTE["accent"])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(pill_bg)
            painter.drawRoundedRect(QRectF(b_rect), QUEUE_BTN_RADIUS, QUEUE_BTN_RADIUS)

            dpr = max(1.0, float(pix.devicePixelRatio() or 1.0))
            lw, lh = pix.width() / dpr, pix.height() / dpr
            cx, cy = b_rect.left() + b_rect.width() / 2.0, b_rect.top() + b_rect.height() / 2.0
            if abs(scale - 1.0) > 0.01:
                painter.translate(cx, cy)
                painter.scale(scale, scale)
                painter.drawPixmap(QPoint(int(round(-lw / 2.0)), int(round(-lh / 2.0))), pix)
            else:
                painter.drawPixmap(int(round(cx - lw / 2.0)), int(round(cy - lh / 2.0)), pix)

        painter.restore()


class QueueListWidget(QListWidget):
    reordered = Signal(list)                    # [track_id, ...]
    library_toggle_requested = Signal(dict)     # row dict

    def __init__(self, parent=None, *, show_library_button: bool = True):
        super().__init__(parent)
        # Public flag: True by default; QueuePanel sets False so queue rows never
        # draw the library +/check action (other track lists are unaffected).
        self.show_library_button = bool(show_library_button)
        self.hover_row = -1
        self.hover_on_button = False
        self._press_on_btn_row = -1
        self._syncing_widths = False
        self._library_checker: Callable[[dict], bool] | None = None
        self._pop_animator = RowActionPopAnimator(lambda _k: self.viewport().update(), self)
        self._delegate = _QueueRowDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setWordWrap(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.viewport().setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        install_smooth_wheel(self)

    def set_show_library_button(self, show: bool) -> None:
        self.show_library_button = bool(show)
        if not self.show_library_button:
            self.hover_on_button = False
            self._press_on_btn_row = -1
            try:
                self.viewport().setToolTip("")
            except Exception:
                pass
        self.viewport().update()

    def sync_item_widths(self) -> None:
        """Clamp every row's width to the current viewport (no horizontal scroll)."""
        if self._syncing_widths:
            return
        self._syncing_widths = True
        try:
            width = max(0, int(self.viewport().width()))
            for i in range(self.count()):
                item = self.item(i)
                if item is not None:
                    item.setSizeHint(QSize(width, QUEUE_ROW_HEIGHT))
        finally:
            self._syncing_widths = False

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self.sync_item_widths()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self.sync_item_widths()

    def set_library_checker(self, checker: Callable[[dict], bool] | None) -> None:
        self._library_checker = checker
        self.viewport().update()

    def is_row_in_library(self, row: dict) -> bool:
        if self._library_checker is not None:
            try:
                return bool(self._library_checker(row))
            except Exception:
                pass
        return False

    def pop_scale_for_row(self, row: dict) -> float:
        key = stable_track_key(row) or f"{row.get('artist', '')}|{row.get('title', '')}"
        return self._pop_animator.scale_for(key)

    def trigger_library_pop(self, row: dict) -> None:
        key = stable_track_key(row) or f"{row.get('artist', '')}|{row.get('title', '')}"
        self._pop_animator.trigger(key)

    def dropEvent(self, event):  # noqa: N802 (Qt API)
        super().dropEvent(event)
        ids = []
        for i in range(self.count()):
            tid = self.item(i).data(ROLE_TRACK_ID)
            if tid:
                ids.append(tid)
        if ids:
            self.reordered.emit(ids)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        row = idx.row()
        on_btn = False
        tip = ""
        if row >= 0 and bool(getattr(self, "show_library_button", True)):
            rect = self.visualRect(idx)
            row_dict = self.item(row).data(ROLE_ITEM_DICT) or {}
            in_lib = self.is_row_in_library(row_dict)
            if _QueueRowDelegate.btn_rect(rect).contains(pos):
                on_btn = True
                tip = "В вашей музыке" if in_lib else "Добавить в Мою музыку"
        if row != self.hover_row or on_btn != self.hover_on_button:
            self.hover_row = row
            self.hover_on_button = on_btn
            self.viewport().setToolTip(tip)
            self.viewport().update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and bool(getattr(self, "show_library_button", True)):
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid() and _QueueRowDelegate.btn_rect(self.visualRect(idx)).contains(pos):
                self._press_on_btn_row = idx.row()
                event.accept()
                return
        self._press_on_btn_row = -1
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self._press_on_btn_row >= 0 and bool(getattr(self, "show_library_button", True)):
            target_row = self._press_on_btn_row
            self._press_on_btn_row = -1
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid() and idx.row() == target_row and _QueueRowDelegate.btn_rect(self.visualRect(idx)).contains(pos):
                row_dict = self.item(target_row).data(ROLE_ITEM_DICT) or {}
                if row_dict:
                    self.trigger_library_pop(row_dict)
                    self.library_toggle_requested.emit(row_dict)
                event.accept()
                return
        self._press_on_btn_row = -1
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if self.hover_row != -1 or self.hover_on_button:
            self.hover_row = -1
            self.hover_on_button = False
            self.viewport().setToolTip("")
            self.viewport().update()
        super().leaveEvent(event)


class QueuePanel(QWidget):
    item_activated = Signal(int)                # order position
    library_toggle_requested = Signal(dict)     # row dict

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("QueuePanel")
        self.list = QueueListWidget(show_library_button=False)
        self.list.setObjectName("QueueList")
        self.list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.list.itemDoubleClicked.connect(lambda item: self.item_activated.emit(self.list.row(item)))
        self.list.library_toggle_requested.connect(self.library_toggle_requested)

        title = QLabel("Очередь")
        title.setObjectName("SectionSubheading")
        hint = QLabel("Перетаскивайте треки для изменения порядка")
        hint.setObjectName("Muted")
        hint.setMinimumWidth(0)
        hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hint.setToolTip("Перетаскивайте треки для изменения порядка")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(title)
        layout.addWidget(hint)
        layout.addWidget(self.list, 1)

    def set_library_checker(self, checker: Callable[[dict], bool] | None) -> None:
        self.list.set_library_checker(checker)

    def refresh_library_badges(self) -> None:
        self.list.viewport().update()

    def set_items(self, items: list[QueueItem], current_pos: int) -> None:
        self.list.clear()
        for i, item in enumerate(items):
            prefix = "▶ " if i == current_pos else "  "
            lw = QListWidgetItem(f"{prefix}{item.artist} — {item.title}")
            lw.setData(ROLE_TRACK_ID, item.track_id)
            lw.setData(
                ROLE_ITEM_DICT,
                {
                    "id": item.track_id,
                    "title": item.title,
                    "artist": item.artist,
                    "duration_sec": item.duration_sec,
                    "url": item.url,
                    "local_audio_path": item.local_audio_path,
                },
            )
            lw.setData(ROLE_IS_CURRENT, i == current_pos)
            lw.setSizeHint(QSize(0, QUEUE_ROW_HEIGHT))
            self.list.addItem(lw)
        self.list.sync_item_widths()
        self.list._current_pos = int(current_pos)
        if 0 <= current_pos < self.list.count():
            self.list.setCurrentRow(current_pos)

    def set_current(self, current_pos: int) -> None:
        """Light update: only old/new active queue rows repaint (no full rebuild)."""
        pos = int(current_pos)
        old = int(getattr(self.list, "_current_pos", -1))
        if old == pos:
            return
        count = self.list.count()
        for i in (old, pos):
            if 0 <= i < count:
                item = self.list.item(i)
                if item is None:
                    continue
                is_current = i == pos
                item.setData(ROLE_IS_CURRENT, is_current)
                text = item.text()
                body = text[2:] if text[:2] in ("▶ ", "  ") else text
                item.setText(("▶ " if is_current else "  ") + body)
        self.list._current_pos = pos
        if 0 <= pos < count:
            self.list.setCurrentRow(pos)
        self.list.viewport().update()
