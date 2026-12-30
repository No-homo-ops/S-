from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import CaptchaChallenge


class VkClientError(Exception):
    """Base VK client error."""


class VkNetworkError(VkClientError):
    """Network/timeout/DNS/TLS error."""


@dataclass(slots=True)
class VkApiError(VkClientError):
    code: int
    message: str
    method: str
    request_params: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"VK API error {self.code} in {self.method}: {self.message}"


class VkAuthError(VkApiError):
    """Invalid/expired token or auth failure."""


class VkPermissionError(VkApiError):
    """No permission / access denied."""


class VkRateLimitError(VkApiError):
    retry_after_sec: float | None = None


class VkCaptchaRequired(VkClientError):
    def __init__(self, challenge: CaptchaChallenge, method: str = ""):
        super().__init__(f"Captcha required for {method or 'VK request'}")
        self.challenge = challenge
        self.method = method


class VkTwoFactorRequired(VkClientError):
    def __init__(self, validation_sid: str | None = None, phone_mask: str | None = None, message: str = "Two-factor authentication required"):
        super().__init__(message)
        self.validation_sid = validation_sid
        self.phone_mask = phone_mask


class VkTrackUnavailableError(VkClientError):
    def __init__(self, track_id: str, reason: str = "Track is unavailable"):
        super().__init__(reason)
        self.track_id = track_id
        self.reason = reason
