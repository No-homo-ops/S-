from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "VKMusicPlayer"
APP_DATA_FOLDER = "VKMusicDesktop"
PORTABLE_FLAG = "portable.flag"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _meipass_dir() -> Path | None:
    raw = getattr(sys, "_MEIPASS", None)
    if not raw:
        return None
    try:
        return Path(raw)
    except Exception:
        return None


def _local_app_data_root() -> Path:
    raw = os.environ.get("LOCALAPPDATA")
    if raw:
        return Path(raw)
    if os.name == "nt":
        return Path.home() / "AppData" / "Local"
    return Path.home() / ".local" / "share"


def is_portable_mode() -> bool:
    """Portable mode is explicit only: portable.flag must exist next to the exe."""
    return is_frozen() and (app_dir() / PORTABLE_FLAG).is_file()


def default_data_dir() -> Path:
    """User data folder: %LOCALAPPDATA%\\VKMusicDesktop for installed builds.

    A frozen build uses portable data (``userdata`` next to the exe) only when
    an explicit ``portable.flag`` marker is present. Source checkouts keep the
    project-local ``userdata`` folder for development/tests.
    """
    if is_frozen():
        if is_portable_mode():
            return app_dir() / "userdata"
        return _local_app_data_root() / APP_DATA_FOLDER
    return app_dir() / "userdata"


def ensure_data_layout(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "cache" / "audio").mkdir(parents=True, exist_ok=True)
    (data_dir / "cache" / "covers").mkdir(parents=True, exist_ok=True)
    (data_dir / "cache" / "tmp").mkdir(parents=True, exist_ok=True)
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)
    return data_dir


def config_path(data_dir: Path | None = None) -> Path:
    base = data_dir or default_data_dir()
    return base / "config.json"


def _binary_roots() -> list[Path]:
    roots: list[Path] = []
    meipass = _meipass_dir()
    if meipass is not None:
        roots.append(meipass)
    roots.append(app_dir())
    roots.append(app_dir() / "_internal")
    seen: set[str] = set()
    out: list[Path] = []
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        out.append(root)
    return out


def find_bundled_binary(name: str) -> Path | None:
    candidates: list[Path] = []
    for root in _binary_roots():
        candidates.extend([
            root / name,
            root / "bin" / name,
            root / "resources" / "bin" / name,
        ])
    for path in candidates:
        if path.is_file():
            return path
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        path = Path(entry) / name
        if path.is_file():
            return path
    return None


def find_libmpv() -> Path | None:
    for name in ("libmpv-2.dll", "mpv-2.dll"):
        found = find_bundled_binary(name)
        if found:
            return found
    return None


def find_ffmpeg() -> Path | None:
    name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    return find_bundled_binary(name)


def asset_path(name: str) -> Path | None:
    """Resolve a project asset both from sources and from a PyInstaller build."""
    bases: list[Path] = []
    meipass = _meipass_dir()
    if meipass is not None:
        bases.append(meipass)
    bases.append(Path(__file__).resolve().parents[1])
    bases.append(app_dir())
    bases.append(app_dir() / "_internal")
    seen: set[str] = set()
    for base in bases:
        key = str(base)
        if key in seen:
            continue
        seen.add(key)
        path = base / "assets" / str(name)
        if path.is_file():
            return path
    return None


def app_icon_path() -> Path | None:
    """Return the bundled application icon (.ico preferred, .png fallback)."""
    return asset_path("app_icon.ico") or asset_path("app_icon.png")
