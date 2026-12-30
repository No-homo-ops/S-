"""Windows current-user autostart (HKCU Run) for VK Music Desktop."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

log = logging.getLogger(__name__)

AUTOSTART_FLAG = "--autostart"
AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "VKMusicDesktop"


def build_autostart_command(
    *,
    executable: str | Path | None = None,
    script: str | Path | None = None,
    python_executable: str | Path | None = None,
) -> str:
    """Return the quoted command written to HKCU\\...\\Run\\VKMusicDesktop."""
    if getattr(sys, "frozen", False):
        exe = Path(executable) if executable is not None else Path(sys.executable)
        return f'"{exe.resolve()}" {AUTOSTART_FLAG}'
    script_path = Path(script) if script is not None else Path(__file__).resolve().parents[1] / "run.py"
    py = Path(python_executable) if python_executable is not None else Path(sys.executable)
    if py.name.lower() == "python.exe":
        candidate = py.with_name("pythonw.exe")
        if candidate.is_file():
            py = candidate
    return f'"{py.resolve()}" "{script_path.resolve()}" {AUTOSTART_FLAG}'


def _norm(value: object) -> str:
    return os.path.normcase(str(value or "").strip())


def read_autostart_value() -> str | None:
    """Read the current HKCU Run value (None when missing/unavailable)."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH) as key:
            value, _kind = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
        return str(value)
    except FileNotFoundError:
        return None
    except OSError:
        return None


def is_autostart_enabled() -> bool:
    """True only when the Run value exists and matches this executable/script."""
    value = read_autostart_value()
    if not value:
        return False
    return _norm(value) == _norm(build_autostart_command())


def set_autostart(enabled: bool) -> bool:
    """Create/remove the HKCU Run value; returns True when the operation succeeded."""
    if sys.platform != "win32":
        return False
    enabled = bool(enabled)
    try:
        import winreg

        if enabled:
            command = build_autostart_command()
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                AUTOSTART_REG_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, command)
            return True
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                AUTOSTART_REG_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
        except FileNotFoundError:
            # Already absent — desired state reached.
            pass
        return True
    except Exception:
        log.warning("Не удалось изменить автозапуск VKMusicDesktop", exc_info=True)
        return False
