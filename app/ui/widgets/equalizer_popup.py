"""Floating 10-band equalizer card for the bottom player bar."""
from __future__ import annotations

import logging

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from app.equalizer import (
    CUSTOM_PRESET_ID,
    DEFAULT_PRESET_ID,
    EQ_BAND_COUNT,
    EQ_FREQ_LABELS,
    EQ_MAX_DB,
    EQ_MIN_DB,
    EQ_PRESET_ORDER,
    bands_for_preset,
    format_gain,
    normalize_bands,
    normalize_preset,
    normalize_user_presets,
    user_preset_by_id,
)
from app.ui.theme import PALETTE
from app.ui.ui_i18n import t

log = logging.getLogger(__name__)

# Compact equalizer band geometry (mirrors Material 3 Expressive sliders).
EQ_COLUMN_WIDTH = 36
EQ_COLUMN_SPACING = 5
EQ_POPUP_WIDTH = EQ_COLUMN_WIDTH * EQ_BAND_COUNT + EQ_COLUMN_SPACING * (EQ_BAND_COUNT - 1) + 42


class EqBandSlider(QSlider):
    """Vertical -12..+12 dB slider with 1 dB step, click/drag/wheel support.

    Painted directly in the Expressive style: a 6px round-capped neutral track,
    an accent segment from 0 dB to the handle and a compact 18x6 pill handle.
    """

    TRACK_WIDTH = 6.0
    HANDLE_WIDTH = 18.0
    HANDLE_HEIGHT = 6.0
    TRACK_MARGIN = 6.0
    HANDLE_GAP = 1.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Vertical, parent)
        self.setObjectName("EqBandSlider")
        self.setRange(EQ_MIN_DB, EQ_MAX_DB)
        self.setSingleStep(1)
        self.setPageStep(1)
        self.setTickInterval(3)
        self.setValue(0)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedSize(EQ_COLUMN_WIDTH, 164)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAutoFillBackground(False)
        self._hovered = False

    def setValue(self, value: int) -> None:  # noqa: N802 (Qt API)
        try:
            v = int(round(float(value)))
        except (TypeError, ValueError):
            v = 0
        super().setValue(max(EQ_MIN_DB, min(EQ_MAX_DB, v)))

    # ---------------------------------------------------------- geometry

    def _work_top(self) -> float:
        return float(self.TRACK_MARGIN)

    def _work_bottom(self) -> float:
        return float(max(self.TRACK_MARGIN + 1.0, self.height() - self.TRACK_MARGIN))

    def value_to_y(self, value: float) -> float:
        """Vertical center coordinate for a dB value (+12 at top, -12 at bottom)."""
        v = max(float(self.minimum()), min(float(self.maximum()), float(value)))
        ratio = (v - float(self.minimum())) / max(1.0, float(self.maximum() - self.minimum()))
        top = self._work_top()
        bottom = self._work_bottom()
        return bottom - ratio * (bottom - top)

    def zero_y(self) -> float:
        return self.value_to_y(0.0)

    def _value_at_y(self, y: float) -> int:
        top = self._work_top()
        bottom = self._work_bottom()
        span = max(1.0, bottom - top)
        ratio = (bottom - float(y)) / span
        ratio = max(0.0, min(1.0, ratio))
        value = self.minimum() + ratio * (self.maximum() - self.minimum())
        return max(self.minimum(), min(self.maximum(), int(round(value))))

    def _handle_center(self) -> tuple[float, float]:
        cx = self.width() / 2.0
        cy = self.value_to_y(float(self.value()))
        return cx, cy

    # ----------------------------------------------------------- painting

    def _is_hot(self) -> bool:
        return bool(self._hovered or self.isSliderDown())

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        cx = self.width() / 2.0
        top = self._work_top()
        bottom = self._work_bottom()

        # Neutral full-height track (thin 6px round-ended groove).
        track_rect = QRectF(cx - self.TRACK_WIDTH / 2.0, top, self.TRACK_WIDTH, bottom - top)
        painter.setBrush(QColor(PALETTE.get("track_inactive", "#3A3D42")))
        painter.drawRoundedRect(track_rect, self.TRACK_WIDTH / 2.0, self.TRACK_WIDTH / 2.0)

        zero = self.zero_y()
        _hx, handle_y = self._handle_center()
        active_color = QColor(PALETTE["accent_hover"] if self._is_hot() else PALETTE["accent"])
        painter.setBrush(active_color)

        # Active segment strictly from 0 dB to the handle, with a small gap
        # around the pill so the horizontal zero marker stays readable.
        gap = self.HANDLE_HEIGHT / 2.0 + self.HANDLE_GAP
        value = int(self.value())
        if value > 0:
            seg_top = handle_y + gap
            seg_bottom = zero
        elif value < 0:
            seg_top = zero
            seg_bottom = handle_y - gap
        else:
            seg_top = seg_bottom = zero
        seg_h = seg_bottom - seg_top
        if seg_h >= 1.0:
            radius = min(self.TRACK_WIDTH / 2.0, seg_h / 2.0)
            painter.drawRoundedRect(
                QRectF(cx - self.TRACK_WIDTH / 2.0, seg_top, self.TRACK_WIDTH, seg_h),
                radius,
                radius,
            )

        # Compact horizontal pill handle: light idle, accent on hover/drag.
        handle_color = QColor(PALETTE["accent_hover"] if self._is_hot() else PALETTE["text"])
        painter.setBrush(handle_color)
        handle_rect = QRectF(
            cx - self.HANDLE_WIDTH / 2.0,
            handle_y - self.HANDLE_HEIGHT / 2.0,
            self.HANDLE_WIDTH,
            self.HANDLE_HEIGHT,
        )
        radius = min(self.HANDLE_HEIGHT / 2.0, self.HANDLE_WIDTH / 2.0)
        painter.drawRoundedRect(handle_rect, radius, radius)
        painter.end()

    # ------------------------------------------------------------ input

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            self._hovered = True
            self.setSliderDown(True)
            self.setValue(self._value_at_y(event.position().y()))
            self.sliderMoved.emit(self.value())
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if (event.buttons() & Qt.MouseButton.LeftButton) and self.isSliderDown():
            self.setValue(self._value_at_y(event.position().y()))
            self.sliderMoved.emit(self.value())
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self.setSliderDown(False)
            self.sliderReleased.emit()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt API)
        delta = event.angleDelta().y() or event.angleDelta().x()
        if not delta:
            event.ignore()
            return
        step = 1 if delta > 0 else -1
        self.setValue(self.value() + step)
        event.accept()


class EqBandsRow(QWidget):
    """Container for the 10 band columns with a 1px 0 dB guide line behind them."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("EqBandsRow")
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(EQ_COLUMN_WIDTH * EQ_BAND_COUNT + EQ_COLUMN_SPACING * (EQ_BAND_COUNT - 1))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._sliders: list[EqBandSlider] = []

    def set_sliders(self, sliders: list[EqBandSlider]) -> None:
        self._sliders = list(sliders)
        self.update()

    def zero_line_y(self) -> int:
        if not self._sliders:
            return self.height() // 2
        first = self._sliders[0]
        y = first.mapTo(self, QPoint(0, 0)).y()
        return int(round(y + first.zero_y()))

    def zero_line_color(self) -> QColor:
        color = QColor(PALETTE.get("border", "#333333"))
        color.setAlpha(110)
        return color

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        if not self._sliders:
            return
        first = self._sliders[0]
        last = self._sliders[-1]
        x1 = first.mapTo(self, QPoint(0, 0)).x()
        x2 = last.mapTo(self, QPoint(last.width(), 0)).x()
        y = self.zero_line_y()
        painter = QPainter(self)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.zero_line_color())
        painter.drawRect(QRect(int(x1), int(y), max(1, int(x2 - x1)), 1))
        painter.end()


class EqualizerPopup(QFrame):
    """Theme-aware floating equalizer card positioned above the player island."""

    state_changed = Signal(bool, str, object)  # enabled, preset_id, bands list[int]
    visibility_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("EqualizerPopup")
        # A plain child overlay inside the main window, never a Qt.Popup window:
        # that keeps every click/selection in the card and combo list alive.
        self.setWindowFlags(Qt.WindowType.Widget)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFixedWidth(EQ_POPUP_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._anchor: QWidget | None = None
        self._updating = False
        self._enabled = False
        self._preset_id = DEFAULT_PRESET_ID
        self._bands = [0] * EQ_BAND_COUNT
        self._user_presets: list[dict] = []
        self._filter_installed = False
        # True while a band slider is grabbed/dragged, so a stray press can
        # never dismiss the card during a drag that ends outside its bounds.
        self._slider_drag_active = False

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        self.title_label = QLabel(t("eq.title"))
        self.title_label.setObjectName("MixSettingsTitle")
        header.addWidget(self.title_label)
        header.addStretch(1)

        self.enabled_checkbox = QCheckBox(t("eq.enabled"))
        self.enabled_checkbox.setObjectName("SettingsCheckBox")
        self.enabled_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.enabled_checkbox.toggled.connect(self._on_enabled_toggled)
        header.addWidget(self.enabled_checkbox, 0)

        self.reset_btn = QPushButton(t("eq.reset"))
        self.reset_btn.setObjectName("ToolButton")
        self.reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_btn.setMinimumHeight(32)
        self.reset_btn.clicked.connect(self.reset)
        header.addWidget(self.reset_btn, 0)
        root.addLayout(header)

        preset_row = QHBoxLayout()
        preset_row.setContentsMargins(0, 0, 0, 0)
        preset_row.setSpacing(10)
        self.preset_label = QLabel(t("eq.preset"))
        self.preset_label.setObjectName("SettingsPrimaryText")
        preset_row.addWidget(self.preset_label, 0)
        self.preset_combo = QComboBox()
        self.preset_combo.setObjectName("EqPresetCombo")
        self.preset_combo.setMinimumWidth(220)
        self.preset_combo.setMinimumHeight(30)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_index_changed)
        preset_row.addWidget(self.preset_combo, 0)
        preset_row.addStretch(1)
        root.addLayout(preset_row)
        self._populate_presets()

        self.bands_row = EqBandsRow(self)
        bands_row = QHBoxLayout(self.bands_row)
        bands_row.setContentsMargins(0, 0, 0, 0)
        bands_row.setSpacing(EQ_COLUMN_SPACING)
        self.band_sliders: list[EqBandSlider] = []
        self.band_value_labels: list[QLabel] = []
        self.band_labels: list[QLabel] = []
        for idx, freq_label in enumerate(EQ_FREQ_LABELS):
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(5)
            val_lbl = QLabel(format_gain(0))
            val_lbl.setObjectName("SettingsValueText")
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            val_lbl.setFixedWidth(EQ_COLUMN_WIDTH)
            val_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            col.addWidget(val_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

            slider = EqBandSlider(self.bands_row)
            slider.setValue(0)
            slider.valueChanged.connect(lambda value, i=idx: self._on_slider_changed(i, value))
            slider.sliderPressed.connect(self._on_slider_pressed)
            slider.sliderReleased.connect(self._on_slider_released)
            col.addWidget(slider, 0, Qt.AlignmentFlag.AlignHCenter)

            freq_lbl = QLabel(freq_label)
            freq_lbl.setObjectName("Muted")
            freq_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            freq_lbl.setFixedWidth(EQ_COLUMN_WIDTH)
            freq_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            col.addWidget(freq_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

            bands_row.addLayout(col, 0)
            self.band_sliders.append(slider)
            self.band_value_labels.append(val_lbl)
            self.band_labels.append(freq_lbl)
        self.bands_row.set_sliders(self.band_sliders)
        root.addWidget(self.bands_row)
        self.hide()

    # ------------------------------------------------------------------ state

    def state(self) -> tuple[bool, str, list[int]]:
        return bool(self._enabled), str(self._preset_id), list(self._bands)

    def set_user_presets(self, presets: object) -> None:
        """Update the saved custom presets listed in the preset combo."""
        normalized = normalize_user_presets(presets)
        if normalized == self._user_presets:
            return
        self._user_presets = normalized
        self._populate_presets()

    def set_state(
        self,
        enabled: bool,
        preset: str,
        bands: list[int] | tuple[int, ...] | None,
        *,
        emit: bool = False,
    ) -> None:
        self._updating = True
        try:
            self._enabled = bool(enabled)
            self.enabled_checkbox.blockSignals(True)
            self.enabled_checkbox.setChecked(self._enabled)
            self.enabled_checkbox.blockSignals(False)

            normalized_preset = normalize_preset(preset, user_presets=self._user_presets)
            if bands is None:
                if normalized_preset == CUSTOM_PRESET_ID:
                    normalized = [0] * EQ_BAND_COUNT
                else:
                    normalized = bands_for_preset(normalized_preset, user_presets=self._user_presets)
            else:
                normalized = normalize_bands(bands)
            self._bands = normalized
            self._preset_id = normalized_preset
            self._set_combo_preset(normalized_preset)
            for i, slider in enumerate(self.band_sliders):
                slider.blockSignals(True)
                slider.setValue(self._bands[i])
                slider.blockSignals(False)
                self.band_value_labels[i].setText(format_gain(self._bands[i]))
        finally:
            self._updating = False
        if emit:
            self._emit_state()

    def _emit_state(self) -> None:
        self.state_changed.emit(bool(self._enabled), str(self._preset_id), list(self._bands))

    def _is_known_preset(self, preset_id: str) -> bool:
        return (
            preset_id in EQ_PRESET_ORDER
            or user_preset_by_id(self._user_presets, preset_id) is not None
        )

    def _populate_presets(self) -> None:
        self._updating = True
        try:
            self.preset_combo.blockSignals(True)
            self.preset_combo.clear()
            for pid in EQ_PRESET_ORDER:
                self.preset_combo.addItem(t(f"eq.preset.{pid}"), pid)
            for preset in self._user_presets:
                self.preset_combo.addItem(str(preset["name"]), str(preset["id"]))
            self._set_combo_preset(self._preset_id)
            self.preset_combo.blockSignals(False)
        finally:
            self._updating = False

    def _set_combo_preset(self, preset_id: str) -> None:
        idx = self.preset_combo.findData(preset_id)
        if idx < 0:
            idx = self.preset_combo.findData(DEFAULT_PRESET_ID)
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentIndex(max(0, idx))
        self.preset_combo.blockSignals(False)

    def _on_enabled_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        self._enabled = bool(checked)
        self._emit_state()

    def _on_preset_index_changed(self, _index: int) -> None:
        if self._updating:
            return
        pid = str(self.preset_combo.currentData() or DEFAULT_PRESET_ID)
        if not self._is_known_preset(pid):
            pid = DEFAULT_PRESET_ID
        self._preset_id = pid
        if pid != CUSTOM_PRESET_ID:
            self._bands = bands_for_preset(pid, user_presets=self._user_presets)
        self._updating = True
        try:
            for i, slider in enumerate(self.band_sliders):
                slider.blockSignals(True)
                slider.setValue(self._bands[i])
                slider.blockSignals(False)
                self.band_value_labels[i].setText(format_gain(self._bands[i]))
        finally:
            self._updating = False
        self._emit_state()

    def _on_slider_changed(self, index: int, value: int) -> None:
        if self._updating or not (0 <= index < EQ_BAND_COUNT):
            return
        self._bands[index] = max(EQ_MIN_DB, min(EQ_MAX_DB, int(value)))
        self.band_value_labels[index].setText(format_gain(self._bands[index]))
        # Any manual band adjustment switches the preset to Custom.
        self._preset_id = CUSTOM_PRESET_ID
        self._set_combo_preset(CUSTOM_PRESET_ID)
        self._emit_state()

    def reset(self) -> None:
        self.set_state(self._enabled, DEFAULT_PRESET_ID, [0] * EQ_BAND_COUNT, emit=True)

    def set_bands(self, bands: list[int] | tuple[int, ...]) -> None:
        self.set_state(self._enabled, CUSTOM_PRESET_ID, list(bands), emit=True)

    def refresh_language(self) -> None:
        self.title_label.setText(t("eq.title"))
        self.enabled_checkbox.setText(t("eq.enabled"))
        self.reset_btn.setText(t("eq.reset"))
        self.preset_label.setText(t("eq.preset"))
        self._populate_presets()
        self.update()

    def refresh_theme(self) -> None:
        self.update()

    # -------------------------------------------------------------- placement

    def open_above(self, anchor: QWidget) -> None:
        self._anchor = anchor
        parent = self.parentWidget()
        if parent is None:
            self.show()
            return
        self.adjustSize()
        anchor_top_left = anchor.mapTo(parent, QPoint(0, 0))
        anchor_right = anchor_top_left.x() + anchor.width()
        x = anchor_right - self.width()
        y = anchor_top_left.y() - self.height() - 10
        margin = 10
        x = max(margin, min(max(margin, parent.width() - self.width() - margin), x))
        y = max(margin, y)
        self.move(x, y)
        self.show()
        self.raise_()

    def toggle_above(self, anchor: QWidget) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.open_above(anchor)

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        app = QApplication.instance()
        if app is not None and not self._filter_installed:
            app.installEventFilter(self)
            self._filter_installed = True
        self.visibility_changed.emit(True)

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        app = QApplication.instance()
        if app is not None and self._filter_installed:
            app.removeEventFilter(self)
            self._filter_installed = False
        self.visibility_changed.emit(False)
        super().hideEvent(event)

    def _on_slider_pressed(self) -> None:
        self._slider_drag_active = True

    def _on_slider_released(self) -> None:
        self._slider_drag_active = False

    @staticmethod
    def _global_rect(widget: QWidget) -> QRect:
        rect = widget.rect()
        return QRect(widget.mapToGlobal(rect.topLeft()), rect.size())

    @staticmethod
    def _is_descendant_of(obj, ancestor: QWidget | None) -> bool:
        if ancestor is None or not isinstance(obj, QWidget):
            return False
        try:
            return obj is ancestor or ancestor.isAncestorOf(obj)
        except Exception:
            return False

    def _combo_popup_windows(self) -> list[QWidget]:
        windows: list[QWidget] = []
        combo_window: QWidget | None = None
        try:
            combo_window = self.preset_combo.view().window()
            if combo_window is not self and combo_window not in windows:
                windows.append(combo_window)
        except Exception:
            combo_window = None
        try:
            active = QApplication.activePopupWidget()
            if active is not None:
                active_window = active.window()
                owned_by_combo = active_window is combo_window
                if not owned_by_combo:
                    try:
                        owned_by_combo = active_window.isAncestorOf(self.preset_combo.view())
                    except Exception:
                        owned_by_combo = False
                if owned_by_combo and active_window is not self and active_window not in windows:
                    windows.append(active_window)
        except Exception:
            pass
        return windows

    def _combo_popup_open(self) -> bool:
        for window in self._combo_popup_windows():
            try:
                if window.isVisible():
                    return True
            except Exception:
                continue
        return False

    def _is_combo_popup_event(self, obj, global_pos: QPoint) -> bool:
        """True for clicks inside the QComboBox drop-down (separate window)."""
        for window in self._combo_popup_windows():
            try:
                # Use real screen coordinates: while a Qt.Popup drop-down grabs
                # the mouse, a click outside its window may still be delivered
                # to the popup container. Such an outside click must dismiss
                # the card, while clicks on list items/scrollbars are inside.
                if window.isVisible() and self._global_rect(window).contains(global_pos):
                    return True
            except Exception:
                continue
        return False

    def _is_inside_card(self, global_pos: QPoint, obj=None) -> bool:
        if self._is_descendant_of(obj, self):
            return True
        try:
            return self._global_rect(self).contains(global_pos)
        except Exception:
            return False

    def _is_anchor_event(self, global_pos: QPoint, obj=None) -> bool:
        anchor = self._anchor
        if anchor is None:
            return False
        if self._is_descendant_of(obj, anchor):
            return True
        try:
            return self._global_rect(anchor).contains(global_pos)
        except Exception:
            return False

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt API)
        if not self.isVisible():
            return False
        etype = event.type()
        if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            # Esc closes only the combo drop-down while it is open; a second Esc
            # (or Esc with the list closed) dismisses the equalizer card.
            if self._combo_popup_open():
                self.preset_combo.hidePopup()
                return True
            self.hide()
            return True
        if etype != QEvent.Type.MouseButtonPress:
            # Never dismiss on mouse move/release: dragging a band slider may
            # legitimately travel outside the card frame before release.
            return False
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        if self._slider_drag_active:
            return False
        gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
        if self._is_inside_card(gp, obj):
            return False
        if self._is_combo_popup_event(obj, gp):
            return False
        if self._is_anchor_event(gp, obj):
            # The equalizer button owns its own toggle; let its click through.
            return False
        # Deliberate left click on empty space outside card/list/button.
        self.hide()
        return False
