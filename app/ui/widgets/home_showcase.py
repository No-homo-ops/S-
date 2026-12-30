"""VK Music home showcase: VK Mix hero, curated cards, playlists and track grids."""
from __future__ import annotations

import math

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.services.showcase_service import MOODS
from app.ui.layout_metrics import BOTTOM_OVERLAY_CLEARANCE
from app.ui.theme import PALETTE, icon, is_background_active
from app.ui.ui_animations import HeroGradientAnimator, attach_press_feedback
from app.ui.widgets.playlist_carousel import PlaylistCarousel
from app.ui.widgets.track_list import TrackListWidget

HERO_HEIGHT = 224
HERO_RADIUS = 16


def _paint_soft_glow(p: QPainter, rect, cx: float, cy: float, radius: float, color: str, alpha: float) -> None:
    """Soft blurry spot via a multi-stop radial gradient (painted in QPainter)."""
    a = max(0, min(255, int(alpha)))
    grad = QRadialGradient(cx, cy, max(1.0, radius))
    inner = QColor(color)
    inner.setAlpha(a)
    mid = QColor(color)
    mid.setAlpha(int(a * 0.55))
    outer = QColor(color)
    outer.setAlpha(int(a * 0.16))
    edge = QColor(color)
    edge.setAlpha(0)
    grad.setColorAt(0.0, inner)
    grad.setColorAt(0.42, mid)
    grad.setColorAt(0.76, outer)
    grad.setColorAt(1.0, edge)
    p.fillRect(rect, grad)


class MixHero(QWidget):
    play_requested = Signal()
    mood_changed = Signal(str)        # legacy hook (settings are now edited in the dialog)
    settings_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("MixHero")
        self.setFixedHeight(HERO_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        self._mood = "default"
        self._filters: dict[str, str | None] = {"mood": None, "familiarity": None, "language": None}
        self._phase = 0.0
        self._playing = False

        # 1. Round dark Play/Pause button (48x48) with white icon.
        self.play_btn = QPushButton(self)
        self.play_btn.setObjectName("MixPlayCircle")
        self.play_btn.setFixedSize(48, 48)
        self.play_btn.setIcon(icon("play", 22, PALETTE["white"]))
        self.play_btn.setIconSize(QSize(22, 22))
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setToolTip("Слушать VK Микс")
        self.play_btn.setAccessibleName("Слушать VK Микс")
        self.play_btn.clicked.connect(self.play_requested.emit)
        attach_press_feedback(self.play_btn, base_size=22, press_size=18)

        # 2. Title + subtitle, strictly centered.
        self.title_lbl = QLabel("Слушать VK Микс", self)
        self.title_lbl.setObjectName("MixTitle")
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.subtitle_lbl = QLabel("Музыкальные рекомендации для вас", self)
        self.subtitle_lbl.setObjectName("MixSubtitle")
        self.subtitle_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.subtitle_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        # 4. Translucent capsule «Настроить» with tune icon + optional accented dot.
        self.configure_btn = QPushButton("Настроить", self)
        self.configure_btn.setObjectName("MixConfigureButton")
        self.configure_btn.setIcon(icon("tune", 16, PALETTE["icon_idle"]))
        self.configure_btn.setIconSize(QSize(16, 16))
        self.configure_btn.setFixedHeight(36)
        self.configure_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.configure_btn.setToolTip("Настроить VK Микс")
        self.configure_btn.clicked.connect(self.settings_requested.emit)
        self.settings_btn = self.configure_btn
        self.customize_btn = self.configure_btn

        self.filter_dot = QLabel("●", self)
        self.filter_dot.setObjectName("MixFilterDot")
        self.filter_dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.filter_dot.setToolTip("Активные фильтры VK Микса")
        self.filter_dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.filter_dot.setVisible(False)
        self.filter_badge = self.filter_dot

        config_row = QHBoxLayout()
        config_row.setContentsMargins(0, 0, 0, 0)
        config_row.setSpacing(5)
        config_row.addStretch(1)
        config_row.addWidget(self.configure_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        config_row.addWidget(self.filter_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        config_row.addStretch(1)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(0)
        root.addStretch(1)
        root.addWidget(self.play_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        root.addSpacing(10)
        root.addWidget(self.title_lbl, 0)
        root.addSpacing(3)
        root.addWidget(self.subtitle_lbl, 0)
        root.addSpacing(14)
        root.addLayout(config_row)
        root.addStretch(1)

        self.gradient_anim = HeroGradientAnimator(self, self._on_phase, parent=self)

    def set_mood(self, mood: str, *, emit: bool = False) -> None:
        if mood not in MOODS:
            mood = "default"
        self._mood = mood
        if emit:
            self.mood_changed.emit(self._mood)

    @property
    def mood(self) -> str:
        return self._mood

    def set_filters_state(self, settings: dict | None) -> None:
        settings = settings if isinstance(settings, dict) else {}
        self._filters = {
            "mood": settings.get("mood") or None,
            "familiarity": settings.get("familiarity") or None,
            "language": settings.get("language") or None,
        }
        count = sum(1 for v in self._filters.values() if v)
        self.filter_dot.setVisible(count > 0)
        self.configure_btn.setToolTip(
            f"Настроить VK Микс · активных фильтров: {count}" if count else "Настроить VK Микс"
        )

    def set_filter_state(self, settings: dict | None) -> None:
        self.set_filters_state(settings)

    @property
    def active_filter_count(self) -> int:
        return sum(1 for v in self._filters.values() if v)

    def set_playing(self, playing: bool) -> None:
        playing = bool(playing)
        state = "true" if playing else "false"
        if self._playing == playing and self.play_btn.property("playing") == state:
            return
        self._playing = playing
        self.play_btn.setIcon(icon("pause" if playing else "play", 22, PALETTE["white"]))
        tip = "Пауза" if playing else "Слушать VK Микс"
        self.play_btn.setToolTip(tip)
        self.play_btn.setAccessibleName(tip)
        self.play_btn.setProperty("playing", "true" if playing else "false")
        self.play_btn.style().unpolish(self.play_btn)
        self.play_btn.style().polish(self.play_btn)

    def set_mix_playing(self, playing: bool) -> None:
        self.gradient_anim.set_mix_playing(playing)

    def stop_animations(self) -> None:
        self.gradient_anim.stop_now()

    def refresh_theme(self) -> None:
        self.play_btn.setIcon(icon("pause" if self._playing else "play", 22, PALETTE["white"]))
        self.configure_btn.setIcon(icon("tune", 16, PALETTE["icon_idle"]))
        self.update()

    def _on_phase(self, phase: float) -> None:
        self._phase = phase
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self.gradient_anim.refresh()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self.gradient_anim.stop_now()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt API)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        rect = self.rect().adjusted(0, 0, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(float(rect.x()), float(rect.y()), float(rect.width()), float(rect.height()),
                            float(HERO_RADIUS), float(HERO_RADIUS))

        # Base #1C1C1E card with three soft blurred color spots: violet left,
        # teal-green near the center, blue right. They gently breathe/shift only
        # while the mix is playing (phase is advanced by HeroGradientAnimator).
        phase = self._phase
        p.save()
        p.setClipPath(path)
        mix_bg = QColor(PALETTE["mix_bg"])
        if is_background_active():
            mix_bg.setAlphaF(0.86)
        p.fillPath(path, mix_bg)

        s1 = math.sin(phase) if phase else 0.0
        s2 = (math.sin(phase * 0.8 + 1.3) - math.sin(1.3)) if phase else 0.0
        s3 = (math.sin(phase * 1.1 + 2.2) - math.sin(2.2)) if phase else 0.0

        _paint_soft_glow(
            p, self.rect(),
            w * (0.13 + 0.035 * s1), h * (0.48 + 0.10 * s2), w * 0.44,
            PALETTE["mix_purple"], 128 + 22 * s1,
        )
        _paint_soft_glow(
            p, self.rect(),
            w * (0.50 + 0.030 * s2), h * (0.54 + 0.12 * s1), w * 0.38,
            PALETTE["mix_teal"], 88 + 18 * s3,
        )
        _paint_soft_glow(
            p, self.rect(),
            w * (0.88 + 0.030 * s3), h * (0.46 + 0.10 * s2), w * 0.42,
            PALETTE["mix_blue"], 122 + 22 * s2,
        )
        p.restore()

        p.setPen(QPen(QColor(PALETTE["border"]), 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()


class TrackGridSection(QWidget):
    """Section title + two side-by-side 5-row 52px track columns (10 tracks total)."""

    def __init__(self, title: str, *, cover_provider=None, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("TrackGridSection")

        self.heading = QLabel(title, self)
        self.heading.setObjectName("SectionHeading")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(self.heading)

        cols = QHBoxLayout()
        cols.setContentsMargins(0, 0, 0, 0)
        cols.setSpacing(14)
        self.track_lists: list[TrackListWidget] = []
        for _ in range(2):
            card = QFrame(self)
            card.setObjectName("ContentCard")
            card_lay = QVBoxLayout(card)
            card_lay.setContentsMargins(6, 6, 6, 6)
            card_lay.setSpacing(0)
            tl = TrackListWidget(card, cover_provider=cover_provider)
            tl.set_grid_mode(5)
            card_lay.addWidget(tl)
            self.track_lists.append(tl)
            cols.addWidget(card, 1)

        lay.addLayout(cols)
        self._rows: list[dict] = []

    def set_tracks(self, rows: list[dict]) -> None:
        self._rows = list(rows or [])
        left = self._rows[0::2][:5]
        right = self._rows[1::2][:5]
        self.track_lists[0].set_tracks(left)
        self.track_lists[1].set_tracks(right)

    def set_playing_track(self, track_id: str | None, playing: bool) -> None:
        for tl in self.track_lists:
            tl.set_playing_track(track_id, playing)

    def all_tracks(self) -> list[dict]:
        return list(self._rows)


class HomeShowcase(QWidget):
    """Contents of the «Главная» vertical scroll area."""

    mix_play_requested = Signal()
    mix_mood_changed = Signal(str)
    mix_settings_requested = Signal()

    def __init__(self, *, cover_provider=None, track_cover_provider=None, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("HomeShowcase")
        self.setMinimumWidth(0)

        self.hero = MixHero(self)

        self.collections_carousel = PlaylistCarousel(parent=self, title="Собрано для вас", cover_provider=cover_provider)

        self.playlists_carousel = PlaylistCarousel(parent=self, title="Ваши плейлисты", cover_provider=cover_provider)

        self.recent_section = TrackGridSection("Недавно прослушанные", cover_provider=track_cover_provider, parent=self)
        self.new_section = TrackGridSection("Новые треки / Рекомендации", cover_provider=track_cover_provider, parent=self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 6, 28, BOTTOM_OVERLAY_CLEARANCE)
        lay.setSpacing(22)
        lay.addWidget(self.hero)
        lay.addWidget(self.collections_carousel)
        lay.addWidget(self.playlists_carousel)
        lay.addWidget(self.recent_section)
        lay.addWidget(self.new_section)
        lay.addStretch(1)

        self.hero.play_requested.connect(self.mix_play_requested)
        self.hero.mood_changed.connect(self.mix_mood_changed)
        self.hero.settings_requested.connect(self.mix_settings_requested)

    def set_mix_filters(self, settings: dict | None) -> None:
        self.hero.set_filters_state(settings)

    def set_playing_state(self, *, track_id: str | None, playing: bool, mix_playing: bool) -> None:
        self.hero.set_playing(mix_playing)
        self.hero.set_mix_playing(mix_playing)
        self.recent_section.set_playing_track(track_id, playing)
        self.new_section.set_playing_track(track_id, playing)

    def all_track_lists(self) -> list[TrackListWidget]:
        return self.recent_section.track_lists + self.new_section.track_lists

    def refresh_covers(self) -> None:
        self.collections_carousel.refresh_covers()
        self.playlists_carousel.refresh_covers()

    def stop_animations(self) -> None:
        self.hero.stop_animations()

    def refresh_theme(self) -> None:
        self.hero.refresh_theme()
        for carousel in (self.collections_carousel, self.playlists_carousel):
            refresh = getattr(carousel, "refresh_theme", None)
            if callable(refresh):
                refresh()
        for section in (self.recent_section, self.new_section):
            for tl in section.track_lists:
                tl.viewport().update()
        self.update()
