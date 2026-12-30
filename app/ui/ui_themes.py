"""Five dark color schemes and QSS template rendering for VK Music Player."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from string import Template

from app.ui.ui_icons import checkmark_svg_url_async


DEFAULT_THEME_ID = "vk_blue"


@dataclass(frozen=True, slots=True)
class ThemeSpec:
    id: str
    name: str
    bg: str
    surface: str
    border: str
    accent: str
    accent_hover: str
    accent_soft: str

    def __getitem__(self, key: str):
        try:
            return getattr(self, str(key))
        except AttributeError as exc:
            raise KeyError(key) from exc

    def get(self, key: str, default=None):
        return getattr(self, str(key), default)


THEME_SPECS: tuple[ThemeSpec, ...] = (
    ThemeSpec(
        id="vk_blue",
        name="Ночной синий",
        bg="#141414",
        surface="#1E1E22",
        border="#333333",
        accent="#2688EB",
        accent_hover="#3B96F0",
        accent_soft="#263547",
    ),
    ThemeSpec(
        id="obsidian_violet",
        name="Чёрный с фиолетовым",
        bg="#0E0D12",
        surface="#181622",
        border="#2D283E",
        accent="#8B5CF6",
        accent_hover="#A78BFA",
        accent_soft="#2B2144",
    ),
    ThemeSpec(
        id="deep_emerald",
        name="Графит и изумруд",
        bg="#101413",
        surface="#18201E",
        border="#283834",
        accent="#10B981",
        accent_hover="#34D399",
        accent_soft="#19352D",
    ),
    ThemeSpec(
        id="crimson_noir",
        name="Уголь и рубин",
        bg="#121011",
        surface="#1E191B",
        border="#362A2E",
        accent="#E54865",
        accent_hover="#F2647E",
        accent_soft="#3B1E26",
    ),
    ThemeSpec(
        id="amber_slate",
        name="Тёмный сланец и янтарь",
        bg="#121210",
        surface="#1D1C18",
        border="#35322A",
        accent="#F59E0B",
        accent_hover="#FBBF24",
        accent_soft="#382B14",
    ),
)

THEMES: dict[str, ThemeSpec] = {spec.id: spec for spec in THEME_SPECS}
THEME_ORDER: tuple[str, ...] = tuple(spec.id for spec in THEME_SPECS)

LAYOUT_ISLANDS = "islands"
LAYOUT_CLASSIC = "meridius_classic"
LAYOUT_PRESET_ORDER: tuple[str, ...] = (LAYOUT_ISLANDS, LAYOUT_CLASSIC)


def normalize_layout_preset(value: object) -> str:
    raw = str(value or "").strip().lower()
    if raw == LAYOUT_CLASSIC:
        return LAYOUT_CLASSIC
    return LAYOUT_ISLANDS


def _rgb(color: str) -> tuple[int, int, int]:
    value = str(color or "").strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) >= 8:
        value = value[-6:]
    if len(value) != 6:
        return (0, 0, 0)
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{max(0, min(255, int(round(c)))):02X}" for c in rgb)


def mix(color_a: str, color_b: str, t: float) -> str:
    ar, ag, ab = _rgb(color_a)
    br, bg, bb = _rgb(color_b)
    k = max(0.0, min(1.0, float(t)))
    return _hex((ar + (br - ar) * k, ag + (bg - ag) * k, ab + (bb - ab) * k))


def with_alpha(color: str, alpha: int) -> str:
    r, g, b = _rgb(color)
    return f"#{max(0, min(255, int(alpha))):02X}{r:02X}{g:02X}{b:02X}"


def rgba(color: str, alpha: float) -> str:
    r, g, b = _rgb(color)
    a = max(0.0, min(1.0, float(alpha)))
    return f"rgba({r}, {g}, {b}, {a:.3f})"


def contrast_text(color: str) -> str:
    """Return a readable dark/light foreground for a solid accent color."""
    r, g, b = (c / 255.0 for c in _rgb(color))

    def _lin(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    lum = 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)
    return "#141414" if lum > 0.46 else "#FFFFFF"


# Derived tokens kept identical to the legacy dark-blue palette for the default
# scheme; other schemes derive the same semantics from their base colors.
_LEGACY_VK_BLUE = {
    "surface_hover": "#2C2C2E",
    "surface_pressed": "#333338",
    "border_soft": "#3A3A3D",
    "border_hover": "#3E3E42",
    "field_bg": "#1B1B1D",
    "scrollbar_hover": "#4A4A4D",
    "accent_press": "#1F76CC",
    "accent_soft_hover": "#2F4258",
    "accent_soft_border": "#3B96F0",
    "hero_start": "#1B2A4A",
    "hero_mid": "#241D3B",
    "hero_end": "#1B1B1E",
    "hero_subtitle": "#B8C4D6",
    "track_inactive": "#3A3D42",
    "mix_bg": "#1C1C1E",
    "mix_purple": "#7C4DFF",
    "mix_teal": "#27C4A8",
    "mix_blue": "#2688EB",
    "mix_panel": "#222224",
    "mix_chip": "#2C2C2E",
    "mix_chip_border": "#3E3E42",
    "mix_apply": "#D8DADD",
    "mix_apply_hover": "#EAECEF",
    "mix_apply_pressed": "#D9DCE0",
}


def palette_for(theme_id: str | None, *, layout_preset: str | None = LAYOUT_ISLANDS) -> dict[str, str]:
    """Return the full semantic palette for a theme id (fallback: default)."""
    resolved = theme_id if theme_id in THEMES else DEFAULT_THEME_ID
    if normalize_layout_preset(layout_preset) == LAYOUT_CLASSIC:
        return _classic_palette(resolved)
    spec = THEMES[resolved]
    derived: dict[str, str] = {}
    if resolved == DEFAULT_THEME_ID:
        derived.update(_LEGACY_VK_BLUE)
    else:
        derived.update({
            "surface_hover": mix(spec.surface, "#FFFFFF", 0.075),
            "surface_pressed": mix(mix(spec.surface, spec.border, 0.55), spec.border, 0.35),
            "border_soft": mix(spec.border, spec.surface, 0.35),
            "border_hover": mix(spec.border, spec.accent, 0.24),
            "field_bg": mix(spec.surface, spec.bg, 0.35),
            "scrollbar_hover": mix(spec.border, spec.accent_hover, 0.22),
            "accent_press": mix(spec.accent, "#000000", 0.16),
            "accent_soft_hover": mix(spec.accent_soft, spec.accent_hover, 0.14),
            "accent_soft_border": mix(spec.accent_soft, spec.accent_hover, 0.38),
            "hero_start": mix(spec.bg, spec.accent, 0.28),
            "hero_mid": mix(spec.surface, spec.accent, 0.12),
            "hero_end": spec.surface,
            "hero_subtitle": mix("#E1E3E6", spec.accent_hover, 0.25),
            "track_inactive": mix(spec.border, spec.surface_hover if "surface_hover" in derived else spec.surface, 0.35),
            "mix_bg": mix(spec.surface, spec.bg, 0.45),
            "mix_purple": mix("#7C4DFF", spec.accent_hover, 0.25),
            "mix_teal": mix("#27C4A8", spec.accent_hover, 0.25),
            "mix_blue": spec.accent,
            "mix_panel": mix(spec.surface, "#FFFFFF", 0.03),
            "mix_chip": mix(spec.surface, "#FFFFFF", 0.075),
            "mix_chip_border": mix(spec.border, spec.accent_hover, 0.22),
            "mix_apply": "#D8DADD",
            "mix_apply_hover": "#EAECEF",
            "mix_apply_pressed": "#D9DCE0",
        })
    palette: dict[str, str] = {
        "id": resolved,
        "name": spec.name,
        "bg": spec.bg,
        "surface": spec.surface,
        "surface_alt": mix(spec.surface, spec.bg, 0.35) if resolved != DEFAULT_THEME_ID else "#1C1C1E",
        "border": spec.border,
        "accent": spec.accent,
        "accent_hover": spec.accent_hover,
        "accent_soft": spec.accent_soft,
        "text": "#E1E3E6",
        "muted": "#828282",
        "muted_alt": "#939393",
        "white": "#FFFFFF",
        "accent_text": contrast_text(spec.accent),
        "overlay": "#99000000",
        "overlay_hover": "#66000000",
        "icon_idle": "#C4C7C5",
        "icon_hover": "#E1E3E6",
        "icon_active": spec.accent,
        "icon_active_bg": spec.accent_soft,
        "check_accent": "#4CC38A",
        "check_bg": "#4D4CC38A",
        "check_bg_hover": "#734CC38A",
        "plus_accent": spec.accent,
        "plus_bg": f"#38{spec.accent[1:]}",
        "surface_active": spec.accent_soft,
        "search": derived.get("surface_hover", "#2C2C2E"),
        "surface_hover": derived["surface_hover"],
        "surface_pressed": derived["surface_pressed"],
        "border_soft": derived["border_soft"],
        "border_hover": derived["border_hover"],
        "field_bg": derived["field_bg"],
        "scrollbar_hover": derived["scrollbar_hover"],
        "accent_press": derived["accent_press"],
        "accent_soft_hover": derived["accent_soft_hover"],
        "accent_soft_border": derived["accent_soft_border"],
        "accent_soft_text": mix(spec.accent_hover, "#FFFFFF", 0.35),
        "hero_start": derived["hero_start"],
        "hero_mid": derived["hero_mid"],
        "hero_end": derived["hero_end"],
        "hero_subtitle": derived["hero_subtitle"],
        "track_inactive": derived["track_inactive"],
        "mix_bg": derived["mix_bg"],
        "mix_purple": derived["mix_purple"],
        "mix_teal": derived["mix_teal"],
        "mix_blue": derived["mix_blue"],
        "mix_panel": derived["mix_panel"],
        "mix_chip": derived["mix_chip"],
        "mix_chip_border": derived["mix_chip_border"],
        "mix_apply": derived["mix_apply"],
        "mix_apply_hover": derived["mix_apply_hover"],
        "mix_apply_pressed": derived["mix_apply_pressed"],
        "surface_rgba": rgba(spec.surface, 0.84),
        "surface_strong_rgba": rgba(spec.surface, 0.90),
        "field_rgba": rgba(derived["field_bg"], 0.82),
        "bg_rgba": rgba(spec.bg, 0.28),
    }
    return palette


def theme_specs() -> tuple[ThemeSpec, ...]:
    return THEME_SPECS


def resolve_theme_id(theme_id: str | None) -> str:
    return theme_id if theme_id in THEMES else DEFAULT_THEME_ID


def _classic_palette(resolved: str) -> dict[str, str]:
    """Flat dark 'meridius_classic' palette keeping the selected accent scheme."""
    spec = THEMES[resolved]
    pal = dict(palette_for(resolved, layout_preset=LAYOUT_ISLANDS))
    accent = spec.accent
    accent_hover = spec.accent_hover
    accent_soft = spec.accent_soft
    pal.update({
        "id": resolved,
        "layout": LAYOUT_CLASSIC,
        "bg": "#141416",
        "surface": "#18181B",
        "surface_alt": "#1C1C1F",
        "border": "#222224",
        "border_soft": "#262629",
        "border_hover": "#34343A",
        "field_bg": "#1C1C1F",
        "surface_hover": "#222226",
        "surface_pressed": "#2A2A2F",
        "surface_active": "#252529",
        "scrollbar_hover": "#3A3A40",
        "accent": accent,
        "accent_hover": accent_hover,
        "accent_soft": accent_soft,
        "accent_press": mix(accent, "#000000", 0.18),
        "accent_soft_hover": mix(accent_soft, accent_hover, 0.14),
        "accent_soft_border": mix(accent_soft, accent_hover, 0.38),
        "accent_soft_text": mix(accent_hover, "#FFFFFF", 0.35),
        "accent_text": contrast_text(accent),
        "text": "#F0F0F2",
        "muted": "#8E8E93",
        "muted_alt": "#8E8E93",
        "icon_idle": "#8E8E93",
        "icon_hover": "#F0F0F2",
        "icon_active": accent,
        "icon_active_bg": "#252529",
        "white": "#FFFFFF",
        "track_inactive": "#2E2E33",
        "search": "#1C1C1F",
        "check_accent": "#4CC38A",
        "check_bg": "#4D4CC38A",
        "check_bg_hover": "#734CC38A",
        "plus_accent": accent,
        "plus_bg": f"#38{accent[1:]}",
        "hero_start": "#1A1A1E",
        "hero_mid": "#18181B",
        "hero_end": "#141416",
        "hero_subtitle": "#8E8E93",
        "mix_bg": "#18181B",
        "mix_purple": mix(accent_hover, "#7C4DFF", 0.35),
        "mix_teal": mix(accent_hover, "#27C4A8", 0.35),
        "mix_blue": accent,
        "mix_panel": "#1C1C1F",
        "mix_chip": "#222226",
        "mix_chip_border": "#2E2E33",
        "mix_apply": "#F0F0F2",
        "mix_apply_hover": "#FFFFFF",
        "mix_apply_pressed": "#D8D8DC",
        "sidebar_bg": "#0F0F10",
        "player_bg": "#18181B",
        "player_border": "#262629",
        "classic_line": "#222224",
        "classic_hover": "#222226",
        "classic_active": "#252529",
        "surface_rgba": rgba("#18181B", 0.88),
        "surface_strong_rgba": rgba("#18181B", 0.94),
        "field_rgba": rgba("#1C1C1F", 0.86),
        "bg_rgba": rgba("#141416", 0.42),
    })
    return pal


def theme_qss_template_path() -> Path:
    return Path(__file__).resolve().parent / "styles" / "theme.qss"


# In-memory compiled QSS cache keyed by (layout_preset, theme_id, has_media_bg).
# Repeated style switches reuse the exact string without disk I/O or Template work.
_THEME_QSS_CACHE: dict[tuple[str, str, bool], str] = {}
_THEME_TEMPLATE_TEXT: str | None = None
_THEME_QSS_HITS = 0
_THEME_QSS_MISSES = 0


def _theme_template_text() -> str:
    """Read the QSS template once and keep it in memory."""
    global _THEME_TEMPLATE_TEXT
    if _THEME_TEMPLATE_TEXT is None:
        _THEME_TEMPLATE_TEXT = theme_qss_template_path().read_text(encoding="utf-8")
    return _THEME_TEMPLATE_TEXT


def clear_theme_qss_cache(*, clear_template: bool = True) -> None:
    """Drop compiled QSS strings (and optionally the cached template text)."""
    global _THEME_TEMPLATE_TEXT, _THEME_QSS_HITS, _THEME_QSS_MISSES
    _THEME_QSS_CACHE.clear()
    if clear_template:
        _THEME_TEMPLATE_TEXT = None
    _THEME_QSS_HITS = 0
    _THEME_QSS_MISSES = 0


def theme_qss_cache_info() -> dict[str, int]:
    return {"size": len(_THEME_QSS_CACHE), "hits": _THEME_QSS_HITS, "misses": _THEME_QSS_MISSES}


def background_active_qss(theme_id: str | None, *, layout_preset: str | None = LAYOUT_ISLANDS) -> str:
    """Extra QSS overrides making root surfaces transparent and cards translucent."""
    pal = palette_for(resolve_theme_id(theme_id), layout_preset=layout_preset)
    surface = pal["surface_rgba"]
    strong = pal["surface_strong_rgba"]
    field = pal["field_rgba"]
    return f"""

/* Active background media: transparent root, translucent cards/islands/lists */
QMainWindow, QWidget#CentralRoot, QWidget#MainBody, QWidget#MainContentArea,
QStackedWidget#MainPages, QScrollArea#ContentScroll,
QScrollArea#ContentScroll > QWidget > QWidget, QWidget#ContentColumn,
QWidget#LibraryPage, QWidget#HomeShowcase, QWidget#HomeContainer,
QWidget#PlaylistGridContainer,
QWidget#SettingsView, QWidget#SettingsContent, QWidget#SettingsPage,
QStackedWidget#SettingsSubTabsStack, QWidget#SearchWrap, QWidget#SectionTabs,
QWidget#BottomPlayerWrap, QWidget#TrackGridSection, QWidget#PlaylistCardOuter,
QWidget#CoverHolder, QWidget#CarouselContent, QWidget#MixHero,
QWidget#SettingsSubBox, QScrollArea#ToolStrip, QScrollArea#ToolStrip > QWidget > QWidget,
QScrollArea#PlaylistScroll, QScrollArea#PlaylistScroll > QWidget > QWidget,
QScrollArea#EqChipsScroll, QScrollArea#EqChipsScroll > QWidget > QWidget,
QWidget#EqChipsContent {{
    background: transparent;
}}
QWidget#CentralRoot QLabel {{
    background: transparent;
}}
QFrame#ContentCard, QFrame#PlaylistCard, QFrame#SettingsCard,
QFrame#BottomPlayerIsland, QFrame#BottomPlayerBar, QFrame#PlayerBar,
QFrame#TopNavIsland, QFrame#QueueDrawer, QFrame#LyricsDrawer,
QFrame#MixSettingsCard, QFrame#SettingsSubTabsIsland,
QFrame#SettingsSegmentedIsland, QFrame#EqualizerPopup,
QFrame#EqualizerSettingsCard {{
    background: {surface};
}}
QFrame#SettingsSubTabsIsland QPushButton#SettingsSubTab,
QFrame#SettingsSegmentedIsland QPushButton#SettingsSegmentedButton {{
    background: transparent;
}}
QFrame#SettingsSubTabsIsland QPushButton#SettingsSubTab:checked,
QFrame#SettingsSegmentedIsland QPushButton#SettingsSegmentedButton:checked {{
    background: {pal["accent_soft"]};
}}
QListWidget, QListWidget#QueueList, QFrame#ContentCard QListWidget#TrackList {{
    background: {surface};
}}
QLineEdit, QLineEdit#SearchEdit {{
    background: {field};
}}
QFrame#SettingsCard QLabel {{
    background: transparent;
}}
/* Keep the outer bottom dock transparent over the active background media. */
#BottomPlayerWrap {{
    background: transparent;
    background-color: transparent;
    border: none;
    border-radius: 0px;
}}
/* The floating island card remains fully opaque above transparent page cards. */
QFrame#BottomPlayerIsland, QFrame#BottomPlayerBar {{
    background: {pal["surface"]};
    background-color: {pal["surface"]};
}}
"""


def classic_layout_qss(theme_id: str | None, *, background_active: bool = False) -> str:
    """Meridius Classic layout overrides: flat dark chrome + sidebar + full bar."""
    pal = palette_for(resolve_theme_id(theme_id), layout_preset=LAYOUT_CLASSIC)
    accent = pal["accent"]
    accent_hover = pal["accent_hover"]
    home_bg = "transparent" if background_active else pal["bg"]
    return f"""

/* ================= Meridius Classic layout preset ================= */
QWidget#ClassicTopBar {{
    background: {pal["bg"]};
    border-bottom: none;
}}
QWidget#ClassicTopBrand {{
    background: {pal["sidebar_bg"]};
    border: none;
}}
QLabel#ClassicTopTitle {{
    color: #FFFFFF;
    font-size: 14px;
    font-weight: 700;
    background: transparent;
}}
QPushButton#ClassicHistoryButton, QPushButton#ClassicMenuButton {{
    background: transparent;
    border: none;
    border-radius: 6px;
    padding: 0;
}}
QPushButton#ClassicHistoryButton:hover, QPushButton#ClassicMenuButton:hover {{
    background: {pal["classic_hover"]};
}}
QPushButton#ClassicHistoryButton:pressed, QPushButton#ClassicMenuButton:pressed {{
    background: {pal["classic_active"]};
}}
QPushButton#ClassicHistoryButton:disabled {{
    background: transparent;
}}
QWidget#ClassicSidebar {{
    background: {pal["sidebar_bg"]};
    background-color: {pal["sidebar_bg"]};
    border-right: 1px solid {pal["classic_line"]};
}}
QLabel#ClassicProfileAvatar {{
    background: transparent;
    border: none;
    border-radius: 58px;
}}
QLabel#ClassicProfileName {{
    color: {pal["text"]};
    font-size: 13px;
    font-weight: 700;
    background: transparent;
}}
QLabel#ClassicProfileHandle {{
    color: {pal["muted"]};
    font-size: 11px;
    background: transparent;
}}
QLineEdit#ClassicSearchEdit {{
    background: {pal["field_bg"]};
    color: {pal["text"]};
    border: 1px solid {pal["border"]};
    border-radius: 6px;
    padding: 0 8px;
    min-height: 30px;
    max-height: 30px;
    font-size: 12px;
}}
QLineEdit#ClassicSearchEdit:focus {{
    border: 1px solid {accent};
}}
QPushButton#ClassicNavButton {{
    background: transparent;
    color: {pal["muted"]};
    border: none;
    border-radius: 8px;
    padding: 0 12px;
    text-align: left;
    font-size: 13px;
    font-weight: 600;
    min-height: 38px;
    max-height: 38px;
}}
QPushButton#ClassicNavButton:hover {{
    background: {pal["classic_hover"]};
    color: {pal["text"]};
}}
QPushButton#ClassicNavButton:checked {{
    background: {pal["classic_active"]};
    color: #FFFFFF;
}}
QLabel#ClassicNowPlayingTitle {{
    color: {pal["text"]};
    font-size: 13px;
    font-weight: 700;
    background: transparent;
}}
QLabel#ClassicNowPlayingSource {{
    color: {pal["muted"]};
    font-size: 11px;
    background: transparent;
}}
QScrollArea#ClassicQueueScroll {{
    background: {pal["sidebar_bg"]};
    background-color: {pal["sidebar_bg"]};
    border: none;
}}
QScrollArea#ClassicQueueScroll > QWidget > QWidget,
QWidget#ClassicQueueViewport,
QWidget#ClassicQueueContent {{
    background: {pal["sidebar_bg"]};
    background-color: {pal["sidebar_bg"]};
}}
QFrame#ClassicQueueRow {{
    background: transparent;
    border: none;
    border-radius: 6px;
}}
QFrame#ClassicQueueRow:hover {{
    background: {pal["classic_hover"]};
}}
QFrame#ClassicQueueRow[current="true"] {{
    background: {pal["classic_active"]};
}}
QLabel#ClassicQueueTitle {{
    color: {pal["text"]};
    font-size: 12px;
    font-weight: 600;
    background: transparent;
}}
QLabel#ClassicQueueTitle[current="true"] {{
    color: {accent};
}}
QLabel#ClassicQueueArtist {{
    color: {pal["muted"]};
    font-size: 11px;
    background: transparent;
}}
QWidget#ClassicHome {{
    background: {home_bg};
}}
QLabel#ClassicSectionTitle {{
    color: {pal["text"]};
    font-size: 18px;
    font-weight: 700;
    background: transparent;
}}
QScrollArea#ClassicAlgoScroll {{
    background: transparent;
    border: none;
}}
QScrollArea#ClassicAlgoScroll > QWidget > QWidget,
QWidget#ClassicAlgoContent {{
    background: transparent;
}}
QFrame#ClassicAlgoTile {{
    border: none;
    border-radius: 6px;
}}
QFrame#ClassicAlgoTile QLabel, QFrame#ClassicMixTile QLabel {{
    background: transparent;
    color: #FFFFFF;
}}
QPushButton#ClassicMixTuneButton {{
    background: rgba(255, 255, 255, 42);
    border: none;
    border-radius: 12px;
    padding: 0;
}}
QPushButton#ClassicMixTuneButton:hover {{
    background: rgba(255, 255, 255, 78);
}}
QPushButton#ClassicMixTuneButton:pressed {{
    background: rgba(255, 255, 255, 104);
}}
QFrame#ClassicPlaylistCard {{
    background: transparent;
    border: none;
    border-radius: 6px;
}}
QFrame#ClassicPlaylistCard:hover {{
    background: {pal["classic_hover"]};
}}
QLabel#ClassicPlaylistTitle {{
    color: {pal["text"]};
    font-size: 12px;
    background: transparent;
}}
QScrollArea#ClassicHomeScroll {{
    background: {home_bg};
    border: none;
}}
QWidget#PlayerBarHost {{
    background: transparent;
    border: none;
}}
QFrame#BottomPlayerIsland {{
    background: {pal["player_bg"]};
    border: none;
    border-top: 1px solid {pal["player_border"]};
    border-radius: 0px;
    padding: 0 12px;
    margin: 0px;
}}
QLabel#ClassicTimeLabel {{
    color: {pal["muted"]};
    font-size: 12px;
    background: transparent;
    min-width: 82px;
}}
/* Classic side panels stay fully opaque over an active GIF/video background. */
QFrame#QueueDrawer, QFrame#LyricsDrawer {{
    background: {pal["surface"]};
    background-color: {pal["surface"]};
    border-left: 1px solid {pal["classic_line"]};
}}
QWidget#QueuePanel,
QListWidget#QueueList,
QWidget#QueueListViewport,
QTextEdit#LyricsView,
QWidget#LyricsViewport {{
    background: {pal["surface"]};
    background-color: {pal["surface"]};
    border: none;
}}
/* Flatter corners for the remaining settings/equalizer surfaces. */
QFrame#SettingsCard, QFrame#EqualizerSettingsCard, QFrame#ContentCard,
QFrame#PlaylistCard, QFrame#SettingsSubTabsIsland, QFrame#SettingsSegmentedIsland,
QFrame#QueueDrawer, QFrame#LyricsDrawer, QFrame#EqualizerPopup {{
    border-radius: 8px;
}}
QPushButton#SettingsSubTab, QPushButton#SettingsSegmentedButton {{
    border-radius: 6px;
}}
"""


def theme_qss(
    theme_id: str | None,
    *,
    background_active: bool = False,
    layout_preset: str | None = LAYOUT_ISLANDS,
) -> str:
    """Render the QSS template with the selected theme's color tokens (cached)."""
    global _THEME_QSS_HITS, _THEME_QSS_MISSES
    resolved = resolve_theme_id(theme_id)
    layout = normalize_layout_preset(layout_preset)
    key = (layout, resolved, bool(background_active))
    cached = _THEME_QSS_CACHE.get(key)
    if cached is not None:
        _THEME_QSS_HITS += 1
        return cached
    _THEME_QSS_MISSES += 1
    template_text = _theme_template_text()
    tokens = palette_for(resolved, layout_preset=layout)
    tokens["checkmark_url"] = checkmark_svg_url_async(resolved)
    rendered = Template(template_text).substitute(tokens)
    if background_active:
        rendered += background_active_qss(resolved, layout_preset=layout)
    if layout == LAYOUT_CLASSIC:
        rendered += classic_layout_qss(resolved, background_active=background_active)
    _THEME_QSS_CACHE[key] = rendered
    return rendered


# Friendly aliases for callers/tests that prefer these names.
def get_palette(theme_id: str | None) -> dict[str, str]:
    return palette_for(theme_id)


build_qss = theme_qss
render_qss = theme_qss
THEME_PALETTES: dict[str, dict[str, str]] = {
    spec_id: palette_for(spec_id) for spec_id in THEME_ORDER
}
