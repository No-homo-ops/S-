from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal


MAX_VK_USER_ID = 10_000_000_000
_VK_USER_TOKEN_PREFIX = "vk1" + ".a."


def is_user_access_token(token: Any) -> bool:
    """True only for a real VK user access token; never anon/guest."""
    raw = str(token or "").strip()
    return bool(raw.startswith(_VK_USER_TOKEN_PREFIX) and not raw.lower().startswith("anon"))


def is_guest_access_token(token: Any, user_id: Any = None) -> bool:
    """True for anon* tokens and non-user tokens paired with a 16-digit guest id."""
    raw = str(token or "").strip()
    if raw.lower().startswith("anon"):
        return True
    if not is_user_access_token(raw):
        try:
            uid = int(str(user_id or "0").strip())
        except (TypeError, ValueError):
            uid = 0
        if uid >= MAX_VK_USER_ID:
            return True
    return False


def positive_user_id(value: Any) -> int | None:
    """Return a real positive VK user_id (0 < id < 10_000_000_000) or None."""
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError):
        try:
            as_float = float(raw)
        except (TypeError, ValueError):
            return None
        if not as_float.is_integer():
            return None
        number = int(as_float)
    return number if 0 < number < MAX_VK_USER_ID else None


@dataclass(slots=True, frozen=True)
class WebCookie:
    """One stored VK browser cookie for silent web-token refresh (value is never logged)."""

    name: str
    value: str = field(repr=False, compare=False)
    domain: str = ""
    path: str = "/"


@dataclass(slots=True, frozen=True)
class AuthSession:
    user_id: int | None = None
    access_token: str = field(default="", repr=False, compare=False)
    expires_at: datetime | None = None
    scopes: tuple[str, ...] = ()
    # True when the session was imported from the browser's vk.ru / vk.com cookies.
    web_session: bool = False
    user_agent: str | None = None
    api_domain: str | None = None
    # Browser cookies saved in keyring for fast httpx refresh and persistent profile.
    web_cookies: tuple[WebCookie, ...] = field(default_factory=tuple, repr=False, compare=False)
    browser: str | None = None

    @property
    def cookies(self) -> tuple[WebCookie, ...]:
        """Alias for stored VK browser cookies (never logged)."""
        return self.web_cookies

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        expires_at = self.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= expires_at


@dataclass(slots=True, frozen=True)
class UserProfile:
    user_id: int | None = None
    first_name: str = ""
    last_name: str = ""
    domain: str | None = None
    photo_url: str | None = None
    screen_name: str | None = None
    avatar_path: str | None = None

    @property
    def display_name(self) -> str:
        full_name = f"{self.first_name} {self.last_name}".strip()
        if full_name:
            return full_name
        screen_name = str(self.screen_name or self.domain or "").strip()
        if screen_name:
            return screen_name
        uid = positive_user_id(self.user_id)
        return f"id{uid}" if uid is not None else "VK"


@dataclass(slots=True)
class Track:
    owner_id: int
    audio_id: int
    title: str
    artist: str
    duration_sec: int = 0
    url: str | None = None
    access_key: str | None = None
    lyrics_id: int | None = None
    has_lyrics: bool = False
    cover_url: str | None = None
    album_id: int | None = None
    genre_id: int | None = None
    date_added: int | None = None
    is_available: bool = True
    source: Literal["library", "playlist", "search", "mix", "recommendation", "local"] = "library"

    @property
    def id(self) -> str:
        return f"{self.owner_id}_{self.audio_id}"

    @property
    def is_streamable(self) -> bool:
        return self.is_available and bool(self.url)


@dataclass(slots=True)
class Playlist:
    owner_id: int
    playlist_id: int
    title: str
    description: str = ""
    cover_url: str | None = None
    track_count: int = 0
    access_key: str | None = None
    kind: Literal["owned", "album", "mix", "system"] = "owned"
    author: str = ""
    genre: str = ""
    year: int | None = None
    plays: int = 0
    updated_at: int | None = None
    # Library / ownership metadata (VK "Мои плейлисты" + catalog playlists).
    is_following: bool = False
    in_library: bool | None = None
    owner_name: str = ""
    owner_photo: str | None = None
    original_owner_id: int | None = None
    original_playlist_id: int | None = None
    original_access_key: str | None = None
    followed_playlist_id: int | None = None

    @property
    def id(self) -> str:
        return f"{self.owner_id}_{self.playlist_id}"


@dataclass(slots=True, frozen=True)
class Lyrics:
    track_id: str
    text: str = ""
    timestamps: tuple[tuple[int, str], ...] = ()
    language: str | None = None


@dataclass(slots=True, frozen=True)
class CaptchaChallenge:
    sid: str
    img_url: str
    redirect_url: str | None = None


@dataclass(slots=True, frozen=True)
class CaptchaSolution:
    sid: str
    key: str


@dataclass(slots=True)
class StreamMixResult:
    """One portion of the VK Mix stream returned by a native VK method."""

    tracks: list[Track] = field(default_factory=list)
    next_from: str | None = None
    method: str = ""
    options: dict[str, list[str]] = field(default_factory=dict)
