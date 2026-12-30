"""Shared HTTP connection pool for VK API, OAuth and cover downloads.

A single ``httpx.Client`` reuses keep-alive TCP/TLS connections across the app
(VK API calls, token refresh, images) instead of opening a new connection for
every request or every cover. The pool limits are fixed at 20 total / 10 idle
connections; features that need a custom proxy get their own pooled client.
"""
from __future__ import annotations

import atexit
import logging
import threading
from typing import Mapping

import httpx

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "VKMusicPlayer/1.0 (Windows; personal use)"
MAX_CONNECTIONS = 20
MAX_KEEPALIVE_CONNECTIONS = 10
KEEPALIVE_EXPIRY_SEC = 30.0
DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=5.0)

_lock = threading.Lock()
_shared_client: httpx.Client | None = None


def _limits() -> httpx.Limits:
    return httpx.Limits(
        max_connections=MAX_CONNECTIONS,
        max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
        keepalive_expiry=KEEPALIVE_EXPIRY_SEC,
    )


def shared_http_client() -> httpx.Client:
    """Return the process-wide pooled httpx client (lazily created, thread-safe)."""
    global _shared_client
    with _lock:
        if _shared_client is None or _shared_client.is_closed:
            _shared_client = httpx.Client(
                timeout=DEFAULT_TIMEOUT,
                limits=_limits(),
                headers={"User-Agent": DEFAULT_USER_AGENT},
                follow_redirects=True,
            )
        return _shared_client


def new_pooled_client(
    *,
    timeout: httpx.Timeout | float,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    follow_redirects: bool = True,
) -> httpx.Client:
    """Dedicated pooled client (used when a non-default proxy is configured)."""
    return httpx.Client(
        timeout=timeout,
        limits=_limits(),
        headers=dict(headers or {}),
        proxy=proxy,
        follow_redirects=follow_redirects,
    )


def shutdown_http_pool() -> None:
    """Close the shared client on application exit."""
    global _shared_client
    with _lock:
        client = _shared_client
        _shared_client = None
    if client is not None:
        try:
            client.close()
        except Exception:
            log.debug("Не удалось закрыть общий HTTP-клиент", exc_info=True)


atexit.register(shutdown_http_pool)
