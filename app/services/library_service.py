from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

from app.storage.repositories.playlists_repo import PlaylistsRepository
from app.storage.repositories.tracks_repo import TracksRepository
from app.vk_client.client import VKClient
from app.vk_client.errors import VkApiError
from app.vk_client.models import Playlist, Track

log = logging.getLogger(__name__)

_WS_RE = re.compile(r"[\s\u00a0]+")
_DASH_RE = re.compile(r"[‐‑‒–—―]+")


def _norm_token(text: Any) -> str:
    s = str(text or "").strip().lower().replace("ё", "е")
    s = _DASH_RE.sub("-", s)
    return _WS_RE.sub(" ", s)


def normalize_artist_title(artist: Any, title: Any) -> tuple[str, str] | None:
    a = _norm_token(artist)
    t = _norm_token(title)
    if not t:
        return None
    return (a, t)


def extract_owner_audio(item: Any) -> tuple[int, int] | None:
    """Return `(owner_id, audio_id)` for VK tracks from a row dict, Track or QueueItem."""
    if isinstance(item, dict):
        oid = item.get("owner_id")
        aid = item.get("audio_id")
        raw_id = item.get("id") or item.get("track_id")
    else:
        oid = getattr(item, "owner_id", None)
        aid = getattr(item, "audio_id", None)
        raw_id = getattr(item, "track_id", None) or getattr(item, "id", None)

    if oid is not None and aid is not None:
        try:
            oi, ai = int(oid), int(aid)
            if oi != 0 and ai != 0 and not str(raw_id or "").startswith("local:"):
                return (oi, ai)
        except (TypeError, ValueError):
            pass

    if raw_id and not str(raw_id).startswith("local:"):
        parts = str(raw_id).split("_")
        if len(parts) == 2:
            try:
                return (int(parts[0]), int(parts[1]))
            except ValueError:
                return None
    return None


def stable_track_key(item: Any) -> str | None:
    """Stable `owner_id_audio_id` key (or `local:...` id when not a VK audio)."""
    pair = extract_owner_audio(item)
    if pair is not None:
        return f"{pair[0]}_{pair[1]}"
    raw_id = item.get("id") if isinstance(item, dict) else (getattr(item, "track_id", None) or getattr(item, "id", None))
    if raw_id:
        s = str(raw_id).strip()
        if s:
            return s
    return None


class LibraryService:
    def __init__(self, *, tracks_repo: TracksRepository, playlists_repo: PlaylistsRepository):
        self.tracks_repo = tracks_repo
        self.playlists_repo = playlists_repo
        self._pl_cache_lock = threading.Lock()
        self._pl_cache: list[dict] | None = None
        self._pl_cache_ts: float = 0.0

        self._mem_lock = threading.RLock()
        self._mem_loaded = False
        self._my_keys: set[str] = set()
        self._my_meta: dict[tuple[str, str], set[str]] = {}
        # Maps original `owner_id_audio_id` -> `(user_owner_id, added_audio_id)` returned by audio.add.
        self._vk_added_copies: dict[str, tuple[int, int]] = {}

    # ------------------------------------------------- «Моя музыка» membership

    def _ensure_membership_loaded(self) -> None:
        with self._mem_lock:
            if self._mem_loaded:
                return
            self.refresh_membership_from_db()

    def refresh_membership_from_db(self) -> None:
        try:
            rows = self.tracks_repo.list_library_identity_rows()
        except Exception:
            rows = []
        with self._mem_lock:
            self._my_keys.clear()
            self._my_meta.clear()
            for r in rows:
                self._index_row_locked(r)
            self._mem_loaded = True

    def _index_row_locked(self, item: Any) -> None:
        key = stable_track_key(item)
        if key:
            self._my_keys.add(key)
        artist = item.get("artist") if isinstance(item, dict) else getattr(item, "artist", "")
        title = item.get("title") if isinstance(item, dict) else getattr(item, "title", "")
        mk = normalize_artist_title(artist, title)
        if mk is not None:
            bucket = self._my_meta.setdefault(mk, set())
            bucket.add(key or f"{mk[0]}|{mk[1]}")

    def _unindex_row_locked(self, item: Any) -> None:
        key = stable_track_key(item)
        if key:
            self._my_keys.discard(key)
        artist = item.get("artist") if isinstance(item, dict) else getattr(item, "artist", "")
        title = item.get("title") if isinstance(item, dict) else getattr(item, "title", "")
        mk = normalize_artist_title(artist, title)
        if mk is not None and mk in self._my_meta:
            if key:
                self._my_meta[mk].discard(key)
            # When removing a track by user action, clear normalized match as well so
            # copies of the same song across search/recommendations/queue update cleanly.
            self._my_meta.pop(mk, None)

    def is_in_my_music(self, item: Any) -> bool:
        """Check whether `item` (row dict, Track or QueueItem) is in «Моя музыка».

        Matches first by stable `owner_id_audio_id`, then falls back to normalized
        `artist + title` (which also covers VK copies whose owner_id differs from
        the user's library copy or items missing owner/audio ids).
        """
        if item is None:
            return False
        self._ensure_membership_loaded()
        key = stable_track_key(item)
        artist = item.get("artist") if isinstance(item, dict) else getattr(item, "artist", "")
        title = item.get("title") if isinstance(item, dict) else getattr(item, "title", "")
        mk = normalize_artist_title(artist, title)
        with self._mem_lock:
            if key and key in self._my_keys:
                return True
            if mk is not None and bool(self._my_meta.get(mk)):
                return True
        return False

    def mark_in_my_music_optimistic(self, item: Any, in_library: bool) -> None:
        self._ensure_membership_loaded()
        with self._mem_lock:
            if in_library:
                self._index_row_locked(item)
            else:
                self._unindex_row_locked(item)

    def add_to_my_music(self, client: VKClient | None, row: dict) -> dict:
        """Add track to user's VK library (if connected) and persist `source='library'`."""
        self._ensure_membership_loaded()
        pair = extract_owner_audio(row)
        orig_key = stable_track_key(row)
        added_pair: tuple[int, int] | None = None

        # New track must appear at the very top of "Моя музыка" (like VK web).
        try:
            min_pos = self.tracks_repo.min_library_position()
            target_position = 0 if min_pos is None else int(min_pos) - 1
            self.tracks_repo.shift_library_positions(1)
            target_position = 0
        except Exception:
            target_position = 0

        if client is not None and pair is not None:
            call = getattr(client, "_call", None)
            if callable(call):
                params: dict[str, Any] = {"owner_id": pair[0], "audio_id": pair[1]}
                if row.get("access_key"):
                    params["access_key"] = row["access_key"]
                try:
                    resp = call("audio.add", params)
                    if isinstance(resp, int) and resp > 0:
                        uid = int(getattr(getattr(client, "session", None), "user_id", 0) or pair[0])
                        added_pair = (uid, int(resp))
                    elif isinstance(resp, dict) and resp.get("audio_id"):
                        uid = int(getattr(getattr(client, "session", None), "user_id", 0) or pair[0])
                        added_pair = (uid, int(resp["audio_id"]))
                except VkApiError as e:
                    # Token without audio write scope (or read-only token): fall back to local library mark.
                    if e.code not in (3, 7, 15, 27, 100, 201):
                        raise
                    log.info("audio.add недоступен для токена (code=%s), сохраняем локально: %s", e.code, e)

        # Ensure track row exists in SQLite with source='library'.
        track_id = str(row.get("id") or orig_key or "")
        now_ts = int(time.time())
        if track_id:
            if pair is not None:
                self.tracks_repo.upsert_vk_track(
                    track_id=track_id,
                    owner_id=pair[0],
                    audio_id=pair[1],
                    title=str(row.get("title") or "Без названия"),
                    artist=str(row.get("artist") or "Неизвестный исполнитель"),
                    duration_sec=int(row.get("duration_sec") or 0),
                    url=row.get("url"),
                    access_key=row.get("access_key"),
                    lyrics_id=row.get("lyrics_id"),
                    has_lyrics=bool(row.get("has_lyrics")),
                    cover_url=row.get("cover_url"),
                    is_available=bool(row.get("is_available", True)),
                    source="library",
                    date_added=int(row.get("date_added") or now_ts),
                    position=target_position,
                )
            else:
                self.tracks_repo.set_library_membership(track_id, True)
                self.tracks_repo.set_library_order({track_id: target_position})

        if added_pair is not None:
            new_id = f"{added_pair[0]}_{added_pair[1]}"
            self.tracks_repo.upsert_vk_track(
                track_id=new_id,
                owner_id=added_pair[0],
                audio_id=added_pair[1],
                title=str(row.get("title") or "Без названия"),
                artist=str(row.get("artist") or "Неизвестный исполнитель"),
                duration_sec=int(row.get("duration_sec") or 0),
                url=row.get("url"),
                access_key=row.get("access_key"),
                lyrics_id=row.get("lyrics_id"),
                has_lyrics=bool(row.get("has_lyrics")),
                cover_url=row.get("cover_url"),
                is_available=True,
                source="library",
                date_added=int(row.get("date_added") or now_ts),
                position=target_position,
            )

        with self._mem_lock:
            self._index_row_locked(row)
            if orig_key and added_pair is not None:
                self._vk_added_copies[orig_key] = added_pair
                self._my_keys.add(f"{added_pair[0]}_{added_pair[1]}")

        out = dict(row)
        out["source"] = "library"
        out["position"] = target_position
        out["date_added"] = int(row.get("date_added") or now_ts)
        return out

    def remove_from_my_music(self, client: VKClient | None, row: dict) -> bool:
        """Remove track from user's VK library (if owned/added) and clear `source='library'`."""
        self._ensure_membership_loaded()
        orig_key = stable_track_key(row)
        pair = extract_owner_audio(row)
        artist = str(row.get("artist") or "")
        title = str(row.get("title") or "")

        delete_target: tuple[int, int] | None = None
        user_id = int(getattr(getattr(client, "session", None), "user_id", 0) or 0) if client is not None else 0

        with self._mem_lock:
            if orig_key and orig_key in self._vk_added_copies:
                delete_target = self._vk_added_copies.pop(orig_key)
            elif pair is not None and (user_id == 0 or pair[0] == user_id):
                delete_target = pair
            elif user_id != 0:
                mk = normalize_artist_title(artist, title)
                for candidate_key in list(self._my_meta.get(mk, ()) if mk else ()):
                    c_pair = extract_owner_audio({"id": candidate_key})
                    if c_pair is not None and c_pair[0] == user_id:
                        delete_target = c_pair
                        break

        if client is not None and delete_target is not None and user_id != 0 and delete_target[0] == user_id:
            call = getattr(client, "_call", None)
            if callable(call):
                try:
                    call("audio.delete", {"owner_id": delete_target[0], "audio_id": delete_target[1]})
                except VkApiError as e:
                    if e.code not in (3, 7, 15, 27, 100, 201):
                        raise
                    log.info("audio.delete недоступен для токена (code=%s), снимаем отметку локально", e.code)

        track_id = str(row.get("id") or orig_key or "")
        if track_id and not track_id.startswith("local:"):
            self.tracks_repo.set_library_membership(track_id, False)
        if delete_target is not None:
            self.tracks_repo.set_library_membership(f"{delete_target[0]}_{delete_target[1]}", False)
        if artist or title:
            self.tracks_repo.set_library_membership_by_meta(artist, title, False)

        with self._mem_lock:
            self._unindex_row_locked(row)
            if delete_target is not None:
                self._my_keys.discard(f"{delete_target[0]}_{delete_target[1]}")
        return True

    def get_playlists_cached(self, client: VKClient, *, ttl_sec: float = 60.0, force: bool = False) -> list[dict]:
        """Fetch playlists once and share result between home showcase and Playlists tab.

        Runs in worker threads; lock serializes concurrent callers so only one
        audio.getPlaylists request hits VK, and the second caller reuses cache.
        """
        with self._pl_cache_lock:
            now = time.monotonic()
            if (
                not force
                and self._pl_cache is not None
                and (now - self._pl_cache_ts) < ttl_sec
            ):
                return [dict(r) for r in self._pl_cache]
            rows = self.load_playlists(client)
            self._pl_cache = [dict(r) for r in rows]
            self._pl_cache_ts = time.monotonic()
            return rows

    def load_my_music(self, client: VKClient, *, limit: int | None = None) -> list[dict]:
        tracks: list[Track] = []
        offset = 0
        page = 200
        max_pages = 25  # safety guard
        pages = 0
        seen_ids: set[str] = set()
        while pages < max_pages:
            batch = client.get_my_audios(offset=offset, count=page)
            pages += 1
            if not batch:
                log.info("audio.get вернул пустую страницу: page=%s offset=%s total=%s", pages, offset, len(tracks))
                break
            # Preserve VK order exactly: keep first occurrence by owner_id_audio_id.
            new_items = [t for t in batch if t.id not in seen_ids]
            log.info(
                "audio.get page=%s offset=%s got=%s new=%s total_before=%s",
                pages, offset, len(batch), len(new_items), len(tracks),
            )
            if not new_items:
                # API may ignore offset and return same first page repeatedly.
                break
            for t in new_items:
                seen_ids.add(t.id)
            tracks.extend(new_items)
            # Advance by requested page size/count returned to keep VK pagination stable.
            offset += len(batch)
            if limit and len(tracks) >= limit:
                tracks = tracks[:limit]
                break
            # Stop when VK returns less than requested page.
            if len(batch) < page:
                break
        log.info("Загрузка моей музыки завершена: tracks=%s pages=%s", len(tracks), pages)

        full_refresh = limit is None
        self._upsert_tracks(tracks, positions=({t.id: i for i, t in enumerate(tracks)} if full_refresh else None))
        if full_refresh:
            try:
                self.tracks_repo.set_library_order({t.id: i for i, t in enumerate(tracks)})
                # Tracks no longer present in VK "My music" should not keep stale library position.
                # Keep local files untouched; only clear VK library rows missing from the fresh full list.
                placeholders = ",".join("?" for _ in tracks) or "''"
                params: list[Any] = [t.id for t in tracks]
                self.tracks_repo.db.execute(
                    f"""
                    UPDATE tracks
                    SET position = NULL
                    WHERE source = 'library'
                      AND id NOT IN ({placeholders})
                    """,
                    tuple(params),
                )
            except Exception:
                log.debug("Не удалось обновить позиции 'Моей музыки'", exc_info=True)

        with self._mem_lock:
            for t in tracks:
                self._index_row_locked(t)
            self._mem_loaded = True
        return [self._track_to_row(t) for t in tracks]

    def search(self, client: VKClient, query: str, *, count: int = 50) -> list[dict]:
        tracks = client.search_tracks(query, count=count)
        self._upsert_tracks(tracks)
        return [self._track_to_row(t) for t in tracks]

    def invalidate_playlists_cache(self) -> None:
        """Forget the in-memory audio.getPlaylists cache (after follow/unfollow)."""
        with self._pl_cache_lock:
            self._pl_cache = None
            self._pl_cache_ts = 0.0

    def load_playlists(self, client: VKClient) -> list[dict]:
        playlists = client.get_playlists()
        payload: list[dict] = []
        result: list[dict] = []
        for position, p in enumerate(playlists):
            is_following = bool(getattr(p, "is_following", False))
            payload.append({
                "playlist_id": p.id,
                "owner_id": p.owner_id,
                "vk_playlist_id": p.playlist_id,
                "title": p.title,
                "description": p.description,
                "cover_url": p.cover_url,
                "track_count": p.track_count,
                "access_key": p.access_key,
                "kind": p.kind,
                "position": position,
                "is_following": is_following,
                "in_library": True,
                "owner_name": str(getattr(p, "owner_name", "") or ""),
                "owner_photo": getattr(p, "owner_photo", None),
                "author": str(getattr(p, "author", "") or ""),
                "genre": str(getattr(p, "genre", "") or ""),
                "year": getattr(p, "year", None),
                "plays": int(getattr(p, "plays", 0) or 0),
                "update_time": getattr(p, "updated_at", None),
                "original_owner_id": getattr(p, "original_owner_id", None),
                "original_playlist_id": getattr(p, "original_playlist_id", None),
                "original_access_key": getattr(p, "original_access_key", None),
                "followed_playlist_id": (p.playlist_id if is_following else None),
            })
            row = self._playlist_to_row(p)
            row["position"] = position
            row["in_library"] = True
            result.append(row)
        # Full VK response fetched successfully: batch upsert + stale cleanup in one transaction.
        self.playlists_repo.replace_all(payload)
        return result

    def load_playlist_tracks(self, client: VKClient, playlist: Playlist) -> list[dict]:
        tracks: list[Track] = []
        offset = 0
        page = 100
        pages = 0
        max_pages = 50
        seen_ids: set[str] = set()
        last_error: Exception | None = None
        try:
            while pages < max_pages:
                batch = client.get_playlist_tracks(playlist, offset=offset, count=page)
                pages += 1
                if not batch:
                    break
                new_items = [t for t in batch if t.id not in seen_ids]
                if not new_items:
                    break
                for t in new_items:
                    seen_ids.add(t.id)
                tracks.extend(new_items)
                offset += len(batch)
                if len(batch) > page:
                    # Client already fetched all pages internally (VKClient full loader).
                    break
                if len(batch) < page:
                    break
        except Exception as exc:
            last_error = exc
        if not tracks:
            cached = self.load_cached_playlist_tracks(playlist)
            if cached:
                log.info(
                    "VK playlist tracks: cached fallback owner_id=%s playlist_id=%s rows=%d",
                    playlist.owner_id, playlist.playlist_id, len(cached),
                )
                return cached
            if last_error is not None:
                raise last_error
            return []
        try:
            self._upsert_tracks(tracks)
            self._cache_playlist_tracks(playlist, tracks)
        except Exception:
            log.debug("Не удалось закэшировать треки плейлиста", exc_info=True)
        return [self._track_to_row(t) for t in tracks]

    def load_cached_playlist_tracks(self, playlist: Playlist) -> list[dict]:
        """Read cached (playlist_owner_id, playlist_id) -> tracks relation from SQLite."""
        keys: list[str] = []
        try:
            keys.append(str(playlist.id))
        except Exception:
            pass
        orig_owner = getattr(playlist, "original_owner_id", None)
        orig_pid = getattr(playlist, "original_playlist_id", None)
        if orig_owner not in (None, "") and orig_pid not in (None, ""):
            keys.append(f"{int(orig_owner)}_{int(orig_pid)}")
        for key in keys:
            try:
                rows = self.tracks_repo.db.query_all(
                    """
                    SELECT t.* FROM playlist_tracks pt
                    INNER JOIN tracks t ON t.id = pt.track_id
                    WHERE pt.playlist_id = ?
                    ORDER BY pt.position ASC
                    """,
                    (key,),
                )
            except Exception:
                rows = []
            if rows:
                return [dict(r) for r in rows]
        return []

    def _cache_playlist_tracks(self, playlist: Playlist, tracks: list[Track]) -> None:
        if not tracks:
            return
        track_ids = [t.id for t in tracks if getattr(t, "id", None)]
        if not track_ids:
            return
        top_id = str(playlist.id)
        self.playlists_repo.ensure_cached_playlist(
            playlist_id=top_id,
            owner_id=playlist.owner_id,
            vk_playlist_id=playlist.playlist_id,
            title=playlist.title,
            kind=getattr(playlist, "kind", "playlist") or "playlist",
            access_key=getattr(playlist, "access_key", None),
            track_count=len(track_ids),
            owner_name=str(getattr(playlist, "owner_name", "") or ""),
            author=str(getattr(playlist, "author", "") or ""),
            genre=str(getattr(playlist, "genre", "") or ""),
            year=getattr(playlist, "year", None),
            plays=int(getattr(playlist, "plays", 0) or 0),
            update_time=getattr(playlist, "updated_at", None),
            original_owner_id=getattr(playlist, "original_owner_id", None),
            original_playlist_id=getattr(playlist, "original_playlist_id", None),
            original_access_key=getattr(playlist, "original_access_key", None),
        )
        self.playlists_repo.replace_playlist_tracks(top_id, track_ids)
        orig_owner = getattr(playlist, "original_owner_id", None)
        orig_pid = getattr(playlist, "original_playlist_id", None)
        if orig_owner not in (None, "") and orig_pid not in (None, ""):
            orig_id = f"{int(orig_owner)}_{int(orig_pid)}"
            if orig_id != top_id:
                self.playlists_repo.ensure_cached_playlist(
                    playlist_id=orig_id,
                    owner_id=int(orig_owner),
                    vk_playlist_id=int(orig_pid),
                    title=playlist.title,
                    kind=getattr(playlist, "kind", "playlist") or "playlist",
                    access_key=getattr(playlist, "original_access_key", None),
                    track_count=len(track_ids),
                    owner_name=str(getattr(playlist, "owner_name", "") or ""),
                    author=str(getattr(playlist, "author", "") or ""),
                    genre=str(getattr(playlist, "genre", "") or ""),
                    year=getattr(playlist, "year", None),
                    plays=int(getattr(playlist, "plays", 0) or 0),
                    update_time=getattr(playlist, "updated_at", None),
                )
                self.playlists_repo.replace_playlist_tracks(orig_id, track_ids)

    def upsert_tracks(self, tracks: list[Track]) -> None:
        self._upsert_tracks(tracks)

    def _upsert_tracks(self, tracks: list[Track], *, positions: dict[str, int] | None = None) -> None:
        if not tracks:
            return
        payload = [
            {
                "track_id": t.id,
                "owner_id": t.owner_id,
                "audio_id": t.audio_id,
                "title": t.title,
                "artist": t.artist,
                "duration_sec": t.duration_sec,
                "url": t.url,
                "access_key": t.access_key,
                "lyrics_id": t.lyrics_id,
                "has_lyrics": t.has_lyrics,
                "cover_url": t.cover_url,
                "is_available": t.is_available,
                "source": t.source,
                "date_added": t.date_added,
                "position": (positions.get(t.id) if positions else None),
            }
            for t in tracks
        ]
        self.tracks_repo.upsert_vk_tracks(payload)

    @staticmethod
    def _track_to_row(t: Track) -> dict:
        return {
            "id": t.id,
            "owner_id": t.owner_id,
            "audio_id": t.audio_id,
            "title": t.title,
            "artist": t.artist,
            "duration_sec": t.duration_sec,
            "url": t.url,
            "access_key": t.access_key,
            "local_audio_path": None,
            "source": t.source,
            "cover_url": t.cover_url,
            "date_added": t.date_added,
        }

    @staticmethod
    def _playlist_to_row(p: Playlist) -> dict:
        return {
            "id": p.id,
            "owner_id": p.owner_id,
            "vk_playlist_id": p.playlist_id,
            "title": p.title,
            "description": p.description,
            "track_count": p.track_count,
            "access_key": p.access_key,
            "kind": p.kind,
            "cover_url": p.cover_url,
            "author": getattr(p, "author", ""),
            "genre": getattr(p, "genre", ""),
            "year": getattr(p, "year", None),
            "plays": getattr(p, "plays", 0),
            "updated_at": getattr(p, "updated_at", None),
            "is_following": bool(getattr(p, "is_following", False)),
            "in_library": getattr(p, "in_library", None),
            "owner_name": str(getattr(p, "owner_name", "") or ""),
            "owner_photo": getattr(p, "owner_photo", None),
            "original_owner_id": getattr(p, "original_owner_id", None),
            "original_playlist_id": getattr(p, "original_playlist_id", None),
            "original_access_key": getattr(p, "original_access_key", None),
            "followed_playlist_id": getattr(p, "followed_playlist_id", None),
        }





