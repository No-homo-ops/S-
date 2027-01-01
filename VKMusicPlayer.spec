# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Sквиртл (VKMusicDesktop) -- onedir/windowed build."""

import re
from pathlib import Path

ROOT = Path(SPECPATH).resolve()
BIN_DIR = ROOT / "resources" / "bin"

# Single source of truth: app/version.py (also used by build_release.ps1/installer).
_version_file = ROOT / "app" / "version.py"
_version_match = re.search(
    r'APP_VERSION\s*=\s*["\']([^"\']+)["\']',
    _version_file.read_text(encoding="utf-8-sig"),
)
if not _version_match:
    raise SystemExit(f"APP_VERSION not found in {_version_file}")
APP_VERSION = _version_match.group(1)
print(f"[spec] VKMusicDesktop version: {APP_VERSION}")

datas = [
    (str(ROOT / "assets" / "app_icon.ico"), "assets"),
    (str(ROOT / "assets" / "app_icon.png"), "assets"),
    (str(ROOT / "app" / "ui" / "styles"), "app/ui/styles"),
    (str(ROOT / "app" / "ui" / "assets"), "app/ui/assets"),
]
# Explicit CA bundle for clean Windows machines / frozen builds.
try:
    import certifi as _certifi

    _certifi_ca = Path(_certifi.where())
    if _certifi_ca.is_file():
        datas.append((str(_certifi_ca), "certifi"))
except Exception:
    pass

# Include any other project .qss / .json resources (outside build/dist/userdata).
_known_dirs = {(ROOT / "app" / "ui" / "styles").resolve(), (ROOT / "app" / "ui" / "assets").resolve()}
_skip_parts = {"__pycache__", "build", "dist", "releases", "userdata", ".venv", ".git"}
for _base in (ROOT / "app", ROOT / "assets"):
    if not _base.is_dir():
        continue
    for _ext in ("*.qss", "*.json"):
        for _file in _base.rglob(_ext):
            if any(part in _skip_parts for part in _file.parts):
                continue
            if _file.parent.resolve() in _known_dirs:
                continue
            _rel_parent = _file.parent.relative_to(ROOT)
            datas.append((str(_file.parent), str(_rel_parent).replace("\\", "/")))

binaries = []
_libmpv = next((BIN_DIR / n for n in ("libmpv-2.dll", "mpv-2.dll") if (BIN_DIR / n).is_file()), None)
if _libmpv is None:
    raise SystemExit(f"libmpv DLL not found in {BIN_DIR} (expected libmpv-2.dll or mpv-2.dll)")
binaries.append((str(_libmpv), "."))

_ffmpeg = BIN_DIR / "ffmpeg.exe"
if not _ffmpeg.is_file():
    raise SystemExit(f"ffmpeg.exe not found in {BIN_DIR}")
binaries.append((str(_ffmpeg), "."))

hiddenimports = [
    "mpv",
    "httpx",
    "httpcore",
    "h11",
    "certifi",
    "PySide6.QtSvg",
    "keyring",
    "keyring.backends.Windows",
    "browser_cookie3",
    "lz4",
    "lz4.block",
    "Cryptodome",
    "Cryptodome.Cipher",
    "Cryptodome.Cipher.AES",
    "Cryptodome.Protocol.KDF",
    "Cryptodome.Util.Padding",
    "shadowcopy",
    "win32com",
    "win32com.client",
    "pythoncom",
    "wmi",
    "app.integrations.media_keys",
    "app.integrations.smtc",
]

a = Analysis(
    ["run.py"],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VKMusicDesktop",
    icon=str(ROOT / "assets" / "app_icon.ico"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="VKMusicDesktop",
)
