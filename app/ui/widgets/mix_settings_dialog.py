"""«Настроить VK Микс» dialog: centered VK-style card over a dimmed main window."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.ui.theme import PALETTE, icon

MOOD_OPTIONS: list[tuple[str, str]] = [
    ("Радостно", "joyful"),
    ("Грустно", "sad"),
    ("Активно", "energetic"),
    ("Спокойно", "calm"),
    ("Любовь", "love"),
]

FAMILIARITY_OPTIONS: list[tuple[str, str]] = [
    ("Знакомое", "familiar"),
    ("Незнакомое", "unfamiliar"),
    ("Новинки", "new"),
]

LANGUAGE_OPTIONS: list[tuple[str, str]] = [
    ("Русский", "russian"),
    ("Иностранный", "foreign"),
    ("Без слов", "instrumental"),
]

SECTION_TITLES = {
    "mood": "НАСТРОЕНИЕ",
    "familiarity": "УЗНАВАЕМОСТЬ",
    "language": "ЯЗЫК",
}

CARD_WIDTH = 420
CARD_RADIUS = 18
CLOSE_SIZE = 32


class ChipScrollRow(QScrollArea):
    """Horizontal chip strip without a visible scrollbar.

    Supports mouse-wheel horizontal scrolling and click-drag panning (dragging
    over chips pans the row instead of toggling them; a plain click still works).
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MixChipScroll")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.viewport().setAutoFillBackground(False)

        self.chips: list[QPushButton] = []
        self._pressed = False
        self._dragging = False
        self._start_x = 0
        self._start_scroll = 0

        self.content = QWidget()
        self.content.setObjectName("MixChipContent")
        self.content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self.row = QHBoxLayout(self.content)
        self.row.setContentsMargins(0, 2, 2, 2)
        self.row.setSpacing(8)
        self.setWidget(self.content)
        self.viewport().installEventFilter(self)

    def add_chip(self, btn: QPushButton) -> None:
        btn.setFixedHeight(36)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.row.addWidget(btn)
        btn.installEventFilter(self)
        self.chips.append(btn)
        self._sync_content()

    def finalize(self) -> None:
        self._sync_content()
        QTimer.singleShot(0, self._sync_content)

    def _sync_content(self) -> None:
        if not self.chips:
            return
        self.row.activate()
        hint = self.content.sizeHint()
        height = max(40, hint.height())
        self.content.setFixedSize(max(0, hint.width()), height)

    def scroll_by(self, dx: int) -> None:
        bar = self.horizontalScrollBar()
        bar.setValue(bar.value() + int(dx))

    def _wheel_scroll(self, event) -> None:
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta:
            self.scroll_by(int(-delta * 0.6))
        elif not event.pixelDelta().isNull():
            self.scroll_by(-int(event.pixelDelta().y() or event.pixelDelta().x()))
        event.accept()

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._wheel_scroll(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self._dragging = False
            self._start_x = int(event.globalPosition().x())
            self._start_scroll = self.horizontalScrollBar().value()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if self._pressed and (event.buttons() & Qt.MouseButton.LeftButton):
            dx = int(event.globalPosition().x()) - self._start_x
            if abs(dx) > 6:
                self._dragging = True
            if self._dragging:
                self.horizontalScrollBar().setValue(self._start_scroll - dx)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._pressed = False
        self._dragging = False
        super().mouseReleaseEvent(event)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt API)
        et = event.type()
        if et == QEvent.Type.Wheel and (obj is self.viewport() or obj in self.chips):
            self._wheel_scroll(event)
            return True
        if obj in self.chips:
            if et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._pressed = True
                self._dragging = False
                self._start_x = int(event.globalPosition().x())
                self._start_scroll = self.horizontalScrollBar().value()
                return False
            if et == QEvent.Type.MouseMove and self._pressed and (event.buttons() & Qt.MouseButton.LeftButton):
                dx = int(event.globalPosition().x()) - self._start_x
                if abs(dx) > 6:
                    self._dragging = True
                if self._dragging:
                    self.horizontalScrollBar().setValue(self._start_scroll - dx)
                    return True
                return False
            if et == QEvent.Type.MouseButtonRelease and self._pressed:
                was_drag = self._dragging
                self._pressed = False
                self._dragging = False
                if was_drag:
                    try:
                        obj.setDown(False)
                    except Exception:
                        pass
                    return True
                return False
        return super().eventFilter(obj, event)


class _SectionTitle(QLabel):
    """Small uppercase section heading with explicit 0.6px letter spacing."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("MixSettingsSection")

    def _apply_spacing(self) -> None:
        f = self.font()
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.6)
        self.setFont(f)

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self._apply_spacing()


class MixSettingsDialog(QDialog):
    """Non-blocking modal overlay with the VK Mix preference card."""

    settings_applied = Signal(dict)

    def __init__(self, parent: QWidget | None = None, *, settings: dict | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MixSettingsDialog")
        self.setWindowTitle("Настроить VK Микс")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setModal(True)

        self._selection: dict[str, str | None] = {"mood": None, "familiarity": None, "language": None}
        self.chip_buttons: dict[str, dict[str, QPushButton]] = {
            "mood": {},
            "familiarity": {},
            "language": {},
        }

        self.card = QFrame(self)
        self.card.setObjectName("MixSettingsCard")
        self.card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(24, 22, 24, 22)
        card_lay.setSpacing(0)

        self.title_label = QLabel("Настроить VK Микс")
        self.title_label.setObjectName("MixSettingsTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        card_lay.addWidget(self.title_label)
        card_lay.addSpacing(18)

        # 1. Mood: horizontally scrollable chips (5 options do not fit 372px).
        card_lay.addWidget(_SectionTitle(SECTION_TITLES["mood"]))
        card_lay.addSpacing(8)
        self.mood_row = ChipScrollRow(self.card)
        for label, value in MOOD_OPTIONS:
            self.mood_row.add_chip(self._make_chip("mood", value, label))
        self.mood_row.finalize()
        card_lay.addWidget(self.mood_row)
        card_lay.addSpacing(16)

        # 2. Familiarity: 3 chips in one row.
        card_lay.addWidget(_SectionTitle(SECTION_TITLES["familiarity"]))
        card_lay.addSpacing(8)
        self.familiarity_row = self._make_fixed_row("familiarity", FAMILIARITY_OPTIONS)
        card_lay.addWidget(self.familiarity_row)
        card_lay.addSpacing(16)

        # 3. Language: 3 chips in one row.
        card_lay.addWidget(_SectionTitle(SECTION_TITLES["language"]))
        card_lay.addSpacing(8)
        self.language_row = self._make_fixed_row("language", LANGUAGE_OPTIONS)
        card_lay.addWidget(self.language_row)
        card_lay.addSpacing(20)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        self.reset_btn = QPushButton("Сбросить")
        self.reset_btn.setObjectName("MixResetButton")
        self.reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.reset_btn.setFixedHeight(36)
        self.reset_btn.clicked.connect(self.reset_selection)
        actions.addWidget(self.reset_btn)
        actions.addStretch(1)
        self.apply_btn = QPushButton("Применить")
        self.apply_btn.setObjectName("MixApplyButton")
        self.apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_btn.setFixedHeight(36)
        self.apply_btn.clicked.connect(self._apply)
        actions.addWidget(self.apply_btn)
        card_lay.addLayout(actions)

        # Convenience aliases for lookups.
        self.mood_chips = self.chip_buttons["mood"]
        self.familiarity_chips = self.chip_buttons["familiarity"]
        self.language_chips = self.chip_buttons["language"]

        self.close_btn = QPushButton("×", self)
        self.close_btn.setObjectName("MixSettingsClose")
        self.close_btn.setFixedSize(CLOSE_SIZE, CLOSE_SIZE)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Закрыть")
        self.close_btn.setAccessibleName("Закрыть")
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.clicked.connect(self.reject)

        self.set_settings(settings or {})
        if parent is not None:
            parent.installEventFilter(self)

    # ------------------------------------------------------------- chip helpers

    def _make_chip(self, group: str, value: str, label: str) -> QPushButton:
        btn = QPushButton(label)
        btn.setObjectName("MixChip")
        btn.setCheckable(True)
        btn.setAutoExclusive(False)
        btn.setFixedHeight(36)
        btn.setProperty("group", group)
        btn.setProperty("value", value)
        btn.clicked.connect(lambda checked=False, g=group, v=value: self._on_chip_clicked(g, v, checked))
        self.chip_buttons[group][value] = btn
        return btn

    def _make_fixed_row(self, group: str, options: list[tuple[str, str]]) -> QWidget:
        row_w = QWidget(self.card)
        row_w.setObjectName("MixSettingsSubBox")
        row = QHBoxLayout(row_w)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        for label, value in options:
            row.addWidget(self._make_chip(group, value, label))
        row.addStretch(1)
        return row_w

    def _on_chip_clicked(self, group: str, value: str, checked: bool) -> None:
        if checked:
            for other_value, other in self.chip_buttons[group].items():
                if other_value != value and other.isChecked():
                    other.blockSignals(True)
                    other.setChecked(False)
                    other.blockSignals(False)
            self._selection[group] = value
        elif self._selection.get(group) == value:
            self._selection[group] = None

    # ------------------------------------------------------------ settings API

    def set_settings(self, settings: dict | None) -> None:
        settings = settings if isinstance(settings, dict) else {}
        for group in ("mood", "familiarity", "language"):
            value = settings.get(group)
            if value in (None, "", "default"):
                value = None
            buttons = self.chip_buttons[group]
            if value not in buttons:
                value = None
            self._selection[group] = value
            for key, btn in buttons.items():
                btn.blockSignals(True)
                btn.setChecked(key == value)
                btn.blockSignals(False)

    def get_settings(self) -> dict:
        return {
            "mood": self._selection.get("mood"),
            "familiarity": self._selection.get("familiarity"),
            "language": self._selection.get("language"),
        }

    # Alias used by tests/tools.
    settings = get_settings

    def reset_selection(self) -> None:
        self.set_settings({})

    def _apply(self) -> None:
        self.settings_applied.emit(self.get_settings())
        self.accept()

    # ------------------------------------------------------------- overlay/window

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
        card_w = min(CARD_WIDTH, max(300, w - 96))
        self.card.setFixedWidth(card_w)
        lay = self.card.layout()
        if lay is not None:
            lay.activate()
        card_h = max(180, self.card.sizeHint().height())
        x = max(0, (w - card_w) // 2)
        y = max(12, (h - card_h) // 2)
        self.card.setGeometry(x, y, card_w, card_h)
        self.close_btn.move(min(w - CLOSE_SIZE - 6, x + card_w + 10), max(8, y))
        self.card.raise_()
        self.close_btn.raise_()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._sync_overlay_geometry()
        super().showEvent(event)
        self._position_card()
        QTimer.singleShot(0, self._position_card)
        self.raise_()
        self.activateWindow()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._position_card()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt API)
        if obj is self.parentWidget() and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Move,
            QEvent.Type.WindowStateChange,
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
