from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any, Callable

from .auth import AuthManager, redact_auth_secrets
from .errors import (
    VkApiError,
    VkAuthError,
    VkCaptchaRequired,
    VkClientError,
    VkPermissionError,
    VkRateLimitError,
    VkTrackUnavailableError,
)
from .models import (
    AuthSession,
    CaptchaChallenge,
    CaptchaSolution,
    Lyrics,
    Playlist,
    StreamMixResult,
    Track,
    UserProfile,
    positive_user_id,
)
from .parsers import parse_lyrics, parse_playlists, parse_tracks
from .transport import TransportConfig, VkTransport, fetch_profile_payload, profile_from_payload

log = logging.getLogger(__name__)

# VK Mix settings option aliases: canonical app keys (mood / familiarity /
# language) -> system option ids / labels returned by audio.getStreamMixSettings.
_MIX_OPTION_ALIASES: dict[str, dict[str, str]] = {
    "mood": {
        "happy": "joyful", "joy": "joyful", "joyful": "joyful", "радостно": "joyful", "весело": "joyful",
        "sad": "sad", "грустно": "sad",
        "active": "energetic", "energetic": "energetic", "активно": "energetic", "бодро": "energetic",
        "calm": "calm", "спокойно": "calm",
        "love": "love", "любовь": "love", "romantic": "love",
    },
    "familiarity": {
        "known": "familiar", "familiar": "familiar", "знакомое": "familiar",
        "unknown": "unfamiliar", "unfamiliar": "unfamiliar", "незнакомое": "unfamiliar",
        "fresh": "new", "new": "new", "новинки": "new",
    },
    "language": {
        "ru": "russian", "rus": "russian", "russian": "russian", "русский": "russian",
        "international": "foreign", "foreign": "foreign", "иностранный": "foreign",
        "instrumental": "instrumental", "no_words": "instrumental", "без слов": "instrumental",
    },
}

_MIX_DEFAULT_CATEGORY_IDS = {"mood": "vibes", "familiarity": "recognitions", "language": "langs"}


class VKClient:
    API_BASE = "https://api.vk.com/method/"

    def __init__(
        self,
        session: AuthSession,
        *,
        transport: VkTransport | None = None,
        transport_config: TransportConfig | None = None,
        auth: AuthManager | None = None,
        on_session_invalid: Callable[[VkAuthError], None] | None = None,
        api_version: str = "5.199",
    ) -> None:
        self._session = session
        if transport_config is None and getattr(session, "user_agent", None):
            transport_config = TransportConfig(user_agent=str(session.user_agent))
        self._transport_config = transport_config
        self._transport = transport or VkTransport(transport_config)
        self._owns_transport = transport is None
        self._auth = auth
        self._on_session_invalid = on_session_invalid
        self._api_version = api_version
        self._stream_mix_state: dict[str, Any] | None = None
        self._owner_info_cache: dict[int, dict[str, Any]] = {}

    def set_auth_manager(self, auth: AuthManager | None) -> None:
        """Attach the shared AuthManager used for silent token refresh on error_code 5."""
        self._auth = auth

    @classmethod
    def from_stored_session(cls, *, account: str = "default", auth: AuthManager | None = None,
                            transport_config: TransportConfig | None = None) -> "VKClient":
        auth = auth or AuthManager(transport_config=transport_config)
        session = auth.restore_session(account=account)
        if not session:
            raise VkAuthError(code=5, message="Нет сохранённой VK-сессии", method="restore_session")
        return cls(
            session,
            transport_config=transport_config,
            auth=auth,
            on_session_invalid=None,
        )

    @property
    def session(self) -> AuthSession:
        return self._session

    def close(self) -> None:
        if self._owns_transport:
            self._transport.close()

    def __enter__(self) -> "VKClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _refresh_session_once(self, failed_session: AuthSession, *, method: str = "") -> bool:
        auth = self._auth
        if auth is None or not bool(getattr(failed_session, "web_session", False)):
            return False
        try:
            refreshed = auth.refresh_session(failed_session)
        except Exception as e:
            log.info(
                "VK token refresh failed before retry (%s): %s",
                method or "api",
                type(e).__name__,
            )
            return False
        if refreshed is None:
            return False
        if str(getattr(refreshed, "access_token", "") or "") == str(
            getattr(failed_session, "access_token", "") or ""
        ):
            return False
        self._session = refreshed
        return True

    def _call(self, method: str, params: dict[str, Any], *, captcha: CaptchaSolution | None = None) -> Any:
        refreshed = False
        while True:
            data: dict[str, Any] = {
                "access_token": self._session.access_token,
                "v": self._api_version,
                **params,
            }
            if captcha is not None:
                data["captcha_sid"] = captcha.sid
                data["captcha_key"] = captcha.key

            payload = self._transport.request_json("POST", self.API_BASE + method, data=data)
            if "error" in payload:
                err = payload.get("error") or {}
                code = int(err.get("error_code") or 0)
                if code == 5 and not refreshed and self._refresh_session_once(self._session, method=method):
                    refreshed = True
                    continue
                self._raise_api_error(method, err)
            return payload.get("response")

    def _raise_api_error(self, method: str, err: dict[str, Any]) -> None:
        code = int(err.get("error_code") or 0)
        message = redact_auth_secrets(str(err.get("error_msg") or "VK API error"))
        params = err.get("request_params")
        req = params if isinstance(params, dict) else None
        if req is not None:
            req = {
                k: ("***" if str(k).lower() in ("access_token", "code", "remixsid") else (
                    redact_auth_secrets(v) if isinstance(v, str) else v
                ))
                for k, v in req.items()
            }

        if code == 14:
            challenge = CaptchaChallenge(
                sid=str(err.get("captcha_sid") or ""),
                img_url=str(err.get("captcha_img") or ""),
                redirect_url=err.get("redirect_uri"),
            )
            raise VkCaptchaRequired(challenge, method=method)
        if code == 5:
            exc = VkAuthError(code=code, message=message, method=method, request_params=req)
            if self._on_session_invalid:
                try:
                    self._on_session_invalid(exc)
                except Exception:
                    pass
            raise exc
        if code in (6, 9, 29):
            retry = err.get("retry_after")
            raise VkRateLimitError(code=code, message=message, method=method, request_params=req, retry_after_sec=float(retry) if retry else None)
        if code in (7, 15, 200, 201, 203):
            raise VkPermissionError(code=code, message=message, method=method, request_params=req)
        raise VkApiError(code=code, message=message, method=method, request_params=req)

    def _profile_from_cookie_pages(self) -> UserProfile | None:
        """Fallback profile from vk.ru/audio or vk.ru/feed using saved cookie session."""
        session = self._session
        cookies = tuple(getattr(session, "web_cookies", ()) or ())
        if not cookies:
            return None
        try:
            from . import web_session as web_session_mod

            cookie_session = web_session_mod.make_session_from_stored_cookies(
                str(getattr(session, "browser", "") or "chrome"),
                cookies,
                user_agent=getattr(session, "user_agent", None),
            )
            if cookie_session is None or not cookie_session.has_auth:
                return None
            timeout_sec = 8.0
            try:
                cfg_timeout = getattr(self._transport_config, "timeout_read_sec", None)
                if cfg_timeout:
                    timeout_sec = min(8.0, max(3.0, float(cfg_timeout)))
            except Exception:
                timeout_sec = 8.0
            payload = web_session_mod.fetch_profile_from_web_pages(
                cookie_session, timeout=timeout_sec
            )
            if not payload:
                return None
            profile = profile_from_payload(payload)
            if positive_user_id(profile.user_id) is None:
                return None
            log.info(
                "VK profile: получен cookie-page fallback (user_id=%s, name=%s)",
                profile.user_id,
                bool(profile.first_name or profile.last_name),
            )
            return profile
        except Exception as e:
            log.info("VK profile: cookie-page fallback не удался (%s)", type(e).__name__)
            return None

    def _accept_profile(self, profile: UserProfile) -> UserProfile:
        uid = positive_user_id(profile.user_id)
        if uid is None:
            raise VkClientError("empty_response")
        if profile.user_id != uid:
            profile = replace(profile, user_id=uid)
        previous_uid = positive_user_id(self._session.user_id)
        if previous_uid != uid:
            self._session = replace(self._session, user_id=uid)
            auth = self._auth
            if auth is not None:
                try:
                    saver = getattr(auth, "save_session", None)
                    if callable(saver):
                        saver(self._session)
                    else:
                        auth.store.save(self._session)
                    log.info("VK profile: реальный user_id=%s сохранён в keyring", uid)
                except Exception as e:
                    log.warning(
                        "VK profile: не удалось обновить user_id в keyring (%s)",
                        type(e).__name__,
                    )
        return profile

    def get_current_profile(self, *, captcha: CaptchaSolution | None = None) -> UserProfile:
        refreshed = False
        while True:
            session = self._session
            uid = positive_user_id(session.user_id)
            try:
                payload = fetch_profile_payload(
                    self._transport,
                    session.access_token,
                    user_id=uid,
                    captcha_sid=(captcha.sid if captcha is not None else None),
                    captcha_key=(captcha.key if captcha is not None else None),
                    preferred_domain=getattr(session, "api_domain", None),
                )
                profile = profile_from_payload(payload, fallback_user_id=uid)
                if positive_user_id(profile.user_id) is None:
                    raise VkClientError("empty_response")
                return self._accept_profile(profile)
            except VkAuthError as exc:
                if (
                    getattr(exc, "code", 0) == 5
                    and not refreshed
                    and self._refresh_session_once(session, method="users.get")
                ):
                    refreshed = True
                    continue
                if getattr(exc, "code", 0) == 5 and self._on_session_invalid:
                    try:
                        self._on_session_invalid(exc)
                    except Exception:
                        pass
                raise
            except Exception:
                # Network/API/empty-response failure: try authorized cookie pages.
                cookie_profile = self._profile_from_cookie_pages()
                if cookie_profile is not None:
                    return self._accept_profile(cookie_profile)
                raise

    def get_profile(self, *, captcha: CaptchaSolution | None = None) -> UserProfile:
        return self.get_current_profile(captcha=captcha)

    def ensure_user_id(self) -> int | None:
        """Resolve and persist a real positive user_id when the session still has none."""
        uid = positive_user_id(self._session.user_id)
        if uid is not None:
            return uid
        self.get_current_profile()
        return positive_user_id(self._session.user_id)

    def get_my_audios(self, *, offset: int = 0, count: int = 100, captcha: CaptchaSolution | None = None) -> list[Track]:
        uid = positive_user_id(self._session.user_id)
        if uid is None:
            uid = self.ensure_user_id()
        if uid is None:
            return []
        return self.get_audios(owner_id=uid, offset=offset, count=count, captcha=captcha)

    def get_audios(
        self,
        *,
        owner_id: int,
        playlist_id: int | None = None,
        album_id: int | None = None,
        access_key: str | None = None,
        offset: int = 0,
        count: int = 100,
        captcha: CaptchaSolution | None = None,
    ) -> list[Track]:
        params: dict[str, Any] = {
            "owner_id": int(owner_id),
            "offset": int(offset),
            "count": int(count),
        }
        if playlist_id is not None:
            params["playlist_id"] = int(playlist_id)
        if album_id is not None:
            params["album_id"] = int(album_id)
        if access_key:
            params["access_key"] = str(access_key)
        resp = self._call("audio.get", params, captcha=captcha)
        items = (resp or {}).get("items") if isinstance(resp, dict) else []
        return parse_tracks(items, source="playlist" if (playlist_id is not None or album_id is not None) else "library")

    @staticmethod
    def _audio_ref(audio: str | Track) -> str:
        """VK audio reference: owner_audio[_access_key] for audio.getById."""
        if isinstance(audio, Track):
            ref = f"{audio.owner_id}_{audio.audio_id}"
            key = str(getattr(audio, "access_key", "") or "").strip()
            if key:
                ref = f"{ref}_{key}"
            return ref
        return str(audio)

    def get_audio_by_id(self, audio: str | Track, *, captcha: CaptchaSolution | None = None) -> Track:
        audios = self._audio_ref(audio)
        resp = self._call("audio.getById", {"audios": audios}, captcha=captcha)
        items = resp if isinstance(resp, list) else (resp or {}).get("items", [])
        tracks = parse_tracks(items, source="library")
        if not tracks:
            raise VkTrackUnavailableError(audios, "Трек не найден или недоступен")
        return tracks[0]

    def resolve_stream_url(self, track: Track, *, captcha: CaptchaSolution | None = None) -> str:
        if track.url and track.is_available:
            # URLs may expire; caller can force refresh by passing track with url=None.
            return track.url
        fresh = self.get_audio_by_id(track, captcha=captcha)
        if not fresh.url:
            raise VkTrackUnavailableError(fresh.id, "У трека нет доступного URL")
        return fresh.url

    def get_playlists(self, *, owner_id: int | None = None, offset: int = 0, count: int = 100,
                      captcha: CaptchaSolution | None = None) -> list[Playlist]:
        """Load ALL VK playlists page by page, preserving VK order.

        Pages are requested with offset/count until the server-reported total is
        reached or an empty page arrives. Duplicate (owner_id, playlist_id)
        entries are dropped keeping the first occurrence; no sorting/shuffling.
        """
        if owner_id is not None:
            owner = positive_user_id(owner_id)
        else:
            owner = positive_user_id(self._session.user_id)
            if owner is None:
                owner = self.ensure_user_id()
        if owner is None:
            return []
        page_size = max(1, int(count))
        offset_current = max(0, int(offset))
        loaded: list[Playlist] = []
        seen: set[tuple[int, int]] = set()
        raw_received = 0
        total: int | None = None
        pages = 0
        max_pages = 100
        while pages < max_pages:
            pages += 1
            params: dict[str, Any] = {
                "owner_id": owner,
                "offset": offset_current,
                "count": page_size,
            }
            resp = self._call("audio.getPlaylists", params, captcha=captcha)
            if isinstance(resp, dict):
                items = resp.get("items") or []
                if resp.get("count") is not None:
                    try:
                        total = int(resp.get("count"))
                    except (TypeError, ValueError):
                        total = None
            elif isinstance(resp, list):
                items = resp
            else:
                items = []
            if not isinstance(items, list) or not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                playlist = parse_playlists([item], kind="owned")
                if not playlist:
                    continue
                p = playlist[0]
                key = (int(p.owner_id), int(p.playlist_id))
                if key in seen:
                    continue
                seen.add(key)
                loaded.append(p)
            raw_count = len(items)
            raw_received += raw_count
            # Full pages advance by requested count; partial server pages advance
            # by returned items so we never skip playlists.
            offset_current += page_size if raw_count >= page_size else raw_count
            if total is not None and len(loaded) >= total:
                break
            if total is None and raw_count < page_size:
                break
        log.info(
            "VK: метод audio.getPlaylists вернул %d плейлистов (страниц=%d, получено записей=%d, total=%s)",
            len(loaded), pages, raw_received, total if total is not None else "-",
        )
        return loaded

    @staticmethod
    def _playlist_track_candidates(playlist: Playlist) -> list[tuple[int, int, str | None, str]]:
        """Ordered (owner_id, playlist_id, access_key, label): top-level then original."""
        out: list[tuple[int, int, str | None, str]] = []
        seen: set[tuple[int, int, str | None]] = set()

        def add(owner_value: Any, playlist_value: Any, key_value: Any, label: str) -> None:
            try:
                owner = int(owner_value)
                pid = int(playlist_value)
            except (TypeError, ValueError):
                return
            if owner == 0 or pid == 0:
                return
            key = str(key_value).strip() if key_value not in (None, "") else None
            sig = (owner, pid, key)
            if sig in seen:
                return
            seen.add(sig)
            out.append((owner, pid, key, label))

        add(getattr(playlist, "owner_id", None), getattr(playlist, "playlist_id", None),
            getattr(playlist, "access_key", None), "primary")
        add(
            getattr(playlist, "original_owner_id", None),
            getattr(playlist, "original_playlist_id", None),
            getattr(playlist, "original_access_key", None),
            "original",
        )
        return out

    @staticmethod
    def _extract_playlist_tracks_payload(payload: Any, _depth: int = 0) -> list[dict]:
        """Extract audios[] from audio.getPlaylistById / execute / catalog.getAudio."""
        if _depth > 4:
            return []
        if isinstance(payload, list):
            return [x for x in payload if isinstance(x, dict)]
        if not isinstance(payload, dict):
            return []
        for key in ("audios", "items", "tracks", "list"):
            value = payload.get(key)
            if isinstance(value, list):
                items = [x for x in value if isinstance(x, dict)]
                if items:
                    return items
        for key in ("playlist", "response"):
            nested = payload.get(key)
            if isinstance(nested, (dict, list)):
                items = VKClient._extract_playlist_tracks_payload(nested, _depth + 1)
                if items:
                    return items
        return []

    def _fetch_playlist_tracks_audio_get(
        self,
        *,
        owner_id: int,
        playlist_id: int,
        access_key: str | None,
        source_label: str,
        is_album: bool,
        offset: int,
        page_size: int,
        captcha: CaptchaSolution | None,
    ) -> list[Track]:
        tracks: list[Track] = []
        seen_ids: set[str] = set()
        current_offset = max(0, int(offset))
        pages = 0
        total: int | None = None
        while pages < 100:
            pages += 1
            params: dict[str, Any] = {
                "owner_id": int(owner_id),
                "playlist_id": int(playlist_id),
                "offset": current_offset,
                "count": int(page_size),
            }
            if is_album:
                params["album_id"] = int(playlist_id)
            if access_key:
                params["access_key"] = str(access_key)
            try:
                resp = self._call("audio.get", params, captcha=captcha)
            except Exception as e:
                log.info(
                    "VK playlist tracks: method=audio.get request=%s owner_id=%s playlist_id=%s "
                    "album_id=%s offset=%s count=%s access_key_present=%s vk_code=%s tracks=%d",
                    source_label, int(owner_id), int(playlist_id), int(playlist_id) if is_album else "-",
                    current_offset, int(page_size), bool(access_key), getattr(e, "code", None), len(tracks),
                )
                raise
            items = resp.get("items") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
            if isinstance(resp, dict) and resp.get("count") is not None:
                try:
                    total = int(resp.get("count"))
                except (TypeError, ValueError):
                    total = None
            batch = parse_tracks([x for x in (items or []) if isinstance(x, dict)], source="playlist")
            new_items: list[Track] = []
            for t in batch:
                if t.id in seen_ids:
                    continue
                seen_ids.add(t.id)
                new_items.append(t)
            tracks.extend(new_items)
            log.info(
                "VK playlist tracks: method=audio.get request=%s owner_id=%s playlist_id=%s "
                "album_id=%s offset=%s count=%s access_key_present=%s vk_code=0 tracks=%d",
                source_label, int(owner_id), int(playlist_id), int(playlist_id) if is_album else "-",
                current_offset, int(page_size), bool(access_key), len(tracks),
            )
            raw_count = len(items or [])
            if raw_count <= 0:
                break
            if total is not None and len(tracks) >= total:
                break
            current_offset += raw_count if raw_count < page_size else int(page_size)
            if raw_count < page_size:
                break
            if not new_items:
                break
        return tracks

    def _fetch_playlist_tracks_by_method(
        self,
        *,
        method: str,
        owner_id: int,
        playlist_id: int,
        access_key: str | None,
        captcha: CaptchaSolution | None,
    ) -> list[Track]:
        inner: dict[str, Any] = {
            "owner_id": int(owner_id),
            "playlist_id": int(playlist_id),
            "extra_fields": "owner,duration",
        }
        if access_key:
            inner["access_key"] = str(access_key)
        if method == "execute":
            code = f"return API.audio.getPlaylistById({json.dumps(inner, ensure_ascii=False)});"
            params: dict[str, Any] = {"code": code}
        elif method == "catalog.getAudio":
            params = {
                "owner_id": int(owner_id),
                "playlist_id": int(playlist_id),
                "need_blocks": 1,
            }
            if access_key:
                params["access_key"] = str(access_key)
        else:
            params = inner
        try:
            resp = self._call(method, params, captcha=captcha)
        except Exception as e:
            log.info(
                "VK playlist tracks: method=%s owner_id=%s playlist_id=%s access_key_present=%s "
                "vk_code=%s tracks=0",
                method, int(owner_id), int(playlist_id), bool(access_key), getattr(e, "code", None),
            )
            raise
        items = self._extract_playlist_tracks_payload(resp)
        if not items and method == "catalog.getAudio":
            items = self._extract_audio_items(resp)
        tracks = parse_tracks(items, source="playlist")
        if access_key:
            for t in tracks:
                if not t.access_key:
                    t.access_key = str(access_key)
        log.info(
            "VK playlist tracks: method=%s owner_id=%s playlist_id=%s access_key_present=%s "
            "vk_code=0 tracks=%d",
            method, int(owner_id), int(playlist_id), bool(access_key), len(tracks),
        )
        return tracks

    def get_playlist_tracks(self, playlist: Playlist, *, offset: int = 0, count: int = 100,
                            captcha: CaptchaSolution | None = None) -> list[Track]:
        """Load ALL tracks of a VK playlist/album with safe fallbacks.

        Tries audio.get (count=100 pages, playlist_id and album_id for albums),
        then the original pair for followed copies, then audio.getPlaylistById /
        execute / catalog.getAudio. Falls back to original_* identifiers when
        VK returns access denied or an empty page for non-empty playlist.
        """
        page_size = max(1, min(100, int(count or 100)))
        candidates = self._playlist_track_candidates(playlist)
        if not candidates:
            return []
        is_album = str(getattr(playlist, "kind", "") or "").lower() == "album"
        last_error: Exception | None = None
        for owner_id, playlist_id, access_key, source_label in candidates:
            try:
                tracks = self._fetch_playlist_tracks_audio_get(
                    owner_id=owner_id, playlist_id=playlist_id, access_key=access_key,
                    source_label=source_label, is_album=is_album, offset=offset,
                    page_size=page_size, captcha=captcha,
                )
            except (VkAuthError, VkCaptchaRequired):
                raise
            except Exception as e:
                last_error = e
                continue
            if tracks:
                return tracks
        # Fallback methods for artist albums and restricted playlists.
        for owner_id, playlist_id, access_key, source_label in candidates:
            for method in ("audio.getPlaylistById", "execute", "catalog.getAudio"):
                try:
                    tracks = self._fetch_playlist_tracks_by_method(
                        method=method, owner_id=owner_id, playlist_id=playlist_id,
                        access_key=access_key, captcha=captcha,
                    )
                except (VkAuthError, VkCaptchaRequired):
                    raise
                except Exception as e:
                    last_error = e
                    continue
                if tracks:
                    return tracks
        if last_error is not None:
            log.info(
                "VK playlist tracks: all requests failed owner_id=%s playlist_id=%s access_key_present=%s vk_code=%s",
                int(getattr(playlist, "owner_id", 0) or 0),
                int(getattr(playlist, "playlist_id", 0) or 0),
                bool(getattr(playlist, "access_key", None)),
                getattr(last_error, "code", None),
            )
        return []

    def get_owner_info(self, owner_id: int, *, captcha: CaptchaSolution | None = None) -> dict[str, Any]:
        """Resolve a VK playlist owner (user or community) to display name + avatar.

        Never raises for missing/invalid owners: returns empty name so the caller
        can fall back to the playlist's own author metadata.
        """
        try:
            oid = int(owner_id)
        except (TypeError, ValueError):
            return {"name": "", "photo_url": None, "is_group": False}
        cached = self._owner_info_cache.get(oid)
        if cached is not None:
            return dict(cached)
        info: dict[str, Any] = {"name": "", "photo_url": None, "is_group": oid < 0}
        try:
            if oid > 0:
                resp = self._call(
                    "users.get",
                    {"user_ids": oid, "fields": "photo_100,photo_200"},
                    captcha=captcha,
                )
                user = resp[0] if isinstance(resp, list) and resp else {}
                if isinstance(user, dict):
                    name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
                    info = {
                        "name": name,
                        "photo_url": user.get("photo_100") or user.get("photo_200"),
                        "is_group": False,
                    }
            elif oid < 0:
                gid = abs(oid)
                candidates = [gid]
                # VK "new" community ids (2_000_000_000+) sometimes map back to the
                # legacy group id in groups.getById; try both without failing hard.
                if gid >= 2_000_000_000:
                    candidates.append(gid - 2_000_000_000)
                for cand in candidates:
                    try:
                        resp = self._call(
                            "groups.getById",
                            {"group_id": cand, "fields": "photo_100,photo_200"},
                            captcha=captcha,
                        )
                    except VkApiError:
                        continue
                    group: dict[str, Any] = {}
                    if isinstance(resp, dict) and isinstance(resp.get("groups"), list) and resp["groups"]:
                        group = resp["groups"][0] or {}
                    elif isinstance(resp, list) and resp:
                        group = resp[0] or {}
                    elif isinstance(resp, dict):
                        group = resp
                    name = str(group.get("name") or "").strip()
                    if name:
                        info = {
                            "name": name,
                            "photo_url": group.get("photo_100") or group.get("photo_200"),
                            "is_group": True,
                        }
                        break
        except Exception as e:
            log.info("Не удалось получить владельца VK %s: %s", oid, e)
        self._owner_info_cache[oid] = dict(info)
        return info

    def follow_playlist(self, playlist: Playlist, *, captcha: CaptchaSolution | None = None) -> Any:
        """Add a playlist (own or someone else's) to the user's VK library."""
        params: dict[str, Any] = {
            "owner_id": int(playlist.owner_id),
            "playlist_id": int(playlist.playlist_id),
        }
        if playlist.access_key:
            params["access_key"] = str(playlist.access_key)
        return self._call("audio.followPlaylist", params, captcha=captcha)

    def unfollow_playlist(
        self,
        playlist: Playlist | None = None,
        *,
        owner_id: int | None = None,
        playlist_id: int | None = None,
        captcha: CaptchaSolution | None = None,
    ) -> Any:
        """Remove a playlist from the user's VK library (deletes the followed copy)."""
        if owner_id is None and playlist is not None:
            owner_id = int(playlist.owner_id)
        if playlist_id is None and playlist is not None:
            playlist_id = int(playlist.playlist_id)
        if owner_id is None or playlist_id is None:
            raise VkClientError("Не указан плейлист для удаления из библиотеки")
        return self._call(
            "audio.deletePlaylist",
            {"owner_id": int(owner_id), "playlist_id": int(playlist_id)},
            captcha=captcha,
        )

    def search_tracks(self, query: str, *, offset: int = 0, count: int = 50, performer_only: bool = False,
                      captcha: CaptchaSolution | None = None) -> list[Track]:
        params: dict[str, Any] = {
            "q": query,
            "offset": int(offset),
            "count": int(count),
            "auto_complete": 1,
            "performer_only": 1 if performer_only else 0,
        }
        resp = self._call("audio.search", params, captcha=captcha)
        items = (resp or {}).get("items") if isinstance(resp, dict) else []
        return parse_tracks(items, source="search")

    def get_recommendations(self, *, seed_track: Track | None = None, count: int = 100,
                            captcha: CaptchaSolution | None = None) -> list[Track]:
        params: dict[str, Any] = {"count": int(count), "user_id": self._session.user_id}
        if seed_track is not None:
            params["target_audio"] = seed_track.id
        # VK has had different recommendation methods; try a safe fallback chain.
        try:
            resp = self._call("audio.getRecommendations", params, captcha=captcha)
            items = (resp or {}).get("items") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
            tracks = parse_tracks(items, source="mix")
            log.info(
                "VK: метод audio.getRecommendations вернул %d треков (user_id=%s, target_audio=%s)",
                len(tracks), self._session.user_id, params.get("target_audio", "-"),
            )
            return tracks
        except VkApiError as e:
            log.info("VK: метод audio.getRecommendations недоступен (code=%s), fallback на audio.get", getattr(e, "code", None))
            # Fallback: user's popular/list may not be ideal, but keeps app working.
            tracks = self.get_my_audios(offset=0, count=min(count, 100), captcha=captcha)
            log.info("VK: метод audio.get вернул %d треков (fallback рекомендаций)", len(tracks))
            return tracks

    # ------------------------------------------------------------------ VK Mix

    def reset_stream_mix(self) -> None:
        """Forget the pagination cursor/dedupe set for the current mix options."""
        self._stream_mix_state = None

    @staticmethod
    def _norm_mix_text(value: Any) -> str:
        return str(value or "").replace("\xa0", " ").strip().lower().replace("ё", "е")

    @classmethod
    def _mix_group_for_category(cls, cat_id: Any, title: Any) -> str | None:
        text = f"{cls._norm_mix_text(cat_id)} {cls._norm_mix_text(title)}"
        if any(key in text for key in ("vibe", "mood", "настроен")):
            return "mood"
        if any(key in text for key in ("recogn", "familiar", "узнаваем")):
            return "familiarity"
        if any(key in text for key in ("lang", "язык")):
            return "language"
        return None

    @classmethod
    def _canonical_mix_option(cls, group: str, raw_id: Any, title: Any) -> str | None:
        aliases = _MIX_OPTION_ALIASES.get(group, {})
        candidates = [cls._norm_mix_text(raw_id), cls._norm_mix_text(title)]
        for candidate in candidates:
            if candidate and candidate in aliases:
                return aliases[candidate]
        # Fallback for labels like "Без слов (инструментал)".
        title_norm = cls._norm_mix_text(title)
        for key, canonical in aliases.items():
            if key and len(key) > 2 and key in title_norm:
                return canonical
        return None

    @classmethod
    def _parse_stream_mix_settings(cls, raw: Any) -> dict:
        """Normalize audio.getStreamMixSettings response to canonical groups.

        System ids come from VK (e.g. vibes: happy/active/love, recognitions:
        known/unknown/fresh, langs: ru/international/instrumental) and are kept
        untouched so requests pass VK's own option ids instead of UI labels.
        """
        data = raw if isinstance(raw, dict) else {}
        settings = data.get("settings") if isinstance(data.get("settings"), dict) else data
        if not isinstance(settings, dict):
            settings = {}
        categories_raw: list[Any] = []
        for key in ("mix_categories", "categories", "sections"):
            value = settings.get(key)
            if isinstance(value, list):
                categories_raw = value
                break
        if not categories_raw and isinstance(raw, list):
            categories_raw = raw

        groups: dict[str, dict[str, str]] = {"mood": {}, "familiarity": {}, "language": {}}
        labels: dict[str, dict[str, str]] = {"mood": {}, "familiarity": {}, "language": {}}
        category_ids: dict[str, str] = {}
        selected: dict[str, list[str]] = {"mood": [], "familiarity": [], "language": []}
        categories_out: list[dict] = []

        def add_options(group: str, raw_category_id: str, container: Any) -> None:
            if isinstance(container, dict):
                options = container.get("options")
                if options is None:
                    options = container.get("values")
                if options is None:
                    options = container.get("items")
                if options is None:
                    options = [
                        {"id": k, "title": v}
                        for k, v in container.items()
                        if k not in ("id", "title", "type", "name", "label")
                    ]
            else:
                options = container
            if not isinstance(options, list):
                return
            for opt in options:
                if isinstance(opt, str):
                    raw_opt_id, label, is_selected = opt, opt, False
                elif isinstance(opt, dict):
                    raw_opt_id = (
                        opt.get("id") or opt.get("value") or opt.get("tag")
                        or opt.get("key") or opt.get("option_id")
                    )
                    label = opt.get("title") or opt.get("label") or opt.get("name") or raw_opt_id or ""
                    is_selected = bool(opt.get("selected"))
                else:
                    continue
                if raw_opt_id is None:
                    continue
                canonical = cls._canonical_mix_option(group, raw_opt_id, label)
                if not canonical:
                    continue
                if canonical not in groups[group]:
                    groups[group][canonical] = str(raw_opt_id)
                    labels[group][canonical] = str(label or raw_opt_id)
                if is_selected and canonical not in selected[group]:
                    selected[group].append(canonical)

        for cat in categories_raw:
            if not isinstance(cat, dict):
                continue
            cat_id = str(cat.get("id") or cat.get("key") or cat.get("name") or "")
            title = str(cat.get("title") or cat.get("name") or cat.get("label") or "")
            group = cls._mix_group_for_category(cat_id, title)
            if not group:
                continue
            if cat_id:
                category_ids[group] = cat_id
            add_options(group, cat_id, cat)
            categories_out.append({
                "id": cat_id,
                "title": title,
                "type": str(cat.get("type") or ""),
                "group": group,
                "options": [
                    {
                        "id": raw_id,
                        "value": canonical,
                        "title": labels[group].get(canonical, raw_id),
                    }
                    for canonical, raw_id in groups[group].items()
                ],
            })

        # Simple adapter/fake fallback: {"mood": [...], "familiarity": {...}, "language": [...]}
        if not categories_out:
            for group, keys in (
                ("mood", ("mood", "vibes")),
                ("familiarity", ("familiarity", "recognitions")),
                ("language", ("language", "langs")),
            ):
                for key in keys:
                    if key not in settings:
                        continue
                    container = settings.get(key)
                    if isinstance(container, dict) and (
                        "options" in container or "values" in container or "items" in container
                    ):
                        cat_id = str(container.get("id") or _MIX_DEFAULT_CATEGORY_IDS[group])
                        category_ids.setdefault(group, cat_id)
                        add_options(group, cat_id, container)
                        title = str(container.get("title") or group)
                    else:
                        cat_id = _MIX_DEFAULT_CATEGORY_IDS[group]
                        category_ids.setdefault(group, cat_id)
                        add_options(group, cat_id, container)
                        title = group
                    categories_out.append({
                        "id": cat_id, "title": title, "type": "", "group": group,
                        "options": [
                            {"id": raw_id, "value": canonical, "title": labels[group].get(canonical, raw_id)}
                            for canonical, raw_id in groups[group].items()
                        ],
                    })
                    break

        return {
            "raw": raw,
            "title": str(settings.get("title") or data.get("title") or ""),
            "subtitle": str(settings.get("subtitle") or data.get("subtitle") or ""),
            "multi_select": bool(settings.get("multi_select", False)),
            "categories": categories_out,
            "category_ids": category_ids,
            "groups": groups,
            "labels": labels,
            "selected": selected,
        }

    def get_stream_mix_settings(self, *, captcha: CaptchaSolution | None = None) -> dict:
        """Fetch VK's own Mix settings (categories + system option ids)."""
        raw = self._call("audio.getStreamMixSettings", {}, captcha=captcha)
        parsed = self._parse_stream_mix_settings(raw)
        option_count = sum(len(opts) for opts in (parsed.get("groups") or {}).values())
        log.info(
            "VK Mix: метод audio.getStreamMixSettings вернул %d категорий / %d опций",
            len(parsed.get("categories") or []), option_count,
        )
        return parsed

    @staticmethod
    def build_stream_mix_options(
        settings: dict | None, *, mood: str | None = None,
        familiarity: str | None = None, language: str | None = None,
    ) -> dict[str, list[str]]:
        """Map canonical UI values to VK's system category/option ids."""
        settings = settings if isinstance(settings, dict) else {}
        groups = settings.get("groups") or {}
        category_ids = settings.get("category_ids") or {}
        out: dict[str, list[str]] = {}
        for group, value in (("mood", mood), ("familiarity", familiarity), ("language", language)):
            if not value:
                continue
            raw_option = (groups.get(group) or {}).get(str(value))
            if not raw_option:
                continue
            category_id = str(category_ids.get(group) or _MIX_DEFAULT_CATEGORY_IDS[group])
            out.setdefault(category_id, []).append(str(raw_option))
        return out

    @staticmethod
    def _extract_stream_mix_items(payload: Any) -> tuple[list[dict], str | None]:
        if isinstance(payload, list):
            return [x for x in payload if isinstance(x, dict)], None
        if not isinstance(payload, dict):
            return [], None
        items: list[Any] = []
        for key in ("items", "audios", "tracks", "list", "stream"):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
            if isinstance(value, dict) and isinstance(value.get("items"), list):
                items = value["items"]
                break
        if not items and isinstance(payload.get("response"), (list, dict)):
            return VKClient._extract_stream_mix_items(payload["response"])
        next_from = (
            payload.get("next_from") or payload.get("nextFrom")
            or payload.get("next_from_id")
        )
        return [x for x in items if isinstance(x, dict)], (str(next_from) if next_from not in (None, "") else None)

    @classmethod
    def _extract_audio_items(cls, payload: Any, _depth: int = 0) -> list[dict]:
        """Collect real audio dicts from catalog.getAudio / blocks payloads."""
        out: list[dict] = []
        seen: set[tuple[Any, Any]] = set()

        def add(item: dict) -> None:
            key = (item.get("owner_id"), item.get("id") or item.get("audio_id"))
            if key[0] is None or key[1] is None or key in seen:
                return
            seen.add(key)
            out.append(item)

        if _depth > 5:
            return out
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                if item.get("owner_id") is not None and ("title" in item) and (item.get("id") is not None or item.get("audio_id") is not None):
                    add(item)
                else:
                    for sub in cls._extract_audio_items(item, _depth + 1):
                        add(sub)
            return out
        if isinstance(payload, dict):
            for key in ("items", "audios", "tracks"):
                value = payload.get(key)
                if isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            if item.get("owner_id") is not None and "title" in item and (item.get("id") is not None or item.get("audio_id") is not None):
                                add(item)
                            else:
                                for sub in cls._extract_audio_items(item, _depth + 1):
                                    add(sub)
            for key in ("blocks", "playlists", "recommended_playlists", "catalog", "sectionData", "section_data"):
                value = payload.get(key)
                if isinstance(value, (list, dict)):
                    for sub in cls._extract_audio_items(value, _depth + 1):
                        add(sub)
            return out
        return out

    def get_catalog_audio(
        self, *, need_blocks: bool = True, section_id: str | None = None,
        start_from: str | None = None, count: int | None = None,
        captcha: CaptchaSolution | None = None,
    ) -> dict:
        params: dict[str, Any] = {}
        if need_blocks:
            params["need_blocks"] = 1
        if section_id:
            params["section_id"] = str(section_id)
        if start_from:
            params["start_from"] = str(start_from)
        if count:
            params["count"] = int(count)
        resp = self._call("catalog.getAudio", params, captcha=captcha)
        resp = resp if isinstance(resp, dict) else {}
        tracks = self._extract_audio_items(resp)
        sections = ((resp.get("catalog") or {}).get("sections") or []) if isinstance(resp.get("catalog"), dict) else []
        log.info(
            "VK: метод catalog.getAudio вернул %d треков, плейлистов=%d, секций=%d",
            len(tracks),
            len(resp.get("playlists") or []) if isinstance(resp.get("playlists"), list) else 0,
            len(sections) if isinstance(sections, list) else 0,
        )
        return resp

    def get_catalog_section(
        self, section_id: str, *, start_from: str | None = None,
        count: int = 20, captcha: CaptchaSolution | None = None,
    ) -> dict:
        params: dict[str, Any] = {"section_id": str(section_id), "count": int(count)}
        if start_from:
            params["start_from"] = str(start_from)
        resp = self._call("catalog.getSection", params, captcha=captcha)
        resp = resp if isinstance(resp, dict) else {}
        tracks = self._extract_audio_items(resp)
        log.info("VK: метод catalog.getSection вернул %d треков (section_id=%s)", len(tracks), str(section_id)[:12])
        return resp

    def get_stream_mix(
        self, *, mood: str | None = None, familiarity: str | None = None,
        language: str | None = None, mix_id: str | None = None,
        count: int = 12, next_from: str | None = None,
        captcha: CaptchaSolution | None = None, max_pages: int = 4,
    ) -> StreamMixResult:
        """Fetch a real portion of the VK Mix stream.

        Tries audio.getStreamMixAudios, then audio.getStreamMix, then
        catalog.getAudio. Selected UI filters are resolved to VK system option
        ids from audio.getStreamMixSettings; no text search is used here.
        """
        options_map: dict[str, list[str]] = {}
        if mood or familiarity or language:
            try:
                settings = self.get_stream_mix_settings(captcha=captcha)
                options_map = self.build_stream_mix_options(
                    settings, mood=mood, familiarity=familiarity, language=language
                )
            except Exception as e:
                log.info("VK Mix: audio.getStreamMixSettings недоступен (%s)", type(e).__name__)
        options_key = json.dumps(options_map, sort_keys=True, ensure_ascii=False)
        state = self._stream_mix_state
        if not isinstance(state, dict) or state.get("options_key") != options_key:
            state = {"options_key": options_key, "next_from": None, "seen": set()}
            self._stream_mix_state = state
        start = str(next_from) if next_from not in (None, "") else state.get("next_from")
        want = max(1, int(count))
        max_pages = max(1, int(max_pages))
        options_json = json.dumps(options_map, ensure_ascii=False) if options_map else None

        for method in ("audio.getStreamMixAudios", "audio.getStreamMix"):
            collected: list[Track] = []
            seen_local: set[str] = set(state.get("seen") or set())
            cursor = start
            pages = 0
            while pages < max_pages and len(collected) < want:
                pages += 1
                params: dict[str, Any] = {"count": want, "user_id": int(self._session.user_id)}
                if mix_id:
                    params["mix_id"] = str(mix_id)
                if options_json:
                    params["options"] = options_json
                if cursor not in (None, ""):
                    if str(cursor).lstrip("-").isdigit():
                        params["offset"] = int(cursor)
                        if method == "audio.getStreamMix":
                            params["next_from"] = str(cursor)
                    else:
                        params["next_from"] = str(cursor)
                elif method == "audio.getStreamMixAudios":
                    params["offset"] = 0
                try:
                    resp = self._call(method, params, captcha=captcha)
                except VkApiError as e:
                    log.info("VK Mix: метод %s недоступен (code=%s)", method, getattr(e, "code", None))
                    collected = []
                    break
                except Exception as e:
                    log.info("VK Mix: метод %s ошибка (%s)", method, type(e).__name__)
                    collected = []
                    break
                items, page_next = self._extract_stream_mix_items(resp)
                if not items:
                    log.info("VK Mix: метод %s вернул пустой ответ (страница %d)", method, pages)
                    break
                tracks = parse_tracks(items, source="mix")
                new_tracks: list[Track] = []
                for track in tracks:
                    if not track.is_available or track.id in seen_local:
                        continue
                    seen_local.add(track.id)
                    new_tracks.append(track)
                collected.extend(new_tracks)
                if page_next not in (None, ""):
                    cursor = str(page_next)
                else:
                    cur_offset = int(params.get("offset") or 0)
                    cursor = str(cur_offset + len(items))
                if not new_tracks and pages > 1:
                    break
                if not new_tracks and cursor == start:
                    break
            if collected:
                state["next_from"] = cursor
                state["seen"].update(t.id for t in collected)
                log.info(
                    "VK Mix: метод %s вернул %d треков (страниц=%d, options=%s)",
                    method, len(collected), pages, options_map or "нет",
                )
                return StreamMixResult(tracks=collected, next_from=cursor, method=method, options=options_map)

        # Last native attempt: real VK catalog audio section.
        try:
            catalog = self.get_catalog_audio(need_blocks=True, captcha=captcha)
            items = self._extract_audio_items(catalog)
            tracks = parse_tracks(items, source="mix")
            seen_ids: set[str] = set(state.get("seen") or set())
            out_tracks: list[Track] = []
            for track in tracks:
                if not track.is_available or track.id in seen_ids:
                    continue
                seen_ids.add(track.id)
                out_tracks.append(track)
                if len(out_tracks) >= want:
                    break
            if out_tracks:
                state["seen"].update(t.id for t in out_tracks)
                state["next_from"] = None
                log.info("VK Mix: метод catalog.getAudio вернул %d треков (fallback потока)", len(out_tracks))
                return StreamMixResult(tracks=out_tracks, next_from=None, method="catalog.getAudio", options=options_map)
        except VkApiError as e:
            log.info("VK Mix: метод catalog.getAudio недоступен (code=%s)", getattr(e, "code", None))
        except Exception as e:
            log.info("VK Mix: метод catalog.getAudio ошибка (%s)", type(e).__name__)
        log.info("VK Mix: нативные методы не вернули треков (options=%s)", options_map or "нет")
        return StreamMixResult(tracks=[], next_from=None, method="", options=options_map)

    # Convenience alias for callers expecting a track list.
    def get_stream_mix_tracks(self, **kwargs) -> list[Track]:
        return self.get_stream_mix(**kwargs).tracks

    def get_lyrics(self, track: Track, *, captcha: CaptchaSolution | None = None) -> Lyrics | None:
        if not track.lyrics_id:
            return None
        resp = self._call("audio.getLyrics", {"lyrics_id": int(track.lyrics_id)}, captcha=captcha)
        if not isinstance(resp, dict):
            return None
        return parse_lyrics(resp, track_id=track.id)
