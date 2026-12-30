"""Docked bottom player bar (72px) with Material 3 Expressive controls."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from app.ui.theme import PALETTE, ElidedLabel, cover_pixmap
from app.ui.ui_animations import AnimatedPlayPauseButton, attach_press_feedback
from app.ui.ui_i18n import t
from app.ui.ui_icons import (
    ICON_COLOR_ACTIVE,
    ICON_COLOR_HOVER,
    ICON_COLOR_IDLE,
    render_icon,
    volume_icon_name,
)
from app.ui.ui_sliders import ExpressiveVolumeSlider, WavyProgressSlider, format_ms

COVER_SIZE = 44
BAR_HEIGHT = 72


def ms_to_text(ms: int) -> str:
    return format_ms(ms)


class MaterialIconButton(QPushButton):
    """36x36 button that recolors its crisp Material SVG icon on idle/hover/active."""

    def __init__(
        self,
        icon_name: str,
        *,
        icon_px: int = 20,
        object_name: str = "IconBtn",
        checkable: bool = False,
        tooltip: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_px = int(icon_px)
        self._hovered = False

        self.setObjectName(object_name)
        self.setFixedSize(36, 36)
        self.setIconSize(QSize(self._icon_px, self._icon_px))
        self.setCheckable(checkable)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        if tooltip:
            self.setToolTip(tooltip)
            self.setAccessibleName(tooltip)

        if checkable:
            self.toggled.connect(lambda _c: self._refresh_icon())
        self._refresh_icon()

    @property
    def icon_name(self) -> str:
        return self._icon_name

    def set_icon_name(self, name: str) -> None:
        if name != self._icon_name:
            self._icon_name = name
        self._refresh_icon()

    def current_icon_color(self) -> str:
        if self.isCheckable() and self.isChecked():
            return PALETTE["icon_active"]
        if self._hovered:
            return PALETTE["icon_hover"]
        return PALETTE["icon_idle"]

    def _refresh_icon(self) -> None:
        self.setIcon(render_icon(self._icon_name, self._icon_px, self.current_icon_color()))

    def refresh_theme(self) -> None:
        self._refresh_icon()
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = True
        self._refresh_icon()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self._hovered = False
        self._refresh_icon()
        super().leaveEvent(event)


class LibraryButton(MaterialIconButton):
    """36x36 '+ / check' button showing whether the current track is in «Моя музыка»."""

    def __init__(self, parent: QWidget | None = None) -> None:
        self._in_library = False
        super().__init__(
            "add",
            icon_px=20,
            object_name="IconBtn",
            checkable=False,
            tooltip="Добавить в Мою музыку",
            parent=parent,
        )
        self.setEnabled(False)

    @property
    def in_library(self) -> bool:
        return self._in_library

    def set_in_library(self, in_library: bool) -> None:
        in_library = bool(in_library)
        self._in_library = in_library
        self.set_icon_name("check" if in_library else "add")
        tip = "Убрать из Моей музыки" if in_library else "Добавить в Мою музыку"
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        self._refresh_icon()

    def current_icon_color(self) -> str:
        if getattr(self, "_in_library", False):
            return PALETTE["check_accent"]
        if self._hovered:
            return PALETTE["accent_hover"]
        return PALETTE["accent"]


class PlayerBar(QFrame):
    play_toggled = Signal()
    next_clicked = Signal()
    prev_clicked = Signal()
    seek_requested = Signal(int)
    volume_changed = Signal(int)
    shuffle_toggled = Signal(bool)
    repeat_changed = Signal(str)
    equalizer_clicked = Signal()
    queue_toggled = Signal(bool)
    library_toggle_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("BottomPlayerIsland")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(BAR_HEIGHT)
        self.setMaximumWidth(1200)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._seeking = False
        self._playing = False
        self._repeat_mode = "off"
        self._cover_seed = ""
        self._muted = False
        self._pre_mute_volume = 80
        self._layout_mode = "islands"
        self._layout_host: QWidget | None = None
        self._cover_px = COVER_SIZE
        self._cover_radius = 8
        self._position_ms = 0
        self._duration_ms = 0

        self.title = ElidedLabel(t("player.nothing_playing"))
        self.title.setObjectName("NowPlayingTitle")
        self.title.setWordWrap(False)
        self.title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.title.setMinimumWidth(80)
        self.subtitle = ElidedLabel(t("player.choose_track"))
        self.subtitle.setObjectName("NowPlayingArtist")
        self.subtitle.setWordWrap(False)
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.subtitle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.subtitle.setMinimumWidth(80)

        self.library_btn = LibraryButton()
        self.library_btn.clicked.connect(self.library_toggle_requested)

        self.prev_btn = MaterialIconButton(
            "skip_previous",
            icon_px=22,
            object_name="TransportBtn",
            tooltip="Предыдущий трек",
        )
        attach_press_feedback(self.prev_btn, base_size=22, press_size=18)

        self.play_btn = AnimatedPlayPauseButton()
        self.play_btn.setToolTip(t("player.play_pause"))
        self.play_btn.setAccessibleName(t("player.play_pause"))

        self.next_btn = MaterialIconButton(
            "skip_next",
            icon_px=22,
            object_name="TransportBtn",
            tooltip="Следующий трек",
        )
        attach_press_feedback(self.next_btn, base_size=22, press_size=18)

        self.cover = QLabel()
        self.cover.setObjectName("MiniCover")
        self.cover.setFixedSize(COVER_SIZE, COVER_SIZE)
        self.cover.setPixmap(cover_pixmap(COVER_SIZE, "empty", radius=8))
        self.cover.setScaledContents(True)

        self.pos_label = QLabel("0:00")
        self.pos_label.setObjectName("TimeLabel")
        self.pos_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.pos_label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.dur_label = QLabel("0:00")
        self.dur_label.setObjectName("TimeLabel")
        self.dur_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.dur_label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.classic_time_label = QLabel("0:00 / 0:00")
        self.classic_time_label.setObjectName("ClassicTimeLabel")
        self.classic_time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.classic_time_label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.classic_time_label.hide()

        self.seek = WavyProgressSlider()
        self.seek.setObjectName("SeekSlider")
        self.seek.setRange(0, 0)
        self.seek.setMinimumWidth(60)

        self.shuffle_btn = MaterialIconButton(
            "shuffle",
            icon_px=20,
            object_name="IconBtn",
            checkable=True,
            tooltip="Перемешать",
        )

        self.repeat_btn = MaterialIconButton(
            "repeat",
            icon_px=20,
            object_name="IconBtn",
            checkable=True,
            tooltip="Повтор: выкл",
        )

        self.equalizer_btn = MaterialIconButton(
            "equalizer",
            icon_px=20,
            object_name="IconBtn",
            checkable=True,
            tooltip=t("player.equalizer"),
        )
        self.equalizer_btn.setToolTip(t("player.equalizer"))
        self.equalizer_btn.setAccessibleName(t("player.equalizer"))
        self.eq_btn = self.equalizer_btn

        self.queue_btn = MaterialIconButton(
            "queue_music",
            icon_px=20,
            object_name="IconBtn",
            checkable=True,
            tooltip="Очередь воспроизведения",
        )

        self.vol_btn = MaterialIconButton(
            "volume_up",
            icon_px=20,
            object_name="IconBtn",
            checkable=False,
            tooltip="Без звука / Включить звук",
        )
        # Keep backwards-compatible attribute alias.
        self.vol_icon = self.vol_btn

        self.volume = ExpressiveVolumeSlider()
        self.volume.setObjectName("VolumeSlider")
        self.volume.setRange(0, 100)
        self.volume.setValue(80)
        self.volume.setMinimumWidth(64)
        self.volume.setMaximumWidth(100)
        self.volume.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.vol_label = QLabel("80%", self)
        self.vol_label.setObjectName("TimeLabel")
        self.vol_label.setVisible(False)

        self._outer_layout = QVBoxLayout(self)
        self._outer_layout.setContentsMargins(0, 0, 0, 0)
        self._outer_layout.setSpacing(0)
        self._build_root_layout("islands")

        self.play_btn.clicked.connect(self.play_toggled)
        self.next_btn.clicked.connect(self.next_clicked)
        self.prev_btn.clicked.connect(self.prev_clicked)
        self.shuffle_btn.toggled.connect(self.shuffle_toggled)
        self.repeat_btn.clicked.connect(self._cycle_repeat)
        self.equalizer_btn.clicked.connect(lambda _checked=False: self.equalizer_clicked.emit())
        self.queue_btn.toggled.connect(self.queue_toggled)
        self.vol_btn.clicked.connect(self.toggle_mute)
        self.volume.valueChanged.connect(self._on_volume)
        self.seek.sliderPressed.connect(self._on_seek_pressed)
        self.seek.sliderReleased.connect(self._on_seek_released)
        self.seek.sliderMoved.connect(lambda v: self.pos_label.setText(ms_to_text(v)))
        self.seek.seek_requested.connect(self._on_seek_committed)

    # --------------------------------------------------------------- layout

    def layout_mode(self) -> str:
        return self._layout_mode

    def cover_size(self) -> int:
        return int(self._cover_px)

    def cover_radius(self) -> int:
        return int(self._cover_radius)

    def _update_classic_time(self) -> None:
        self.classic_time_label.setText(
            f"{ms_to_text(self._position_ms)} / {ms_to_text(self._duration_ms)}"
        )

    def _build_root_layout(self, mode: str) -> None:
        classic = str(mode or "") == "meridius_classic"
        host = QWidget(self)
        host.setObjectName("PlayerBarHost")
        host.setAutoFillBackground(False)
        persistent = (
            self.title, self.subtitle, self.library_btn, self.prev_btn, self.play_btn,
            self.next_btn, self.cover, self.pos_label, self.dur_label, self.classic_time_label,
            self.seek, self.shuffle_btn, self.repeat_btn, self.equalizer_btn, self.queue_btn,
            self.vol_btn, self.volume,
        )
        for widget in persistent:
            widget.setParent(host)
        old_host = self._layout_host
        if old_host is not None:
            self._outer_layout.removeWidget(old_host)
            old_host.setParent(None)
            old_host.deleteLater()
        self._layout_host = host
        self._layout_mode = "meridius_classic" if classic else "islands"
        self._outer_layout.addWidget(host)

        if classic:
            self.setFixedHeight(60)
            self.setMaximumWidth(16777215)
            self._cover_px = 40
            self._cover_radius = 6
            self.cover.setFixedSize(40, 40)
            self.cover.setPixmap(cover_pixmap(40, self._cover_seed or "empty", radius=6))
            self.volume.setMaximumWidth(86)
            self.pos_label.hide()
            self.dur_label.hide()
            self.classic_time_label.show()
            self._update_classic_time()
        else:
            self.setFixedHeight(BAR_HEIGHT)
            self.setMaximumWidth(1200)
            self._cover_px = COVER_SIZE
            self._cover_radius = 8
            self.cover.setFixedSize(COVER_SIZE, COVER_SIZE)
            if not self.cover.pixmap() or self.cover.pixmap().isNull() or self.cover.pixmap().width() != COVER_SIZE:
                self.cover.setPixmap(cover_pixmap(COVER_SIZE, self._cover_seed or "empty", radius=8))
            self.volume.setMaximumWidth(100)
            self.classic_time_label.hide()
            self.pos_label.show()
            self.dur_label.show()

        meta = QVBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(2)
        meta.addStretch(1)
        meta.addWidget(self.title, 0)
        meta.addWidget(self.subtitle, 0)
        meta.addStretch(1)

        if classic:
            transport = QHBoxLayout()
            transport.setContentsMargins(0, 0, 0, 0)
            transport.setSpacing(4)
            for w in (self.prev_btn, self.play_btn, self.next_btn):
                transport.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)
            left = QHBoxLayout()
            left.setContentsMargins(0, 0, 0, 0)
            left.setSpacing(8)
            left.addLayout(transport, 0)
            left.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignVCenter)
            left.addLayout(meta, 1)

            center = QHBoxLayout()
            center.setContentsMargins(0, 0, 0, 0)
            center.setSpacing(10)
            center.addWidget(self.seek, 1, Qt.AlignmentFlag.AlignVCenter)
            center.addWidget(self.classic_time_label, 0, Qt.AlignmentFlag.AlignVCenter)

            right = QHBoxLayout()
            right.setContentsMargins(0, 0, 0, 0)
            right.setSpacing(4)
            for w in (
                self.library_btn, self.shuffle_btn, self.repeat_btn,
                self.equalizer_btn, self.queue_btn, self.vol_btn, self.volume,
            ):
                right.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)

            root = QHBoxLayout(host)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(12)
            root.addLayout(left, 4)
            root.addLayout(center, 5)
            root.addLayout(right, 0)
        else:
            transport = QHBoxLayout()
            transport.setContentsMargins(0, 0, 0, 0)
            transport.setSpacing(4)
            for w in (self.shuffle_btn, self.prev_btn, self.play_btn, self.next_btn, self.repeat_btn):
                transport.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)

            progress = QHBoxLayout()
            progress.setContentsMargins(0, 0, 0, 0)
            progress.setSpacing(6)
            progress.addWidget(self.pos_label, 0, Qt.AlignmentFlag.AlignVCenter)
            progress.addWidget(self.seek, 1, Qt.AlignmentFlag.AlignVCenter)
            progress.addWidget(self.dur_label, 0, Qt.AlignmentFlag.AlignVCenter)

            left = QHBoxLayout()
            left.setContentsMargins(0, 0, 0, 0)
            left.setSpacing(10)
            left.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignVCenter)
            left.addLayout(meta, 1)
            left.addWidget(self.library_btn, 0, Qt.AlignmentFlag.AlignVCenter)

            center = QHBoxLayout()
            center.setContentsMargins(0, 0, 0, 0)
            center.setSpacing(10)
            center.addLayout(transport, 0)
            center.addLayout(progress, 1)

            right = QHBoxLayout()
            right.setContentsMargins(0, 0, 0, 0)
            right.setSpacing(6)
            for w in (self.equalizer_btn, self.queue_btn, self.vol_btn, self.volume):
                right.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)

            root = QHBoxLayout(host)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(12)
            root.addLayout(left, 3)
            root.addLayout(center, 6)
            root.addLayout(right, 0)

    def set_layout_mode(self, mode: str) -> None:
        target = "meridius_classic" if str(mode or "") == "meridius_classic" else "islands"
        if target == self._layout_mode and self._layout_host is not None:
            return
        self._build_root_layout(target)

    # -------------------------------------------------------- transport & seek

    def _on_seek_pressed(self) -> None:
        self._seeking = True

    def _on_seek_released(self) -> None:
        self._seeking = False

    def _on_seek_committed(self, value: int) -> None:
        self._seeking = False
        self.pos_label.setText(ms_to_text(value))
        self.seek_requested.emit(int(value))

    # ---------------------------------------------------------- volume & mute

    def _apply_volume_visual(self, v: int) -> None:
        self.vol_label.setText(f"{v}%")
        self._sync_volume_icon(v)

    def _on_volume(self, value: int) -> None:
        v = max(0, min(100, int(value)))
        if v > 0:
            self._muted = False
            self._pre_mute_volume = v
        self._apply_volume_visual(v)
        self.volume_changed.emit(v)

    def apply_external_volume(self, value: int) -> None:
        """Reflect an external/mpv volume echo without bouncing it back to mpv."""
        v = max(0, min(100, int(value)))
        if v > 0:
            self._muted = False
            self._pre_mute_volume = v
        self._apply_volume_visual(v)

    def _sync_volume_icon(self, value: int | None = None) -> None:
        v = self.volume.value() if value is None else int(value)
        self.vol_btn.set_icon_name(volume_icon_name(v, muted=self._muted or v <= 0))

    def toggle_mute(self) -> None:
        cur = self.volume.value()
        if not self._muted and cur > 0:
            self._pre_mute_volume = cur
            self._muted = True
            self.volume.setValue(0)
        else:
            self._muted = False
            restore = self._pre_mute_volume if self._pre_mute_volume > 0 else 80
            self.volume.setValue(restore)
        self._sync_volume_icon()

    # --------------------------------------------------------- shuffle/repeat

    def _cycle_repeat(self) -> None:
        modes = ["off", "all", "one"]
        idx = modes.index(self._repeat_mode) if self._repeat_mode in modes else 0
        self._repeat_mode = modes[(idx + 1) % len(modes)]
        self._update_repeat_button()
        self.repeat_changed.emit(self._repeat_mode)

    def _update_repeat_button(self) -> None:
        active = self._repeat_mode != "off"
        glyph = "repeat_one" if self._repeat_mode == "one" else "repeat"
        self.repeat_btn.blockSignals(True)
        self.repeat_btn.setChecked(active)
        self.repeat_btn.set_icon_name(glyph)
        self.repeat_btn.blockSignals(False)
        self.repeat_btn.setToolTip(t(f"player.repeat.{self._repeat_mode}"))

    def refresh_language(self) -> None:
        self.play_btn.setToolTip(t("player.play_pause"))
        self.play_btn.setAccessibleName(t("player.play_pause"))
        self.repeat_btn.setToolTip(t(f"player.repeat.{self._repeat_mode}"))
        self.equalizer_btn.setToolTip(t("player.equalizer"))
        self.equalizer_btn.setAccessibleName(t("player.equalizer"))
        self.equalizer_btn._refresh_icon()
        if not self._playing and self.title.text() in ("Ничего не играет", "Nothing playing"):
            self.title.setText(t("player.nothing_playing"))
        if not self._playing and self.subtitle.text() in ("Выберите трек для воспроизведения", "Choose a track to play"):
            self.subtitle.setText(t("player.choose_track"))
        self.update()

    # ------------------------------------------------------------ public state

    def set_playing(self, playing: bool) -> None:
        playing = bool(playing)
        changed = self._playing != playing
        self._playing = playing
        # Never restart an in-flight morph when re-applying the same state, and
        # always ensure the button and bar repaint (signal may come from controller).
        if changed or self.play_btn.is_playing() != playing:
            self.play_btn.set_playing(playing)
        self.play_btn.update()
        self.seek.set_playing(playing)
        self.update()

    def set_buffering(self, buffering: bool) -> None:
        self.seek.set_buffering(bool(buffering))

    def stop_animations(self) -> None:
        self.seek.stop_animations()

    def refresh_animations(self) -> None:
        self.seek._update_target_amplitude()

    def refresh_theme(self) -> None:
        for btn in self.findChildren(MaterialIconButton):
            btn._refresh_icon()
        self.play_btn.update()
        self.seek.update()
        self.volume.update()
        self.update()

    def set_track(self, title: str, artist: str, track_id: str = "", cover: QPixmap | None = None) -> None:
        self.title.setText(title or "Ничего не играет")
        self.subtitle.setText(artist or "")
        self.title.setToolTip(title or "")
        self.subtitle.setToolTip(artist or "")
        seed = track_id or f"{artist}|{title}"
        if seed != self._cover_seed or cover is not None:
            self._cover_seed = seed
            self.cover.setPixmap(
                cover if cover is not None else cover_pixmap(self._cover_px, seed, radius=self._cover_radius)
            )

    def set_library_state(self, in_library: bool, *, enabled: bool = True) -> None:
        self.library_btn.setEnabled(bool(enabled))
        self.library_btn.set_in_library(bool(in_library))

    def set_position(self, ms: int) -> None:
        self._position_ms = max(0, int(ms))
        if not self._seeking and not self.seek.isSliderDown():
            self.seek.blockSignals(True)
            self.seek.setValue(int(ms))
            self.seek.blockSignals(False)
            self.pos_label.setText(ms_to_text(ms))
        self._update_classic_time()

    def set_duration(self, ms: int) -> None:
        self._duration_ms = max(0, int(ms))
        self.seek.setRange(0, max(0, int(ms)))
        self.dur_label.setText(ms_to_text(ms))
        self._update_classic_time()

    def set_shuffle(self, enabled: bool) -> None:
        self.shuffle_btn.blockSignals(True)
        self.shuffle_btn.setChecked(bool(enabled))
        self.shuffle_btn._refresh_icon()
        self.shuffle_btn.blockSignals(False)

    def set_repeat(self, mode: str) -> None:
        self._repeat_mode = mode if mode in ("off", "all", "one") else "off"
        self._update_repeat_button()
