from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from app.http_pool import new_pooled_client, shared_http_client

from .errors import (
    VkApiError,
    VkAuthError,
    VkCaptchaRequired,
    VkClientError,
    VkNetworkError,
    VkTwoFactorRequired,
)
from .models import CaptchaChallenge, UserProfile

log = logging.getLogger(__name__)

PROFILE_TIMEOUT_SEC = 8.0
PROFILE_RETRY_COUNT = 1
PROFILE_FIELDS = "photo_200,photo_100,screen_name"
PROFILE_API_DOMAINS = ("https://api.vk.ru/method/", "https://api.vk.com/method/")

_SECRET_RE = re.compile(
    r"((?:[\"'])?(?:access_token|code|remixsid)(?:[\"'])?\s*[=:]\s*[\"']?)[^&\s\"',)}]+",
    re.IGNORECASE,
)


def _redact_secrets(text: Any) -> str:
    return _SECRET_RE.sub(r"\1***", str(text or ""))


@dataclass(slots=True, frozen=True)
class TransportConfig:
    timeout_connect_sec: float = 5.0
    timeout_read_sec: float = 20.0
    max_retries: int = 2
    backoff_sec: float = 0.7
    proxy: str | None = None
    user_agent: str = "VKMusicPlayer/0.1 (Windows; personal use)"


class VkTransport:
    def __init__(self, config: TransportConfig | None = None) -> None:
        self.config = config or TransportConfig()
        self._timeout = httpx.Timeout(
            connect=self.config.timeout_connect_sec,
            read=self.config.timeout_read_sec,
            write=self.config.timeout_read_sec,
            pool=self.config.timeout_connect_sec,
        )
        self._headers = {"User-Agent": self.config.user_agent}
        if self.config.proxy:
            # Custom proxy needs its own client, but it still uses the shared pool
            # limits/keep-alive settings instead of opening a connection per call.
            self._client = new_pooled_client(
                timeout=self._timeout,
                headers=self._headers,
                proxy=self.config.proxy,
                follow_redirects=True,
            )
            self._owns_client = True
        else:
            # Reuse the process-wide keep-alive connection pool.
            self._client = shared_http_client()
            self._owns_client = False

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "VkTransport":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def request_json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: httpx.Timeout | float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        retry_count = self.config.max_retries if retries is None else int(retries)
        attempts = max(1, retry_count + 1)
        req_headers = dict(self._headers)
        if headers:
            req_headers.update(headers)
        req_timeout = self._timeout if timeout is None else timeout
        for attempt in range(attempts):
            try:
                resp = self._client.request(
                    method.upper(), url, params=params, data=data, headers=req_headers,
                    timeout=req_timeout,
                )
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise VkClientError("Unexpected VK response type")
                return payload
            except httpx.TimeoutException as e:
                last_exc = e
            except httpx.TransportError as e:
                last_exc = e
            except httpx.HTTPStatusError as e:
                # Retry only 429/5xx
                status = e.response.status_code
                if status == 429 or 500 <= status <= 599:
                    last_exc = e
                else:
                    body = ""
                    try:
                        body = e.response.text[:300]
                    except Exception:
                        pass
                    raise VkNetworkError(_redact_secrets(f"HTTP {status}: {body}")) from e
            except ValueError as e:
                raise VkClientError(_redact_secrets(f"Invalid JSON response: {e}")) from e

            if attempt < attempts - 1:
                import time
                time.sleep(self.config.backoff_sec * (2 ** attempt))
        raise VkNetworkError(_redact_secrets(str(last_exc) if last_exc else "Network error"))


def _profile_request_json(
    transport: Any,
    url: str,
    data: dict[str, Any],
    *,
    retries: int = PROFILE_RETRY_COUNT,
) -> dict[str, Any]:
    """Call transport with 8s timeout / bounded retries when supported (keeps test fakes compatible)."""
    extra: dict[str, Any] = {}
    try:
        sig = inspect.signature(transport.request_json)
        accepts_var = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if accepts_var or "timeout" in sig.parameters:
            extra["timeout"] = PROFILE_TIMEOUT_SEC
        if accepts_var or "retries" in sig.parameters:
            extra["retries"] = max(0, int(retries))
    except Exception:
        pass
    return transport.request_json("POST", url, data=data, **extra)


def fetch_profile_payload(
    transport: Any,
    access_token: str,
    *,
    user_id: int = 0,
    captcha_sid: str | None = None,
    captcha_key: str | None = None,
    preferred_domain: str | None = None,
) -> dict[str, Any]:
    """Fetch current VK profile: users.get -> account.getProfileInfo, api.vk.ru -> api.vk.com.

    Returns the raw profile dict (first_name/last_name/screen_name/photo_200...).
    Error code 5 is raised immediately (expired/revoked token, no retry loop).
    """
    base: dict[str, Any] = {"access_token": access_token, "v": "5.199"}
    if captcha_sid:
        base["captcha_sid"] = str(captcha_sid)
    if captcha_key:
        base["captcha_key"] = str(captcha_key)
    users_params = dict(base)
    users_params["fields"] = PROFILE_FIELDS
    if user_id:
        users_params["user_ids"] = str(int(user_id))
    specs: list[tuple[str, dict[str, Any]]] = [
        ("users.get", users_params),
        ("account.getProfileInfo", dict(base)),
    ]
    domains = list(PROFILE_API_DOMAINS)
    pref = str(preferred_domain or "").strip().lower()
    if "vk.ru" in pref:
        domains.sort(key=lambda u: 0 if "api.vk.ru" in u else 1)
    elif "vk.com" in pref:
        domains.sort(key=lambda u: 0 if "api.vk.com" in u else 1)

    last_error: Exception | None = None
    network_error: Exception | None = None
    attempted = False
    for method, params in specs:
        for domain in domains:
            url = domain + method
            # Only the primary endpoint gets the transport-level retry so an
            # offline/failing network cannot multiply timeouts across fallbacks.
            retries = PROFILE_RETRY_COUNT if not attempted else 0
            attempted = True
            try:
                payload = _profile_request_json(transport, url, params, retries=retries)
            except (VkAuthError, VkCaptchaRequired, VkTwoFactorRequired):
                raise
            except Exception as e:
                if isinstance(e, (VkNetworkError, TimeoutError, ConnectionError)):
                    safe_e = VkNetworkError(redact_auth_secrets_text(str(e)))
                    last_error = safe_e
                    network_error = safe_e
                else:
                    last_error = e
                continue
            if isinstance(payload, dict) and "error" in payload:
                err = payload.get("error") or {}
                code = int(err.get("error_code") or 0)
                message = redact_auth_secrets_text(str(err.get("error_msg") or "VK API error"))
                if code == 5:
                    raise VkAuthError(code=5, message=message, method=method)
                if code == 14:
                    raise VkCaptchaRequired(
                        CaptchaChallenge(
                            sid=str(err.get("captcha_sid") or ""),
                            img_url=str(err.get("captcha_img") or ""),
                            redirect_url=err.get("redirect_uri"),
                        ),
                        method=method,
                    )
                last_error = VkApiError(code=code, message=message, method=method)
                continue
            response = payload.get("response") if isinstance(payload, dict) else None
            if isinstance(response, list) and response:
                response = response[0]
            if isinstance(response, dict) and (
                response.get("first_name") or response.get("last_name") or response.get("id")
            ):
                return response
            # Empty/malformed response: keep a more specific previous error.
            if last_error is None:
                last_error = VkAuthError(code=5, message="Не удалось получить профиль", method=method)
    if network_error is not None and not isinstance(last_error, VkApiError):
        raise network_error
    if last_error is not None:
        raise last_error
    raise VkAuthError(code=5, message="Не удалось получить профиль", method="users.get")


def redact_auth_secrets_text(text: Any) -> str:
    return _redact_secrets(text)


def profile_from_payload(payload: Mapping[str, Any] | None, *, fallback_user_id: int = 0) -> UserProfile:
    data = payload if isinstance(payload, Mapping) else {}
    try:
        uid = int(data.get("id") or data.get("user_id") or fallback_user_id or 0)
    except (TypeError, ValueError):
        uid = int(fallback_user_id or 0)
    screen = str(data.get("screen_name") or data.get("domain") or "").strip() or None
    photo = (
        data.get("photo_200")
        or data.get("photo_100")
        or data.get("photo_200_orig")
        or data.get("photo_max_orig")
        or None
    )
    return UserProfile(
        user_id=uid,
        first_name=str(data.get("first_name") or ""),
        last_name=str(data.get("last_name") or ""),
        domain=screen,
        photo_url=str(photo) if photo else None,
        screen_name=screen,
    )
