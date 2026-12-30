"""Horizontal rows and grids of VK-style cards (148x148 cover, radius 12)."""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.ui.layout_metrics import BOTTOM_OVERLAY_CLEARANCE
from app.ui.theme import PALETTE, ElidedLabel, cover_pixmap, icon
from app.ui.ui_animations import CARD_HOVER_MS, animate_property, install_smooth_wheel

COVER_SIZE = 148
COVER_RADIUS = 12
CARD_W = 164
CARD_H = 212


class _PlaylistCard(QWidget):
    """Card wrapper with lift + bottom-right Play fade on hover.

    Outer widget has no QLayout so lift animates child position without fighting
    QLayout or reflowing neighbouring cards.
    """

    activated = Signal(dict)
    play_requested = Signal(dict)

    def __init__(self, row: dict, *, cover_provider: Callable[[dict], QPixmap] | None = None, parent=None):
        super().__init__(parent)
        self.setObjectName("PlaylistCardOuter")
        self.row = row
        self._cover_provider = cover_provider
        self.setFixedSize(CARD_W, CARD_H)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        self._hovered = False
        self._base_pos = QPoint(4, 4)

        self.body = QFrame(self)
        self.body.setObjectName("PlaylistCard")
        self.body.setProperty("hover", "false")
        self.body.setGeometry(self._base_pos.x(), self._base_pos.y(), CARD_W - 8, 204)

        title = str(row.get("title") or "Плейлист")
        self._seed = str(row.get("id") or row.get("title") or "playlist")

        # Cover container without QLayout -> exact bottom-right button position.
        self.cover_holder = QWidget(self.body)
        self.cover_holder.setObjectName("CoverHolder")
        self.cover_holder.setFixedSize(COVER_SIZE, COVER_SIZE)

        self.cover = QLabel(self.cover_holder)
        self.cover.setObjectName("PlaylistCover")
        self.cover.setGeometry(0, 0, COVER_SIZE, COVER_SIZE)
        self.refresh_cover()

        self.play_btn = QPushButton(self.cover_holder)
        self.play_btn.setObjectName("PlaylistPlayOverlay")
        self.play_btn.setIcon(icon("play", 18, PALETTE["white"]))
        self.play_btn.setIconSize(QPixmap(18, 18).size())
        self.play_btn.setFixedSize(36, 36)
        self.play_btn.move(COVER_SIZE - 36 - 8, COVER_SIZE - 36 - 8)
        self.play_btn.setToolTip(f"Слушать: {title}")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.clicked.connect(lambda: self.play_requested.emit(self.row))
        self.play_btn.raise_()

        self._play_opacity = QGraphicsOpacityEffect(self.play_btn)
        self._play_opacity.setOpacity(0.0)
        self.play_btn.setGraphicsEffect(self._play_opacity)
        self.play_btn.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.title_lbl = ElidedLabel(title, self.body)
        self.title_lbl.setObjectName("PlaylistTitle")
        self.title_lbl.setFixedSize(COVER_SIZE, 20)

        sub_text = str(row.get("subtitle") or "")
        if not sub_text:
            count = int(row.get("track_count") or 0)
            sub_text = f"{count} треков" if count else "Плейлист VK"
        self.sub_lbl = ElidedLabel(sub_text, self.body)
        self.sub_lbl.setObjectName("PlaylistSubtitle")
        self.sub_lbl.setFixedSize(COVER_SIZE, 18)

        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(4, 4, 4, 6)
        lay.setSpacing(4)
        lay.addWidget(self.cover_holder)
        lay.addWidget(self.title_lbl)
        lay.addWidget(self.sub_lbl)

        for w in (self, self.body, self.cover_holder, self.cover, self.title_lbl, self.sub_lbl):
            w.installEventFilter(self)
            w.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.play_btn.installEventFilter(self)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)

    def refresh_cover(self) -> None:
        pix = None
        if self._cover_provider is not None:
            try:
                pix = self._cover_provider(self.row)
            except Exception:
                pix = None
        if pix is None or pix.isNull():
            pix = cover_pixmap(COVER_SIZE, self._seed, radius=COVER_RADIUS)
        cur = self.cover.pixmap()
        if cur is None or cur.isNull() or cur.cacheKey() != pix.cacheKey():
            self.cover.setPixmap(pix)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self.body.resize(CARD_W - 8, 204)
        if not self._hovered:
            self.body.move(self._base_pos)

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        QTimer.singleShot(0, self._sync_hover_from_cursor)
        super().leaveEvent(event)

    def eventFilter(self, obj, event):  # noqa: N802 (Qt API)
        et = event.type()
        if et in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.HoverEnter, QEvent.Type.HoverLeave):
            QTimer.singleShot(0, self._sync_hover_from_cursor)
        elif et == QEvent.Type.MouseButtonRelease and obj is not self.play_btn:
            if event.button() == Qt.MouseButton.LeftButton:
                pos_in_card = self.mapFromGlobal(event.globalPosition().toPoint())
                if not self._is_play_pos(pos_in_card):
                    self.activated.emit(self.row)
                    return True
        return super().eventFilter(obj, event)

    def _is_play_pos(self, pos_in_card: QPoint) -> bool:
        tl = self.play_btn.mapTo(self, QPoint(0, 0))
        return QRect(tl, self.play_btn.size()).contains(pos_in_card)

    def _sync_hover_from_cursor(self) -> None:
        try:
            inside = self.isVisible() and self.rect().contains(self.mapFromGlobal(QCursor.pos()))
        except RuntimeError:
            return
        self._set_hovered(inside)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            pos_in_card = event.position().toPoint()
            if not self._is_play_pos(pos_in_card):
                self.activated.emit(self.row)
        super().mouseReleaseEvent(event)

    def _set_hovered(self, hovered: bool) -> None:
        if hovered == self._hovered:
            return
        self._hovered = bool(hovered)
        self.body.setProperty("hover", "true" if self._hovered else "false")
        self.body.style().unpolish(self.body)
        self.body.style().polish(self.body)

        target_y = self._base_pos.y() - (4 if self._hovered else 0)
        animate_property(
            self.body,
            b"pos",
            QPoint(self._base_pos.x(), target_y),
            duration=CARD_HOVER_MS,
            start_value=self.body.pos(),
        )
        animate_property(
            self._play_opacity,
            b"opacity",
            1.0 if self._hovered else 0.0,
            duration=CARD_HOVER_MS,
            start_value=self._play_opacity.opacity(),
        )
        self.play_btn.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not self._hovered)


class PlaylistCarousel(QWidget):
    playlist_activated = Signal(dict)
    playlist_play_requested = Signal(dict)

    def __init__(self, parent=None, *, title: str = "", cover_provider: Callable[[dict], QPixmap] | None = None):
        super().__init__(parent)
        self.setObjectName("PlaylistCarousel")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._cards: list[_PlaylistCard] = []
        self._cover_provider = cover_provider
        self._hovered = False
        self._wheel_watch: set[QWidget] = set()

        self.heading = QLabel(title, self)
        self.heading.setObjectName("SectionHeading")
        # Parent is set at construction: setVisible(True) on a parentless QLabel
        # would briefly create a top-level micro-window during MainWindow startup.
        self.heading.setVisible(bool(title))

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("PlaylistScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFixedHeight(CARD_H + 4)
        self.scroll.setMinimumWidth(0)
        self.scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        self.content = QWidget(self.scroll)
        self.content.setObjectName("CarouselContent")
        self.content.setMinimumWidth(0)
        self.row = QHBoxLayout(self.content)
        self.row.setContentsMargins(4, 0, 4, 0)
        self.row.setSpacing(12)
        self.row.addStretch(1)
        self.scroll.setWidget(self.content)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        if title:
            lay.addWidget(self.heading)
        lay.addWidget(self.scroll)

        self.left_btn = QPushButton(self)
        self.left_btn.setObjectName("CarouselArrow")
        self.left_btn.setIcon(icon("chevron_left", 18, PALETTE["text"]))
        self.left_btn.setIconSize(QPixmap(18, 18).size())
        self.left_btn.setFixedSize(36, 36)
        self.left_btn.setToolTip("Предыдущие")
        self.left_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.left_btn.setVisible(False)
        self.left_btn.clicked.connect(lambda: self._scroll_by(-1))

        self.right_btn = QPushButton(self)
        self.right_btn.setObjectName("CarouselArrow")
        self.right_btn.setIcon(icon("chevron_right", 18, PALETTE["text"]))
        self.right_btn.setIconSize(QPixmap(18, 18).size())
        self.right_btn.setFixedSize(36, 36)
        self.right_btn.setToolTip("Следующие")
        self.right_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.right_btn.setVisible(False)
        self.right_btn.clicked.connect(lambda: self._scroll_by(1))

        for w in (self, self.scroll, self.scroll.viewport(), self.content, self.heading,
                  self.left_btn, self.right_btn):
            w.installEventFilter(self)
        self._wheel_watch = {self.left_btn, self.right_btn}
        self.scroll.horizontalScrollBar().valueChanged.connect(lambda _v: self._update_arrows())

    def refresh_theme(self) -> None:
        self.left_btn.setIcon(icon("chevron_left", 18, PALETTE["text"]))
        self.right_btn.setIcon(icon("chevron_right", 18, PALETTE["text"]))
        for card in getattr(self, "_cards", []) or []:
            btn = getattr(card, "play_btn", None)
            if btn is not None:
                btn.setIcon(icon("play", 18, PALETTE["white"]))
            card.update()
        self.update()

    def set_title(self, text: str) -> None:
        self.heading.setText(text)
        self.heading.setVisible(bool(text))
        self.layout().removeWidget(self.heading)
        if text:
            self.layout().insertWidget(0, self.heading)

    def set_cover_provider(self, provider: Callable[[dict], QPixmap] | None) -> None:
        self._cover_provider = provider
        for card in self._cards:
            card._cover_provider = provider
            card.refresh_cover()

    def refresh_covers(self) -> None:
        for card in self._cards:
            card.refresh_cover()

    @staticmethod
    def _row_signature(row: dict) -> tuple:
        count = int(row.get("track_count") or 0)
        sub = str(row.get("subtitle") or "") or (f"{count} треков" if count else "Плейлист VK")
        return (
            str(row.get("id") or ""),
            str(row.get("title") or ""),
            sub,
            str(row.get("cover_url") or ""),
        )

    def _signature(self, rows: list[dict]) -> list[tuple]:
        return [self._row_signature(r) for r in (rows or [])]

    def set_playlists(self, rows: list[dict]) -> None:
        rows = list(rows or [])
        # Keep existing card widgets when content is unchanged: no flicker on
        # tab switches and in-place updates preserve hover/lift animations.
        if self._signature(rows) == [self._row_signature(c.row) for c in self._cards]:
            for card, r in zip(self._cards, rows):
                card.row = r
                card.refresh_cover()
            self.setVisible(bool(rows))
            self._update_arrows()
            return

        self.setUpdatesEnabled(False)
        self.content.setUpdatesEnabled(False)
        try:
            for card in self._cards:
                self.row.removeWidget(card)
                card.setParent(None)
                card.deleteLater()
            self._cards.clear()
            self._wheel_watch = {self.left_btn, self.right_btn}
            for row in rows:
                card = _PlaylistCard(row, cover_provider=self._cover_provider, parent=self.content)
                card.activated.connect(self.playlist_activated)
                card.play_requested.connect(self.playlist_play_requested)
                self.row.insertWidget(self.row.count() - 1, card)
                self._cards.append(card)
                # Wheel over any card pixel (cover, title, subtitle, play overlay)
                # must scroll the page vertically, not get stuck on the card.
                self._wheel_watch.add(card)
                card.installEventFilter(self)
                for child in card.findChildren(QWidget):
                    self._wheel_watch.add(child)
                    child.installEventFilter(self)
        finally:
            self.content.setUpdatesEnabled(True)
            self.setUpdatesEnabled(True)
        self.setVisible(bool(rows))
        QTimer.singleShot(0, self._update_arrows)

    def _scroll_by(self, direction: int) -> None:
        sb = self.scroll.horizontalScrollBar()
        step = max(220, self.scroll.viewport().width() - 60)
        target = max(sb.minimum(), min(sb.maximum(), sb.value() + direction * step))
        animate_property(sb, b"value", int(target), duration=180, start_value=sb.value())

    def _update_arrows(self) -> None:
        sb = self.scroll.horizontalScrollBar()
        show = self._hovered and self.isVisible() and sb.maximum() > 0
        self.left_btn.setVisible(bool(show and sb.value() > sb.minimum()))
        self.right_btn.setVisible(bool(show and sb.value() < sb.maximum()))
        self._position_arrows()

    def _position_arrows(self) -> None:
        geo = self.scroll.geometry()
        y = geo.y() + 8 + 74 - 18  # center over the 148px cover row (arrow height 36 -> half 18)
        self.left_btn.move(geo.x() + 10, max(0, y))
        self.right_btn.move(geo.x() + geo.width() - 36 - 10, max(0, y))
        self.left_btn.raise_()
        self.right_btn.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._position_arrows()
        QTimer.singleShot(0, self._update_arrows)

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = True
        self._update_arrows()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        QTimer.singleShot(0, self._sync_hover_from_cursor)
        super().leaveEvent(event)

    def _sync_hover_from_cursor(self) -> None:
        try:
            self._hovered = bool(self.isVisible() and self.rect().contains(self.mapFromGlobal(QCursor.pos())))
        except RuntimeError:
            return
        self._update_arrows()

    def _vertical_scroll_ancestor(self) -> QScrollArea | None:
        """Nearest outer vertical QScrollArea (e.g. the page scroll of «Главная»)."""
        w = self.parentWidget()
        while w is not None:
            if isinstance(w, QScrollArea) and w is not self.scroll:
                try:
                    policy = w.verticalScrollBarPolicy()
                except Exception:
                    policy = Qt.ScrollBarPolicy.ScrollBarAsNeeded
                if policy != Qt.ScrollBarPolicy.ScrollBarAlwaysOff:
                    bar = w.verticalScrollBar()
                    if bar.maximum() > bar.minimum():
                        return w
            w = w.parentWidget()
        return None

    def _forward_wheel_vertical(self, event) -> bool:
        """Send a vertical wheel event to the outer page scroll area unchanged."""
        target = self._vertical_scroll_ancestor()
        if target is None:
            return False
        viewport = target.viewport()
        gpos = event.globalPosition()
        local = viewport.mapFromGlobal(gpos.toPoint())
        cloned = QWheelEvent(
            QPointF(local),
            QPointF(gpos),
            event.pixelDelta(),
            event.angleDelta(),
            event.buttons(),
            event.modifiers(),
            event.phase(),
            event.inverted(),
        )
        QApplication.sendEvent(viewport, cloned)
        return True

    def _handle_wheel_event(self, event) -> bool:
        delta_angle = event.angleDelta()
        dy, dx = delta_angle.y(), delta_angle.x()
        # Vertical wheel (or vertical-dominant diagonal): never hijack it for
        # horizontal row scrolling — the page scrolls down/up instead.
        if abs(dy) >= abs(dx):
            if self._forward_wheel_vertical(event):
                event.accept()
                return True
            event.ignore()
            return False
        # Native horizontal trackpad gesture / horizontal wheel keeps scrolling the row.
        pixel = event.pixelDelta()
        delta = dx if dx else pixel.x()
        if not delta:
            return False
        sb = self.scroll.horizontalScrollBar()
        base = sb.value()
        prev_anim = getattr(self, "_ui_anim__wheel", None)
        if prev_anim is not None:
            base = getattr(self, "_wheel_target", base)
        target = base - (int(delta * 1.6) if dx else int(delta))
        target = max(sb.minimum(), min(sb.maximum(), target))
        if target != sb.value():
            self._wheel_target = target
            animate_property(sb, b"value", target, duration=180, start_value=sb.value())
            event.accept()
            return True
        event.ignore()
        return False

    def eventFilter(self, obj, event):  # noqa: N802 (Qt API)
        et = event.type()
        if et in (QEvent.Type.Enter, QEvent.Type.Leave):
            if obj not in self._wheel_watch:
                QTimer.singleShot(0, self._sync_hover_from_cursor)
        elif et == QEvent.Type.Wheel and (
            obj is self
            or obj is self.scroll
            or obj is self.scroll.viewport()
            or obj is self.content
            or obj is self.heading
            or obj in self._wheel_watch
        ):
            return self._handle_wheel_event(event)
        return super().eventFilter(obj, event)


class PlaylistGridPage(QWidget):
    """Grid of playlist cards for the «Плейлисты» tab."""

    playlist_activated = Signal(dict)
    playlist_play_requested = Signal(dict)

    def __init__(self, parent=None, *, cover_provider: Callable[[dict], QPixmap] | None = None):
        super().__init__(parent)
        self._cover_provider = cover_provider
        self._cards: list[_PlaylistCard] = []
        self._cols = 0

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("ContentScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.container = QWidget(self.scroll)
        self.container.setObjectName("PlaylistGridContainer")
        self.grid = QGridLayout(self.container)
        self.grid.setContentsMargins(28, 14, 28, BOTTOM_OVERLAY_CLEARANCE)
        self.grid.setSpacing(14)
        self.scroll.setWidget(self.container)
        install_smooth_wheel(self.scroll)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.scroll)

    def set_playlists(self, rows: list[dict]) -> None:
        rows = list(rows or [])
        if (
            PlaylistCarousel._row_signature is not None
            and [PlaylistCarousel._row_signature(r) for r in rows]
            == [PlaylistCarousel._row_signature(c.row) for c in self._cards]
        ):
            for card, r in zip(self._cards, rows):
                card.row = r
                card.refresh_cover()
            self._reflow()
            return
        self.setUpdatesEnabled(False)
        self.container.setUpdatesEnabled(False)
        try:
            for card in self._cards:
                self.grid.removeWidget(card)
                card.setParent(None)
                card.deleteLater()
            self._cards.clear()
            self._cols = 0
            for row in rows or []:
                card = _PlaylistCard(row, cover_provider=self._cover_provider, parent=self.container)
                card.activated.connect(self.playlist_activated)
                card.play_requested.connect(self.playlist_play_requested)
                self._cards.append(card)
            self._reflow()
        finally:
            self.container.setUpdatesEnabled(True)
            self.setUpdatesEnabled(True)

    def refresh_covers(self) -> None:
        for card in self._cards:
            card.refresh_cover()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._reflow()

    def _reflow(self) -> None:
        w = max(400, self.scroll.viewport().width() - 56)
        cols = max(1, min(8, (w + 14) // (CARD_W + 14)))
        if cols == self._cols and self.grid.count() == len(self._cards):
            return
        self._cols = cols
        while self.grid.count():
            self.grid.takeAt(0)
        for i, card in enumerate(self._cards):
            r, c = divmod(i, cols)
            self.grid.addWidget(card, r, c, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
