"""Meridius Classic Home: algorithm tiles and a dense adaptive playlist grid."""
from __future__ import annotations

import math
from typing import Callable

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.services.showcase_service import MOOD_LABELS_LOOKUP
from app.ui.theme import PALETTE, ElidedLabel, cover_pixmap, icon
from app.ui.ui_animations import AnimatedPlayPauseButton, HeroGradientAnimator
from app.ui.ui_i18n import t

TILE_W = 156
TILE_H = 192
TILE_RADIUS = 6
PLAYLIST_CARD_W = 144
PLAYLIST_COVER = 144
PLAYLIST_CARD_H = 170
PLAYLIST_RADIUS = 4
MAX_PLAYLIST_COLS = 7

TILE_GRADIENTS: tuple[tuple[str, str], ...] = (
    ("#2D6BFF", "#1736A6"),
    ("#8B4DFF", "#4A22B8"),
    ("#FF4D8D", "#B01D58"),
    ("#17C784", "#0A7A52"),
    ("#2463E8", "#4B2AB8"),
)

TILE_KEYS: tuple[str, ...] = (
    "classic.tile.for_you",
    "classic.tile.discoveries",
    "classic.tile.day1",
    "classic.tile.day2",
    "classic.tile.week",
)


class MixPlayPauseButton(AnimatedPlayPauseButton):
    """48x48 translucent dark Play/Pause button for the classic VK Mix tile.

    Reuses AnimatedPlayPauseButton's 200ms OutCubic play->pause morph, click
    0.92->1.0 scale response and hover tracking; only the squircle radii
    (14<->18), size (48) and translucent dark backdrop differ.
    """

    MORPH_DURATION_MS = 200
    RADIUS_PLAY = 14.0
    RADIUS_PAUSE = 18.0
    BUTTON_SIZE = 48

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicMixPlayButton")
        # Keep the public flag/behavior from AnimatedPlayPauseButton but not its QSS objectName.
        self.setFixedSize(self.BUTTON_SIZE, self.BUTTON_SIZE)
        self.setToolTip("Запустить VK Микс")
        self.setAccessibleName("Запустить VK Микс")

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        return QSize(self.BUTTON_SIZE, self.BUTTON_SIZE)

    def set_playing(self, playing: bool, *, animate: bool = True) -> None:
        super().set_playing(playing, animate=animate)
        text = "Пауза VK Микс" if playing else "Запустить VK Микс"
        self.setToolTip(text)
        self.setAccessibleName(text)

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0
        hovered = self._hovered or self.underMouse()
        # Soft dark backing: rgba(20,20,24,175) -> rgba(20,20,24,215) on hover/press.
        bg = QColor(20, 20, 24, 215 if (hovered or self.isDown()) else 175)
        painter.save()
        painter.translate(cx, cy)
        painter.scale(self._scale, self._scale)
        half_w, half_h = (w - 1.0) / 2.0, (h - 1.0) / 2.0
        radius = self.current_radius
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(
            QRectF(-half_w, -half_h, half_w * 2.0, half_h * 2.0),
            radius,
            radius,
        )
        self._draw_glyph(painter)
        painter.restore()
        painter.end()


class ClassicMixTile(QFrame):
    """First tile of «Собрано алгоритмами»: animated VK Mix linear gradient."""

    play_requested = Signal()
    settings_requested = Signal()

    _FAMILIARITY_LABELS = {"familiar": "Знакомое", "unfamiliar": "Незнакомое", "new": "Новинки"}
    _LANGUAGE_LABELS = {"russian": "Русский", "foreign": "Иностранный", "instrumental": "Без слов"}

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicMixTile")
        self.setFixedSize(TILE_W, TILE_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        self._phase = 0.0
        self._playing = False
        self._filters: dict[str, str | None] = {"mood": None, "familiarity": None, "language": None}

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 10, 12)
        lay.setSpacing(6)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(4)
        self.title_label = QLabel("VK Микс")
        self.title_label.setObjectName("ClassicMixTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        tf = QFont("Segoe UI")
        tf.setPixelSize(16)
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(tf)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        head.addWidget(self.title_label, 1)

        self.tune_btn = QPushButton()
        self.tune_btn.setObjectName("ClassicMixTuneButton")
        self.tune_btn.setFixedSize(26, 26)
        self.tune_btn.setIconSize(QSize(15, 15))
        self.tune_btn.setIcon(icon("tune", 15, PALETTE.get("white", "#FFFFFF")))
        self.tune_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tune_btn.setToolTip("Настроить VK Микс")
        self.tune_btn.setAccessibleName("Настроить VK Микс")
        self.tune_btn.clicked.connect(self.settings_requested.emit)
        head.addWidget(self.tune_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)
        lay.addStretch(1)

        self.subtitle_label = QLabel("Слушать рекомендации")
        self.subtitle_label.setObjectName("ClassicMixSubtitle")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        sf = QFont("Segoe UI")
        sf.setPixelSize(11)
        self.subtitle_label.setFont(sf)
        self.subtitle_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.subtitle_label, 0)

        # Centered between title and subtitle, away from the top-right tune button.
        self.play_btn = MixPlayPauseButton(self)
        self.play_btn.move((TILE_W - self.play_btn.width()) // 2, (TILE_H - self.play_btn.height()) // 2)
        self.play_btn.clicked.connect(self._on_play_button_clicked)
        self.play_btn.raise_()

        self.gradient_anim = HeroGradientAnimator(self, self._on_phase, parent=self)
        self._update_subtitle()

    def _on_play_button_clicked(self, _checked: bool = False) -> None:
        self.play_requested.emit()

    def _on_phase(self, phase: float) -> None:
        self._phase = float(phase)
        self.update()

    def set_playing(self, playing: bool) -> None:
        self._playing = bool(playing)
        self.play_btn.set_playing(self._playing)
        self.gradient_anim.set_mix_playing(self._playing)
        self.update()

    def set_mix_playing(self, playing: bool) -> None:
        self.set_playing(playing)

    def set_filters_state(self, settings: dict | None) -> None:
        data = settings if isinstance(settings, dict) else {}
        mood = data.get("mood")
        if mood in (None, "", "default"):
            mood = None
        familiarity = data.get("familiarity")
        if familiarity not in self._FAMILIARITY_LABELS:
            familiarity = None
        language = data.get("language")
        if language not in self._LANGUAGE_LABELS:
            language = None
        self._filters = {"mood": mood, "familiarity": familiarity, "language": language}
        self._update_subtitle()

    def _update_subtitle(self) -> None:
        labels: list[str] = []
        mood = self._filters.get("mood")
        if mood:
            labels.append(str(MOOD_LABELS_LOOKUP.get(mood, mood)))
        fam = self._filters.get("familiarity")
        if fam:
            labels.append(self._FAMILIARITY_LABELS.get(fam, fam))
        lang = self._filters.get("language")
        if lang:
            labels.append(self._LANGUAGE_LABELS.get(lang, lang))
        if labels:
            text = "Фильтры: " + ", ".join(labels)
            self.subtitle_label.setToolTip("Активные фильтры VK Микса: " + ", ".join(labels))
        else:
            text = "Слушать рекомендации"
            self.subtitle_label.setToolTip("VK Микс с текущими настройками")
        self.subtitle_label.setText(text)

    def stop_animations(self) -> None:
        self.gradient_anim.stop_now()

    def refresh_animations(self) -> None:
        self.gradient_anim.refresh()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        self.gradient_anim.refresh()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt API)
        self.gradient_anim.stop_now()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0.0, 0.0, float(self.width()), float(self.height())), TILE_RADIUS, TILE_RADIUS)
        painter.setClipPath(clip)

        w = float(self.width())
        h = float(self.height())
        phase = self._phase
        angle = -0.65 + 0.5 * math.sin(phase * 0.75)
        radius = math.hypot(w, h) / 2.0
        cx, cy = w / 2.0, h / 2.0
        dx, dy = math.cos(angle) * radius, math.sin(angle) * radius
        grad = QLinearGradient(cx - dx, cy - dy, cx + dx, cy + dy)
        # Pure multi-stop linear gradient: deep blue -> violet -> teal-green -> deep blue.
        grad.setColorAt(0.0, QColor("#143FE0"))
        p1 = max(0.08, min(0.46, 0.34 + 0.07 * math.sin(phase * 0.9)))
        grad.setColorAt(p1, QColor("#6B3CF4"))
        p2 = max(p1 + 0.12, min(0.88, 0.68 + 0.07 * math.cos(phase * 0.8)))
        grad.setColorAt(p2, QColor("#12B99B"))
        grad.setColorAt(1.0, QColor("#1A46D8"))
        painter.fillRect(self.rect(), grad)
        painter.end()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            pos = event.position().toPoint()
            if (not self.tune_btn.geometry().contains(self.tune_btn.mapFromParent(pos))
                    and not self.play_btn.geometry().contains(pos)):
                self.play_requested.emit()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def refresh_theme(self) -> None:
        self.tune_btn.setIcon(icon("tune", 15, PALETTE.get("white", "#FFFFFF")))
        self.play_btn.refresh_theme()
        self.update()

    def refresh_language(self) -> None:
        self._update_subtitle()
        self.update()


class ClassicAlgoTile(QFrame):
    """Bright 156x192 gradient tile with a large title and short caption."""

    activated = Signal(dict)

    def __init__(self, index: int, title: str, subtitle: str, payload: dict | None, parent=None) -> None:
        super().__init__(parent)
        self.index = int(index)
        self.payload = dict(payload or {})
        self.setObjectName("ClassicAlgoTile")
        self.setFixedSize(TILE_W, TILE_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor if payload else Qt.CursorShape.ArrowCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 12, 12)
        lay.setSpacing(6)
        self.title_label = QLabel(title)
        self.title_label.setObjectName("ClassicTileTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        tf = QFont("Segoe UI")
        tf.setPixelSize(16)
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_label.setFont(tf)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.title_label, 0)
        lay.addStretch(1)
        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setObjectName("ClassicTileSubtitle")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        sf = QFont("Segoe UI")
        sf.setPixelSize(11)
        self.subtitle_label.setFont(sf)
        self.subtitle_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.subtitle_label, 0)

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        c1, c2 = TILE_GRADIENTS[self.index % len(TILE_GRADIENTS)]
        grad = QLinearGradient(0.0, 0.0, float(self.width()), float(self.height()))
        grad.setColorAt(0.0, QColor(c1))
        grad.setColorAt(1.0, QColor(c2))
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), TILE_RADIUS, TILE_RADIUS)
        painter.fillPath(path, grad)
        painter.end()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self.payload and self.rect().contains(event.position().toPoint()):
            self.activated.emit(dict(self.payload))
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ClassicPlaylistCard(QFrame):
    """Dense square playlist card (144px cover radius 4, one elided title line)."""

    activated = Signal(dict)

    def __init__(self, row: dict, *, cover_provider: Callable[[dict], object] | None = None, parent=None) -> None:
        super().__init__(parent)
        self.row = dict(row or {})
        self._cover_provider = cover_provider
        self._seed = str(self.row.get("id") or self.row.get("title") or "playlist")
        self.setObjectName("ClassicPlaylistCard")
        self.setFixedSize(PLAYLIST_CARD_W, PLAYLIST_CARD_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.cover = QLabel()
        self.cover.setObjectName("ClassicPlaylistCover")
        self.cover.setFixedSize(PLAYLIST_COVER, PLAYLIST_COVER)
        self.cover.setScaledContents(True)
        self.cover.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.cover, 0)
        self.title_label = ElidedLabel(str(self.row.get("title") or "Плейлист"))
        self.title_label.setObjectName("ClassicPlaylistTitle")
        self.title_label.setFixedSize(PLAYLIST_CARD_W, 18)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.title_label, 0)
        self.refresh_cover()

    def refresh_cover(self) -> None:
        pix = None
        if self._cover_provider is not None:
            try:
                pix = self._cover_provider(self.row)
            except Exception:
                pix = None
        if pix is None or getattr(pix, "isNull", lambda: True)():
            pix = cover_pixmap(PLAYLIST_COVER, self._seed, radius=PLAYLIST_RADIUS)
        self.cover.setPixmap(pix)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.activated.emit(dict(self.row))
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ClassicPlaylistsGrid(QWidget):
    """Adaptive dense grid (up to 7 cards per row on wide layouts)."""

    playlist_activated = Signal(dict)

    def __init__(self, *, cover_provider: Callable[[dict], object] | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicPlaylistsGrid")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._cover_provider = cover_provider
        self._rows: list[dict] = []
        self._cards: list[ClassicPlaylistCard] = []
        self._cols = 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(16)

    def set_playlists(self, rows: list[dict]) -> None:
        new_rows = [dict(r) for r in (rows or []) if isinstance(r, dict)]
        if [
            (str(r.get("id") or ""), str(r.get("title") or ""), str(r.get("cover_url") or ""))
            for r in new_rows
        ] == [
            (str(r.get("id") or ""), str(r.get("title") or ""), str(r.get("cover_url") or ""))
            for r in self._rows
        ]:
            self._rows = new_rows
            for card, row in zip(self._cards, new_rows):
                card.row = dict(row)
                card.title_label.setText(str(row.get("title") or "Плейлист"))
                card.refresh_cover()
            self._reflow(force=True)
            return
        while self.grid.count():
            item = self.grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._cards = []
        self._rows = new_rows
        for row in self._rows:
            card = ClassicPlaylistCard(row, cover_provider=self._cover_provider)
            card.activated.connect(self.playlist_activated)
            self._cards.append(card)
        self._cols = 0
        self._reflow(force=True)

    def _column_count(self) -> int:
        avail = max(PLAYLIST_CARD_W, int(self.width()))
        cols = (avail + 12) // (PLAYLIST_CARD_W + 12)
        return max(1, min(MAX_PLAYLIST_COLS, cols))

    def _reflow(self, *, force: bool = False) -> None:
        cols = self._column_count()
        if not force and cols == self._cols and self.grid.count() == len(self._cards):
            return
        self._cols = cols
        while self.grid.count():
            self.grid.takeAt(0)
        for i, card in enumerate(self._cards):
            row, col = divmod(i, cols)
            self.grid.addWidget(card, row, col, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.updateGeometry()

    def refresh_covers(self) -> None:
        for card in self._cards:
            card.refresh_cover()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._reflow()

    @property
    def columns(self) -> int:
        return self._cols


class ClassicHome(QWidget):
    """Scrollable content for the «Главная» tab in Meridius Classic."""

    collection_activated = Signal(dict)
    playlist_activated = Signal(dict)
    mix_play_requested = Signal()
    mix_settings_requested = Signal()

    def __init__(
        self,
        *,
        cover_provider: Callable[[dict], object] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ClassicHome")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._cover_provider = cover_provider
        self._collections: list[dict] = []
        self._tile_payloads: list[tuple[str, str, dict | None]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 88)
        root.setSpacing(14)

        self.collected_title = QLabel(t("classic.collected"))
        self.collected_title.setObjectName("ClassicSectionTitle")
        root.addWidget(self.collected_title)

        self.algo_scroll = QScrollArea()
        self.algo_scroll.setObjectName("ClassicAlgoScroll")
        self.algo_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.algo_scroll.setWidgetResizable(True)
        self.algo_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.algo_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.algo_scroll.setFixedHeight(TILE_H + 18)
        self.algo_scroll.setMinimumWidth(0)
        self.algo_scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.algo_content = QWidget()
        self.algo_content.setObjectName("ClassicAlgoContent")
        self.algo_layout = QHBoxLayout(self.algo_content)
        self.algo_layout.setContentsMargins(0, 0, 0, 0)
        self.algo_layout.setSpacing(12)
        self.algo_scroll.setWidget(self.algo_content)
        root.addWidget(self.algo_scroll)

        self.playlists_title = QLabel(t("classic.your_playlists"))
        self.playlists_title.setObjectName("ClassicSectionTitle")
        root.addWidget(self.playlists_title)

        self.playlists_grid = ClassicPlaylistsGrid(cover_provider=cover_provider)
        self.playlists_grid.playlist_activated.connect(self.playlist_activated)
        root.addWidget(self.playlists_grid)
        root.addStretch(1)

        self.mix_tile = ClassicMixTile(self)
        self.mix_tile.play_requested.connect(self.mix_play_requested)
        self.mix_tile.settings_requested.connect(self.mix_settings_requested)
        self._rebuild_tiles()

    # ----------------------------------------------------------- data/model

    def _tile_specs(self) -> list[tuple[str, str, dict | None]]:
        cols = [c for c in self._collections if isinstance(c, dict)]
        by_id = {str(c.get("id") or ""): c for c in cols}

        def pick(*keys: str, fallback: int = 0) -> dict | None:
            for key in keys:
                if key in by_id:
                    return by_id[key]
            if cols:
                return cols[min(fallback, len(cols) - 1)]
            return None

        sources = [
            pick("smart_similar", "smart_new", fallback=0),
            pick("smart_disc", fallback=4),
            pick("smart_day", fallback=0),
            pick("smart_new", fallback=3),
            pick("smart_recent", "smart_cached", fallback=1),
        ]
        out: list[tuple[str, str, dict | None]] = []
        for key, payload in zip(TILE_KEYS, sources):
            title = t(key)
            caption = ""
            if payload:
                caption = str(payload.get("subtitle") or payload.get("title") or "").strip()
            out.append((title, caption or t("classic.tile.subtitle"), payload))
        return out

    def _rebuild_tiles(self) -> None:
        while self.algo_layout.count():
            item = self.algo_layout.takeAt(0)
            w = item.widget()
            if w is None or w is self.mix_tile:
                continue
            w.setParent(None)
            w.deleteLater()
        self._tile_payloads = self._tile_specs()
        # VK Mix is always the first tile, before «Для вас» and the other collections.
        self.algo_layout.addWidget(self.mix_tile, 0)
        for i, (title, subtitle, payload) in enumerate(self._tile_payloads):
            tile = ClassicAlgoTile(i, title, subtitle, payload)
            tile.activated.connect(self.collection_activated)
            self.algo_layout.addWidget(tile, 0)
        self.algo_layout.addStretch(1)
        self.algo_layout.invalidate()
        self.algo_content.setMinimumWidth(0)
        self.algo_layout.activate()
        self.algo_content.setMinimumWidth(max(0, self.algo_layout.sizeHint().width()))
        if self.algo_content.width() < self.algo_content.minimumWidth():
            self.algo_content.resize(self.algo_content.minimumWidth(), self.algo_content.height())

    def set_collections(self, collections: list[dict]) -> None:
        self._collections = [dict(c) for c in (collections or []) if isinstance(c, dict)]
        self._rebuild_tiles()

    def set_playlists(self, rows: list[dict]) -> None:
        self.playlists_grid.set_playlists(rows)

    def refresh_covers(self) -> None:
        self.playlists_grid.refresh_covers()

    def set_mix_playing(self, playing: bool) -> None:
        self.mix_tile.set_playing(playing)

    def set_mix_filters(self, settings: dict | None) -> None:
        self.mix_tile.set_filters_state(settings)

    def stop_animations(self) -> None:
        self.mix_tile.stop_animations()

    def refresh_animations(self) -> None:
        self.mix_tile.refresh_animations()

    def refresh_language(self) -> None:
        self.collected_title.setText(t("classic.collected"))
        self.playlists_title.setText(t("classic.your_playlists"))
        self.mix_tile.refresh_language()
        self._rebuild_tiles()

    def refresh_theme(self) -> None:
        self.mix_tile.refresh_theme()
        self.update()
        self.playlists_grid.update()
