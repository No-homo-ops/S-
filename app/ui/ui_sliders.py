"""Material 3 Expressive progress & volume sliders (Android 14–16 media style).

Both sliders draw directly via QPainter with Antialiasing and devicePixelRatio
awareness, a vertical pill handle with transparent 6px gaps on both sides, and
preserve the standard QSlider signal/method surface (`value`, `setValue`,
`setRange`, `minimum`, `maximum`, `sliderPressed`, `sliderMoved`,
`sliderReleased`, `valueChanged`).
"""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from app.ui.theme import PALETTE
from app.ui.ui_animations import GOVERNOR, animation_frame_ms


ACTIVE_COLOR = "#2688EB"
ACTIVE_HOVER_COLOR = "#3B96F0"
INACTIVE_TRACK_COLOR = "#3A3D42"
HANDLE_COLOR = "#E1E3E6"
HANDLE_DRAG_COLOR = "#3B96F0"
TOOLTIP_BG_COLOR = "#263547"
TOOLTIP_BORDER_COLOR = "#3B96F0"
TOOLTIP_TEXT_COLOR = "#E1E3E6"

HANDLE_GAP_PX = 6.0
TRACK_THICKNESS_IDLE = 4.0
TRACK_THICKNESS_HOVER = 5.0
HANDLE_WIDTH_IDLE = 4.0
HANDLE_WIDTH_DRAG = 6.0
HANDLE_HEIGHT_IDLE = 16.0
HANDLE_HEIGHT_HOVER = 18.0
HANDLE_HEIGHT_DRAG = 20.0

WAVE_LENGTH_PX = 30.0
WAVE_MAX_AMPLITUDE = 3.5
WAVE_EDGE_FADE_PX = 10.0
WAVE_TIMER_INTERVAL_MS = 17        # legacy fallback; live interval = animation_frame_ms()
WAVE_CYCLES_PER_SEC = 1.4          # smooth Android-like travelling wave
WAVE_COLLAPSE_MS = 220
HOVER_MORPH_MS = 140

# Volume wheel / animation / echo-hold tuning.
VOLUME_STEP_DELTA = 120
VOLUME_STEP_VALUE = 5
VOLUME_ANIM_MS = 110
VOLUME_ECHO_HOLD_MS = 250


def format_ms(ms: int) -> str:
    total = max(0, int(ms) // 1000)
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 <= edge0:
        return 1.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


class _ExpressiveSliderBase(QWidget):
    """Shared geometry, pill handle, hover/drag morphing and QSlider-compatible API."""

    valueChanged = Signal(int)
    sliderPressed = Signal()
    sliderMoved = Signal(int)
    sliderReleased = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._min = 0
        self._max = 100
        self._value = 0
        self._hovered = False
        self._dragging = False
        self._hover_x: float = -1.0

        self._hover_progress = 0.0   # 0.0 idle -> 1.0 hovered
        self._drag_progress = 0.0    # 0.0 normal -> 1.0 dragging

        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(HOVER_MORPH_MS)
        self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_anim.valueChanged.connect(self._on_hover_anim)

        self._drag_anim = QVariantAnimation(self)
        self._drag_anim.setDuration(HOVER_MORPH_MS)
        self._drag_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._drag_anim.valueChanged.connect(self._on_drag_anim)

        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(26)

    # -------------------------------------------------------- QSlider API surface

    def minimum(self) -> int:
        return self._min

    def maximum(self) -> int:
        return self._max

    def value(self) -> int:
        return self._value

    def isSliderDown(self) -> bool:  # noqa: N802 (Qt API)
        return self._dragging

    def setRange(self, minimum: int, maximum: int) -> None:  # noqa: N802 (Qt API)
        mn = int(minimum)
        mx = max(mn, int(maximum))
        if mn == self._min and mx == self._max:
            return
        self._min = mn
        self._max = mx
        clamped = max(self._min, min(self._max, self._value))
        if clamped != self._value:
            self._value = clamped
            self.valueChanged.emit(self._value)
        self.update()

    def setMinimum(self, minimum: int) -> None:  # noqa: N802 (Qt API)
        self.setRange(minimum, max(int(minimum), self._max))

    def setMaximum(self, maximum: int) -> None:  # noqa: N802 (Qt API)
        self.setRange(min(self._min, int(maximum)), maximum)

    def setValue(self, value: int) -> None:  # noqa: N802 (Qt API)
        v = max(self._min, min(self._max, int(value)))
        if v == self._value:
            return
        self._value = v
        self.valueChanged.emit(self._value)
        self.update()

    # --------------------------------------------------------------- animations

    def _animate_to(self, anim: QVariantAnimation, current: float, target: float, setter) -> None:
        if GOVERNOR.suspended or abs(current - target) < 0.01:
            anim.stop()
            setter(target)
            return
        anim.stop()
        anim.setStartValue(float(current))
        anim.setEndValue(float(target))
        anim.start()

    def _on_hover_anim(self, value) -> None:
        self._hover_progress = float(value)
        self.update()

    def _on_drag_anim(self, value) -> None:
        self._drag_progress = float(value)
        self.update()

    def _set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if self._hovered == hovered:
            return
        self._hovered = hovered
        self._animate_to(
            self._hover_anim,
            self._hover_progress,
            1.0 if hovered else 0.0,
            self._on_hover_anim,
        )

    def _set_dragging(self, dragging: bool) -> None:
        dragging = bool(dragging)
        if self._dragging == dragging:
            return
        self._dragging = dragging
        self._animate_to(
            self._drag_anim,
            self._drag_progress,
            1.0 if dragging else 0.0,
            self._on_drag_anim,
        )
        self._on_drag_state_changed(dragging)

    def _on_drag_state_changed(self, _dragging: bool) -> None:
        pass

    # ----------------------------------------------------------------- geometry

    def _horizontal_padding(self) -> float:
        return 8.0

    def _track_bounds(self) -> tuple[float, float]:
        pad = self._horizontal_padding()
        x0 = pad
        x1 = max(x0 + 1.0, float(self.width()) - pad)
        return x0, x1

    def _ratio(self) -> float:
        span = self._max - self._min
        if span <= 0:
            return 0.0
        return max(0.0, min(1.0, (self._value - self._min) / float(span)))

    def _value_at_x(self, x: float) -> int:
        x0, x1 = self._track_bounds()
        span = self._max - self._min
        if span <= 0 or x1 <= x0:
            return self._min
        t = max(0.0, min(1.0, (x - x0) / (x1 - x0)))
        return int(round(self._min + t * span))

    def _handle_x(self) -> float:
        x0, x1 = self._track_bounds()
        return x0 + self._ratio() * (x1 - x0)

    def _current_track_thickness(self) -> float:
        active_t = max(self._hover_progress, self._drag_progress)
        return TRACK_THICKNESS_IDLE + (TRACK_THICKNESS_HOVER - TRACK_THICKNESS_IDLE) * active_t

    def _current_handle_size(self) -> tuple[float, float]:
        w = HANDLE_WIDTH_IDLE + (HANDLE_WIDTH_DRAG - HANDLE_WIDTH_IDLE) * self._drag_progress
        hover_h = HANDLE_HEIGHT_IDLE + (HANDLE_HEIGHT_HOVER - HANDLE_HEIGHT_IDLE) * self._hover_progress
        h = hover_h + (HANDLE_HEIGHT_DRAG - hover_h) * self._drag_progress
        return w, h

    def refresh_theme(self) -> None:
        self.update()

    def _active_color(self) -> QColor:
        c_idle = QColor(PALETTE["accent"])
        c_hot = QColor(PALETTE["accent_hover"])
        t = max(self._hover_progress, self._drag_progress)
        if t <= 0.001:
            return c_idle
        return QColor(
            int(round(c_idle.red() + (c_hot.red() - c_idle.red()) * t)),
            int(round(c_idle.green() + (c_hot.green() - c_idle.green()) * t)),
            int(round(c_idle.blue() + (c_hot.blue() - c_idle.blue()) * t)),
        )

    def _handle_color(self) -> QColor:
        c_idle = QColor(PALETTE["icon_hover"])
        c_drag = QColor(PALETTE["accent_hover"])
        t = self._drag_progress
        if t <= 0.001:
            return c_idle
        return QColor(
            int(round(c_idle.red() + (c_drag.red() - c_idle.red()) * t)),
            int(round(c_idle.green() + (c_drag.green() - c_idle.green()) * t)),
            int(round(c_idle.blue() + (c_drag.blue() - c_idle.blue()) * t)),
        )

    def _draw_inactive_right(self, painter: QPainter, right_start: float, x1: float, cy: float, thickness: float) -> None:
        if x1 - right_start >= 1.5:
            pen = QPen(QColor(PALETTE["track_inactive"]), thickness)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(QPointF(right_start, cy), QPointF(x1, cy))

    def _draw_handle_pill(self, painter: QPainter, hx: float, cy: float) -> tuple[float, float]:
        hw, hh = self._current_handle_size()
        rect = QRectF(hx - hw / 2.0, cy - hh / 2.0, hw, hh)
        radius = hw / 2.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._handle_color())
        painter.drawRoundedRect(rect, radius, radius)
        return hw, hh

    def _paint_straight_track(self, painter: QPainter) -> None:
        """Paint the shared straight Expressive track + pill handle with 6px gaps."""
        x0, x1 = self._track_bounds()
        cy = float(self.height()) / 2.0
        thickness = self._current_track_thickness()
        hx = self._handle_x()
        hw, _ = self._current_handle_size()

        left_end = hx - hw / 2.0 - HANDLE_GAP_PX
        right_start = hx + hw / 2.0 + HANDLE_GAP_PX

        # Inactive right segment (theme neutral track color, round caps)
        self._draw_inactive_right(painter, max(x0, right_start), x1, cy, thickness)

        # Active left segment (theme accent, hover/drag accent_hover, round caps)
        if left_end - x0 >= 1.2:
            pen = QPen(self._active_color(), thickness)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(QPointF(x0, cy), QPointF(left_end, cy))

        # Vertical pill handle (4x16 idle; 6x20 while dragging; accent on drag)
        self._draw_handle_pill(painter, hx, cy)

    # ------------------------------------------------------------- input events

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hover_x = -1.0
        self._set_hovered(False)
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        pos_x = float(event.position().x())
        self._hover_x = pos_x
        if not self._hovered:
            self._set_hovered(True)
        if self._dragging:
            new_val = self._value_at_x(pos_x)
            if new_val != self._value:
                self._value = new_val
                self._on_interactive_move(new_val)
            self.update()
        else:
            self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            pos_x = float(event.position().x())
            self._hover_x = pos_x
            self._set_dragging(True)
            self.sliderPressed.emit()
            new_val = self._value_at_x(pos_x)
            if new_val != self._value:
                self._value = new_val
            self._on_interactive_move(self._value)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            pos_x = float(event.position().x())
            new_val = self._value_at_x(pos_x)
            if new_val != self._value:
                self._value = new_val
                self._on_interactive_move(new_val)
            self._set_dragging(False)
            self._on_interactive_release(self._value)
            self.sliderReleased.emit()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _on_interactive_move(self, value: int) -> None:
        self.valueChanged.emit(value)
        self.sliderMoved.emit(value)

    def _on_interactive_release(self, _value: int) -> None:
        pass


class WavyProgressSlider(_ExpressiveSliderBase):
    """Material 3 Expressive audio progress slider with animated sine wave.

    - Active left segment is a smooth sine wave (wavelength 30px, amplitude 3.5px)
      that collapses smoothly to 0px (220ms OutCubic) on pause, buffering or drag.
    - First 10px and last 10px before the 6px handle gap use a smoothstep envelope
      (0 -> 1 -> 0) so the wave never terminates abruptly.
    - Wave phase advances via QTimer at native monitor refresh (frame_ms 60..144 Hz,
      ~1.4 cycles/sec) using delta-time ONLY while playing and the window is
      visible/active (stopped on pause, minimize or hide to tray).
    - Visual scrubbing is immediate; `seek_requested` commits on mouse release
      so mpv never stutters during drags. Mouse wheel events are ignored.
    - Hovering displays a floating `mm:ss` badge above the cursor.
    """

    seek_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._playing = False
        self._buffering = False
        self._amplitude = 0.0
        self._phase = 0.0
        self._wavelength = WAVE_LENGTH_PX

        self._amp_anim = QVariantAnimation(self)
        self._amp_anim.setDuration(WAVE_COLLAPSE_MS)
        self._amp_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._amp_anim.valueChanged.connect(self._on_amp_changed)
        self._amp_anim.finished.connect(self._sync_wave_timer)

        self._wave_timer = QTimer(self)
        self._wave_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._wave_timer.setInterval(animation_frame_ms())
        self._wave_timer.timeout.connect(self._tick_wave)
        self._last_wave_tick = 0.0

        # Cached hover badge font (created once, never inside paintEvent).
        self._badge_font = QFont("Segoe UI", 8)
        self._badge_font.setWeight(QFont.Weight.DemiBold)
        self._badge_fm = QFontMetrics(self._badge_font)

        # Vertical room for the wave + 20px pill at the bottom AND the mm:ss hover pill
        # drawn strictly above the handle (never below the track / window edge).
        self.setFixedHeight(44)
        GOVERNOR.suspension_changed.connect(self._on_governor_changed)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        return QSize(260, 44)

    # ------------------------------------------------------------ public state

    @property
    def amplitude(self) -> float:
        return self._amplitude

    @property
    def wave_timer(self) -> QTimer:
        return self._wave_timer

    def is_wave_running(self) -> bool:
        return self._wave_timer.isActive()

    def set_playing(self, playing: bool) -> None:
        playing = bool(playing)
        if self._playing == playing:
            self._sync_wave_timer()
            return
        self._playing = playing
        self._update_target_amplitude()

    def set_buffering(self, buffering: bool) -> None:
        buffering = bool(buffering)
        if self._buffering == buffering:
            return
        self._buffering = buffering
        self._update_target_amplitude()

    def stop_animations(self) -> None:
        """Immediately halt the phase timer (used on hide/minimize/tray)."""
        self._wave_timer.stop()
        self._last_wave_tick = 0.0
        self._amp_anim.stop()
        if not self._playing:
            self._amplitude = 0.0

    # --------------------------------------------------------- wave controller

    def _want_wave(self) -> bool:
        return (
            self._playing
            and not self._buffering
            and not self._dragging
            and self._max > self._min
        )

    def _can_run_timer(self) -> bool:
        if GOVERNOR.suspended or not self.isVisible():
            return False
        win = self.window()
        if win is not None and (not win.isVisible() or win.isMinimized() or win.isHidden()):
            return False
        return self._playing and not self._buffering and not self._dragging and (self._amplitude > 0.02 or self._want_wave())

    def _update_target_amplitude(self) -> None:
        target = WAVE_MAX_AMPLITUDE if self._want_wave() else 0.0
        if GOVERNOR.suspended or not self.isVisible():
            self._amp_anim.stop()
            self._amplitude = target
            self._sync_wave_timer()
            self.update()
            return
        if abs(self._amplitude - target) < 0.02:
            self._amp_anim.stop()
            self._amplitude = target
            self._sync_wave_timer()
            self.update()
            return
        self._amp_anim.stop()
        self._amp_anim.setStartValue(float(self._amplitude))
        self._amp_anim.setEndValue(float(target))
        self._amp_anim.start()
        self._sync_wave_timer()

    def _on_amp_changed(self, value) -> None:
        self._amplitude = float(value)
        self._sync_wave_timer()
        self.update()

    def _sync_wave_timer(self) -> None:
        if self._can_run_timer():
            if not self._wave_timer.isActive():
                frame_ms = animation_frame_ms()
                self._wave_timer.setInterval(frame_ms)
                self._last_wave_tick = time.perf_counter() - frame_ms / 1000.0
                self._wave_timer.start()
        else:
            if self._wave_timer.isActive():
                self._wave_timer.stop()
            self._last_wave_tick = 0.0

    def _tick_wave(self) -> None:
        if not self._can_run_timer():
            self._wave_timer.stop()
            self._last_wave_tick = 0.0
            return
        now = time.perf_counter()
        last = self._last_wave_tick if self._last_wave_tick > 0.0 else (now - self._wave_timer.interval() / 1000.0)
        dt = max(0.0, min(0.1, now - last))
        self._last_wave_tick = now
        self._phase = (self._phase + 2.0 * math.pi * WAVE_CYCLES_PER_SEC * dt) % (2.0 * math.pi)
        self.update()

    def _on_governor_changed(self, suspended: bool) -> None:
        if suspended:
            self._wave_timer.stop()
            self._last_wave_tick = 0.0
            self._amp_anim.stop()
        else:
            self._update_target_amplitude()

    def _on_drag_state_changed(self, _dragging: bool) -> None:
        self._update_target_amplitude()

    def setRange(self, minimum: int, maximum: int) -> None:  # noqa: N802 (Qt API)
        super().setRange(minimum, maximum)
        self._update_target_amplitude()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self._update_target_amplitude()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._wave_timer.stop()
        self._last_wave_tick = 0.0
        super().hideEvent(event)

    # ------------------------------------------------------------- scrubbing

    def _on_interactive_move(self, value: int) -> None:
        # Update time label via sliderMoved without spamming mpv seek on every pixel.
        self.sliderMoved.emit(value)

    def _on_interactive_release(self, value: int) -> None:
        self.valueChanged.emit(value)
        self.seek_requested.emit(int(value))

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt API)
        # Scrubbing is click/drag only: wheel must not change time or seek mpv,
        # and stays available to the parent container.
        event.ignore()

    # ---------------------------------------------------------------- painting

    def _build_wave_path(self, x_start: float, x_end: float, cy: float, amp: float) -> QPainterPath:
        path = QPainterPath()
        length = x_end - x_start
        if length <= 0.5:
            return path
        path.moveTo(x_start, cy)
        if amp <= 0.04 or length < 4.0:
            path.lineTo(x_end, cy)
            return path

        # Sample at ~1.5 logical px (scaled cleanly on HiDPI by vector QPainterPath).
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        step = max(0.8, 1.6 / min(2.0, dpr))
        steps = max(2, int(math.ceil(length / step)))
        dx = length / steps
        fade = min(WAVE_EDGE_FADE_PX, length * 0.45)
        omega = (2.0 * math.pi) / self._wavelength

        for i in range(1, steps + 1):
            x = x_start + i * dx
            dist_left = x - x_start
            dist_right = x_end - x
            env = _smoothstep(0.0, fade, dist_left) * _smoothstep(0.0, fade, dist_right)
            y = cy + amp * env * math.sin(omega * dist_left - self._phase)
            path.lineTo(x, y)
        return path

    def track_center_y(self) -> float:
        """Y coordinate of the progress track / wave centreline inside the widget."""
        return max(22.0, float(self.height()) - 14.0)

    def _hover_badge_geometry(self) -> tuple[QRectF, QFont, str] | None:
        if not (self._hovered or self._dragging) or self._max <= self._min:
            return None
        x0, x1 = self._track_bounds()
        tx = self._handle_x() if self._dragging else self._hover_x
        if tx < x0 - 4 or tx > x1 + 4:
            return None
        tx = max(x0, min(x1, tx))
        ms = self._value if self._dragging else self._value_at_x(tx)
        label = format_ms(ms)

        fm = self._badge_fm
        tw = float(fm.horizontalAdvance(label) + 12)
        th = 16.0
        bx = max(1.0, min(max(1.0, float(self.width()) - tw - 1.0), tx - tw / 2.0))

        # Place strictly above the handle's top edge (and therefore above the track).
        _hw, hh = self._current_handle_size()
        handle_top = self.track_center_y() - hh / 2.0
        by = max(0.0, handle_top - th - 4.0)
        badge_rect = QRectF(bx, by, tw, th)
        return badge_rect, self._badge_font, label

    def hover_badge_rect(self) -> QRectF:
        """Current hover/scrub `mm:ss` badge rect in local widget coordinates (empty if hidden)."""
        geom = self._hover_badge_geometry()
        return QRectF(geom[0]) if geom is not None else QRectF()

    def _draw_hover_time_badge(self, painter: QPainter, _cy: float | None = None) -> None:
        geom = self._hover_badge_geometry()
        if geom is None:
            return
        badge_rect, font, label = geom

        bg = QColor(PALETTE["accent_soft"])
        bg.setAlpha(242)
        painter.setPen(QPen(QColor(PALETTE["accent_hover"]), 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(badge_rect, 5.0, 5.0)

        painter.setFont(font)
        painter.setPen(QColor(PALETTE["text"]))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, label)

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        x0, x1 = self._track_bounds()
        cy = self.track_center_y()
        thickness = self._current_track_thickness()
        hx = self._handle_x()
        hw, _ = self._current_handle_size()

        left_end = hx - hw / 2.0 - HANDLE_GAP_PX
        right_start = hx + hw / 2.0 + HANDLE_GAP_PX

        # 1. Inactive right track (#3A3D42, flat rounded line after 6px gap)
        self._draw_inactive_right(painter, max(x0, right_start), x1, cy, thickness)

        # 2. Active left track (sine wave while playing, smooth straight line when paused/dragging)
        if left_end - x0 >= 1.2:
            wave_path = self._build_wave_path(x0, left_end, cy, self._amplitude)
            pen = QPen(self._active_color(), thickness)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(wave_path)

        # 3. Vertical pill handle with 6px breathing room on both sides
        self._draw_handle_pill(painter, hx, cy)

        # 4. Hover / scrub timestamp badge (`mm:ss`) above cursor
        self._draw_hover_time_badge(painter, cy)
        painter.end()


class ExpressiveVolumeSlider(_ExpressiveSliderBase):
    """Material 3 Expressive straight volume slider with pill handle & 6px gaps.

    Wheel input accumulates sub-notch deltas and updates an integer target while
    one reusable animation glides the displayed pill/active line to that target.
    Hover/drag thickness animations stay independent so wheel ticks never make
    the pill pulse vertically.
    """

    ANIM_DURATION_MS = VOLUME_ANIM_MS
    ECHO_HOLD_MS = VOLUME_ECHO_HOLD_MS

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._target_volume = 80
        self._display_volume = 80.0
        self._wheel_accum = 0
        self._last_user_interaction = 0.0

        self._volume_anim = QVariantAnimation(self)
        self._volume_anim.setDuration(self.ANIM_DURATION_MS)
        self._volume_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._volume_anim.valueChanged.connect(self._on_volume_anim_value)
        self._volume_anim.finished.connect(self._on_volume_anim_finished)

        self.setRange(0, 100)
        self.setValue(80)
        self.setFixedWidth(92)
        self.setFixedHeight(26)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        return QSize(92, 26)

    # ----------------------------------------------------------- value split

    def value(self) -> int:
        """QSlider-compatible logical value: the latest requested target."""
        return int(self._target_volume)

    def setValue(self, value: int) -> None:  # noqa: N802 (Qt API)
        v = max(self._min, min(self._max, int(value)))
        changed = (
            v != self._target_volume
            or v != self._value
            or abs(float(self._display_volume) - float(v)) > 0.01
        )
        self._volume_anim.stop()
        self._target_volume = v
        self._display_volume = float(v)
        self._value = v
        self._wheel_accum = 0
        if changed:
            self.valueChanged.emit(v)
            self.update()

    def _ratio(self) -> float:
        span = self._max - self._min
        if span <= 0:
            return 0.0
        return max(0.0, min(1.0, (float(self._display_volume) - self._min) / float(span)))

    def _touch_user_interaction(self) -> None:
        self._last_user_interaction = time.monotonic()

    def is_user_adjusting(self) -> bool:
        """True while dragging, animating or within 250ms of the last wheel step."""
        if self._dragging:
            return True
        try:
            if self._volume_anim.state() == QVariantAnimation.State.Running:
                return True
        except Exception:
            pass
        if self._last_user_interaction <= 0.0:
            return False
        age_ms = (time.monotonic() - self._last_user_interaction) * 1000.0
        return age_ms < float(self.ECHO_HOLD_MS)

    def _animate_display_volume(self) -> None:
        target = float(self._target_volume)
        if GOVERNOR.suspended or abs(float(self._display_volume) - target) < 0.01:
            self._volume_anim.stop()
            self._display_volume = target
            self.update()
            return
        # Always restart from the actual on-screen position, never from an old target.
        self._volume_anim.stop()
        self._volume_anim.setStartValue(float(self._display_volume))
        self._volume_anim.setEndValue(target)
        self._volume_anim.start()

    def _on_volume_anim_value(self, value) -> None:
        self._display_volume = float(value)
        self.update()

    def _on_volume_anim_finished(self) -> None:
        self._display_volume = float(self._target_volume)
        self.update()

    # ------------------------------------------------------------- drag hooks

    def _on_interactive_move(self, value: int) -> None:
        v = max(self._min, min(self._max, int(value)))
        self._volume_anim.stop()
        self._target_volume = v
        self._display_volume = float(v)
        self._value = v
        self._wheel_accum = 0
        self._touch_user_interaction()
        super()._on_interactive_move(v)

    def _on_interactive_release(self, _value: int) -> None:
        self._touch_user_interaction()

    # ----------------------------------------------------------------- wheel

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt API)
        delta = int(event.angleDelta().y())
        if delta == 0:
            event.ignore()
            return
        # Reverse rotation must react from the first full notch: drop leftover
        # accumulation belonging to the opposite direction.
        if self._wheel_accum != 0 and (delta > 0) != (self._wheel_accum > 0):
            self._wheel_accum = 0
        self._wheel_accum += delta

        steps = 0
        while abs(self._wheel_accum) >= VOLUME_STEP_DELTA:
            direction = 1 if self._wheel_accum > 0 else -1
            self._wheel_accum -= direction * VOLUME_STEP_DELTA
            steps += direction

        if steps:
            self._touch_user_interaction()
            new_target = max(
                self._min,
                min(self._max, self._target_volume + steps * VOLUME_STEP_VALUE),
            )
            if new_target != self._target_volume:
                self._target_volume = new_target
                self._value = new_target
                self._animate_display_volume()
                self.valueChanged.emit(new_target)
                self.sliderMoved.emit(new_target)
        event.accept()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self._paint_straight_track(painter)
        painter.end()


class ExpressiveStepSlider(_ExpressiveSliderBase):
    """Straight Material 3 Expressive slider with strict step snapping.

    Shares the exact track/pill painter with ``ExpressiveVolumeSlider``
    (4px/5px rounded track, 6px gaps, 4x16 -> 6x20 pill handle), but snaps every
    input path (click, drag, wheel, keyboard) to ``step`` (5% by default).
    """

    def __init__(self, parent: QWidget | None = None, *, step: int = 5):
        super().__init__(parent)
        self._step = max(1, int(step))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # --------------------------------------------------------- QSlider-like API
    def singleStep(self) -> int:  # noqa: N802 (Qt API)
        return self._step

    def pageStep(self) -> int:  # noqa: N802 (Qt API)
        return self._step

    def tickInterval(self) -> int:  # noqa: N802 (Qt API)
        return self._step

    def orientation(self):  # noqa: N802 (Qt API)
        return Qt.Orientation.Horizontal

    def setSingleStep(self, step: int) -> None:  # noqa: N802 (Qt API)
        self._step = max(1, int(step))
        self._value = self.snap(self._value)
        self.update()

    def setPageStep(self, step: int) -> None:  # noqa: N802 (Qt API)
        self._step = max(1, int(step))
        self._value = self.snap(self._value)
        self.update()

    def setTickInterval(self, _step: int) -> None:  # noqa: N802 (Qt API)
        pass

    def snap(self, value: int) -> int:
        try:
            raw = float(value)
        except (TypeError, ValueError):
            raw = float(self._min)
        snapped = int(round(raw / float(self._step))) * self._step
        return max(self._min, min(self._max, snapped))

    def setValue(self, value: int) -> None:  # noqa: N802 (Qt API)
        super().setValue(self.snap(value))

    def _value_at_x(self, x: float) -> int:
        return self.snap(super()._value_at_x(x))

    # ----------------------------------------------------------------- input
    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt API)
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Down):
            self.setValue(self.value() - self._step)
            event.accept()
            return
        if key in (Qt.Key.Key_Right, Qt.Key.Key_Up):
            self.setValue(self.value() + self._step)
            event.accept()
            return
        if key == Qt.Key.Key_PageDown:
            self.setValue(self.value() - self._step)
            event.accept()
            return
        if key == Qt.Key.Key_PageUp:
            self.setValue(self.value() + self._step)
            event.accept()
            return
        if key == Qt.Key.Key_Home:
            self.setValue(self._min)
            event.accept()
            return
        if key == Qt.Key.Key_End:
            self.setValue(self._max)
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt API)
        delta = event.angleDelta().y() or event.angleDelta().x()
        if not delta:
            event.ignore()
            return
        direction = 1 if delta > 0 else -1
        self.setValue(self.value() + direction * self._step)
        event.accept()

    # ---------------------------------------------------------------- painting
    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self._paint_straight_track(painter)
        painter.end()
