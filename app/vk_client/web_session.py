"""Import a VK web session from the default browser's cookies (vk.ru / vk.com).

Highlights:
- Detects the Windows default browser (https UserChoice ProgId) and reads its
  cookie DBs first, then safely tries other supported browsers.
- Copies every locked SQLite Cookies DB (all profiles: Default, Profile 1, ...)
  to a temp directory before handing it to browser_cookie3, and removes the copy
  in a finally block. Uses FILE_SHARE_READ|WRITE|DELETE on Windows if normal
  copying fails.
- Never logs cookie values or tokens: diagnostics report only names/bools,
  HTTP status and short result codes.
- Exchanges cookies for a web token via POST login.vk.ru/?act=web_token
  (fallback login.vk.com), extracting data.access_token / data.user_id.
- Fallback for Chromium App-Bound Encryption / silent refresh: launches Chrome/Edge
  with the persistent <user_data_dir>\auth_profile + remote debugging port and
  talks to it via local DevTools HTTP/WebSocket (Network.getCookies /
  Runtime.evaluate / Page.navigate).
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import httpx

from app.http_pool import ca_bundle_path

from .models import positive_user_id

log = logging.getLogger(__name__)

VK_DOMAINS = ("vk.ru", "vk.com")
AUTH_COOKIE_NAMES = ("remixsid", "remixnsid", "remixlang", "remixstlid")
PRIMARY_AUTH_COOKIE = "remixsid"
WEB_APP_ID = "6287487"
WEB_TOKEN_URLS = (
    ("https://login.vk.ru/?act=web_token", "https://vk.ru", "https://vk.ru/"),
    ("https://login.vk.com/?act=web_token", "https://vk.com", "https://vk.com/"),
)
AUDIO_PAGE_URLS = ("https://vk.ru/audio", "https://vk.com/audio")
DEVTOOLS_COOKIE_URLS = (
    "https://vk.ru",
    "https://login.vk.ru",
    "https://vk.com",
    "https://login.vk.com",
)
DEVTOOLS_WEB_TOKEN_URL = "https://login.vk.ru/?act=web_token&version=1&app_id=6287487"
WEB_TOKEN_QUERY = {"version": "1", "app_id": WEB_APP_ID}
WEB_TOKEN_FORM = {"version": "1", "app_id": WEB_APP_ID}
MIN_REMIXSID_LENGTH = 8

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
FIREFOX_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"

SUPPORTED_BROWSERS = ("chrome", "edge", "firefox", "opera", "brave", "yandex", "chromium", "vivaldi")
BROWSER_LABELS = {
    "chrome": "Chrome",
    "edge": "Edge",
    "firefox": "Firefox",
    "opera": "Opera",
    "brave": "Brave",
    "yandex": "Yandex",
    "chromium": "Chromium",
    "vivaldi": "Vivaldi",
}
AUTH_PROFILE_DIR_NAME = "auth_profile"

# Only one Chrome/Edge process may use <user_data_dir>\auth_profile at a time.
_AUTH_PROFILE_BROWSER_LOCK = threading.Lock()
_ACTIVE_AUTH_SESSIONS_LOCK = threading.Lock()
_ACTIVE_AUTH_SESSIONS: set[Any] = set()


def auth_profile_dir(user_data_dir: str | Path | None = None) -> Path:
    """Persistent browser profile directory: <user_data_dir>\\auth_profile."""
    if user_data_dir is not None:
        base = Path(user_data_dir).expanduser()
    else:
        from app.paths import default_data_dir

        base = default_data_dir()
    return (base / AUTH_PROFILE_DIR_NAME).resolve()


def auth_profile_exists(user_data_dir: str | Path | None = None) -> bool:
    try:
        return auth_profile_dir(user_data_dir).is_dir()
    except Exception:
        return False

_TOKEN_TEXT_PATTERNS = (
    re.compile(r'(?:^|[^A-Za-z0-9_])["\']?access_token["\']?\s*[:=]\s*["\']([^"\'\s<>]{16,})["\']'),
    re.compile(r'(?:^|[^A-Za-z0-9_])["\']?accessToken["\']?\s*[:=]\s*["\']([^"\'\s<>]{16,})["\']'),
    re.compile(r'\baccess_token=([A-Za-z0-9._~%-]{16,})'),
)


@dataclass(slots=True)
class _CookieView:
    name: str
    value: str = field(repr=False)
    domain: str = ""
    path: str = "/"


@dataclass(slots=True)
class VkWebSessionCookies:
    browser: str
    cookies: tuple[Any, ...] = field(repr=False)
    auth_names: tuple[str, ...] = ()
    fingerprint: str = ""
    user_agent: str = CHROME_UA

    @property
    def has_auth(self) -> bool:
        return PRIMARY_AUTH_COOKIE in self.auth_names


@dataclass(slots=True)
class BrowserCookieReport:
    browser: str
    label: str
    profiles_found: int = 0
    profiles_read: int = 0
    cookie_count: int = 0
    error: str = ""  # "", "app_bound", "locked", "permission", "error"
    error_detail: str = ""
    domain_auth: dict[str, dict[str, bool]] = field(default_factory=dict)


@dataclass(slots=True)
class VkCookieReadResult:
    session: VkWebSessionCookies | None = None
    preferred_browser: str | None = None
    preferred_prog_id: str = ""
    browsers_tried: tuple[str, ...] = ()
    error_browsers: tuple[str, ...] = ()
    reports: tuple[BrowserCookieReport, ...] = ()
    decryption_error: bool = False

    @property
    def had_errors(self) -> bool:
        return bool(self.error_browsers)

    @property
    def has_remixsid(self) -> bool:
        if self.session is not None and self.session.has_auth:
            return True
        for report in self.reports:
            dom = report.domain_auth or {}
            if bool((dom.get("vk.ru") or {}).get("remixsid")) or bool((dom.get("vk.com") or {}).get("remixsid")):
                return True
        return False

    def summary_line(self) -> str:
        prog = self.preferred_prog_id or "—"
        browser = self.preferred_browser or "—"
        head = f"Браузер: {browser} ({prog})"
        report = next((r for r in self.reports if r.browser == self.preferred_browser), None)
        if report is None and self.reports:
            report = self.reports[0]
        if report is None:
            return f"{head} · cookie: нет данных"
        if report.error == "app_bound":
            state = f"{report.label}: ошибка расшифровки (App-Bound Encryption)"
        elif report.error == "locked":
            state = f"{report.label}: база Cookies занята"
        elif report.error == "permission":
            state = f"{report.label}: нет доступа к cookie-файлу"
        elif report.error:
            state = f"{report.label}: ошибка чтения cookie"
        elif report.profiles_found <= 0:
            state = f"{report.label}: cookie-файл не найден"
        elif report.cookie_count <= 0 and report.profiles_read > 0:
            state = f"{report.label}: cookie пусто"
        elif report.cookie_count <= 0:
            state = f"{report.label}: cookie пусто"
        else:
            state = f"{report.label}: cookie прочитано (профилей {report.profiles_read}/{report.profiles_found})"
        dom = report.domain_auth or {}
        ru = dom.get("vk.ru") or {}
        com = dom.get("vk.com") or {}
        bits = (
            f".vk.ru remixsid={bool(ru.get('remixsid'))} remixnsid={bool(ru.get('remixnsid'))}; "
            f".vk.com remixsid={bool(com.get('remixsid'))} remixnsid={bool(com.get('remixnsid'))}"
        )
        text = f"{head} · cookie: {state} · {bits}"
        if self.session is not None and self.session.browser != self.preferred_browser:
            text += f" · выбрана сессия {self.session.browser}"
        return text


@dataclass(slots=True)
class WebTokenResult:
    token: str | None = field(default=None, repr=False)
    user_id: int | None = None
    expires_in: int | None = None
    http_status: int | None = None
    code: str = "unavailable"  # ok | remixsid_invalid | redirect | parse_error | http_error | network_error
    endpoint: str = ""
    error_info: str = ""

    def summary_line(self) -> str:
        if not self.endpoint:
            return "web_token: —"
        where = ""
        low = self.endpoint.lower()
        if "login.vk.ru" in low or "vk.ru/" in low:
            where = "vk.ru"
        elif "login.vk.com" in low or "vk.com/" in low:
            where = "vk.com"
        status = f"HTTP {self.http_status}" if self.http_status is not None else "без HTTP-ответа"
        extra = f", user_id={self.user_id}" if (self.code == "ok" and self.user_id) else ""
        return f"web_token: {status} {self.code}{extra}" + (f" ({where})" if where else "")

    @property
    def message(self) -> str:
        if self.code == "remixsid_invalid":
            return "Сессия VK в браузере устарела или недействительна. Войдите на vk.ru заново или вставьте токен вручную."
        if self.code == "redirect":
            return "VK перенаправил запрос токена на страницу входа — сессия браузера недействительна. Войдите на vk.ru заново."
        if self.code == "parse_error":
            return "VK вернул неожиданный ответ при получении токена. Попробуйте войти через сайт ещё раз."
        if self.code == "http_error":
            return f"VK вернул HTTP {self.http_status} при получении токена. Попробуйте ещё раз или вставьте токен вручную."
        if self.code == "network_error":
            return "Сетевая ошибка при получении токена VK. Проверьте интернет и повторите вход."
        return "Не удалось получить веб-токен VK. Попробуйте войти через сайт ещё раз."


class VkWebSessionError(Exception):
    """Friendly browser-cookie import error (never contains cookies/tokens)."""

    def __init__(self, message: str, *, code: str = "", http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


# ------------------------------------------------------------ default browser


def browser_from_prog_id(prog_id: str) -> str | None:
    low = str(prog_id or "").strip().lower()
    if not low:
        return None
    if "yandex" in low:
        return "yandex"
    if "firefox" in low:
        return "firefox"
    if "msedge" in low or "edge" in low:
        return "edge"
    if "brave" in low:
        return "brave"
    if "opera" in low:
        return "opera"
    if "vivaldi" in low:
        return "vivaldi"
    if "chromium" in low:
        return "chromium"
    if "chrome" in low:
        return "chrome"
    return None


def read_default_browser_choice() -> tuple[str | None, str]:
    """Return (browser_key, ProgId) from the Windows https UserChoice registry key."""
    if sys.platform != "win32":
        return None, ""
    try:
        import winreg

        subkey = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            prog_id, _kind = winreg.QueryValueEx(key, "ProgId")
        prog = str(prog_id or "")
        return browser_from_prog_id(prog), prog
    except Exception:
        return None, ""


def detect_default_browser() -> str | None:
    return read_default_browser_choice()[0]


def browser_display_name(browser: str) -> str:
    name = str(browser or "").strip().lower()
    return BROWSER_LABELS.get(name, name.capitalize() or "браузер")


def user_agent_for_browser(browser: str) -> str:
    return FIREFOX_UA if str(browser or "").lower() == "firefox" else CHROME_UA


# -------------------------------------------------------- cookie file discovery


def _win_env_path(env_var: str, *parts: str) -> Path:
    base = os.environ.get(env_var) or ""
    if not base:
        home = Path.home()
        base = str(home / "AppData" / ("Local" if env_var == "LOCALAPPDATA" else "Roaming"))
    return Path(base).joinpath(*parts)


def _chromium_user_data_dirs(browser: str) -> list[Path]:
    if browser == "chrome":
        return [_win_env_path("LOCALAPPDATA", "Google", "Chrome", "User Data")]
    if browser == "edge":
        return [_win_env_path("LOCALAPPDATA", "Microsoft", "Edge", "User Data")]
    if browser == "brave":
        return [_win_env_path("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "User Data")]
    if browser == "yandex":
        return [_win_env_path("LOCALAPPDATA", "Yandex", "YandexBrowser", "User Data")]
    if browser == "chromium":
        return [_win_env_path("LOCALAPPDATA", "Chromium", "User Data")]
    if browser == "vivaldi":
        return [_win_env_path("LOCALAPPDATA", "Vivaldi", "User Data")]
    if browser == "opera":
        return [
            _win_env_path("APPDATA", "Opera Software", "Opera Stable"),
            _win_env_path("APPDATA", "Opera Software", "Opera GX Stable"),
        ]
    return []


def _chromium_profile_dirs(user_data: Path, browser: str) -> list[tuple[str, Path]]:
    if not user_data.is_dir():
        return []
    if browser == "opera":
        # Opera Stable / Opera GX Stable is itself the default profile root.
        return [("Default", user_data)]
    out: list[tuple[str, Path]] = []
    default_dir = user_data / "Default"
    if default_dir.is_dir():
        out.append(("Default", default_dir))
    try:
        children = sorted(user_data.iterdir(), key=lambda p: p.name.lower())
    except Exception:
        children = []
    for child in children:
        if child.is_dir() and child.name.lower().startswith("profile "):
            out.append((child.name, child))
    if not out:
        out.append(("Default", user_data))
    return out


def _find_cookie_dbs(browser: str) -> list[tuple[str, Path]]:
    """All cookie DB files for a browser across Default / Profile N etc."""
    out: list[tuple[str, Path]] = []
    if browser == "firefox":
        roots = [
            _win_env_path("APPDATA", "Mozilla", "Firefox", "Profiles"),
            _win_env_path("LOCALAPPDATA", "Mozilla", "Firefox", "Profiles"),
        ]
        seen: set[str] = set()
        for root in roots:
            try:
                if not root.is_dir():
                    continue
                for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                    db = child / "cookies.sqlite"
                    if db.is_file() and str(db) not in seen:
                        seen.add(str(db))
                        out.append((child.name, db))
            except Exception:
                continue
        return out
    for user_data in _chromium_user_data_dirs(browser):
        for label, pdir in _chromium_profile_dirs(user_data, browser):
            for rel in ("Network/Cookies", "Cookies"):
                db = pdir / rel
                try:
                    if db.is_file():
                        out.append((label, db))
                        break
                except OSError:
                    continue
    return out


def _find_local_state(browser: str) -> Path | None:
    if browser == "firefox":
        return None
    for user_data in _chromium_user_data_dirs(browser):
        for candidate in (user_data / "Local State", user_data.parent / "Local State"):
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
    return None


# --------------------------------------------------------------- locked-file copy


def _copy_with_shared_read_windows(src: Path, dst: Path) -> None:
    import ctypes
    from ctypes import wintypes

    generic_read = 0x80000000
    share_all = 0x1 | 0x2 | 0x4  # READ | WRITE | DELETE
    open_existing = 3
    attrs_normal = 0x80
    invalid = wintypes.HANDLE(-1).value
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = k32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    read_file = k32.ReadFile
    read_file.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    read_file.restype = wintypes.BOOL
    close_handle = k32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    handle = create_file(str(src), generic_read, share_all, None, open_existing, attrs_normal, None)
    if not handle or handle == invalid:
        raise OSError(ctypes.get_last_error(), f"CreateFileW failed for {src.name}")
    try:
        with open(dst, "wb") as out:
            buf = ctypes.create_string_buffer(1024 * 1024)
            read = wintypes.DWORD(0)
            while True:
                ok = read_file(handle, buf, len(buf), ctypes.byref(read), None)
                if not ok:
                    raise OSError(ctypes.get_last_error(), "ReadFile failed")
                if read.value == 0:
                    break
                out.write(buf.raw[: read.value])
    finally:
        close_handle(handle)


def copy_locked_file(src: Path, dst: Path) -> None:
    """Copy a possibly locked cookie DB (browser open) to a private temp path."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(src, dst)
        return
    except Exception as first:
        if sys.platform == "win32":
            try:
                _copy_with_shared_read_windows(src, dst)
                return
            except Exception as e:
                raise e from first
        raise


def _classify_cookie_error(err: BaseException) -> tuple[str, str]:
    name = type(err).__name__.lower()
    msg = str(err or "").lower()
    if any(k in name or k in msg for k in ("invalidtag", "app-bound", "app bound", "decrypt", "decryption", "encrypt", "cipher", "unpad")):
        return "app_bound", type(err).__name__
    if any(k in name or k in msg for k in ("databaseislocked", "database is locked", "locked", "sharing violation", "in use")):
        return "locked", type(err).__name__
    if any(k in name or k in msg for k in ("permission", "access is denied", "winerror 5", "requiresadmin", "admin")):
        return "permission", type(err).__name__
    return "error", type(err).__name__


def _auth_domain_flags(cookies: Iterable[Any]) -> dict[str, dict[str, bool]]:
    found: dict[str, set[str]] = {"vk.ru": set(), "vk.com": set()}
    for cookie in cookies or []:
        name = str(getattr(cookie, "name", "") or "")
        if name not in AUTH_COOKIE_NAMES:
            continue
        host = str(getattr(cookie, "domain", "") or "").lower().lstrip(".")
        if host == "vk.ru" or host.endswith(".vk.ru"):
            found["vk.ru"].add(name)
        elif host == "vk.com" or host.endswith(".vk.com"):
            found["vk.com"].add(name)
    return {
        dom: {"remixsid": "remixsid" in found[dom], "remixnsid": "remixnsid" in found[dom]}
        for dom in ("vk.ru", "vk.com")
    }


def _is_vk_host(host: str) -> bool:
    low = str(host or "").lower().lstrip(".")
    return low == "vk.ru" or low.endswith(".vk.ru") or low == "vk.com" or low.endswith(".vk.com")


def _load_cookie_domains(browser: str, cookie_file: str, key_file: str | None, domain_name: str) -> list[Any]:
    """Call browser_cookie3 for one copied DB file and one domain."""
    import browser_cookie3 as bc3

    loaders: dict[str, Callable[..., Iterable[Any]]] = {
        "chrome": bc3.chrome,
        "edge": bc3.edge,
        "firefox": bc3.firefox,
        "opera": bc3.opera,
        "brave": bc3.brave,
        "chromium": bc3.chromium,
        "vivaldi": bc3.vivaldi,
    }
    if browser == "yandex":
        obj = bc3.ChromiumBased("yandex", cookie_file=cookie_file, domain_name=domain_name, key_file=key_file)
        return list(obj.load())
    loader = loaders.get(browser)
    if loader is None:
        return []
    return list(loader(cookie_file=cookie_file, domain_name=domain_name, key_file=key_file))


def _read_browser_cookies(browser: str) -> tuple[list[Any], BrowserCookieReport]:
    label = browser_display_name(browser)
    report = BrowserCookieReport(browser=browser, label=label)
    dbs = _find_cookie_dbs(browser)
    report.profiles_found = len(dbs)
    if not dbs:
        report.domain_auth = _auth_domain_flags([])
        return [], report
    cookies: list[Any] = []
    seen: set[tuple[str, str, str, str]] = set()
    local_state = _find_local_state(browser)
    try:
        with tempfile.TemporaryDirectory(prefix=f"vkm_cookie_{browser}_") as tmp_name:
            tmp = Path(tmp_name)
            key_copy: Path | None = None
            if local_state is not None:
                try:
                    key_copy = tmp / "Local State"
                    copy_locked_file(local_state, key_copy)
                except Exception:
                    key_copy = None
            for idx, (profile_label, db_path) in enumerate(dbs):
                copy_path = tmp / f"cookies_{idx}.sqlite"
                try:
                    copy_locked_file(db_path, copy_path)
                except Exception as e:
                    kind, detail = _classify_cookie_error(e)
                    if kind == "error":
                        kind = "locked"
                    if not report.error:
                        report.error = kind
                        report.error_detail = detail
                    log.debug("cookie copy failed for %s/%s: %s", browser, profile_label, detail)
                    continue
                profile_ok = False
                for domain in VK_DOMAINS:
                    try:
                        loaded = _load_cookie_domains(browser, str(copy_path), str(key_copy) if key_copy else None, domain)
                    except Exception as e:
                        kind, detail = _classify_cookie_error(e)
                        if report.error != "app_bound":
                            report.error = kind
                            report.error_detail = detail
                        log.debug("cookie read failed for %s/%s (%s): %s", browser, profile_label, domain, detail)
                        continue
                    profile_ok = True
                    for cookie in loaded:
                        name = str(getattr(cookie, "name", "") or "")
                        host = str(getattr(cookie, "domain", "") or "")
                        if not name or not _is_vk_host(host):
                            continue
                        key = (
                            host.lower().lstrip("."),
                            str(getattr(cookie, "path", "") or "/"),
                            name,
                            str(getattr(cookie, "value", "") or ""),
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        cookies.append(cookie)
                if profile_ok:
                    report.profiles_read += 1
    finally:
        pass
    report.cookie_count = len(cookies)
    report.domain_auth = _auth_domain_flags(cookies)
    return cookies, report


def _is_valid_remixsid_value(value: Any) -> bool:
    """Reject empty/placeholder remixsid values before the user finishes login."""
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if len(cleaned) < MIN_REMIXSID_LENGTH:
        return False
    if any(ch.isspace() for ch in cleaned):
        return False
    return cleaned.lower() not in ("undefined", "null", "deleted", "none", "false", "true", "remixsid")


def _domain_matches(domain: str, required: str) -> bool:
    host = str(domain or "").lower().lstrip(".")
    want = str(required or "").lower().lstrip(".")
    return bool(want) and (host == want or host.endswith("." + want))


def _make_session(
    browser: str,
    cookies: list[Any],
    *,
    require_domain: str | None = None,
    user_agent: str | None = None,
) -> VkWebSessionCookies | None:
    auth_values: dict[str, str] = {}
    for cookie in cookies:
        name = str(getattr(cookie, "name", "") or "")
        value = str(getattr(cookie, "value", "") or "")
        if name not in AUTH_COOKIE_NAMES or not value:
            continue
        domain = str(getattr(cookie, "domain", "") or "")
        if require_domain and not _domain_matches(domain, require_domain):
            continue
        if name == PRIMARY_AUTH_COOKIE and not _is_valid_remixsid_value(value):
            continue
        auth_values.setdefault(name, value)
    auth_names = tuple(name for name in AUTH_COOKIE_NAMES if auth_values.get(name))
    if PRIMARY_AUTH_COOKIE not in auth_names:
        return None
    fingerprint = hashlib.sha256(
        "|".join(f"{name}={auth_values[name]}" for name in AUTH_COOKIE_NAMES if name in auth_values).encode("utf-8")
    ).hexdigest()[:24]
    return VkWebSessionCookies(
        browser=browser,
        cookies=tuple(cookies),
        auth_names=auth_names,
        fingerprint=fingerprint,
        user_agent=user_agent or user_agent_for_browser(browser),
    )


def read_vk_cookies(*, preferred_browser: str | None = None) -> VkCookieReadResult:
    """Read VK auth cookies from default browser first, then supported fallbacks.

    Checks Default + Profile N of every browser and copies cookie DBs to temp
    before passing them to browser_cookie3 (browser may keep SQLite locked).
    """
    if preferred_browser is None:
        detected, prog_id = read_default_browser_choice()
    else:
        detected, prog_id = str(preferred_browser or "").strip().lower() or None, ""
    preferred = detected
    result = VkCookieReadResult(preferred_browser=preferred, preferred_prog_id=prog_id)
    order = ([preferred] if preferred in SUPPORTED_BROWSERS else []) + [
        name for name in SUPPORTED_BROWSERS if name != preferred
    ]
    reports: list[BrowserCookieReport] = []
    tried: list[str] = []
    errors: list[str] = []
    decryption_error = False
    for browser in order:
        tried.append(browser)
        cookies, report = _read_browser_cookies(browser)
        reports.append(report)
        if report.error:
            errors.append(browser)
            if report.error == "app_bound" and (browser == preferred or preferred is None):
                decryption_error = True
            log.debug(
                "cookie read %s: error=%s profiles=%s/%s",
                browser, report.error, report.profiles_read, report.profiles_found,
            )
        else:
            log.debug(
                "cookie read %s: profiles=%s/%s cookies=%s domains=%s",
                browser, report.profiles_read, report.profiles_found, report.cookie_count, report.domain_auth,
            )
        if cookies:
            session = _make_session(browser, cookies)
            if session is not None:
                result.session = session
                break
    # If any decryption error occurred on the preferred browser, make sure fallback triggers.
    pref_report = next((r for r in reports if r.browser == preferred), None)
    if pref_report is not None and pref_report.error == "app_bound":
        decryption_error = True
    result.browsers_tried = tuple(tried)
    result.error_browsers = tuple(errors)
    result.reports = tuple(reports)
    result.decryption_error = decryption_error
    return result


# ------------------------------------------------------------ token extraction


def build_httpx_cookies(cookies: Iterable[Any]) -> httpx.Cookies:
    """Put each browser/DevTools cookie into httpx.Cookies with its real domain and path.

    Domains are never rewritten (a .vk.ru cookie is not copied onto .vk.com and
    vice versa); httpx's cookie jar decides which request URLs receive each cookie.
    """
    jar = httpx.Cookies()
    for cookie in cookies:
        name = str(getattr(cookie, "name", "") or "")
        if not name:
            continue
        value = str(getattr(cookie, "value", "") or "")
        domain = str(getattr(cookie, "domain", "") or "")
        path = str(getattr(cookie, "path", "") or "/") or "/"
        try:
            jar.set(name, value, domain=domain, path=path)
        except Exception:
            continue
    return jar


def _looks_like_token(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    token = value.strip()
    if len(token) < 16 or len(token) > 4096:
        return False
    if any(ch.isspace() for ch in token):
        return False
    if token.lower() in ("unauthorized", "error", "undefined", "null", "false", "true"):
        return False
    return True


def _find_token_in_obj(obj: Any, depth: int = 0) -> str | None:
    if depth > 6:
        return None
    if isinstance(obj, str):
        stripped = obj.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return _find_token_in_obj(json.loads(stripped), depth + 1)
            except Exception:
                return None
        return None
    if isinstance(obj, dict):
        for key in ("access_token", "accessToken", "token"):
            val = obj.get(key)
            if _looks_like_token(val):
                return str(val).strip()
        for key in ("data", "response", "payload", "result"):
            if key in obj:
                token = _find_token_in_obj(obj[key], depth + 1)
                if token:
                    return token
        return None
    if isinstance(obj, (list, tuple)):
        for item in obj:
            token = _find_token_in_obj(item, depth + 1)
            if token:
                return token
    return None


def _extract_token_from_text(text: str) -> str | None:
    raw = str(text or "")
    if not raw:
        return None
    raw = raw.replace('\\"', '"').replace("\\'", "'")
    stripped = raw.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            token = _find_token_in_obj(json.loads(stripped))
            if token:
                return token
        except Exception:
            pass
    for pattern in _TOKEN_TEXT_PATTERNS:
        for match in pattern.finditer(raw):
            candidate = match.group(1)
            if _looks_like_token(candidate):
                return candidate.strip()
    return None


def _extract_user_id_from_text(text: str) -> int | None:
    match = re.search(r'["\']?(?:user_id|userId)["\']?\s*[:=]\s*["\']?(\d+)', str(text or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def _clean_json_control_prefix(text: Any) -> str:
    """Strip whitespace/BOM and VK anti-XSSI prefixes before json.loads."""
    raw = str(text or "").lstrip("\ufeff \t\r\n")
    prefixes = ("<!--", "for(;;);", "while(1);")
    changed = True
    while changed:
        changed = False
        low = raw[:16].lower()
        for prefix in prefixes:
            if low.startswith(prefix):
                raw = raw[len(prefix):].lstrip("\ufeff \t\r\n")
                changed = True
                break
    return raw


def _top_level_json_keys(text: Any) -> list[str]:
    cleaned = _clean_json_control_prefix(text)
    if not cleaned.startswith("{"):
        return []
    try:
        obj = json.loads(cleaned)
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    return [str(k)[:64] for k in list(obj.keys())[:24]]


def _url_host_path(raw_url: Any) -> str:
    if raw_url is None:
        return ""
    try:
        if hasattr(raw_url, "host") and hasattr(raw_url, "path"):
            return f"{getattr(raw_url, 'host', '') or ''}{getattr(raw_url, 'path', '') or ''}"
        parsed = urlparse(str(raw_url))
        return f"{parsed.hostname or ''}{parsed.path or ''}"
    except Exception:
        return ""


def _web_token_safe_diag(
    body: Any,
    *,
    url: Any = None,
    content_type: Any = "",
) -> str:
    """Safe web_token diagnostics: URL host/path, content-type, length, top-level JSON keys only."""
    keys = _top_level_json_keys(body)
    where = _url_host_path(url) or "-"
    ctype = str(content_type or "").strip()[:80] or "-"
    return f"url={where} content-type={ctype} body_len={len(str(body or ''))} keys={keys}"


def _parse_web_token_json(resp_text: str) -> tuple[str | None, int | None, int | None, str]:
    """Parse VK web_token JSON -> (access_token, user_id, expires_in, error_info).

    Supports anti-XSSI prefixes and both nested data.access_token and flat access_token.
    """
    cleaned = _clean_json_control_prefix(resp_text)
    try:
        payload = json.loads(cleaned)
    except Exception:
        return None, None, None, "parse_error"
    if not isinstance(payload, dict):
        return None, None, None, "parse_error"

    candidates: list[dict[str, Any]] = []

    def add_candidate(obj: Any) -> None:
        if isinstance(obj, dict) and all(obj is not existing for existing in candidates):
            candidates.append(obj)

    data = payload.get("data")
    if isinstance(data, dict):
        add_candidate(data)
    elif isinstance(data, str):
        try:
            nested = json.loads(_clean_json_control_prefix(data))
            if isinstance(nested, dict):
                add_candidate(nested)
        except Exception:
            pass
    for key in ("response", "result", "payload"):
        extra = payload.get(key)
        if isinstance(extra, dict):
            add_candidate(extra)
    add_candidate(payload)

    token = None
    uid: int | None = None
    exp: int | None = None
    for candidate in candidates:
        if token is None:
            raw_token = (
                candidate.get("access_token")
                or candidate.get("accessToken")
                or candidate.get("token")
            )
            if _looks_like_token(raw_token):
                token = str(raw_token).strip()
        if uid is None:
            raw_uid = (
                candidate.get("user_id")
                if candidate.get("user_id") not in (None, "")
                else candidate.get("uid")
            )
            if raw_uid in (None, ""):
                raw_uid = candidate.get("id")
            try:
                uid = int(raw_uid) if raw_uid not in (None, "") else None
            except (TypeError, ValueError):
                uid = None
        if exp is None:
            raw_exp = (
                candidate.get("expires_in")
                if candidate.get("expires_in") is not None
                else candidate.get("expires")
            )
            try:
                exp = int(float(raw_exp)) if raw_exp not in (None, "") else None
            except (TypeError, ValueError):
                exp = None

    if token is None:
        token = _find_token_in_obj(payload)
    if uid is None:
        uid = _extract_user_id_from_text(cleaned)

    def first_error(obj: dict[str, Any]) -> str:
        for key in ("error_info", "error_description", "error_msg", "error", "message", "type"):
            val = obj.get(key)
            if val and not isinstance(val, (dict, list)):
                text_val = str(val)
                if text_val.lower() not in ("web_token", "ok", "success"):
                    return text_val
        return ""

    err = first_error(payload)
    if not err:
        for candidate in candidates:
            if candidate is payload:
                continue
            err = first_error(candidate)
            if err:
                break
    return (str(token).strip() if _looks_like_token(token) else None), uid, exp, err


def _classify_web_token_failure(body: str, err: str) -> str:
    err_low = (err or "").lower()
    if err in ("parse_error",):
        return "parse_error"
    if any(k in err_low for k in ("unauth", "invalid", "session", "expired", "cookie", "login", "remixsid", "auth")):
        return "remixsid_invalid"
    if not _clean_json_control_prefix(body).startswith("{"):
        return "parse_error"
    if err_low and err_low not in ("web_token", "ok", "success"):
        return "remixsid_invalid"
    return "parse_error"


def request_web_token(
    cookie_session: VkWebSessionCookies,
    *,
    timeout: float = 15.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> WebTokenResult:
    """POST VK web-token endpoint with cookies; parse data.access_token/data.user_id.

    Returns WebTokenResult with diagnostic code:
    ok | remixsid_invalid | redirect | parse_error | http_error | network_error
    Never logs or returns cookie values in diagnostics; token only in .token.
    """
    if cookie_session is None or not cookie_session.has_auth:
        return WebTokenResult(code="remixsid_invalid", error_info="no_cookies")
    jar = build_httpx_cookies(cookie_session.cookies)
    base_headers = {
        "User-Agent": cookie_session.user_agent or CHROME_UA,
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Origin": "https://vk.ru",
        "Referer": "https://vk.ru/",
        "Accept": "application/json, text/plain, */*",
    }
    factory = client_factory or httpx.Client
    try:
        client = factory(
            cookies=jar,
            headers=base_headers,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            verify=ca_bundle_path(),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
    except Exception as e:
        return WebTokenResult(code="network_error", error_info=type(e).__name__)
    last = WebTokenResult(code="network_error")
    primary_invalid: WebTokenResult | None = None
    primary_url = WEB_TOKEN_URLS[0][0]
    with client:
        for url, origin, referer in WEB_TOKEN_URLS:
            try:
                resp = client.post(
                    url,
                    params=dict(WEB_TOKEN_QUERY),
                    data=dict(WEB_TOKEN_FORM),
                    headers={
                        "Origin": origin,
                        "Referer": referer,
                        "Accept": "application/json, text/plain, */*",
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    follow_redirects=True,
                )
            except Exception as e:
                last = WebTokenResult(code="network_error", endpoint=url, error_info=type(e).__name__)
                continue
            status = int(getattr(resp, "status_code", 0) or 0)
            body = str(getattr(resp, "text", "") or "")
            if 300 <= status < 400:
                last = WebTokenResult(http_status=status, code="redirect", endpoint=url, error_info="redirect")
                continue
            if status != 200:
                code = "remixsid_invalid" if status in (401, 403) else "http_error"
                last = WebTokenResult(http_status=status, code=code, endpoint=url, error_info=f"http_{status}")
                if url == primary_url and code == "remixsid_invalid":
                    primary_invalid = last
                continue
            token, uid, exp, err = _parse_web_token_json(body)
            if token:
                return WebTokenResult(
                    token=token,
                    user_id=uid,
                    expires_in=exp,
                    http_status=status,
                    code="ok",
                    endpoint=url,
                )
            code = _classify_web_token_failure(body, err)
            if status == 200 and not token:
                ctype = ""
                try:
                    headers = getattr(resp, "headers", None)
                    if headers is not None:
                        ctype = headers.get("content-type") or headers.get("Content-Type") or ""
                except Exception:
                    ctype = ""
                log.warning(
                    "web_token: HTTP 200 без access_token (code=%s, %s)",
                    code,
                    _web_token_safe_diag(
                        body,
                        url=getattr(resp, "url", None),
                        content_type=ctype,
                    ),
                )
            last = WebTokenResult(
                http_status=status,
                code=code,
                endpoint=url,
                error_info=(err or ("parse_error" if code == "parse_error" else ""))[:80],
            )
            if url == primary_url and code == "remixsid_invalid":
                primary_invalid = last
        # Last-resort HTML check (music page may embed a web token for some accounts).
        for url in AUDIO_PAGE_URLS:
            try:
                resp = client.get(
                    url,
                    headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
                    follow_redirects=True,
                )
            except Exception:
                continue
            status = int(getattr(resp, "status_code", 0) or 0)
            if status != 200:
                continue
            page_text = str(getattr(resp, "text", "") or "")
            token = _extract_token_from_text(page_text)
            if token:
                uid = _extract_user_id_from_text(page_text)
                return WebTokenResult(
                    token=token,
                    user_id=uid,
                    http_status=status,
                    code="ok",
                    endpoint=url,
                )
    # Preserve login.vk.ru remixsid_invalid even if the secondary endpoint gave
    # a different error, so the caller can retry inside the Chrome tab via CDP.
    if primary_invalid is not None:
        return primary_invalid
    return last


def request_web_token_via_devtools(
    cdp_session: Any,
    *,
    timeout: float = 15.0,
) -> WebTokenResult:
    """Run fetch(web_token) inside the open Chrome/Edge tab via CDP Runtime.evaluate.

    The browser sends its native cookies, TLS fingerprint and client hints; used
    when a plain httpx request returns remixsid_invalid.
    """
    endpoint = DEVTOOLS_WEB_TOKEN_URL
    try:
        raw = cdp_session.fetch_web_token(timeout=timeout)
    except Exception as e:
        return WebTokenResult(code="network_error", endpoint=endpoint, error_info=type(e).__name__)
    if not isinstance(raw, dict):
        return WebTokenResult(code="network_error", endpoint=endpoint, error_info="no_result")
    status = int(raw.get("status") or 0)
    body = str(raw.get("text") or "")
    if 300 <= status < 400:
        return WebTokenResult(http_status=status, code="redirect", endpoint=endpoint, error_info="redirect")
    if status == 0:
        return WebTokenResult(http_status=0, code="network_error", endpoint=endpoint, error_info="fetch_failed")
    if status != 200:
        code = "remixsid_invalid" if status in (401, 403) else "http_error"
        return WebTokenResult(http_status=status, code=code, endpoint=endpoint, error_info=f"http_{status}")
    token, uid, exp, err = _parse_web_token_json(body)
    if not token:
        token = _extract_token_from_text(body)
        if token and uid is None:
            uid = _extract_user_id_from_text(body)
    if token:
        return WebTokenResult(
            token=token,
            user_id=uid,
            expires_in=exp,
            http_status=status,
            code="ok",
            endpoint=endpoint,
        )
    code = _classify_web_token_failure(body, err)
    if status == 200:
        log.warning(
            "web_token via CDP: HTTP 200 без access_token (code=%s, %s)",
            code,
            _web_token_safe_diag(
                body,
                url=raw.get("url"),
                content_type=raw.get("contentType") or raw.get("content_type") or "",
            ),
        )
    return WebTokenResult(
        http_status=status,
        code=code,
        endpoint=endpoint,
        error_info=(err or ("parse_error" if code == "parse_error" else ""))[:80],
    )


def refresh_web_token(
    cookie_session: VkWebSessionCookies,
    *,
    timeout: float = 15.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> WebTokenResult:
    """Fast httpx refresh using cookies saved in keyring (same parser as web login)."""
    return request_web_token(cookie_session, timeout=timeout, client_factory=client_factory)


def fetch_web_access_token(
    cookie_session: VkWebSessionCookies,
    *,
    timeout: float = 15.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> str:
    result = request_web_token(cookie_session, timeout=timeout, client_factory=client_factory)
    if result.token:
        return result.token
    raise VkWebSessionError(result.message, code=result.code, http_status=result.http_status)


# ------------------------------------------------- Chromium DevTools fallback


def find_installed_chromium_browser(prefer: str | None = None) -> tuple[str, Path] | None:
    """Find installed Chrome/Edge in standard Windows locations."""
    prefer = str(prefer or "").strip().lower()
    order: list[str] = []
    if prefer in ("chrome", "edge"):
        order.append(prefer)
    for name in ("chrome", "edge"):
        if name not in order:
            order.append(name)
    paths: dict[str, list[Path]] = {"chrome": [], "edge": []}
    pf = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
    pf86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    for base in (pf, pf86, local):
        paths["chrome"].append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
        paths["edge"].append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    for name in order:
        for exe in paths[name]:
            try:
                if exe.is_file():
                    return name, exe
            except OSError:
                continue
    return None


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class DevToolsError(Exception):
    pass


class _CdpWebSocket:
    """Minimal stdlib WebSocket client for the local Chrome DevTools endpoint."""

    def __init__(self, url: str, timeout: float = 4.0):
        self.url = url
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._buf = b""
        self._next_id = 0
        self._lock = threading.RLock()

    def connect(self) -> None:
        parsed = urlparse(self.url)
        host = parsed.hostname or "127.0.0.1"
        port = int(parsed.port or 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        sock = socket.create_connection((host, port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise DevToolsError("websocket handshake closed")
            data += chunk
            if len(data) > 65536:
                sock.close()
                raise DevToolsError("websocket handshake too large")
        head, _, rest = data.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line:
            sock.close()
            raise DevToolsError("websocket upgrade rejected")
        self._sock = sock
        self._buf = rest

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise DevToolsError("websocket closed")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_message(self) -> str:
        fragments = bytearray()
        while True:
            head = self._recv_exact(2)
            b1, b2 = head[0], head[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            if length > 16 * 1024 * 1024:
                raise DevToolsError("websocket frame too large")
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise DevToolsError("websocket closed by browser")
            if opcode in (0x0, 0x1, 0x2):
                fragments += payload
                if fin:
                    return fragments.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        with self._lock:
            if self._sock is None:
                raise DevToolsError("websocket not connected")
            self._next_id += 1
            mid = self._next_id
            self._sock.settimeout(float(timeout if timeout is not None else self.timeout))
            self._send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                text = self._read_message()
                try:
                    msg = json.loads(text)
                except Exception:
                    continue
                if not isinstance(msg, dict) or msg.get("id") != mid:
                    continue
                if "error" in msg:
                    err = msg.get("error") or {}
                    raise DevToolsError(str(err.get("message") or "CDP error") if isinstance(err, dict) else "CDP error")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    def close(self) -> None:
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


class AuthProfileChromiumSession:
    """Chrome/Edge with the persistent <user_data_dir>\\auth_profile + remote debugging.

    close() only terminates the browser process; the profile directory is kept so
    the long-lived VK session stays available for silent token refresh.
    """

    def __init__(
        self,
        browser: str,
        executable: Path | str,
        *,
        start_url: str = "https://vk.ru",
        launch_timeout: float = 20.0,
        profile_dir: Path | str | None = None,
        headless: bool = False,
        profile_lock_timeout: float = 5.0,
    ) -> None:
        self.browser = browser
        self.executable = Path(executable)
        self.start_url = start_url
        self.launch_timeout = float(launch_timeout)
        self.profile_dir = (
            Path(profile_dir).expanduser().resolve() if profile_dir is not None else auth_profile_dir()
        )
        self.headless = bool(headless)
        self.profile_lock_timeout = max(0.0, float(profile_lock_timeout))
        self.proc: subprocess.Popen | None = None
        self.port: int = 0
        self.ws: _CdpWebSocket | None = None
        self.user_agent: str = ""
        self._connected_once = False
        self._closed = False
        self._profile_lock_held = False
        self._lock = threading.RLock()
        self._close_guard = threading.Lock()
        # One top-level navigation per URL for the whole login session.
        self._navigated_audio_once = False
        self._navigated_token_once = False
        self._navigated_urls: set[str] = set()
        self._auth_completed = False

    def _release_profile_lock(self) -> None:
        if self._profile_lock_held:
            self._profile_lock_held = False
            try:
                _AUTH_PROFILE_BROWSER_LOCK.release()
            except RuntimeError:
                pass

    def start(self) -> "AuthProfileChromiumSession":
        with self._lock:
            if self._closed:
                raise DevToolsError("session cancelled")
            if self.proc is not None:
                return self
            profile_existed = self.profile_dir.is_dir()
            log.info(
                "Chrome/Edge auth_profile: path=%s existing=%s headless=%s",
                self.profile_dir,
                profile_existed,
                self.headless,
            )
            try:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                raise DevToolsError(f"auth profile unavailable: {type(e).__name__}") from e
            self.port = _free_tcp_port()
            if self.profile_lock_timeout > 0:
                acquired = _AUTH_PROFILE_BROWSER_LOCK.acquire(timeout=self.profile_lock_timeout)
            else:
                acquired = _AUTH_PROFILE_BROWSER_LOCK.acquire(blocking=False)
            if not acquired:
                raise DevToolsError("auth profile is busy")
            self._profile_lock_held = True
            args = [
                str(self.executable),
                f"--user-data-dir={self.profile_dir}",
                f"--remote-debugging-port={self.port}",
            ]
            if self.headless:
                args.extend(["--headless=new", "--disable-gpu"])
            args.extend([
                "--no-first-run",
                "--no-default-browser-check",
                "--remote-allow-origins=*",
                "--disable-sync",
                "--disable-extensions",
                "--disable-default-apps",
            ])
            # Normal URL argument (not --app): visible login gets a full browser
            # window with tabs/address bar and the persistent profile.
            args.append(self.start_url)
            kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "stdin": subprocess.DEVNULL,
                "close_fds": True,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            try:
                self.proc = subprocess.Popen(args, **kwargs)
            except Exception:
                self._release_profile_lock()
                raise
            with _ACTIVE_AUTH_SESSIONS_LOCK:
                _ACTIVE_AUTH_SESSIONS.add(self)
        return self

    def _debug_targets(self) -> list[dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", int(self.port), timeout=1.5)
        try:
            conn.request("GET", "/json")
            resp = conn.getresponse()
            raw = resp.read(2_000_000)
        finally:
            conn.close()
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, list) else []

    def _debug_version(self) -> dict[str, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", int(self.port), timeout=1.5)
        try:
            conn.request("GET", "/json/version")
            resp = conn.getresponse()
            raw = resp.read(1_000_000)
        finally:
            conn.close()
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else {}

    def _process_alive(self) -> bool:
        with self._lock:
            proc = self.proc
            closed = self._closed
        return bool(proc is not None and not closed and proc.poll() is None)

    def is_running(self) -> bool:
        return self._process_alive()

    def is_window_open(self) -> bool:
        """True while the profile browser process has the VK app page open."""
        if not self._process_alive():
            return False
        with self._lock:
            connected = self._connected_once
        if not connected:
            return True
        try:
            targets = self._debug_targets()
        except Exception:
            return False
        return any(isinstance(t, dict) and t.get("type") == "page" for t in targets)

    def _ensure_debugger(self) -> None:
        if self.ws is not None:
            return
        deadline = time.monotonic() + self.launch_timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if not self._process_alive():
                raise DevToolsError("browser process exited")
            try:
                targets = self._debug_targets()
                page = next(
                    (t for t in targets if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")),
                    None,
                )
                if page is None:
                    page = next((t for t in targets if isinstance(t, dict) and t.get("webSocketDebuggerUrl")), None)
                if page is not None:
                    ws = _CdpWebSocket(str(page["webSocketDebuggerUrl"]), timeout=4.0)
                    ws.connect()
                    try:
                        ws.call("Network.enable", timeout=3.0)
                    except Exception:
                        pass
                    ua = ""
                    try:
                        version = ws.call("Browser.getVersion", timeout=3.0)
                        ua = str(version.get("userAgent") or "").strip()
                    except Exception:
                        pass
                    if not ua:
                        try:
                            ua = str(self._debug_version().get("User-Agent") or "").strip()
                        except Exception:
                            pass
                    if ua:
                        self.user_agent = ua
                    self.ws = ws
                    self._connected_once = True
                    return
            except Exception as e:
                last_err = e
            time.sleep(0.2)
        raise DevToolsError(f"devtools not ready: {type(last_err).__name__ if last_err else 'timeout'}")

    def get_user_agent(self, *, timeout: float = 4.0) -> str:
        with self._lock:
            if self._closed:
                return ""
            try:
                self._ensure_debugger()
            except Exception:
                return self.user_agent
            return self.user_agent

    def read_cookies(self, *, timeout: float = 4.0) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                return []
            try:
                self._ensure_debugger()
                ws = self.ws
            except Exception:
                self.ws = None
                return []
        if ws is None:
            return []
        try:
            result = ws.call(
                "Network.getCookies",
                {"urls": list(DEVTOOLS_COOKIE_URLS)},
                timeout=timeout,
            )
        except Exception:
            try:
                ws.close()
            except Exception:
                pass
            with self._lock:
                if self.ws is ws:
                    self.ws = None
            return []
        cookies = result.get("cookies") if isinstance(result, dict) else None
        if not isinstance(cookies, list):
            return []
        return [c for c in cookies if isinstance(c, dict)]

    def _evaluate_async_value(self, ws: _CdpWebSocket, expression: str, *, timeout: float) -> Any:
        result = ws.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
            timeout=timeout,
        )
        if not isinstance(result, dict) or result.get("exceptionDetails"):
            return None
        inner = result.get("result")
        return inner.get("value") if isinstance(inner, dict) else None

    def _read_page_snapshot(self, ws: _CdpWebSocket, *, timeout: float = 3.0) -> dict[str, Any] | None:
        expression = (
            "(() => {"
            " const b = document.body; const d = document.documentElement;"
            " let storage = '';"
            " try { for (let i = 0; i < localStorage.length; i++) {"
            " const k = localStorage.key(i);"
            " storage += String(k) + '=' + String(localStorage.getItem(k) || '') + '\\n'; } } catch (e) {}"
            " try { for (let i = 0; i < sessionStorage.length; i++) {"
            " const k = sessionStorage.key(i);"
            " storage += String(k) + '=' + String(sessionStorage.getItem(k) || '') + '\\n'; } } catch (e) {}"
            " let vkState = ''; try { vkState = JSON.stringify(window.vk || null) || ''; } catch (e) {}"
            " return {url: String(location.href || ''), ready: String(document.readyState || ''),"
            " text: b ? String(b.innerText || b.textContent || '') : '',"
            " html: d ? String(d.innerHTML || '') : '',"
            " storage: storage.slice(0, 200000), vk: vkState.slice(0, 200000)};"
            "})()"
        )
        result = ws.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            timeout=timeout,
        )
        if not isinstance(result, dict) or result.get("exceptionDetails"):
            return None
        inner = result.get("result")
        value = inner.get("value") if isinstance(inner, dict) else None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _snapshot_search_text(snap: dict[str, Any]) -> str:
        return "\n".join(str(snap.get(key) or "") for key in ("text", "html", "storage", "vk"))

    @staticmethod
    def _is_audio_page_url(url: str) -> bool:
        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").rstrip("/").lower()
        return host in ("vk.ru", "www.vk.ru", "m.vk.ru") and path == "/audio"

    @staticmethod
    def _is_web_token_url(url: str) -> bool:
        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        query = (parsed.query or "").lower()
        path = (parsed.path or "").lower()
        return host in ("login.vk.ru", "login.vk.com") and ("web_token" in query or "web_token" in path)

    @classmethod
    def _same_tab_url(cls, current: str, target: str) -> bool:
        cur = urlparse(str(current or ""))
        tgt = urlparse(str(target or ""))
        if (cur.hostname or "").lower() != (tgt.hostname or "").lower():
            return False
        if (cur.path or "/").rstrip("/") != (tgt.path or "/").rstrip("/"):
            return False
        if "web_token" in (tgt.query or "").lower():
            return "web_token" in (cur.query or "").lower()
        return True

    def _snapshot_token_result(self, snap: dict[str, Any]) -> dict[str, Any] | None:
        combined = self._snapshot_search_text(snap)
        if _extract_token_from_text(combined):
            self._auth_completed = True
            return {
                "status": 200,
                "url": str(snap.get("url") or ""),
                "text": combined,
                "contentType": "",
            }
        return None

    def _navigate_for_token(self, ws: _CdpWebSocket, url: str, *, timeout: float = 4.0) -> dict[str, Any] | None:
        """Navigate the same tab at most once per URL and read text/HTML/storage/vk state."""
        pre: dict[str, Any] | None = None
        try:
            pre = self._read_page_snapshot(ws, timeout=1.5)
        except Exception:
            pre = None
        if isinstance(pre, dict):
            found = self._snapshot_token_result(pre)
            if found is not None:
                return found
            current_url = str(pre.get("url") or "")
            if self._same_tab_url(current_url, url) and str(pre.get("ready") or "") == "complete":
                if self._is_audio_page_url(url):
                    self._navigated_audio_once = True
                if self._is_web_token_url(url):
                    self._navigated_token_once = True
                return {
                    "status": 200,
                    "url": current_url or url,
                    "text": self._snapshot_search_text(pre),
                    "contentType": "",
                }
        is_audio = self._is_audio_page_url(url)
        is_token = self._is_web_token_url(url)
        if (
            (is_audio and self._navigated_audio_once)
            or (is_token and self._navigated_token_once)
            or url in self._navigated_urls
        ):
            # Strictly no repeated Page.navigate for the same URL in one login session.
            if isinstance(pre, dict):
                return {
                    "status": 200,
                    "url": str(pre.get("url") or url),
                    "text": self._snapshot_search_text(pre),
                    "contentType": "",
                }
            return None
        if is_audio:
            self._navigated_audio_once = True
        if is_token:
            self._navigated_token_once = True
        self._navigated_urls.add(url)
        try:
            ws.call("Page.enable", timeout=2.0)
        except Exception:
            pass
        try:
            ws.call("Page.navigate", {"url": url}, timeout=5.0)
        except Exception:
            return None
        target_host = (urlparse(url).hostname or "").lower()
        deadline = time.monotonic() + max(1.5, float(timeout))
        complete_since: float | None = None
        last: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            try:
                snap = self._read_page_snapshot(ws, timeout=3.0)
            except Exception:
                time.sleep(0.25)
                continue
            if not isinstance(snap, dict):
                time.sleep(0.25)
                continue
            last = snap
            combined = self._snapshot_search_text(snap)
            if _extract_token_from_text(combined):
                self._auth_completed = True
                return {
                    "status": 200,
                    "url": str(snap.get("url") or url),
                    "text": combined,
                    "contentType": "",
                }
            current_url = str(snap.get("url") or "").lower()
            if target_host and target_host in current_url and str(snap.get("ready") or "") == "complete":
                if complete_since is None:
                    complete_since = time.monotonic()
                elif time.monotonic() - complete_since >= 0.6:
                    break
            time.sleep(0.3)
        if last is not None:
            ready_complete = str(last.get("ready") or "") == "complete"
            return {
                "status": 200 if ready_complete else 0,
                "url": str(last.get("url") or url),
                "text": self._snapshot_search_text(last),
                "contentType": "",
            }
        return None

    def _fetch_web_token_same_origin(self, ws: _CdpWebSocket, *, timeout: float = 15.0) -> dict[str, Any] | None:
        """Same-origin POST only when the tab is already on login.vk.ru/com (no CORS)."""
        expression = (
            "(async () => {\n"
            "  try {\n"
            "    const r = await fetch('/?act=web_token&version=1&app_id=6287487', {\n"
            "      method: 'POST',\n"
            "      credentials: 'include',\n"
            "      redirect: 'follow',\n"
            "      headers: {'Accept': 'application/json, text/plain, */*', 'Content-Type': 'application/x-www-form-urlencoded', 'X-Requested-With': 'XMLHttpRequest'},\n"
            "      body: 'version=1&app_id=6287487'\n"
            "    });\n"
            "    const text = await r.text();\n"
            "    return {status: r.status, url: r.url, text: text, contentType: (r.headers && r.headers.get) ? (r.headers.get('content-type') || '') : ''};\n"
            "  } catch (e) {\n"
            "    return {status: 0, url: '', text: String((e && e.message) || e)};\n"
            "  }\n"
            "})()"
        )
        try:
            value = self._evaluate_async_value(ws, expression, timeout=timeout)
        except Exception:
            return None
        if not isinstance(value, dict):
            return None
        return dict(value)

    def fetch_web_token(self, *, timeout: float = 15.0) -> dict[str, Any] | None:
        """Read/extract web_token without repeatedly reloading the tab.

        1) Scan current page (text/HTML/storage/window.vk) without navigation.
        2) If the tab is already on login.vk.ru/com, do a same-origin POST (never cross-origin).
        3) Otherwise navigate to login.vk.ru web_token URL once per session.
        4) If needed, navigate to https://vk.ru/audio once and scan it without reloading.
        """
        with self._lock:
            if self._closed or self._auth_completed:
                return None
            try:
                self._ensure_debugger()
                ws = self.ws
            except Exception:
                self.ws = None
                return None
        if ws is None:
            return None
        pre: dict[str, Any] | None = None
        same_origin_result: dict[str, Any] | None = None
        try:
            pre = self._read_page_snapshot(ws, timeout=2.0)
        except Exception:
            pre = None
        if isinstance(pre, dict):
            found = self._snapshot_token_result(pre)
            if found is not None:
                return found
            pre_url = str(pre.get("url") or "")
            pre_host = (urlparse(pre_url).hostname or "").lower()
            pre_ready = str(pre.get("ready") or "")
            # Already on authorized audio page: read it, never reload/navigate away.
            if self._is_audio_page_url(pre_url) and pre_ready == "complete":
                self._navigated_audio_once = True
                return {
                    "status": 200,
                    "url": pre_url,
                    "text": self._snapshot_search_text(pre),
                    "contentType": "",
                }
            # Same-origin POST only inside login.vk.ru/com; no cross-domain fetch.
            if pre_host in ("login.vk.ru", "login.vk.com"):
                self._navigated_token_once = True
                same = self._fetch_web_token_same_origin(ws, timeout=timeout)
                if same is not None:
                    if _extract_token_from_text(str(same.get("text") or "")):
                        self._auth_completed = True
                        return same
                    same_origin_result = same

        nav_timeout = max(2.0, min(4.0, float(timeout) * 0.3))
        last: dict[str, Any] | None = (
            same_origin_result if same_origin_result is not None else (
                pre if isinstance(pre, dict) else None
            )
        )
        if not self._navigated_token_once:
            nav = self._navigate_for_token(ws, DEVTOOLS_WEB_TOKEN_URL, timeout=nav_timeout)
            if nav is not None:
                last = nav
                if _extract_token_from_text(str(nav.get("text") or "")):
                    self._auth_completed = True
                    return {
                        "status": 200,
                        "url": str(nav.get("url") or DEVTOOLS_WEB_TOKEN_URL),
                        "text": str(nav.get("text") or ""),
                        "contentType": str(nav.get("contentType") or ""),
                    }
        if not self._navigated_audio_once:
            nav_audio = self._navigate_for_token(ws, AUDIO_PAGE_URLS[0], timeout=nav_timeout)
            if nav_audio is not None:
                last = nav_audio
                if _extract_token_from_text(str(nav_audio.get("text") or "")):
                    self._auth_completed = True
                    return {
                        "status": 200,
                        "url": str(nav_audio.get("url") or AUDIO_PAGE_URLS[0]),
                        "text": str(nav_audio.get("text") or ""),
                        "contentType": str(nav_audio.get("contentType") or ""),
                    }
        else:
            # Page is already open: only re-read snapshot (no Page.navigate).
            try:
                cur = self._read_page_snapshot(ws, timeout=1.5)
            except Exception:
                cur = None
            if isinstance(cur, dict):
                found = self._snapshot_token_result(cur)
                if found is not None:
                    return found
                last = {
                    "status": 200 if str(cur.get("ready") or "") == "complete" else 0,
                    "url": str(cur.get("url") or ""),
                    "text": self._snapshot_search_text(cur),
                    "contentType": "",
                }
        return last

    def close(self) -> None:
        with self._close_guard:
            with self._lock:
                self._closed = True
                ws = self.ws
                self.ws = None
                proc = self.proc
                self.proc = None
            # Prefer a graceful CDP Browser.close so Chrome/Edge flushes cookies and
            # the long-lived VK session to auth_profile before we fall back to kill.
            if proc is not None and proc.poll() is None and ws is not None:
                try:
                    ws.call("Browser.close", timeout=2.0)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            if proc is not None:
                try:
                    if proc.poll() is None and sys.platform == "win32":
                        try:
                            subprocess.run(
                                ["taskkill.exe", "/F", "/T", "/PID", str(proc.pid)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5,
                                creationflags=subprocess.CREATE_NO_WINDOW,
                            )
                        except Exception:
                            pass
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except Exception:
                            proc.kill()
                            try:
                                proc.wait(timeout=3.0)
                            except Exception:
                                pass
                except Exception:
                    pass
            with _ACTIVE_AUTH_SESSIONS_LOCK:
                _ACTIVE_AUTH_SESSIONS.discard(self)
            self._release_profile_lock()
        # Never delete self.profile_dir here: it is the persistent VK session profile.
        # AuthManager.logout() / --cleanup-userdata call clear_auth_profile() explicitly.


# Backward-compatible public name for existing callers/imports.
TemporaryChromiumSession = AuthProfileChromiumSession
_AUTH_PROFILE_SESSION_CLASS = AuthProfileChromiumSession


class FallbackControl:
    """Thread-safe cancel handle for the profile Chrome/Edge login window."""

    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._session: AuthProfileChromiumSession | None = None

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def attach(self, session: AuthProfileChromiumSession) -> None:
        with self._lock:
            self._session = session
        if self.cancel_event.is_set():
            try:
                session.close()
            except Exception:
                pass

    def detach(self) -> None:
        with self._lock:
            self._session = None

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            session = self._session
        if session is not None:
            # Closing the browser may take a moment; never block the GUI thread
            # on the Cancel button. The persistent auth_profile is NOT removed.
            threading.Thread(target=session.close, name="vk-login-close", daemon=True).start()


def _terminate_windows_profile_processes(profile_path: Path) -> None:
    """Best-effort termination of leftover Chrome/Edge processes using this profile."""
    if sys.platform != "win32":
        return
    try:
        env = os.environ.copy()
        env["VKM_AUTH_PROFILE_PATH"] = str(profile_path)
        script = (
            "$target = $env:VKM_AUTH_PROFILE_PATH; "
            "if (-not $target) { exit 0 }; "
            "$procs = Get-CimInstance Win32_Process -Filter "
            "\"Name='chrome.exe' OR Name='msedge.exe' OR Name='chromium.exe'\" "
            "-ErrorAction SilentlyContinue | "
            "Where-Object { $_.CommandLine -and "
            "$_.CommandLine.IndexOf($target, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
            "Select-Object -ExpandProperty ProcessId; "
            "if ($procs) { $procs | ConvertTo-Json -Compress }"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=env,
        )
        raw = str(result.stdout or "").strip()
        if not raw:
            return
        parsed = json.loads(raw)
        pids = parsed if isinstance(parsed, list) else [parsed]
        for raw_pid in pids:
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                continue
            if pid > 0:
                subprocess.run(
                    ["taskkill.exe", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
    except Exception:
        pass


def close_auth_profile_browsers(profile_dir: str | Path | None = None, *, kill_external: bool = False) -> None:
    """Terminate running browser process(es) for auth_profile without touching its files."""
    target: Path | None = None
    if profile_dir is not None:
        try:
            target = Path(profile_dir).expanduser().resolve()
        except Exception:
            target = Path(profile_dir).expanduser()
    with _ACTIVE_AUTH_SESSIONS_LOCK:
        sessions = list(_ACTIVE_AUTH_SESSIONS)
    for session in sessions:
        try:
            session_profile = Path(getattr(session, "profile_dir", "")).expanduser().resolve()
        except Exception:
            session_profile = None
        if target is not None and session_profile is not None and session_profile != target:
            continue
        try:
            session.close()
        except Exception:
            pass
    if kill_external and target is not None:
        _terminate_windows_profile_processes(target)


def clear_auth_profile(profile_dir: str | Path | None = None) -> bool:
    """Close the profile browser and fully remove <user_data_dir>\\auth_profile."""
    target = (
        Path(profile_dir).expanduser().resolve()
        if profile_dir is not None
        else auth_profile_dir()
    )
    close_auth_profile_browsers(profile_dir if profile_dir is not None else None, kill_external=False)
    if not target.exists():
        return True
    for attempt in range(20):
        try:
            shutil.rmtree(target)
        except Exception:
            if attempt in (4, 9, 14):
                _terminate_windows_profile_processes(target)
            time.sleep(0.15)
        else:
            break
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    return not target.exists()


def refresh_web_token_via_auth_profile(
    profile_dir: str | Path | None = None,
    *,
    browser: str | None = None,
    timeout: float = 15.0,
    launch_timeout: float = 20.0,
) -> WebTokenResult:
    """Headless CDP refresh using the persistent auth_profile (profile is kept)."""
    endpoint = DEVTOOLS_WEB_TOKEN_URL
    path = Path(profile_dir).expanduser().resolve() if profile_dir is not None else auth_profile_dir()
    profile_existed = path.is_dir()
    log.info(
        "Тихое продление VK: auth_profile=%s existing=%s headless=True",
        path,
        profile_existed,
    )
    if not profile_existed:
        return WebTokenResult(code="no_profile", endpoint=endpoint, error_info="no_profile")
    found = find_installed_chromium_browser(browser)
    if found is None:
        return WebTokenResult(code="unavailable", endpoint=endpoint, error_info="browser_unavailable")
    bname, exe = found
    session_cls = AuthProfileChromiumSession
    try:
        original_cls = globals().get("_AUTH_PROFILE_SESSION_CLASS")
        alias_cls = globals().get("TemporaryChromiumSession")
        if session_cls is original_cls and alias_cls is not None and alias_cls is not original_cls:
            session_cls = alias_cls
    except Exception:
        pass
    session = session_cls(
        bname,
        exe,
        start_url="https://vk.ru",
        launch_timeout=launch_timeout,
        profile_dir=path,
        headless=True,
        profile_lock_timeout=0.0,
    )
    try:
        session.start()
        # request_web_token_via_devtools runs fetch(web_token) inside the tab and
        # falls back to Page.navigate to DEVTOOLS_WEB_TOKEN_URL through CDP.
        return request_web_token_via_devtools(session, timeout=timeout)
    except DevToolsError as e:
        code = "profile_busy" if "busy" in str(e).lower() else "browser_error"
        return WebTokenResult(code=code, endpoint=endpoint, error_info=type(e).__name__)
    except Exception as e:
        return WebTokenResult(code="browser_error", endpoint=endpoint, error_info=type(e).__name__)
    finally:
        try:
            session.close()
        except Exception:
            pass


def make_session_from_devtools_cookies(
    browser: str,
    raw_cookies: Iterable[dict[str, Any]] | None,
    *,
    require_domain: str | None = "vk.ru",
    user_agent: str | None = None,
) -> VkWebSessionCookies | None:
    """Build a cookie session from Chrome DevTools Network.getCookies entries."""
    converted: list[_CookieView] = []
    seen: set[tuple[str, str, str, str]] = set()
    for c in raw_cookies or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        domain = str(c.get("domain") or "")
        if not name:
            continue
        path = str(c.get("path") or "/") or "/"
        key = (domain.lower(), path, name, value)
        if key in seen:
            continue
        seen.add(key)
        converted.append(_CookieView(name=name, value=value, domain=domain, path=path))
    if not converted:
        return None
    return _make_session(
        browser,
        converted,
        require_domain=require_domain,
        user_agent=user_agent,
    )


def make_session_from_stored_cookies(
    browser: str,
    cookies: Iterable[Any] | None,
    *,
    user_agent: str | None = None,
) -> VkWebSessionCookies | None:
    """Rebuild a cookie session from AuthSession.web_cookies for httpx refresh."""
    raw: list[dict[str, Any]] = []
    for item in cookies or ():
        if isinstance(item, dict):
            name = str(item.get("name") or "")
            value = str(item.get("value") or "")
            domain = str(item.get("domain") or "")
            path = str(item.get("path") or "/") or "/"
        else:
            name = str(getattr(item, "name", "") or "")
            value = str(getattr(item, "value", "") or "")
            domain = str(getattr(item, "domain", "") or "")
            path = str(getattr(item, "path", "") or "/") or "/"
        if not name or not value:
            continue
        raw.append({"name": name, "value": value, "domain": domain, "path": path})
    if not raw:
        return None
    return make_session_from_devtools_cookies(
        browser or "chrome",
        raw,
        require_domain=None,
        user_agent=user_agent,
    )


def _page_json_string(text: str, key: str) -> str:
    match = re.search(r'"' + re.escape(key) + r'"\s*:\s*("(?:\\.|[^"\\])*")', str(text or ""))
    if not match:
        return ""
    try:
        value = json.loads(match.group(1))
    except Exception:
        return ""
    return str(value or "").strip()


def _extract_profile_from_page(page_text: str) -> dict[str, Any] | None:
    """Extract basic VK profile fields from an authorized vk.ru HTML/JS page."""
    raw = str(page_text or "")
    if not raw:
        return None

    def first_positive_id(*keys: str) -> int | None:
        for key in keys:
            match = re.search(r'"' + re.escape(key) + r'"\s*:\s*"?(\d+)', raw)
            if match:
                uid = positive_user_id(match.group(1))
                if uid is not None:
                    return uid
        return None

    uid = first_positive_id("user_id", "uid", "viewer_id")
    first_name = _page_json_string(raw, "first_name")
    last_name = _page_json_string(raw, "last_name")
    screen_name = (
        _page_json_string(raw, "screen_name")
        or _page_json_string(raw, "domain")
    )
    if uid is None and (first_name or last_name or screen_name):
        idx = raw.find('"first_name"')
        if idx < 0:
            idx = raw.find('"screen_name"')
        if idx >= 0:
            nearby = raw[max(0, idx - 1500): idx + 3000]
            for key in ("user_id", "uid", "id"):
                match = re.search(r'"' + re.escape(key) + r'"\s*:\s*"?(\d+)', nearby)
                if match:
                    uid = positive_user_id(match.group(1))
                    if uid is not None:
                        break
    if uid is None:
        return None
    photo = ""
    for key in ("photo_200", "photo_100", "photo_200_orig", "photo_max_orig"):
        photo = _page_json_string(raw, key)
        if photo:
            break
    if not photo:
        match = re.search(r'https:(?:\\?/){2}[^"\'\s\\]+userphoto[^"\'\s\\]+', raw)
        if match:
            photo = match.group(0).replace("\\/", "/")
    return {
        "id": uid,
        "first_name": first_name,
        "last_name": last_name,
        "screen_name": screen_name,
        "photo_200": photo or None,
    }


def fetch_profile_from_web_pages(
    cookie_session: VkWebSessionCookies | None,
    *,
    timeout: float = 8.0,
    client_factory: Callable[..., httpx.Client] | None = None,
) -> dict[str, Any] | None:
    """Cookie-session fallback: read basic profile fields from vk.ru/audio and vk.ru/feed."""
    if cookie_session is None or not getattr(cookie_session, "has_auth", False):
        return None
    jar = build_httpx_cookies(cookie_session.cookies)
    headers = {
        "User-Agent": cookie_session.user_agent or CHROME_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    factory = client_factory or httpx.Client
    try:
        client = factory(
            cookies=jar,
            headers=headers,
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            verify=ca_bundle_path(),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )
    except Exception:
        return None
    best: dict[str, Any] | None = None
    with client:
        for url in ("https://vk.ru/audio", "https://vk.ru/feed"):
            try:
                resp = client.get(url, follow_redirects=True)
            except Exception:
                continue
            if int(getattr(resp, "status_code", 0) or 0) != 200:
                continue
            payload = _extract_profile_from_page(str(getattr(resp, "text", "") or ""))
            if not payload:
                continue
            if (
                payload.get("first_name")
                or payload.get("last_name")
                or payload.get("screen_name")
                or payload.get("photo_200")
            ):
                return payload
            if best is None:
                best = payload
    return best


def domain_auth_from_cookies(cookies: Iterable[Any]) -> dict[str, dict[str, bool]]:
    return _auth_domain_flags(cookies)


def format_fallback_cookies_line(browser: str, cookie_session: VkWebSessionCookies | None) -> str:
    label = browser_display_name(browser)
    if cookie_session is not None and cookie_session.has_auth:
        return f"Временное окно: {label} · DevTools · remixsid=True"
    return f"Временное окно: {label} · DevTools · remixsid=False"
