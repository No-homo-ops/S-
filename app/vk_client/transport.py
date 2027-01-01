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
from .models import CaptchaChallenge, UserProfile, positive_user_id

log = logging.getLogger(__name__)

PROFILE_TIMEOUT_SEC = 8.0
PROFILE_RETRY_COUNT = 1
PROFILE_FIELDS = "photo_200,photo_100,screen_name"
PROFILE_API_DOMAINS = ("https://api.vk.ru/method/", "https://api.vk.com/method/")
PROFILE_API_VERSIONS = ("5.199", "5.131")

_SECRET_RE = re.compile(
    r"((?:[\"'])?(?:access_token|code|remixsid)(?:[\"'])?\s*[=:]\s*[\"']?)[^&\s\"',)}]+",
    re.IGNORECASE,
)


def _redact_secrets(text: Any) -> str:
    return _SECRET_RE.sub(r"\1***", str(text or ""))


def network_error_reason(exc: BaseException | None) -> str:
    """Short safe exception type for diagnostics: ConnectError/ReadTimeout/SSLError/etc."""
    if exc is None:
        return "NetworkError"
    chain: list[BaseException] = []
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen and len(chain) < 8:
        seen.add(id(node))
        chain.append(node)
        node = node.__cause__ or node.__context__
    reason = str(getattr(exc, "reason", "") or "").strip()
    if reason:
        return reason
    for item in chain:
        name = type(item).__name__
        text = f"{name} {item}".lower()
        if "certificate_verify_failed" in text or "sslerror" in text or "ssl:" in text or "ssl " in name.lower():
            return "SSLError"
        if "readtimeout" in name.lower() or "read timeout" in text:
            return "ReadTimeout"
        if "connecttimeout" in name.lower() or "connect timeout" in text:
            return "ConnectTimeout"
        if "connect" in name.lower() or "connection" in name.lower() or "all connection attempts" in text:
            return "ConnectError"
        if "timeout" in name.lower():
            return "Timeout"
    return type(exc).__name__ or "NetworkError"


def _is_version_error(code: int, message: str) -> bool:
    low = (message or "").lower()
    return code in (8,) or "version" in low or "верси" in low or "v is invalid" in low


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
        err = VkNetworkError(_redact_secrets(str(last_exc) if last_exc else "Network error"))
        try:
            setattr(err, "reason", network_error_reason(last_exc))
        except Exception:
            pass
        raise err from last_exc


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
    user_id: int | None = None,
    captcha_sid: str | None = None,
    captcha_key: str | None = None,
    preferred_domain: str | None = None,
) -> dict[str, Any]:
    """Fetch current VK profile: users.get -> account.getProfileInfo, api.vk.ru -> api.vk.com.

    `users.get` is called WITHOUT user_ids when user_id is unknown/<=0 (VK returns
    the token owner), and with user_ids=str(id) only for a positive id. Supports
    v=5.199 with fallback to v=5.131 on version errors. Error code 5 raises
    VkAuthError immediately (expired/revoked token, no fallback loop).
    """
    uid = positive_user_id(user_id)
    domains = list(PROFILE_API_DOMAINS)
    pref = str(preferred_domain or "").strip().lower()
    if "vk.ru" in pref:
        domains.sort(key=lambda u: 0 if "api.vk.ru" in u else 1)
    elif "vk.com" in pref:
        domains.sort(key=lambda u: 0 if "api.vk.com" in u else 1)

    last_error: Exception | None = None
    network_error: Exception | None = None
    attempted = False

    def request_endpoint(
        method: str,
        domain: str,
        version: str,
        extra: Mapping[str, Any],
    ) -> tuple[Any | None, tuple[str, int, str] | None]:
        nonlocal attempted, last_error, network_error
        params: dict[str, Any] = {
            "access_token": access_token,
            "v": version,
            **dict(extra),
        }
        if captcha_sid:
            params["captcha_sid"] = str(captcha_sid)
        if captcha_key:
            params["captcha_key"] = str(captcha_key)
        url = domain + method
        # Only the primary endpoint gets transport-level retry so offline/failing
        # network cannot multiply timeouts across all fallbacks.
        retries = PROFILE_RETRY_COUNT if not attempted else 0
        attempted = True
        try:
            payload = _profile_request_json(transport, url, params, retries=retries)
        except (VkAuthError, VkCaptchaRequired, VkTwoFactorRequired):
            raise
        except Exception as e:
            if isinstance(e, (VkNetworkError, TimeoutError, ConnectionError)):
                safe_e = VkNetworkError(redact_auth_secrets_text(str(e)))
                try:
                    setattr(safe_e, "reason", getattr(e, "reason", None) or network_error_reason(e))
                except Exception:
                    pass
                last_error = safe_e
                network_error = safe_e
                return None, ("network", 0, type(e).__name__)
            last_error = e
            return None, ("exception", 0, type(e).__name__)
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
            return None, ("api", code, message)
        response = payload.get("response") if isinstance(payload, dict) else None
        if isinstance(response, list):
            response = response[0] if response else None
        return response, None

    def valid_profile_response(method: str, response: Any) -> bool:
        if not isinstance(response, dict):
            return False
        if method == "users.get":
            return bool(
                positive_user_id(response.get("id") or response.get("user_id"))
                or response.get("first_name")
                or response.get("last_name")
                or response.get("screen_name")
            )
        return bool(
            response.get("first_name")
            or response.get("last_name")
            or response.get("screen_name")
            or positive_user_id(response.get("id") or response.get("user_id"))
            or response.get("photo_200")
        )

    # 1) users.get: no user_ids when unknown -> owner profile; user_ids=str(id) when known.
    users_extra: dict[str, Any] = {"fields": PROFILE_FIELDS}
    if uid is not None:
        users_extra["user_ids"] = str(uid)
    for domain in domains:
        for version in PROFILE_API_VERSIONS:
            response, err = request_endpoint("users.get", domain, version, users_extra)
            if err is not None:
                kind, code, message = err
                if kind == "api" and _is_version_error(code, message) and version != PROFILE_API_VERSIONS[-1]:
                    continue
                break
            if valid_profile_response("users.get", response):
                return response
            # Empty/malformed users.get -> next domain / account.getProfileInfo fallback.
            break

    # 2) account.getProfileInfo fallback (also works without user_ids).
    for domain in domains:
        for version in PROFILE_API_VERSIONS:
            response, err = request_endpoint("account.getProfileInfo", domain, version, {})
            if err is not None:
                kind, code, message = err
                if kind == "api" and _is_version_error(code, message) and version != PROFILE_API_VERSIONS[-1]:
                    continue
                break
            if valid_profile_response("account.getProfileInfo", response):
                return response
            break

    if network_error is not None and not isinstance(last_error, VkApiError):
        raise network_error
    if last_error is not None:
        raise last_error
    raise VkClientError("empty_response")


def redact_auth_secrets_text(text: Any) -> str:
    return _redact_secrets(text)


def profile_from_payload(payload: Mapping[str, Any] | None, *, fallback_user_id: int | None = None) -> UserProfile:
    data = payload if isinstance(payload, Mapping) else {}
    uid = positive_user_id(data.get("id") or data.get("user_id"))
    if uid is None:
        uid = positive_user_id(fallback_user_id)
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
