"""Horizontal section tabs (Главная / Моя музыка / Обзор / Плейлисты / Настройки)
inside a compact floating «island» capsule (#TopNavIsland). The active tab is
highlighted only by its soft pill background (styled in theme.qss); there is no
sliding indicator line anymore."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QSizePolicy, QWidget

from app.ui.ui_i18n import t


TAB_KINDS = ("home", "vk_library", "discover", "playlists", "settings")

TABS = [
    ("Главная", "home"),
    ("Моя музыка", "vk_library"),
    ("Обзор", "discover"),
    ("Плейлисты", "playlists"),
    ("Настройки", "settings"),
]

ISLAND_HEIGHT = 46


class SectionTabs(QWidget):
    section_selected = Signal(str, dict)  # kind, payload

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SectionTabs")
        self._buttons: dict[str, QPushButton] = {}
        self._active: str = ""

        # Outer transparent strip: external margins from the window edges
        # (10px top, 14px sides, 4px bottom) around the centered capsule.
        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 4)
        outer.setSpacing(0)

        self.island = QFrame(self)
        self.island.setObjectName("TopNavIsland")
        self.island.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.island.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.island.setFixedHeight(ISLAND_HEIGHT)

        # QSS padding: 4px 6px handles the inner inset, so layout margins stay 0.
        row = QHBoxLayout(self.island)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        for _label, kind in TABS:
            btn = QPushButton(t(f"nav.{kind}"))
            btn.setObjectName("SectionTab")
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
            btn.clicked.connect(lambda _checked=False, k=kind: self._on_tab(k))
            row.addWidget(btn, 0)
            self._buttons[kind] = btn
        row.addStretch(1)
        self.trailing = row

        outer.addStretch(1)
        outer.addWidget(self.island, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addStretch(1)

        self.select("home")

    def select(self, kind: str, *, animate: bool = True) -> None:
        # `animate` is kept for API compatibility; switching tabs now only
        # changes the checked pill background/text colour via QSS.
        if kind not in self._buttons:
            return
        self._active = kind
        for key, btn in self._buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == kind)
            btn.blockSignals(False)

    def refresh_language(self) -> None:
        for kind, btn in self._buttons.items():
            btn.setText(t(f"nav.{kind}"))
        self.update()

    @property
    def active(self) -> str:
        return self._active

    def add_trailing(self, widget: QWidget) -> None:
        self.trailing.addWidget(widget)

    def _on_tab(self, kind: str) -> None:
        self.select(kind, animate=True)
        self.section_selected.emit(kind, {"kind": kind})


# Compatibility alias for any existing imports.
PlaylistSidebar = SectionTabs
