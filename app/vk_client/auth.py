from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from .errors import (
    VkAuthError,
    VkCaptchaRequired,
    VkNetworkError,
    VkTwoFactorRequired,
)
from .models import (
    AuthSession,
    UserProfile,
    WebCookie,
    is_guest_access_token,
    is_user_access_token,
    positive_user_id,
)
from .transport import TransportConfig, VkTransport

log = logging.getLogger(__name__)

_SENSITIVE_PARAM_RE = re.compile(
    r"((?:[\"'])?(?:access_token|code|remixsid)(?:[\"'])?\s*[=:]\s*[\"']?)[^&\s\"',)}]+",
    re.IGNORECASE,
)


def redact_auth_secrets(text: Any) -> str:
    """Mask access_token/code/remixsid values in any text before UI display or logging."""
    return _SENSITIVE_PARAM_RE.sub(r"\1***", str(text or ""))


def friendly_oauth_error(error: Any = "", description: Any = "") -> str:
    """Human-readable VK/OAuth error (never a raw JSON blob or token)."""
    err = redact_auth_secrets(str(error or "").strip())
    desc = redact_auth_secrets(str(description or "").strip())
    text = desc or err
    low = text.lower()
    if any(k in low for k in ("access_denied", "access denied", "user denied", "user cancelled", "user canceled", "cancelled by user")):
        return (
            "Доступ запрещён: вход VK отменён или приложение не получило доступ. "
            "Попробуйте войти через сайт ещё раз."
        )
    if "captcha" in low:
        return "VK запросил проверку безопасности (капчу). Завершите вход в браузере или попробуйте снова."
    if any(k in low for k in ("two-factor", "two factor", "2fa", "validation")):
        return "VK требует подтверждение двухфакторной авторизации. Завершите вход в браузере."
    if any(k in low for k in ("timeout", "timed out", "время ожидания")):
        return "Время ожидания ответа VK истекло. Проверьте соединение и повторите вход."
    if any(k in low for k in ("network", "connection", "connect", "dns", "ssl", "сетев")):
        return "Сетевая ошибка при обращении к VK. Проверьте интернет и повторите вход."
    if not text:
        return "VK вернул ошибку авторизации без описания. Попробуйте войти через сайт ещё раз."
    return f"VK вернул ошибку авторизации: {text[:300]}"


def oauth_error_from_text(text: Any) -> tuple[str, str] | None:
    """Extract (error, error_description) from a JSON body or an OAuth redirect URL."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except Exception:
            return None
        if isinstance(data, dict) and ("error" in data or "error_description" in data):
            err = data.get("error")
            if isinstance(err, dict):
                return (
                    str(err.get("error") or err.get("code") or ""),
                    str(err.get("error_description") or err.get("description") or err.get("message") or ""),
                )
            return str(err or ""), str(data.get("error_description") or data.get("error_msg") or "")
        return None
    if "error=" in raw or "error_description=" in raw:
        try:
            parsed = urlparse(raw if "://" in raw else "https://placeholder.invalid/?" + raw.lstrip("?#"))
            data = {**parse_qs(parsed.query), **parse_qs(parsed.fragment)}
            err = (data.get("error") or [""])[0]
            desc = (data.get("error_description") or [""])[0]
            if err or desc:
                return str(err), str(desc)
        except Exception:
            return None
    return None


def browser_friendly_error(err: BaseException) -> str:
    """Short human-readable message for the inline settings card (never secrets)."""
    if isinstance(err, VkCaptchaRequired):
        return "VK запросил проверку безопасности (капчу). Завершите вход в браузере и попробуйте снова."
    if isinstance(err, VkTwoFactorRequired):
        return "VK требует подтверждение двухфакторной авторизации. Завершите вход в браузере."
    if isinstance(err, VkNetworkError) or isinstance(err, (TimeoutError, ConnectionError)):
        return "Сетевая ошибка при обращении к VK. Проверьте интернет и повторите вход."
    text = str(getattr(err, "message", "") or err or "").strip()
    parsed = oauth_error_from_text(text)
    if parsed is not None:
        text = friendly_oauth_error(*parsed)
    if not text or text.startswith("{"):
        text = "Не удалось войти через сайт. Попробуйте ещё раз."
    return redact_auth_secrets(text)[:300]


class TokenStore(Protocol):
    def save(self, session: AuthSession, account: str = "default") -> None: ...
    def load(self, account: str = "default") -> AuthSession | None: ...
    def delete(self, account: str = "default") -> None: ...


class KeyringTokenStore:
    SERVICE_NAME = "vk-music-player"
    # Windows Credential Manager has a small per-entry blob limit (~2560 bytes).
    # The primary record stays short (token + metadata); cookies are base64 JSON
    # split into small auxiliary records written after the primary token record.
    COOKIE_CHUNK_INFIX = ".vkaux."
    COOKIE_CHUNK_CHARS = 700
    MAX_COOKIE_CHUNKS = 64

    @classmethod
    def _chunk_account(cls, account: str, index: int) -> str:
        return f"{account}{cls.COOKIE_CHUNK_INFIX}{index}"

    def save(self, session: AuthSession, account: str = "default") -> None:
        import keyring

        if is_guest_access_token(session.access_token, session.user_id):
            raise ValueError("refusing to store anonymous/guest VK token")
        stored_cookies: list[dict[str, str]] = []
        for cookie in (getattr(session, "web_cookies", ()) or ()):
            if isinstance(cookie, dict):
                name = str(cookie.get("name") or "")
                value = str(cookie.get("value") or "")
                domain = str(cookie.get("domain") or "")
                path = str(cookie.get("path") or "/") or "/"
            else:
                name = str(getattr(cookie, "name", "") or "")
                value = str(getattr(cookie, "value", "") or "")
                domain = str(getattr(cookie, "domain", "") or "")
                path = str(getattr(cookie, "path", "") or "/") or "/"
            if name and value:
                stored_cookies.append(
                    {"name": name, "value": value, "domain": domain, "path": path}
                )
        payload = {
            "user_id": positive_user_id(session.user_id),
            "access_token": session.access_token,
            "expires_at": session.expires_at.isoformat() if session.expires_at else None,
            "scopes": list(session.scopes),
            "web_session": bool(getattr(session, "web_session", False)),
            "user_agent": getattr(session, "user_agent", None),
            "api_domain": getattr(session, "api_domain", None),
            "browser": getattr(session, "browser", None),
            "cookie_chunks": 0,
            "cookies_encoding": "base64-json",
        }
        # 1) Persist the short primary token/session record FIRST.
        keyring.set_password(
            self.SERVICE_NAME,
            account,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        if not stored_cookies:
            return
        cookies_json = json.dumps(
            stored_cookies, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        encoded = base64.b64encode(cookies_json).decode("ascii")
        chunks = [
            encoded[pos : pos + self.COOKIE_CHUNK_CHARS]
            for pos in range(0, len(encoded), self.COOKIE_CHUNK_CHARS)
        ]
        if len(chunks) > self.MAX_COOKIE_CHUNKS:
            log.warning(
                "VK cookie не сохранены в keyring: слишком много чанков (%s)", len(chunks)
            )
            return
        # 2) Write auxiliary cookie chunks, then bump the chunk count in the primary record.
        try:
            for index, part in enumerate(chunks):
                chunk_payload = json.dumps(
                    {"i": index, "data": part},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                keyring.set_password(
                    self.SERVICE_NAME,
                    self._chunk_account(account, index),
                    chunk_payload,
                )
            payload["cookie_chunks"] = len(chunks)
            keyring.set_password(
                self.SERVICE_NAME,
                account,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            )
        except Exception:
            # Token/session primary record is already saved; cookies are optional for login.
            log.warning("Не удалось сохранить cookie VK в keyring; токен сохранён отдельно")

    def load(self, account: str = "default") -> AuthSession | None:
        import keyring

        raw = keyring.get_password(self.SERVICE_NAME, account)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            token_value = str(data.get("access_token") or "")
            stored_uid = data.get("user_id")
            if is_guest_access_token(token_value, stored_uid):
                log.info("Сохранённая VK-сессия анонимная/гостевая — очищена")
                self.delete(account=account)
                return None
            expires_at = datetime.fromisoformat(data["expires_at"]) if data.get("expires_at") else None
            uid = positive_user_id(stored_uid)
            if (
                uid is None
                and stored_uid not in (None, "")
                and "cookie_chunks" in data
            ):
                # Migrate stale placeholder/zero user_id (e.g. 100) out of keyring.
                data["user_id"] = None
                try:
                    keyring.set_password(
                        self.SERVICE_NAME,
                        account,
                        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    )
                    log.info("Keyring: некорректный user_id заменён на null")
                except Exception:
                    pass
            raw_cookies = data.get("web_cookies") or []
            try:
                chunk_count = int(data.get("cookie_chunks") or 0)
            except (TypeError, ValueError):
                chunk_count = 0
            if chunk_count > 0:
                parts: list[str] = []
                for index in range(min(chunk_count, self.MAX_COOKIE_CHUNKS)):
                    chunk_raw = keyring.get_password(
                        self.SERVICE_NAME, self._chunk_account(account, index)
                    )
                    if not chunk_raw:
                        log.warning("Часть cookie VK в keyring не найдена; продолжаем без cookie")
                        parts = []
                        break
                    chunk_data = json.loads(chunk_raw)
                    parts.append(str(chunk_data.get("data") or ""))
                if parts:
                    try:
                        decoded = base64.b64decode(
                            "".join(parts).encode("ascii"), validate=True
                        ).decode("utf-8")
                        raw_cookies = json.loads(decoded)
                    except Exception:
                        log.warning("Не удалось прочитать cookie VK из keyring")
                        raw_cookies = []
                else:
                    raw_cookies = []
            web_cookies: list[WebCookie] = []
            if isinstance(raw_cookies, list):
                for item in raw_cookies:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "")
                    value = str(item.get("value") or "")
                    if not name or not value:
                        continue
                    web_cookies.append(
                        WebCookie(
                            name=name,
                            value=value,
                            domain=str(item.get("domain") or ""),
                            path=str(item.get("path") or "/") or "/",
                        )
                    )
            return AuthSession(
                user_id=uid,
                access_token=str(data["access_token"]),
                expires_at=expires_at,
                scopes=tuple(data.get("scopes") or ()),
                web_session=bool(data.get("web_session", False)),
                user_agent=(str(data.get("user_agent")) if data.get("user_agent") else None),
                api_domain=(str(data.get("api_domain")) if data.get("api_domain") else None),
                web_cookies=tuple(web_cookies),
                browser=(str(data.get("browser")) if data.get("browser") else None),
            )
        except Exception:
            log.warning("Не удалось прочитать сохранённую VK-сессию из keyring")
            return None

    def delete(self, account: str = "default") -> None:
        import keyring

        has_reader = callable(getattr(keyring, "get_password", None))
        try:
            keyring.delete_password(self.SERVICE_NAME, account)
        except Exception:
            pass
        # Cookie chunks are small auxiliary records; remove any existing chunk
        # (including partially written/orphaned ones after a failed save).
        if not has_reader:
            return
        for index in range(self.MAX_COOKIE_CHUNKS):
            chunk_account = self._chunk_account(account, index)
            try:
                if not keyring.get_password(self.SERVICE_NAME, chunk_account):
                    continue
            except Exception:
                continue
            try:
                keyring.delete_password(self.SERVICE_NAME, chunk_account)
            except Exception:
                pass


class AuthManager:
    REFRESH_BEFORE_EXPIRY_SEC = 300.0
    AUTOSTART_RETRY_ATTEMPTS = 3
    AUTOSTART_RETRY_DELAY_SEC = 5.0
    FAILED_REFRESH_TTL_SEC = 30.0

    def __init__(
        self,
        store: TokenStore | None = None,
        transport_config: TransportConfig | None = None,
        data_dir: Path | str | None = None,
    ):
        self.store = store or KeyringTokenStore()
        self.transport_config = transport_config or TransportConfig()
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir else None
        self.autostart_mode = False
        self._refresh_lock = threading.Lock()
        self._failed_refresh: dict[str, float] = {}
        self._failed_refresh_codes: dict[str, str] = {}
        self._logout_epoch = 0
        self._logged_out = False
        self.last_refresh_code = ""

    @property
    def auth_profile_dir(self) -> Path:
        from . import web_session as web_session_mod

        return web_session_mod.auth_profile_dir(self.data_dir)

    @property
    def profile_dir(self) -> Path:
        """Alias for <user_data_dir>\\auth_profile."""
        return self.auth_profile_dir

    def login_with_token(self, token: str, *, account: str = "default") -> AuthSession:
        raw = (token or "").strip().strip('"').strip("'")
        if not raw:
            raise VkAuthError(code=5, message="Пустой токен", method="users.get")

        err_info = oauth_error_from_text(raw)
        if err_info is not None:
            raise VkAuthError(code=5, message=friendly_oauth_error(*err_info), method="oauth")

        parsed_session: AuthSession | None = None
        # Users often paste the full redirect URL instead of the raw token.
        if "access_token=" in raw or raw.startswith("http"):
            parsed_session = self.parse_redirect_url(raw)
            token_value = parsed_session.access_token
        elif raw.startswith("access_token="):
            parsed = parse_qs(raw)
            token_value = (parsed.get("access_token") or [""])[0].strip()
        else:
            token_value = raw

        if not token_value:
            raise VkAuthError(code=5, message="Не удалось извлечь access_token", method="users.get")
        if is_guest_access_token(token_value, None):
            raise VkAuthError(
                code=5,
                message="VK вернул гостевой токен. Завершите вход на vk.ru и повторите вход.",
                method="users.get",
            )

        profile = self._fetch_profile(token_value)
        self._check_audio_access(token_value, profile.user_id)
        session = AuthSession(
            user_id=profile.user_id,
            access_token=token_value,
            expires_at=(parsed_session.expires_at if parsed_session is not None else None),
        )
        self.store.save(session, account=account)
        self._logged_out = False
        return session

    @staticmethod
    def _build_web_session(
        cookie_session: Any,
        token_result: Any,
        *,
        user_id: int,
    ) -> AuthSession:
        from . import web_session as web_session_mod

        token = str(getattr(token_result, "token", "") or "").strip()
        if not token:
            raise web_session_mod.VkWebSessionError(
                str(getattr(token_result, "message", "") or "Не удалось получить веб-токен VK."),
                code=str(getattr(token_result, "code", "") or ""),
                http_status=getattr(token_result, "http_status", None),
            )
        cookie_domains = [
            str(getattr(c, "domain", "") or "").lower()
            for c in (getattr(cookie_session, "cookies", ()) or ())
        ]
        api_domain = "vk.ru" if any(".vk.ru" in d for d in cookie_domains) else None
        ua = str(getattr(cookie_session, "user_agent", "") or "").strip() or None
        browser = (
            str(getattr(cookie_session, "browser", "") or "")
            .strip()
            .lower()
            .replace("_devtools", "")
            or None
        )
        web_cookies: list[WebCookie] = []
        for cookie in getattr(cookie_session, "cookies", ()) or ():
            name = str(getattr(cookie, "name", "") or "")
            value = str(getattr(cookie, "value", "") or "")
            if not name or not value:
                continue
            web_cookies.append(
                WebCookie(
                    name=name,
                    value=value,
                    domain=str(getattr(cookie, "domain", "") or ""),
                    path=str(getattr(cookie, "path", "") or "/") or "/",
                )
            )
        return AuthSession(
            user_id=positive_user_id(user_id),
            access_token=token,
            expires_at=AuthManager._expires_at_from_result(token_result),
            web_session=True,
            user_agent=ua,
            api_domain=api_domain,
            web_cookies=tuple(web_cookies),
            browser=browser,
        )

    def _resolve_web_user_id(self, token: str, cookie_session: Any = None) -> int | None:
        """Read current user_id ONLY from the API profile (users.get / account.getProfileInfo)."""
        del cookie_session  # HTML/cookie page heuristics are intentionally not used for user_id.
        try:
            profile = self._fetch_profile(str(token))
            uid = positive_user_id(profile.user_id)
            if uid is not None:
                log.info("Вход через сайт: user_id получен из профиля API (user_id=%s)", uid)
                return uid
        except Exception as e:
            log.info(
                "Вход через сайт: профиль API не вернул user_id (%s)",
                type(e).__name__,
            )
        return None

    def save_session(self, session: AuthSession, *, account: str = "default") -> None:
        """Persist an updated session (e.g. after resolving real positive user_id)."""
        self.store.save(session, account=account)
        self._logged_out = False

    def save_web_cookie_session(
        self,
        cookie_session: Any,
        *,
        token_result: Any = None,
        user_id: int | None = None,
        account: str = "default",
    ) -> AuthSession:
        """Save the web session immediately after web_token (before profile/library loading)."""
        from . import web_session as web_session_mod

        if token_result is None:
            token_result = web_session_mod.request_web_token(
                cookie_session, timeout=self.transport_config.timeout_read_sec
            )
        token = str(getattr(token_result, "token", "") or "").strip()
        if not token or not is_user_access_token(token):
            raise web_session_mod.VkWebSessionError(
                "VK вернул гостевой токен. Завершите вход на vk.ru и повторите попытку.",
                code="anonymous_token",
                http_status=getattr(token_result, "http_status", None),
            )
        uid = positive_user_id(user_id)
        if uid is None:
            log.info("Вход через сайт: user_id не пришёл из API — запрашиваем профиль владельца токена")
            uid = self._resolve_web_user_id(token, cookie_session)
        log.info("Вход через сайт: сохранение сессии в keyring (user_id=%s)", uid or "—")
        session = self._build_web_session(cookie_session, token_result, user_id=uid)
        self.store.save(session, account=account)
        self._logged_out = False
        log.info("Вход через сайт: сессия сохранена в keyring (user_id=%s)", session.user_id or "—")
        return session

    def login_with_web_cookie_session(
        self,
        cookie_session: Any,
        *,
        token_result: Any = None,
        account: str = "default",
    ) -> tuple[AuthSession, UserProfile]:
        """Import a browser cookie session: obtain web token, validate profile+audio, save to keyring.

        The cookie values and access_token are never logged.
        """
        from . import web_session as web_session_mod

        if token_result is None:
            token_result = web_session_mod.request_web_token(
                cookie_session, timeout=self.transport_config.timeout_read_sec
            )
        token = getattr(token_result, "token", None)
        if not token or not is_user_access_token(token):
            raise web_session_mod.VkWebSessionError(
                "VK вернул гостевой токен. Завершите вход на vk.ru и повторите попытку.",
                code="anonymous_token",
                http_status=getattr(token_result, "http_status", None),
            )
        profile = self._fetch_profile(str(token))
        if positive_user_id(profile.user_id) is None:
            uid = self._resolve_web_user_id(str(token), cookie_session)
            if uid is not None:
                profile = replace(profile, user_id=uid)
        self._check_audio_access(token, positive_user_id(profile.user_id))
        session = self._build_web_session(
            cookie_session, token_result, user_id=positive_user_id(profile.user_id)
        )
        self.store.save(session, account=account)
        self._logged_out = False
        browser = str(getattr(cookie_session, "browser", "") or "browser")
        log.info(
            "Вход через сайт: сессия браузера импортирована (user_id=%s, browser=%s)",
            session.user_id,
            browser,
        )
        return session, profile

    @staticmethod
    def _expires_at_from_result(token_result: Any) -> datetime | None:
        raw_exp = getattr(token_result, "expires_in", None)
        try:
            expires_in = int(float(raw_exp)) if raw_exp not in (None, "") else 0
        except (TypeError, ValueError):
            expires_in = 0
        if expires_in > 0:
            return datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        return None

    @staticmethod
    def _expires_within(session: AuthSession | None, seconds: float) -> bool:
        if session is None or session.expires_at is None:
            return False
        expires_at = session.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return expires_at <= datetime.now(timezone.utc) + timedelta(seconds=float(seconds))

    def _has_refresh_source(self, session: AuthSession | None) -> bool:
        if session is None or not bool(getattr(session, "web_session", False)):
            return False
        if getattr(session, "web_cookies", ()):
            return True
        try:
            from . import web_session as web_session_mod

            return web_session_mod.auth_profile_exists(self.data_dir)
        except Exception:
            return False

    def needs_refresh(
        self,
        session: AuthSession | None,
        *,
        before_expiry_sec: float | None = None,
    ) -> bool:
        if session is None or not self._has_refresh_source(session):
            return False
        threshold = (
            self.REFRESH_BEFORE_EXPIRY_SEC
            if before_expiry_sec is None
            else float(before_expiry_sec)
        )
        return self._expires_within(session, threshold)

    def _session_with_refreshed_token(self, session: AuthSession, token_result: Any) -> AuthSession | None:
        token = str(getattr(token_result, "token", "") or "").strip()
        if not token or not is_user_access_token(token):
            return None
        # user_id is never taken from web_token; keep the API-confirmed session id.
        uid = positive_user_id(getattr(session, "user_id", None))
        return AuthSession(
            user_id=uid,
            access_token=token,
            expires_at=self._expires_at_from_result(token_result),
            scopes=tuple(getattr(session, "scopes", ()) or ()),
            web_session=True,
            user_agent=getattr(session, "user_agent", None),
            api_domain=getattr(session, "api_domain", None),
            web_cookies=tuple(getattr(session, "web_cookies", ()) or ()),
            browser=getattr(session, "browser", None),
        )

    def _perform_refresh(self, session: AuthSession, *, timeout: float | None = None) -> AuthSession | None:
        from . import web_session as web_session_mod

        timeout_sec = float(
            timeout
            if timeout is not None
            else (getattr(self.transport_config, "timeout_read_sec", 15.0) or 15.0)
        )
        browser = (
            str(getattr(session, "browser", "") or "")
            .strip()
            .lower()
            .replace("_devtools", "")
            or None
        )
        fast_code = ""
        cookies = tuple(getattr(session, "web_cookies", ()) or ())
        if cookies:
            cookie_session = web_session_mod.make_session_from_stored_cookies(
                browser or "chrome",
                cookies,
                user_agent=getattr(session, "user_agent", None),
            )
            if cookie_session is not None and cookie_session.has_auth:
                try:
                    result = web_session_mod.refresh_web_token(
                        cookie_session,
                        timeout=timeout_sec,
                    )
                except Exception as e:
                    result = web_session_mod.WebTokenResult(
                        code="network_error",
                        error_info=type(e).__name__,
                    )
                if getattr(result, "token", None):
                    self.last_refresh_code = "ok"
                    return self._session_with_refreshed_token(session, result)
                fast_code = str(getattr(result, "code", "") or "")
                if fast_code == "network_error":
                    self.last_refresh_code = "network_error"
                    return None
            else:
                fast_code = "no_cookies"
        else:
            fast_code = "no_cookies"

        try:
            profile_exists = web_session_mod.auth_profile_exists(self.data_dir)
        except Exception:
            profile_exists = False
        if profile_exists:
            try:
                profile_result = web_session_mod.refresh_web_token_via_auth_profile(
                    self.auth_profile_dir,
                    browser=browser,
                    timeout=timeout_sec,
                    launch_timeout=min(20.0, max(8.0, timeout_sec + 5.0)),
                )
            except Exception as e:
                profile_result = web_session_mod.WebTokenResult(
                    code="browser_error",
                    error_info=type(e).__name__,
                )
            if getattr(profile_result, "token", None):
                self.last_refresh_code = "ok"
                return self._session_with_refreshed_token(session, profile_result)
            profile_code = str(getattr(profile_result, "code", "") or "")
            self.last_refresh_code = "network_error" if profile_code == "network_error" else (
                profile_code or fast_code or "refresh_failed"
            )
            return None
        self.last_refresh_code = fast_code or "no_profile"
        return None

    def refresh_session(
        self,
        session: AuthSession | None,
        *,
        account: str = "default",
        force: bool = False,
        timeout: float | None = None,
    ) -> AuthSession | None:
        """Silently refresh a web session via keyring cookies, then headless auth_profile."""
        if session is None or not bool(getattr(session, "web_session", False)):
            self.last_refresh_code = "not_web_session"
            return None
        if not self._has_refresh_source(session):
            self.last_refresh_code = "no_profile"
            return None
        with self._refresh_lock:
            epoch = self._logout_epoch
            current: AuthSession | None = None
            try:
                current = self.store.load(account=account)
            except Exception:
                current = None
            if self._logged_out and current is None:
                self.last_refresh_code = "logged_out"
                return None
            if self._logout_epoch != epoch:
                self.last_refresh_code = "logged_out"
                return None
            if current is not None and str(getattr(current, "access_token", "") or "") != str(
                getattr(session, "access_token", "") or ""
            ):
                self.last_refresh_code = "ok"
                return current

            token_hash = hashlib.sha256(
                str(getattr(session, "access_token", "") or "").encode("utf-8")
            ).hexdigest()
            now = time.monotonic()
            if not force:
                failed_at = self._failed_refresh.get(token_hash)
                if failed_at is not None and (now - failed_at) < self.FAILED_REFRESH_TTL_SEC:
                    self.last_refresh_code = self._failed_refresh_codes.get(token_hash, "recent_failure")
                    return None

            try:
                updated = self._perform_refresh(session, timeout=timeout)
            except Exception as e:
                self.last_refresh_code = (
                    "network_error"
                    if isinstance(e, (VkNetworkError, TimeoutError, ConnectionError))
                    else type(e).__name__
                )
                updated = None
            if self._logged_out or self._logout_epoch != epoch:
                self.last_refresh_code = "logged_out"
                return None
            if updated is not None:
                self._failed_refresh.pop(token_hash, None)
                self._failed_refresh_codes.pop(token_hash, None)
                try:
                    self.store.save(updated, account=account)
                except Exception:
                    log.warning("Не удалось сохранить обновлённую VK-сессию в keyring")
                self.last_refresh_code = "ok"
                log.info("VK web-сессия продлена в фоне (user_id=%s)", updated.user_id)
                return updated
            self._failed_refresh[token_hash] = time.monotonic()
            self._failed_refresh_codes[token_hash] = self.last_refresh_code or "refresh_failed"
            log.info(
                "Тихое продление VK-сессии не удалось (код=%s)",
                self.last_refresh_code or "refresh_failed",
            )
            return None

    def refresh_web_token(
        self,
        session: AuthSession | None,
        *,
        account: str = "default",
        force: bool = False,
        timeout: float | None = None,
    ) -> AuthSession | None:
        """Alias for refresh_session(); fast httpx refresh + auth_profile fallback."""
        return self.refresh_session(session, account=account, force=force, timeout=timeout)

    def _refresh_with_startup_retries(
        self,
        session: AuthSession,
        *,
        account: str = "default",
        force: bool = False,
    ) -> AuthSession | None:
        attempts = self.AUTOSTART_RETRY_ATTEMPTS if self.autostart_mode else 1
        for attempt in range(attempts):
            try:
                updated = self.refresh_session(
                    session,
                    account=account,
                    force=bool(force or (self.autostart_mode and attempt > 0)),
                )
            except Exception as e:
                self.last_refresh_code = (
                    "network_error"
                    if isinstance(e, (VkNetworkError, TimeoutError, ConnectionError))
                    else type(e).__name__
                )
                updated = None
            if updated is not None:
                return updated
            if attempt < attempts - 1 and self.last_refresh_code == "network_error":
                log.info(
                    "Сетевая ошибка при тихом продлении VK-сессии (автозапуск): повтор %s/%s через %.0f сек",
                    attempt + 2,
                    attempts,
                    self.AUTOSTART_RETRY_DELAY_SEC,
                )
                time.sleep(self.AUTOSTART_RETRY_DELAY_SEC)
            else:
                break
        return None

    def restore_session(
        self,
        *,
        account: str = "default",
        refresh: bool = True,
    ) -> AuthSession | None:
        session = self.store.load(account=account)
        if session is None:
            return None
        if is_guest_access_token(session.access_token, session.user_id):
            log.info("Восстановленная VK-сессия анонимная/гостевая — удалена из хранилища")
            try:
                self.store.delete(account=account)
            except Exception:
                pass
            return None
        if refresh and self.needs_refresh(session):
            updated = self._refresh_with_startup_retries(session, account=account)
            if updated is not None:
                return updated
        return session

    def logout(self, *, account: str = "default") -> None:
        self._logout_epoch += 1
        self._logged_out = True
        profile_dir = self.auth_profile_dir
        web_session_mod = None
        try:
            from . import web_session as web_session_mod
        except Exception:
            web_session_mod = None
        if web_session_mod is not None:
            try:
                web_session_mod.close_auth_profile_browsers(profile_dir)
            except Exception:
                pass
        try:
            self.store.delete(account=account)
        finally:
            self._failed_refresh.clear()
            self._failed_refresh_codes.clear()
            if web_session_mod is not None:
                try:
                    web_session_mod.clear_auth_profile(profile_dir)
                except Exception:
                    log.warning("Не удалось очистить профиль входа VK")

    @staticmethod
    def parse_redirect_url(url: str) -> AuthSession:
        raw = (url or "").strip()
        err_info = oauth_error_from_text(raw)
        if err_info is not None:
            raise VkAuthError(code=5, message=friendly_oauth_error(*err_info), method="oauth")
        parsed = urlparse(raw)
        # token may be in fragment or query; also accept raw "access_token=..." input
        frag = parse_qs(parsed.fragment)
        query = parse_qs(parsed.query)
        data = {**query, **frag}
        if not data and "access_token=" in raw:
            data = parse_qs(raw.lstrip("#?"))

        if "error" in data:
            err = (data.get("error_description") or data.get("error") or ["OAuth error"])[0]
            raise VkAuthError(
                code=5,
                message=friendly_oauth_error((data.get("error") or [""])[0], str(err)),
                method="oauth",
            )

        token = (data.get("access_token") or [None])[0]
        user_id = (data.get("user_id") or [None])[0]
        if not token:
            raise VkAuthError(
                code=5,
                message="В ссылке не найден access_token. Скопируйте полную ссылку после входа или вставьте сам токен.",
                method="oauth",
            )

        expires_in_raw = (data.get("expires_in") or ["0"])[0]
        try:
            expires_in = int(expires_in_raw)
        except Exception:
            expires_in = 0
        expires_at = None
        if expires_in > 0:
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

        uid = positive_user_id(user_id)
        return AuthSession(user_id=uid, access_token=str(token), expires_at=expires_at)

    def _fetch_profile(self, token: str) -> UserProfile:
        from .transport import fetch_profile_payload, profile_from_payload

        transport = VkTransport(self.transport_config)
        try:
            payload = fetch_profile_payload(transport, token, user_id=None)
        finally:
            transport.close()
        return profile_from_payload(payload, fallback_user_id=None)

    def _check_audio_access(self, token: str, user_id: int | None) -> None:
        """Verify the token can read VK audio (audio.get, 1 item). Raises VkAuthError."""
        transport = VkTransport(self.transport_config)
        params: dict[str, Any] = {
            "access_token": token,
            "v": "5.199",
            "count": 1,
            "offset": 0,
        }
        owner_id = positive_user_id(user_id)
        if owner_id is not None:
            params["owner_id"] = owner_id
        try:
            payload = transport.request_json(
                "POST",
                "https://api.vk.com/method/audio.get",
                data=params,
            )
        finally:
            transport.close()
        if isinstance(payload, dict) and "error" in payload:
            err = payload.get("error") or {}
            code = int(err.get("error_code") or 0)
            msg = str(err.get("error_msg") or "").strip()
            if code in (15, 201):
                raise VkAuthError(
                    code=5,
                    message="У токена нет доступа к аудио VK. Войдите через сайт или выдайте приложению право audio.",
                    method="audio.get",
                )
            if code == 5:
                raise VkAuthError(
                    code=5,
                    message="VK отклонил токен при проверке доступа к аудио. Войдите заново.",
                    method="audio.get",
                )
            raise VkAuthError(
                code=5,
                message=f"VK не подтвердил доступ к аудио: {redact_auth_secrets(msg) or 'ошибка доступа'}",
                method="audio.get",
            )
