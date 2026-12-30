from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from app.paths import config_path, default_data_dir, ensure_data_layout


@dataclass
class AppConfig:
    data_dir: str = ""  # empty = default data dir (%LOCALAPPDATA%\VKMusicDesktop; portable.flag -> userdata next to exe)
    volume: int = 80
    window_width: int = 1280
    window_height: int = 800
    window_x: int | None = None
    window_y: int | None = None
    minimize_to_tray: bool = True
    cache_limit_mb: int = 1024
    auto_cache_enabled: bool = True
    theme_id: str = "vk_blue"
    language: str = "ru"
    background_path: str = ""
    background_dimming: int = 55
    background_autopause: bool = True
    eq_enabled: bool = False
    eq_preset: str = "flat"
    eq_bands: list[int] = field(default_factory=lambda: [0] * 10)
    eq_user_presets: list[dict] = field(default_factory=list)
    layout_preset: str = "islands"

    def resolved_data_dir(self) -> Path:
        raw = self.data_dir.strip()
        path = Path(raw).expanduser() if raw else default_data_dir()
        return path.resolve()


def load_config() -> AppConfig:
    bootstrap = config_path(default_data_dir())
    if not bootstrap.exists():
        cfg = AppConfig()
        save_config(cfg, bootstrap)
        return cfg
    try:
        data = json.loads(bootstrap.read_text(encoding="utf-8"))
    except Exception:
        return AppConfig()
    known = set(AppConfig.__dataclass_fields__.keys())
    return AppConfig(**{k: v for k, v in data.items() if k in known})


def save_config(config: AppConfig, path: Path | None = None) -> None:
    target = path or config_path(config.resolved_data_dir())
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(config), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
