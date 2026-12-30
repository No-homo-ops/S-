from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from .errors import (
    VkAuthError,
    VkCaptchaRequired,
    VkNetworkError,
    VkTwoFactorRequired,
)
from .models import AuthSession, UserProfile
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

    def save(self, session: AuthSession, account: str = "default") -> None:
        import keyring

        payload = {
            "user_id": session.user_id,
            "access_token": session.access_token,
            "expires_at": session.expires_at.isoformat() if session.expires_at else None,
            "scopes": list(session.scopes),
            "web_session": bool(getattr(session, "web_session", False)),
            "user_agent": getattr(session, "user_agent", None),
            "api_domain": getattr(session, "api_domain", None),
        }
        keyring.set_password(self.SERVICE_NAME, account, json.dumps(payload, ensure_ascii=False))

    def load(self, account: str = "default") -> AuthSession | None:
        import keyring

        raw = keyring.get_password(self.SERVICE_NAME, account)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            expires_at = datetime.fromisoformat(data["expires_at"]) if data.get("expires_at") else None
            return AuthSession(
                user_id=int(data["user_id"]),
                access_token=str(data["access_token"]),
                expires_at=expires_at,
                scopes=tuple(data.get("scopes") or ()),
                web_session=bool(data.get("web_session", False)),
                user_agent=(str(data.get("user_agent")) if data.get("user_agent") else None),
                api_domain=(str(data.get("api_domain")) if data.get("api_domain") else None),
            )
        except Exception:
            log.warning("Не удалось прочитать сохранённую VK-сессию из keyring")
            return None

    def delete(self, account: str = "default") -> None:
        import keyring
        try:
            keyring.delete_password(self.SERVICE_NAME, account)
        except Exception:
            pass


class AuthManager:
    def __init__(self, store: TokenStore | None = None, transport_config: TransportConfig | None = None):
        self.store = store or KeyringTokenStore()
        self.transport_config = transport_config or TransportConfig()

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

        profile = self._fetch_profile(token_value)
        self._check_audio_access(token_value, profile.user_id)
        session = AuthSession(
            user_id=profile.user_id,
            access_token=token_value,
            expires_at=(parsed_session.expires_at if parsed_session is not None else None),
        )
        self.store.save(session, account=account)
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
        if not token:
            raise web_session_mod.VkWebSessionError(
                str(getattr(token_result, "message", "") or "Не удалось получить веб-токен VK."),
                code=str(getattr(token_result, "code", "") or ""),
                http_status=getattr(token_result, "http_status", None),
            )
        profile = self._fetch_profile(str(token))
        self._check_audio_access(token, profile.user_id)
        cookie_domains = [
            str(getattr(c, "domain", "") or "").lower()
            for c in (getattr(cookie_session, "cookies", ()) or ())
        ]
        api_domain = "vk.ru" if any(".vk.ru" in d for d in cookie_domains) else None
        ua = str(getattr(cookie_session, "user_agent", "") or "").strip() or None
        session = AuthSession(
            user_id=int(profile.user_id),
            access_token=token,
            web_session=True,
            user_agent=ua,
            api_domain=api_domain,
        )
        self.store.save(session, account=account)
        browser = str(getattr(cookie_session, "browser", "") or "browser")
        log.info(
            "Вход через сайт: сессия браузера импортирована (user_id=%s, browser=%s)",
            session.user_id,
            browser,
        )
        return session, profile

    def restore_session(self, *, account: str = "default") -> AuthSession | None:
        return self.store.load(account=account)

    def logout(self, *, account: str = "default") -> None:
        self.store.delete(account=account)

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

        uid = 0
        if user_id is not None:
            try:
                uid = int(user_id)
            except Exception:
                uid = 0
        return AuthSession(user_id=uid, access_token=str(token), expires_at=expires_at)

    def _fetch_profile(self, token: str) -> UserProfile:
        from .transport import fetch_profile_payload, profile_from_payload

        transport = VkTransport(self.transport_config)
        try:
            payload = fetch_profile_payload(transport, token)
        finally:
            transport.close()
        return profile_from_payload(payload, fallback_user_id=0)

    def _check_audio_access(self, token: str, user_id: int) -> None:
        """Verify the token can read VK audio (audio.get, 1 item). Raises VkAuthError."""
        transport = VkTransport(self.transport_config)
        try:
            payload = transport.request_json(
                "POST",
                "https://api.vk.com/method/audio.get",
                data={"access_token": token, "v": "5.199", "owner_id": int(user_id), "count": 1, "offset": 0},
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
