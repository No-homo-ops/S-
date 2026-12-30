"""Embedded Equalizer settings card: preset chips and an interactive EQ curve."""
from __future__ import annotations

import logging
from typing import Iterable

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.equalizer import (
    CUSTOM_PRESET_ID,
    DEFAULT_PRESET_ID,
    EQ_BAND_COUNT,
    EQ_CHART_FREQ_LABELS,
    EQ_CHIP_PRESET_IDS,
    EQ_MAX_DB,
    EQ_MIN_DB,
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

GRID_LEVELS: tuple[int, ...] = (12, 6, 0, -6, -12)
HANDLE_FILL = "#F2F4F7"


def _color(name: str, *, alpha: int | None = None) -> QColor:
    color = QColor(PALETTE.get(name, name))
    if not color.isValid():
        color = QColor("#888888")
    if alpha is not None:
        color.setAlpha(max(0, min(255, int(alpha))))
    return color


def _chip_label_key(preset_id: str) -> str:
    if preset_id == "flat":
        return "eq.chip.flat"
    if preset_id == "vocal":
        return "eq.chip.vocal"
    return f"eq.preset.{preset_id}"


class EqualizerCurveWidget(QWidget):
    """Custom-painted 10-band response curve with mouse editing."""

    bands_changed = Signal(object)  # list[int] of 10 gains

    LEFT_MARGIN = 46.0
    RIGHT_MARGIN = 42.0
    TOP_MARGIN = 30.0
    BOTTOM_MARGIN = 44.0
    HANDLE_RADIUS = 7.0
    COLUMN_WIDTH = 6.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("EqualizerCurve")
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setMinimumSize(360, 236)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(236)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self._bands: list[int] = [0] * EQ_BAND_COUNT
        self._dragging_index = -1
        self._hover_index = -1
        # Cached fonts: paintEvent must not allocate QFont objects per frame.
        self._grid_font = QFont(self.font())
        self._grid_font.setPixelSize(10)
        self._freq_font = QFont(self.font())
        self._freq_font.setPixelSize(10)
        self._value_font = QFont(self.font())
        self._value_font.setPixelSize(11)
        self._value_font.setWeight(QFont.Weight.DemiBold)

    # --------------------------------------------------------------- state

    def bands(self) -> list[int]:
        return list(self._bands)

    def set_bands(self, bands: Iterable[object] | None) -> None:
        self._bands = normalize_bands(bands)
        self.update()

    def refresh_theme(self) -> None:
        self.update()

    # ------------------------------------------------------------ geometry

    def plot_rect(self) -> QRectF:
        w = float(max(1, self.width()))
        h = float(max(1, self.height()))
        left = self.LEFT_MARGIN
        right = max(left + 40.0, w - self.RIGHT_MARGIN)
        top = self.TOP_MARGIN
        bottom = max(top + 40.0, h - self.BOTTOM_MARGIN)
        return QRectF(left, top, right - left, bottom - top)

    def band_x(self, index: int) -> float:
        rect = self.plot_rect()
        if EQ_BAND_COUNT <= 1:
            return rect.center().x()
        i = max(0, min(EQ_BAND_COUNT - 1, int(index)))
        return rect.left() + rect.width() * (i / float(EQ_BAND_COUNT - 1))

    def value_to_y(self, gain: float) -> float:
        rect = self.plot_rect()
        zero = rect.center().y()
        ratio = max(float(EQ_MIN_DB), min(float(EQ_MAX_DB), float(gain))) / float(EQ_MAX_DB)
        return zero - ratio * rect.height() / 2.0

    def y_to_value(self, y: float) -> int:
        rect = self.plot_rect()
        zero = rect.center().y()
        ratio = (zero - float(y)) / max(1.0, rect.height() / 2.0)
        value = int(round(ratio * EQ_MAX_DB))
        return max(EQ_MIN_DB, min(EQ_MAX_DB, value))

    def band_at_x(self, x: float) -> int:
        rect = self.plot_rect()
        left = rect.left()
        right = rect.right()
        if x < left - 18.0 or x > right + 18.0:
            return -1
        step = rect.width() / float(EQ_BAND_COUNT - 1)
        idx = int(round((float(x) - left) / max(1.0, step)))
        return max(0, min(EQ_BAND_COUNT - 1, idx))

    def _band_at_pos(self, pos: QPointF) -> int:
        rect = self.plot_rect()
        if pos.y() < rect.top() - 14.0 or pos.y() > rect.bottom() + 22.0:
            return -1
        return self.band_at_x(pos.x())

    # -------------------------------------------------------------- painting

    def _build_curve_paths(self, points: list[tuple[float, float]]) -> tuple[QPainterPath, QPainterPath]:
        curve = QPainterPath()
        fill = QPainterPath()
        rect = self.plot_rect()
        zero_y = rect.center().y()
        if not points:
            return curve, fill
        curve.moveTo(points[0][0], points[0][1])
        fill.moveTo(points[0][0], zero_y)
        fill.lineTo(points[0][0], points[0][1])
        top = rect.top()
        bottom = rect.bottom()
        for i in range(len(points) - 1):
            p0 = points[i - 1] if i > 0 else points[i]
            p1 = points[i]
            p2 = points[i + 1]
            p3 = points[i + 2] if i + 2 < len(points) else p2
            dx = p2[0] - p1[0]
            m1 = (p2[1] - p0[1]) / (p2[0] - p0[0]) if abs(p2[0] - p0[0]) > 1e-6 else 0.0
            m2 = (p3[1] - p1[1]) / (p3[0] - p1[0]) if abs(p3[0] - p1[0]) > 1e-6 else 0.0
            c1 = QPointF(p1[0] + dx / 3.0, max(top, min(bottom, p1[1] + m1 * dx / 3.0)))
            c2 = QPointF(p2[0] - dx / 3.0, max(top, min(bottom, p2[1] - m2 * dx / 3.0)))
            end = QPointF(p2[0], p2[1])
            curve.cubicTo(c1, c2, end)
            fill.cubicTo(c1, c2, end)
        fill.lineTo(points[-1][0], zero_y)
        fill.closeSubpath()
        return curve, fill

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        rect = self.plot_rect()
        zero_y = rect.center().y()
        bands = normalize_bands(self._bands)
        accent = _color("accent")

        # Subtle 1px aligned grid: +12, +6, 0 (stronger), -6, -12 dB.
        painter.setFont(self._grid_font)
        for level in GRID_LEVELS:
            y = self.value_to_y(level)
            y_snap = (round(y * dpr) + 0.5) / dpr
            is_zero = level == 0
            color = _color("border", alpha=175 if is_zero else 76)
            pen = QPen(color, 1.15 if is_zero else 1.0)
            pen.setStyle(Qt.PenStyle.CustomDashLine if is_zero else Qt.PenStyle.DashLine)
            if is_zero:
                pen.setDashPattern([5.0, 3.0])
            painter.setPen(pen)
            painter.drawLine(QPointF(rect.left(), y_snap), QPointF(rect.right(), y_snap))
            painter.setPen(_color("muted_alt"))
            label_rect = QRectF(2.0, y_snap - 8.0, self.LEFT_MARGIN - 10.0, 16.0)
            painter.drawText(label_rect, int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), format_gain(level))

        # Thin round-capped vertical guides for each frequency column.
        guide_pen = QPen(_color("border", alpha=90), 2.0)
        guide_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(guide_pen)
        xs = [self.band_x(i) for i in range(EQ_BAND_COUNT)]
        for x in xs:
            painter.drawLine(QPointF(x, rect.top() + 1.5), QPointF(x, rect.bottom() - 1.5))

        # Frequency captions with units below each guide.
        painter.setFont(self._freq_font)
        painter.setPen(_color("muted_alt"))
        unit = t("eq.hz")
        for x, freq_label in zip(xs, EQ_CHART_FREQ_LABELS):
            cap_rect = QRectF(x - 34.0, rect.bottom() + 10.0, 68.0, 16.0)
            painter.drawText(cap_rect, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop), f"{freq_label} {unit}")

        # Points and cubic spline through all 10 bands.
        points = [(xs[i], self.value_to_y(bands[i])) for i in range(EQ_BAND_COUNT)]
        curve_path, fill_path = self._build_curve_paths(points)

        # Soft accent tint between the curve and the 0 dB baseline.
        fill_color = QColor(accent)
        fill_color.setAlpha(55)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill_color)
        painter.drawPath(fill_path)

        # Dense rounded accent columns from 0 dB to every point.
        painter.setBrush(accent)
        for (x, y), gain in zip(points, bands):
            if gain == 0:
                continue
            top_y = min(y, zero_y)
            height = abs(zero_y - y)
            if height < 0.5:
                continue
            col_rect = QRectF(x - self.COLUMN_WIDTH / 2.0, top_y, self.COLUMN_WIDTH, height)
            radius = min(self.COLUMN_WIDTH / 2.0, height / 2.0)
            painter.drawRoundedRect(col_rect, radius, radius)

        # Smooth 2.5px accent curve on top of the fill.
        curve_pen = QPen(accent, 2.5)
        curve_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        curve_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(curve_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(curve_path)

        # Circular handles: light center, 2.5px accent outline.
        for i, (x, y) in enumerate(points):
            hot = (i == self._dragging_index or i == self._hover_index)
            outline = _color("accent_hover" if hot else "accent")
            outline_pen = QPen(outline, 2.5)
            painter.setPen(outline_pen)
            painter.setBrush(QColor(HANDLE_FILL))
            r = self.HANDLE_RADIUS
            painter.drawEllipse(QRectF(x - r, y - r, r * 2.0, r * 2.0))

        # Compact gain values right above every handle.
        painter.setFont(self._value_font)
        painter.setPen(_color("text"))
        for (x, y), gain in zip(points, bands):
            val_rect = QRectF(x - 24.0, y - 21.0, 48.0, 14.0)
            painter.drawText(val_rect, int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter), format_gain(gain))

        painter.end()

    # ---------------------------------------------------------------- input

    def _apply_band(self, index: int, value: int) -> bool:
        if not (0 <= index < EQ_BAND_COUNT):
            return False
        gain = max(EQ_MIN_DB, min(EQ_MAX_DB, int(value)))
        if self._bands[index] == gain:
            return False
        self._bands[index] = gain
        self.update()
        self.bands_changed.emit(list(self._bands))
        return True

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self._band_at_pos(event.position())
            if idx >= 0:
                self._dragging_index = idx
                self._hover_index = idx
                self._apply_band(idx, self.y_to_value(event.position().y()))
                self.update()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if self._dragging_index >= 0 and (event.buttons() & Qt.MouseButton.LeftButton):
            self._apply_band(self._dragging_index, self.y_to_value(event.position().y()))
            self.update()
            event.accept()
            return
        idx = self._band_at_pos(event.position())
        if idx != self._hover_index:
            self._hover_index = idx
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self._dragging_index >= 0:
            self._dragging_index = -1
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self._band_at_pos(event.position())
            if idx >= 0:
                self._dragging_index = -1
                self._apply_band(idx, 0)
                self.update()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt API)
        # Do not intercept the wheel: Settings page keeps scrolling naturally.
        event.ignore()

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hover_index = -1
        self.update()
        super().leaveEvent(event)


class EqualizerCard(QFrame):
    """Embedded equalizer card for Settings → General."""

    state_changed = Signal(bool, str, object)  # enabled, preset_id, bands list[int]
    preset_save_requested = Signal(str, object)  # name, bands list[int]
    preset_delete_requested = Signal(str)  # user preset id

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("EqualizerSettingsCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._updating = False
        self._enabled = False
        self._preset_id = DEFAULT_PRESET_ID
        self._bands: list[int] = [0] * EQ_BAND_COUNT
        self._user_presets: list[dict] = []
        self._save_row_open = False
        self.preset_chips: dict[str, QPushButton] = {}
        self._user_chip_ids: set[str] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)
        self.title_label = QLabel(t("eq.title"))
        self.title_label.setObjectName("SettingsCardTitle")
        header.addWidget(self.title_label)
        header.addStretch(1)
        self.enabled_checkbox = QCheckBox(t("eq.enabled"))
        self.enabled_checkbox.setObjectName("SettingsCheckBox")
        self.enabled_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.enabled_checkbox.toggled.connect(self._on_enabled_toggled)
        header.addWidget(self.enabled_checkbox, 0)
        root.addLayout(header)

        chips_row = QHBoxLayout()
        chips_row.setContentsMargins(0, 0, 0, 0)
        chips_row.setSpacing(8)
        self.preset_scroll = QScrollArea()
        self.preset_scroll.setObjectName("EqChipsScroll")
        self.preset_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.preset_scroll.setWidgetResizable(True)
        self.preset_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.preset_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.preset_scroll.setFixedHeight(42)
        self.preset_scroll.setMinimumWidth(0)
        self.chips_content = QWidget()
        self.chips_content.setObjectName("EqChipsContent")
        self.chips_layout = QHBoxLayout(self.chips_content)
        self.chips_layout.setContentsMargins(0, 0, 0, 0)
        self.chips_layout.setSpacing(6)
        self.preset_scroll.setWidget(self.chips_content)
        chips_row.addWidget(self.preset_scroll, 1)

        self.save_preset_btn = QPushButton("+ " + t("eq.save_preset"))
        self.save_preset_btn.setObjectName("EqSavePresetButton")
        self.save_preset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_preset_btn.setMinimumHeight(28)
        self.save_preset_btn.clicked.connect(self._toggle_save_row)
        chips_row.addWidget(self.save_preset_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(chips_row)

        self.save_controls = QWidget()
        self.save_controls.setObjectName("EqSaveRow")
        save_row = QHBoxLayout(self.save_controls)
        save_row.setContentsMargins(0, 0, 0, 0)
        save_row.setSpacing(6)
        self.preset_name_edit = QLineEdit()
        self.preset_name_edit.setObjectName("EqPresetNameEdit")
        self.preset_name_edit.setMaxLength(24)
        self.preset_name_edit.setPlaceholderText(t("eq.save.name_placeholder"))
        self.preset_name_edit.setClearButtonEnabled(True)
        self.preset_name_edit.returnPressed.connect(self._submit_save_preset)
        save_row.addWidget(self.preset_name_edit, 1)
        self.save_confirm_btn = QPushButton(t("eq.save_preset"))
        self.save_confirm_btn.setObjectName("EqSavePresetButton")
        self.save_confirm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_confirm_btn.setMinimumHeight(28)
        self.save_confirm_btn.clicked.connect(self._submit_save_preset)
        save_row.addWidget(self.save_confirm_btn, 0)
        self.save_cancel_btn = QPushButton(t("eq.cancel"))
        self.save_cancel_btn.setObjectName("ToolButton")
        self.save_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_cancel_btn.clicked.connect(self._close_save_row)
        save_row.addWidget(self.save_cancel_btn, 0)
        self.save_controls.setVisible(False)
        root.addWidget(self.save_controls)

        self.chart = EqualizerCurveWidget(self)
        self.chart.bands_changed.connect(self._on_chart_bands_changed)
        root.addWidget(self.chart)

        self._rebuild_chips()

    # --------------------------------------------------------------- state

    def state(self) -> tuple[bool, str, list[int]]:
        return bool(self._enabled), str(self._preset_id), list(self._bands)

    def set_user_presets(self, presets: Iterable[dict] | None) -> None:
        normalized = normalize_user_presets(list(presets or []))
        if normalized == self._user_presets:
            self._update_chip_checks()
            return
        self._user_presets = normalized
        self._rebuild_chips()

    def set_state(
        self,
        enabled: bool,
        preset: str,
        bands: Iterable[object] | None,
        *,
        emit: bool = False,
    ) -> None:
        normalized_preset = normalize_preset(preset, user_presets=self._user_presets)
        if bands is None:
            if normalized_preset == CUSTOM_PRESET_ID:
                normalized_bands = [0] * EQ_BAND_COUNT
            else:
                normalized_bands = bands_for_preset(normalized_preset, user_presets=self._user_presets)
        else:
            normalized_bands = normalize_bands(bands)
        self._updating = True
        try:
            self._enabled = bool(enabled)
            self.enabled_checkbox.blockSignals(True)
            self.enabled_checkbox.setChecked(self._enabled)
            self.enabled_checkbox.blockSignals(False)
            self._preset_id = normalized_preset
            self._bands = normalized_bands
            self._update_chip_checks()
            self.chart.set_bands(self._bands)
        finally:
            self._updating = False
        if emit:
            self._emit_state()

    def _emit_state(self) -> None:
        self.state_changed.emit(bool(self._enabled), str(self._preset_id), list(self._bands))

    # --------------------------------------------------------------- chips

    def _rebuild_chips(self) -> None:
        while self.chips_layout.count():
            item = self.chips_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.preset_chips.clear()
        self._user_chip_ids.clear()
        for pid in EQ_CHIP_PRESET_IDS:
            btn = self._make_chip(pid, t(_chip_label_key(pid)), user=False)
            self.chips_layout.addWidget(btn, 0)
            self.preset_chips[pid] = btn
        for preset in self._user_presets:
            pid = str(preset["id"])
            btn = self._make_chip(pid, str(preset["name"]), user=True)
            self.chips_layout.addWidget(btn, 0)
            self.preset_chips[pid] = btn
            self._user_chip_ids.add(pid)
        self.chips_layout.addStretch(1)
        self.chips_layout.invalidate()
        self.chips_content.setMinimumWidth(0)
        self.chips_layout.activate()
        self.chips_content.setMinimumWidth(max(0, self.chips_layout.sizeHint().width()))
        if self.chips_content.width() < self.chips_content.minimumWidth():
            self.chips_content.resize(self.chips_content.minimumWidth(), self.chips_content.height())
        self._update_chip_checks()

    def _make_chip(self, preset_id: str, label: str, *, user: bool) -> QPushButton:
        btn = QPushButton(label)
        btn.setObjectName("EqPresetChip")
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setProperty("eqPresetId", preset_id)
        btn.setProperty("eqUserPreset", bool(user))
        btn.clicked.connect(lambda _checked=False, pid=preset_id: self._on_chip_clicked(pid))
        if user:
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, pid=preset_id, b=btn: self._show_chip_context_menu(pid, pos, b)
            )
        return btn

    def _update_chip_checks(self) -> None:
        for pid, btn in self.preset_chips.items():
            btn.blockSignals(True)
            btn.setChecked(pid == self._preset_id)
            btn.blockSignals(False)

    def _on_chip_clicked(self, preset_id: str) -> None:
        if self._updating:
            return
        if preset_id in self._user_chip_ids:
            found = user_preset_by_id(self._user_presets, preset_id)
            if found is None:
                self._update_chip_checks()
                return
            bands = normalize_bands(found.get("bands"))
        else:
            if preset_id not in EQ_CHIP_PRESET_IDS:
                self._update_chip_checks()
                return
            bands = bands_for_preset(preset_id)
        self._preset_id = preset_id
        self._bands = bands
        self._update_chip_checks()
        self.chart.set_bands(self._bands)
        self._emit_state()

    def _show_chip_context_menu(self, preset_id: str, pos, button: QPushButton) -> None:
        if preset_id not in self._user_chip_ids:
            return
        menu = QMenu(self)
        action = menu.addAction(t("eq.preset.delete"))
        action.triggered.connect(lambda _checked=False, pid=preset_id: self.preset_delete_requested.emit(pid))
        menu.exec(button.mapToGlobal(pos))

    def _toggle_save_row(self) -> None:
        self._save_row_open = not self._save_row_open
        self.save_controls.setVisible(self._save_row_open)
        if self._save_row_open:
            self.preset_name_edit.clear()
            self.preset_name_edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _close_save_row(self) -> None:
        self._save_row_open = False
        self.save_controls.setVisible(False)
        self.preset_name_edit.clear()

    def _submit_save_preset(self) -> None:
        if not self._save_row_open:
            return
        name = self.preset_name_edit.text().strip() or t("eq.save.default_name")
        self.preset_save_requested.emit(name, list(self._bands))
        self._close_save_row()

    # ------------------------------------------------------------- handlers

    def _on_enabled_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        self._enabled = bool(checked)
        self._emit_state()

    def _on_chart_bands_changed(self, bands: object) -> None:
        if self._updating:
            return
        self._bands = normalize_bands(bands if isinstance(bands, (list, tuple)) else [])
        self._preset_id = CUSTOM_PRESET_ID
        self._update_chip_checks()
        self._emit_state()

    # ------------------------------------------------------------ lifecycle

    def refresh_language(self) -> None:
        self.title_label.setText(t("eq.title"))
        self.enabled_checkbox.setText(t("eq.enabled"))
        self.save_preset_btn.setText("+ " + t("eq.save_preset"))
        self.preset_name_edit.setPlaceholderText(t("eq.save.name_placeholder"))
        self.save_confirm_btn.setText(t("eq.save_preset"))
        self.save_cancel_btn.setText(t("eq.cancel"))
        self._rebuild_chips()
        self.chart.update()

    def refresh_theme(self) -> None:
        self.chart.update()
        for btn in self.preset_chips.values():
            btn.update()
        self.update()
