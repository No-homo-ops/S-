"""All UI animations in one module (QPropertyAnimation + OutCubic, light timers).

Timers run only while their target is visible, playing and the window is not
minimized / hidden to tray. No heavy drop-shadow/blur graphics effects are used.
"""
from __future__ import annotations

import math
import time
from typing import Callable

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    QTimer,
    QVariantAnimation,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QGraphicsOpacityEffect,
    QPushButton,
    QWidget,
)

from app.ui.theme import PALETTE


EASE_OUT = QEasingCurve.Type.OutCubic
FADE_DURATION_MS = 140
TAB_INDICATOR_MS = 180
CARD_HOVER_MS = 150
# Legacy constants kept for compatibility; live timers use animation_frame_ms().
EQ_INTERVAL_MS = 17
HERO_INTERVAL_MS = 17
MIN_REFRESH_HZ = 60.0
MAX_REFRESH_HZ = 144.0
FALLBACK_REFRESH_HZ = 60.0
WHEEL_SCROLL_MS = 130
WHEEL_STEP_PX = 96.0
# Phase speed (radians/sec) preserves the previous visual pace at any refresh rate.
EQ_PHASE_SPEED = 0.32 / 0.090
HERO_PHASE_SPEED = 0.06 / 0.110


def screen_refresh_hz(screen=None) -> float:
    """Actual active-monitor refresh rate in 60..144 Hz, safe fallback 60 Hz."""
    try:
        if screen is None:
            screen = None
            try:
                from PySide6.QtWidgets import QApplication

                app = QApplication.instance()
                active = app.activeWindow() if app is not None else None
                if active is not None:
                    screen = active.screen()
            except Exception:
                screen = None
            if screen is None and QGuiApplication.instance() is not None:
                try:
                    screen = QGuiApplication.screenAt(QCursor.pos())
                except Exception:
                    screen = None
                if screen is None:
                    screen = QGuiApplication.primaryScreen()
        rate = float(screen.refreshRate()) if screen is not None else 0.0
        if not math.isfinite(rate) or rate <= 0.0:
            rate = FALLBACK_REFRESH_HZ
        return max(MIN_REFRESH_HZ, min(MAX_REFRESH_HZ, rate))
    except Exception:
        return FALLBACK_REFRESH_HZ


def animation_frame_ms(screen=None) -> int:
    """Frame interval in ms for the active monitor: max(7, round(1000 / Hz))."""
    hz = screen_refresh_hz(screen)
    return max(7, int(round(1000.0 / hz)))


class SmoothWheelScroller(QObject):
    """Light wheel smoothing for a vertical QAbstractScrollArea (130ms OutCubic).

    Direction changes immediately stop the previous animation and start from the
    actual scrollbar position (leftover opposite-direction target is discarded).
    Horizontal-dominant gestures are never intercepted.
    """

    def __init__(self, area: QAbstractScrollArea):
        super().__init__(area.viewport())
        self._area = area
        self._bar = area.verticalScrollBar()
        self._direction = 0
        self._target = float(self._bar.value()) if self._bar is not None else 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(WHEEL_SCROLL_MS)
        self._anim.setEasingCurve(EASE_OUT)
        self._anim.valueChanged.connect(self._on_anim_value)

    def _on_anim_value(self, value) -> None:
        if self._bar is not None:
            try:
                self._bar.setValue(int(round(float(value))))
            except Exception:
                pass

    def handle_wheel(self, event) -> bool:
        bar = self._bar
        if bar is None or bar.maximum() <= bar.minimum():
            return False
        angle = event.angleDelta()
        pixel = event.pixelDelta()
        dx, dy = int(angle.x()), int(angle.y())
        px, py = int(pixel.x()), int(pixel.y())
        if dx == 0 and dy == 0 and px == 0 and py == 0:
            return False
        # Let horizontal rows/trackpads handle horizontal-dominant gestures.
        if abs(dx) > abs(dy) and py == 0:
            return False
        direction = 1 if (dy < 0 or (dy == 0 and py < 0)) else -1
        if direction != self._direction:
            # Reverse wheel direction: discard the previous animated target instantly.
            self._anim.stop()
            self._direction = direction
            base = float(bar.value())
        elif self._anim.state() == QAbstractAnimation.State.Running:
            base = float(self._target)
        else:
            base = float(bar.value())
        if py != 0:
            delta_px = -float(py)
        else:
            delta_px = -(float(dy) / 120.0) * WHEEL_STEP_PX
        target = max(float(bar.minimum()), min(float(bar.maximum()), base + delta_px))
        self._target = target
        self._anim.stop()
        self._anim.setStartValue(float(bar.value()))
        self._anim.setEndValue(target)
        self._anim.start()
        event.accept()
        return True

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt API)
        if event.type() == QEvent.Type.Wheel and obj is self._area.viewport():
            if self.handle_wheel(event):
                return True
        return super().eventFilter(obj, event)


def install_smooth_wheel(widget) -> SmoothWheelScroller | None:
    """Attach SmoothWheelScroller to a vertical QScrollArea/QAbstractItemView."""
    if widget is None or not isinstance(widget, QAbstractScrollArea):
        return None
    try:
        viewport = widget.viewport()
        existing = getattr(viewport, "_smooth_wheel_scroller", None)
        if existing is not None:
            return existing
        scroller = SmoothWheelScroller(widget)
        viewport._smooth_wheel_scroller = scroller
        viewport.installEventFilter(scroller)
        return scroller
    except Exception:
        return None

_LIVE_ANIMS: set[QPropertyAnimation] = set()


class AnimationGovernor(QObject):
    """Tracks whether UI animation timers are allowed to run at all."""

    suspension_changed = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._window_active = True

    def set_window_active(self, active: bool) -> None:
        active = bool(active)
        if self._window_active != active:
            self._window_active = active
            self.suspension_changed.emit(not active)

    @property
    def suspended(self) -> bool:
        return not self._window_active


GOVERNOR = AnimationGovernor()


def _start_anim(anim: QPropertyAnimation, on_finished: Callable | None = None) -> QPropertyAnimation:
    _LIVE_ANIMS.add(anim)

    def _cleanup() -> None:
        _LIVE_ANIMS.discard(anim)
        if on_finished is not None:
            try:
                on_finished()
            except Exception:
                pass
        try:
            anim.deleteLater()
        except Exception:
            pass

    anim.finished.connect(_cleanup)
    anim.start(QAbstractAnimation.DeletionPolicy.KeepWhenStopped)
    return anim


def _discard_anim(anim: QPropertyAnimation) -> None:
    try:
        if anim.state() == QAbstractAnimation.State.Running:
            anim.stop()
    except Exception:
        pass
    _LIVE_ANIMS.discard(anim)
    try:
        anim.deleteLater()
    except Exception:
        pass


def animate_property(
    target: QObject,
    prop: bytes,
    end_value,
    *,
    duration: int,
    start_value=None,
    on_finished: Callable | None = None,
) -> QPropertyAnimation:
    key = "_ui_anim_" + prop.decode("latin1", "ignore")
    prev = getattr(target, key, None)
    if isinstance(prev, QPropertyAnimation) and prev in _LIVE_ANIMS:
        _discard_anim(prev)

    anim = QPropertyAnimation(target, prop)
    anim.setDuration(max(1, int(duration)))
    anim.setEasingCurve(EASE_OUT)
    if start_value is None:
        try:
            start_value = target.property(prop.decode("latin1"))
        except Exception:
            start_value = None
    if start_value is not None:
        anim.setStartValue(start_value)
    anim.setEndValue(end_value)
    setattr(target, key, anim)
    return _start_anim(anim, on_finished)


def animate_geometry(target: QWidget, end_rect: QRect, *, duration: int = TAB_INDICATOR_MS) -> QPropertyAnimation | None:
    if GOVERNOR.suspended:
        target.setGeometry(end_rect)
        return None
    return animate_property(target, b"geometry", end_rect, duration=duration)


def fade_in_widget(widget: QWidget | None, duration: int = FADE_DURATION_MS) -> None:
    """Soft fade-in of a content page; removes QGraphicsOpacityEffect when done."""
    if widget is None:
        return
    if GOVERNOR.suspended or not widget.isVisible():
        widget.setGraphicsEffect(None)
        return
    token = int(getattr(widget, "_fade_token", 0)) + 1
    widget._fade_token = token

    prev_anim = getattr(widget, "_ui_fade_anim", None)
    if isinstance(prev_anim, QPropertyAnimation) and prev_anim in _LIVE_ANIMS:
        _discard_anim(prev_anim)

    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)

    anim = QPropertyAnimation(effect, b"opacity")
    anim.setDuration(max(1, int(duration)))
    anim.setEasingCurve(EASE_OUT)
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)

    def _clear_effect() -> None:
        try:
            if getattr(widget, "_fade_token", 0) == token:
                widget.setGraphicsEffect(None)
            effect.deleteLater()
        except RuntimeError:
            pass

    widget._ui_fade_anim = _start_anim(anim, _clear_effect)


def attach_press_feedback(button: QPushButton, *, base_size: int = 18, press_size: int = 13) -> None:
    """Soft scale/color response on press using native iconSize property (no layout jumps)."""
    normal = QSize(base_size, base_size)
    small = QSize(press_size, press_size)
    button.setIconSize(normal)
    button.setProperty("_press_base_size", base_size)

    def _pressed() -> None:
        if GOVERNOR.suspended:
            return
        animate_property(button, b"iconSize", small, duration=80, start_value=button.iconSize())

    def _released() -> None:
        if GOVERNOR.suspended:
            button.setIconSize(normal)
            return
        animate_property(button, b"iconSize", normal, duration=150, start_value=button.iconSize())

    button.pressed.connect(_pressed)
    button.released.connect(_released)


class EqualizerAnimator(QObject):
    """Drives the 3 QPainter bars of the single visible active track row.

    Timer runs at 80-100ms ONLY when a registered list has the active track,
    playback is running, that row is inside the viewport and the window is
    visible (not minimized or hidden to tray). On pause the timer stops and
    the last bar heights stay frozen on screen.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lists: list = []
        self._phase = 0.0
        self._last_tick = 0.0
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(animation_frame_ms())
        self.timer.timeout.connect(self._tick)
        GOVERNOR.suspension_changed.connect(lambda _s: self.refresh())

    def register(self, track_list) -> None:
        if track_list not in self._lists:
            self._lists.append(track_list)
            track_list.verticalScrollBar().valueChanged.connect(lambda _v: self.refresh())
            # Also watch outer QScrollArea viewports (e.g. «Главная» page scroll)
            # so scrolling a grid row out of view freezes its equalizer promptly.
            from PySide6.QtWidgets import QAbstractScrollArea

            w = track_list.parentWidget()
            seen: set[int] = set()
            while w is not None:
                if isinstance(w, QAbstractScrollArea) and id(w) not in seen:
                    seen.add(id(w))
                    w.verticalScrollBar().valueChanged.connect(lambda _v: self.refresh())
                w = w.parentWidget()

    def refresh(self) -> None:
        targets = self._collect_targets()
        if targets and not GOVERNOR.suspended:
            if not self.timer.isActive():
                frame_ms = animation_frame_ms()
                self.timer.setInterval(frame_ms)
                self._last_tick = time.perf_counter() - frame_ms / 1000.0
                self.timer.start()
        elif self.timer.isActive():
            # Freeze bars immediately at their current heights.
            self.timer.stop()
            self._last_tick = 0.0

    def stop_now(self) -> None:
        if self.timer.isActive():
            self.timer.stop()
        self._last_tick = 0.0

    def _visible_rect(self, track_list, row_index: int) -> QRect:
        """Return the on-screen portion of row_index in viewport local coords.

        Accounts for BOTH the list's own scrolling and outer QScrollArea scrolling
        (e.g. 5-row grids inside the home showcase scroll area).
        """
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QAbstractScrollArea

        model = track_list.model()
        if row_index < 0 or row_index >= model.rowCount():
            return QRect()
        idx = model.index(row_index, 0)
        if not idx.isValid():
            return QRect()
        rect = track_list.visualRect(idx)
        if rect.isNull() or not rect.isValid():
            return QRect()
        vp = track_list.viewport()
        local_vis = rect.intersected(vp.rect())
        if local_vis.isEmpty():
            return QRect()

        vp_tl_global = vp.mapToGlobal(QPoint(0, 0))
        global_vis = QRect(vp_tl_global, vp.size()).intersected(
            QRect(vp.mapToGlobal(local_vis.topLeft()), local_vis.size())
        )
        win = track_list.window()
        if win is not None:
            win_rect = QRect(win.mapToGlobal(QPoint(0, 0)), win.size())
            global_vis = global_vis.intersected(win_rect)

        w = track_list.parentWidget()
        while w is not None and w is not win:
            if isinstance(w, QAbstractScrollArea):
                area_vp = w.viewport()
                area_rect = QRect(area_vp.mapToGlobal(QPoint(0, 0)), area_vp.size())
                global_vis = global_vis.intersected(area_rect)
            w = w.parentWidget()

        if global_vis.isEmpty():
            return QRect()
        top_left = vp.mapFromGlobal(global_vis.topLeft())
        bottom_right = vp.mapFromGlobal(global_vis.bottomRight())
        return QRect(top_left, bottom_right).normalized()

    def _collect_targets(self) -> list:
        targets = []
        for tl in list(self._lists):
            try:
                win = tl.window()
                if win is not None and (not win.isVisible() or win.isMinimized()):
                    continue
                if not tl.isVisibleTo(win):
                    continue
                delegate = getattr(tl, "_delegate", None)
                track_id = getattr(delegate, "_current_track_id", None)
                playing = bool(getattr(delegate, "_playing", False))
                if not track_id or not playing:
                    continue
                row_index = tl.index_of_track(track_id) if hasattr(tl, "index_of_track") else -1
                if row_index < 0:
                    continue
                rect = self._visible_rect(tl, row_index)
                if rect.isEmpty():
                    continue
                targets.append((tl, row_index, rect, track_id))
                break  # strictly one visible active row animates at a time
            except RuntimeError:
                continue
        return targets

    def _tick(self) -> None:
        targets = self._collect_targets()
        if not targets or GOVERNOR.suspended:
            self.timer.stop()
            self._last_tick = 0.0
            return
        now = time.perf_counter()
        last = self._last_tick if self._last_tick > 0.0 else (now - self.timer.interval() / 1000.0)
        dt = max(0.0, min(0.1, now - last))
        self._last_tick = now
        self._phase = (self._phase + dt * EQ_PHASE_SPEED) % (math.pi * 2.0)
        # Smooth continuous sinusoidal interpolation (delta-time based): same visual
        # speed on 60, 120 and 144 Hz monitors, no random jumps.
        t = self._phase
        heights = [
            0.28 + 0.72 * (0.5 + 0.5 * math.sin(t * 1.13 + 0.0)),
            0.24 + 0.76 * (0.5 + 0.5 * math.sin(t * 0.91 + 1.9)),
            0.30 + 0.70 * (0.5 + 0.5 * math.sin(t * 1.31 + 3.7)),
        ]
        heights = [round(h, 3) for h in heights]
        for tl, row_index, rect, track_id in targets:
            try:
                tl._delegate.set_equalizer_heights(heights)
                tl.viewport().update(rect.adjusted(-2, -2, 2, 2))
            except RuntimeError:
                continue


class HeroGradientAnimator(QObject):
    """Gently shifts the VK Mix hero gradient only while the mix is playing."""

    def __init__(self, hero_widget: QWidget, on_phase: Callable[[float], None], parent: QObject | None = None) -> None:
        super().__init__(parent or hero_widget)
        self._hero = hero_widget
        self._on_phase = on_phase
        self._mix_playing = False
        self._phase = 0.0
        self._last_tick = 0.0
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(animation_frame_ms())
        self.timer.timeout.connect(self._tick)
        GOVERNOR.suspension_changed.connect(lambda _s: self.refresh())

    def set_mix_playing(self, playing: bool) -> None:
        self._mix_playing = bool(playing)
        self.refresh()

    def refresh(self) -> None:
        can_run = self._mix_playing and self._hero.isVisibleTo(self._hero.window()) and not GOVERNOR.suspended
        if can_run:
            win = self._hero.window()
            if win is not None and (not win.isVisible() or win.isMinimized()):
                can_run = False
        if can_run and not self.timer.isActive():
            frame_ms = animation_frame_ms()
            self.timer.setInterval(frame_ms)
            self._last_tick = time.perf_counter() - frame_ms / 1000.0
            self.timer.start()
        elif not can_run and self.timer.isActive():
            self.timer.stop()
            self._last_tick = 0.0

    def stop_now(self) -> None:
        if self.timer.isActive():
            self.timer.stop()
        self._last_tick = 0.0

    def _tick(self) -> None:
        self.refresh()
        if not self.timer.isActive():
            return
        now = time.perf_counter()
        last = self._last_tick if self._last_tick > 0.0 else (now - self.timer.interval() / 1000.0)
        dt = max(0.0, min(0.1, now - last))
        self._last_tick = now
        self._phase = (self._phase + dt * HERO_PHASE_SPEED) % (math.pi * 2.0)
        self._on_phase(self._phase)


def _rounded_polygon_path(points: list[tuple[float, float]], radius: float) -> QPainterPath:
    """Build a closed QPainterPath with quadratic-rounded corners of `radius`."""
    path = QPainterPath()
    n = len(points)
    if n < 3:
        return path
    for i in range(n):
        px, py = points[(i - 1) % n]
        cx, cy = points[i]
        nx, ny = points[(i + 1) % n]

        v1x, v1y = px - cx, py - cy
        v2x, v2y = nx - cx, ny - cy
        len1 = math.hypot(v1x, v1y)
        len2 = math.hypot(v2x, v2y)
        if len1 < 1e-4 or len2 < 1e-4:
            if i == 0:
                path.moveTo(cx, cy)
            else:
                path.lineTo(cx, cy)
            continue

        r = min(radius, len1 * 0.45, len2 * 0.45)
        sx, sy = cx + (v1x / len1) * r, cy + (v1y / len1) * r
        ex, ey = cx + (v2x / len2) * r, cy + (v2y / len2) * r
        if i == 0:
            path.moveTo(sx, sy)
        else:
            path.lineTo(sx, sy)
        path.quadTo(QPointF(cx, cy), QPointF(ex, ey))
    path.closeSubpath()
    return path


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


class AnimatedPlayPauseButton(QAbstractButton):
    """Material 3 Expressive 42x42 Play/Pause button with squircle & glyph morph.

    - Paused (`progress = 0.0`): 13px corner radius, `#2688EB` (`#3B96F0` on hover),
      rounded Play triangle.
    - Playing (`progress = 1.0`): smooth transition to 17px corner radius and
      morph of the rounded Play triangle into two rounded vertical Pause bars
      via QVariantAnimation (200ms, QEasingCurve.OutCubic).
    - Click / press scale response (`0.92 -> 1.0`).
    """

    MORPH_DURATION_MS = 200
    RADIUS_PLAY = 13.0
    RADIUS_PAUSE = 17.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Primary")
        self.setFixedSize(42, 42)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        self._playing = False
        self._progress = 0.0       # 0.0 = Play triangle, 1.0 = Pause bars
        self._scale = 1.0
        self._hovered = False

        self._morph_anim = QVariantAnimation(self)
        self._morph_anim.setDuration(self.MORPH_DURATION_MS)
        self._morph_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._morph_anim.valueChanged.connect(self._on_morph_value)

        self._scale_anim = QVariantAnimation(self)
        self._scale_anim.setDuration(150)
        self._scale_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scale_anim.valueChanged.connect(self._on_scale_value)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        return QSize(42, 42)

    @property
    def progress(self) -> float:
        return self._progress

    @property
    def current_radius(self) -> float:
        return _lerp(self.RADIUS_PLAY, self.RADIUS_PAUSE, self._progress)

    @property
    def current_scale(self) -> float:
        return self._scale

    def is_playing(self) -> bool:
        return self._playing

    def set_playing(self, playing: bool, *, animate: bool = True) -> None:
        playing = bool(playing)
        target = 1.0 if playing else 0.0
        self._playing = playing
        if not animate or GOVERNOR.suspended or not self.isVisible():
            self._morph_anim.stop()
            self._progress = target
            self.update()
            return
        if abs(self._progress - target) < 0.005 and self._morph_anim.state() != QAbstractAnimation.State.Running:
            self._progress = target
            self.update()
            return
        self._morph_anim.stop()
        self._morph_anim.setStartValue(float(self._progress))
        self._morph_anim.setEndValue(float(target))
        self._morph_anim.start()

    def refresh_theme(self) -> None:
        self.update()

    def _on_morph_value(self, value) -> None:
        self._progress = max(0.0, min(1.0, float(value)))
        self.update()

    def _on_scale_value(self, value) -> None:
        self._scale = float(value)
        self.update()

    def _animate_scale(self, target: float, duration: int) -> None:
        if GOVERNOR.suspended:
            self._scale_anim.stop()
            self._scale = target
            self.update()
            return
        self._scale_anim.stop()
        self._scale_anim.setDuration(duration)
        self._scale_anim.setStartValue(float(self._scale))
        self._scale_anim.setEndValue(float(target))
        self._scale_anim.start()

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
            self._animate_scale(0.92, 85)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton:
            # Crisp 0.92 -> 1.0 spring-back on click release
            if self._scale > 0.96 and not GOVERNOR.suspended:
                self._scale = 0.92
            self._animate_scale(1.0, 165)
        super().mouseReleaseEvent(event)

    def _draw_glyph(self, painter: QPainter) -> None:
        t = self._progress
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PALETTE["white"]))

        # Pure Play endpoint: single seamless rounded triangle (optically centered +0.9px).
        if t <= 0.01:
            tri = _rounded_polygon_path(
                [(-5.0, -7.4), (7.6, 0.0), (-5.0, 7.4)],
                radius=2.0,
            )
            painter.drawPath(tri)
            return

        # Pure Pause endpoint: two crisp rounded vertical capsules.
        if t >= 0.99:
            bar_w = 4.2
            bar_h = 14.4
            gap_half = 2.1
            r = 2.1
            painter.drawRoundedRect(QRectF(-gap_half - bar_w, -bar_h / 2.0, bar_w, bar_h), r, r)
            painter.drawRoundedRect(QRectF(gap_half, -bar_h / 2.0, bar_w, bar_h), r, r)
            return

        # Smooth intermediate morph: split triangle -> two vertical rounded bars.
        # Left quad: left half of Play wedge -> left Pause bar
        l_tl = (_lerp(-5.0, -6.3, t), _lerp(-7.4, -7.2, t))
        l_tr = (_lerp(1.1, -2.1, t), _lerp(-3.82, -7.2, t))
        l_br = (_lerp(1.1, -2.1, t), _lerp(3.82, 7.2, t))
        l_bl = (_lerp(-5.0, -6.3, t), _lerp(7.4, 7.2, t))

        # Right quad: right tip of Play wedge -> right Pause bar
        r_tl = (_lerp(0.55, 2.1, t), _lerp(-4.14, -7.2, t))
        r_tr = (_lerp(7.6, 6.3, t), _lerp(-0.45, -7.2, t))
        r_br = (_lerp(7.6, 6.3, t), _lerp(0.45, 7.2, t))
        r_bl = (_lerp(0.55, 2.1, t), _lerp(4.14, 7.2, t))

        corner_r = _lerp(1.65, 2.1, t)
        painter.drawPath(_rounded_polygon_path([l_tl, l_tr, l_br, l_bl], corner_r))
        painter.drawPath(_rounded_polygon_path([r_tl, r_tr, r_br, r_bl], corner_r))

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0

        if not self.isEnabled():
            bg = QColor(PALETTE["surface_hover"])
        elif self.isDown():
            bg = QColor(PALETTE["accent_press"])
        elif self._hovered or self.underMouse():
            bg = QColor(PALETTE["accent_hover"])
        else:
            bg = QColor(PALETTE["accent"])

        painter.save()
        painter.translate(cx, cy)
        painter.scale(self._scale, self._scale)

        half_w, half_h = (w - 1.0) / 2.0, (h - 1.0) / 2.0
        radius = self.current_radius
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(-half_w, -half_h, half_w * 2.0, half_h * 2.0), radius, radius)

        self._draw_glyph(painter)
        painter.restore()
        painter.end()


class RowActionPopAnimator(QObject):
    """Short 140ms OutCubic scale-pop when `+` morphs into `check` (or back)."""

    POP_DURATION_MS = 140

    def __init__(self, on_update: Callable[[str], None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._on_update = on_update
        self._scales: dict[str, float] = {}
        self._anims: dict[str, QVariantAnimation] = {}

    def scale_for(self, key: str) -> float:
        return self._scales.get(key, 1.0)

    def trigger(self, key: str) -> None:
        if not key:
            return
        prev = self._anims.pop(key, None)
        if prev is not None:
            prev.stop()
            prev.deleteLater()
        if GOVERNOR.suspended:
            self._scales.pop(key, None)
            self._on_update(key)
            return

        anim = QVariantAnimation(self)
        anim.setDuration(self.POP_DURATION_MS)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)

        def _step(val) -> None:
            t = float(val)
            # Crisp Material pop curve: 0.62 -> 1.16 -> 1.0
            if t < 0.55:
                u = t / 0.55
                scale = 0.62 + (1.16 - 0.62) * u
            else:
                u = (t - 0.55) / 0.45
                scale = 1.16 + (1.0 - 1.16) * u
            self._scales[key] = scale
            self._on_update(key)

        def _done() -> None:
            self._scales.pop(key, None)
            self._anims.pop(key, None)
            self._on_update(key)
            anim.deleteLater()

        anim.valueChanged.connect(_step)
        anim.finished.connect(_done)
        self._anims[key] = anim
        anim.start()
