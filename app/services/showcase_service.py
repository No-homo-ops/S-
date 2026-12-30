"""Home showcase and VK Mix data builders (run in worker threads via run_task).

Uses only public VKClient methods plus optional, fully guarded catalog probes;
vk_client, PlayQueue and the audio engine are not modified here. Every collection
and mix batch has deterministic local fallbacks so cards are never empty and
«Слушать» always has tracks to play (even offline from local DB / cache).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import inspect
import json
import logging
import random
import re
from pathlib import Path
from typing import Any

from app.services.library_service import LibraryService
from app.storage.repositories.playlists_repo import PlaylistsRepository
from app.storage.repositories.tracks_repo import TracksRepository
from app.vk_client.models import Track
from app.vk_client.parsers import parse_playlists, parse_tracks

log = logging.getLogger(__name__)

MOODS = ("default", "joyful", "sad", "energetic", "calm", "love", "new")
MOOD_LABELS_LOOKUP = {
    "default": "По умолчанию",
    "joyful": "Радостно",
    "sad": "Грустно",
    "energetic": "Активно",
    "calm": "Спокойно",
    "love": "Любовь",
    "new": "Новинки",
}

MIX_FAMILIARITY_VALUES = ("familiar", "unfamiliar", "new")
MIX_LANGUAGE_VALUES = ("russian", "foreign", "instrumental")

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_OST_BEAT_RE = re.compile(r"(?<![a-z])(ost|beat)(?![a-z])")


class ShowcaseService:
    def __init__(
        self,
        *,
        tracks_repo: TracksRepository,
        playlists_repo: PlaylistsRepository,
        library_service: LibraryService,
    ) -> None:
        self.tracks_repo = tracks_repo
        self.playlists_repo = playlists_repo
        self.library_service = library_service
        self.last_mix_method: str = ""
        self.last_mix_track_count: int = 0
        self.last_mix_next_from: str | None = None

    # ------------------------------------------------------------------ local DB

    def load_local_snapshot(self) -> dict[str, list[dict]]:
        db = self.tracks_repo.db
        library = self.tracks_repo.list_recent(800)

        history_rows: list[dict] = []
        try:
            rows = db.query_all(
                """
                SELECT t.* FROM tracks t
                INNER JOIN (
                    SELECT track_id, MAX(id) AS max_id
                    FROM listening_history
                    GROUP BY track_id
                ) h ON t.id = h.track_id
                ORDER BY h.max_id DESC
                LIMIT 60
                """
            )
            history_rows = [dict(r) for r in rows]
        except Exception as e:
            log.debug("listening_history недоступна: %s", e)

        ts_rows = [
            dict(r)
            for r in db.query_all(
                "SELECT * FROM tracks WHERE last_played_at IS NOT NULL ORDER BY last_played_at DESC LIMIT 60"
            )
        ]
        recent = self._dedup_rows(history_rows + ts_rows)
        if len(recent) < 10:
            recent = self._top_up(recent, library, 10)

        top_played = [
            dict(r)
            for r in db.query_all(
                "SELECT * FROM tracks WHERE play_count > 0 ORDER BY play_count DESC, last_played_at DESC LIMIT 60"
            )
        ]

        cached_raw = [
            dict(r)
            for r in db.query_all(
                """
                SELECT * FROM tracks
                WHERE local_audio_path IS NOT NULL AND local_audio_path != ''
                ORDER BY COALESCE(last_played_at, updated_at) DESC
                LIMIT 300
                """
            )
        ]
        cached: list[dict] = []
        for r in cached_raw:
            p = r.get("local_audio_path")
            if p and Path(p).is_file():
                cached.append(r)
                if len(cached) >= 100:
                    break

        playlists = self.playlists_repo.list_all()
        new_local = self._top_up([], library, 30)

        return {
            "library": library,
            "recent": recent,
            "top_played": top_played,
            "cached": cached,
            "playlists": playlists,
            "new_local": new_local,
        }

    def merge_db(self, rows: list[dict] | None) -> list[dict]:
        rows = list(rows or [])
        if not rows:
            return []
        ids = [str(r["id"]) for r in rows if r.get("id")]
        merged: dict[str, dict] = {}
        for i in range(0, len(ids), 400):
            try:
                for r in self.tracks_repo.get_by_ids(ids[i:i + 400]):
                    merged[r["id"]] = dict(r)
            except Exception as e:
                log.debug("merge_db error: %s", e)
                break

        out: list[dict] = []
        seen: set[str] = set()
        for r in rows:
            rid = r.get("id")
            if not rid or rid in seen:
                continue
            seen.add(str(rid))
            base = merged.get(str(rid), {})
            item = dict(base)
            for k, v in r.items():
                if v is not None:
                    item[k] = v
            if base.get("local_audio_path"):
                item["local_audio_path"] = base["local_audio_path"]
            if base.get("cover_url") and not item.get("cover_url"):
                item["cover_url"] = base["cover_url"]
            item.setdefault("title", "Без названия")
            item.setdefault("artist", "Неизвестный исполнитель")
            item.setdefault("duration_sec", 0)
            out.append(item)
        return out

    @staticmethod
    def track_from_row(row: dict | None) -> Track | None:
        if not row:
            return None
        try:
            owner_id = int(row.get("owner_id"))
            audio_id = int(row.get("audio_id"))
        except Exception:
            tid = str(row.get("id") or "")
            parts = tid.split("_", 1)
            if len(parts) != 2:
                return None
            try:
                owner_id, audio_id = int(parts[0]), int(parts[1])
            except ValueError:
                return None
        if not owner_id or not audio_id:
            return None
        return Track(
            owner_id=owner_id,
            audio_id=audio_id,
            title=str(row.get("title") or ""),
            artist=str(row.get("artist") or ""),
            duration_sec=int(row.get("duration_sec") or 0),
            access_key=row.get("access_key"),
        )

    # ------------------------------------------------------------- remote fetches

    @staticmethod
    def _adapter_filter_kwargs(fn, filters: dict | None) -> dict:
        """Only pass mix filters to a vk_client adapter that explicitly accepts them."""
        if fn is None or not filters:
            return {}
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return {}
        params = sig.parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        out: dict[str, Any] = {}
        for key in ("mood", "familiarity", "language"):
            value = filters.get(key)
            if value in (None, "", "default"):
                continue
            if accepts_kwargs or key in params:
                out[key] = value
        return out

    def _safe_recommendations(
        self, client, *, count: int = 50, seed_track: Track | None = None,
        filters: dict | None = None,
    ) -> list[dict]:
        if client is None or not hasattr(client, "get_recommendations"):
            return []
        fn = client.get_recommendations
        kwargs: dict[str, Any] = {"seed_track": seed_track, "count": count}
        extra = self._adapter_filter_kwargs(fn, filters)
        try:
            try:
                tracks = fn(**kwargs, **extra) or []
            except TypeError:
                if not extra:
                    raise
                tracks = fn(**kwargs) or []
        except Exception as e:
            log.info(
                "VK: audio.getRecommendations недоступен (%s, code=%s)",
                type(e).__name__, getattr(e, "code", None),
            )
            return []
        rows = self._tracks_to_rows(tracks)
        log.info(
            "VK: audio.getRecommendations вернул %d треков (seed=%s)",
            len(rows), seed_track.id if seed_track is not None else "-",
        )
        return rows

    def _call_native_mix(
        self, client, *, mood: str, familiarity: str | None, language: str | None,
        count: int, next_from: str | None = None,
    ) -> tuple[list[dict], str, str | None]:
        """Call VKClient.get_stream_mix (or an adapter's same-named method)."""
        if client is None:
            return [], "", None
        fn = getattr(client, "get_stream_mix", None)
        if not callable(fn):
            return [], "", None
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            params, accepts_kwargs = {}, True
        desired: dict[str, Any] = {
            "mood": None if mood in (None, "", "default") else mood,
            "familiarity": familiarity,
            "language": language,
            "count": count,
        }
        if next_from is not None:
            desired["next_from"] = next_from
        kwargs: dict[str, Any] = {}
        for key, value in desired.items():
            if value is None or (key == "mood" and value == "default"):
                continue
            if accepts_kwargs or key in params:
                kwargs[key] = value
        try:
            res = fn(**kwargs)
        except TypeError:
            try:
                res = fn() if not params else fn(count=count)
            except Exception as e:
                log.info(
                    "VK Mix: get_stream_mix недоступен (%s, code=%s)",
                    type(e).__name__, getattr(e, "code", None),
                )
                return [], "", None
        except Exception as e:
            log.info(
                "VK Mix: get_stream_mix недоступен (%s, code=%s)",
                type(e).__name__, getattr(e, "code", None),
            )
            return [], "", None

        method = ""
        next_token: str | None = None
        if hasattr(res, "tracks"):
            raw_tracks = list(getattr(res, "tracks") or [])
            next_token = getattr(res, "next_from", None)
            method = str(getattr(res, "method", "") or "")
        elif isinstance(res, dict):
            raw_tracks = list(res.get("tracks") or res.get("items") or [])
            next_token = res.get("next_from")
            method = str(res.get("method") or "")
        else:
            raw_tracks = list(res or [])
        if not raw_tracks:
            return [], method, next_token
        if isinstance(raw_tracks[0], Track):
            rows = self._tracks_to_rows(raw_tracks)
        else:
            rows = self.merge_db([dict(x) for x in raw_tracks if isinstance(x, dict)])
        if rows and not method:
            method = "audio.getStreamMixAudios"
        return rows, method, (str(next_token) if next_token not in (None, "") else None)

    def _mix_fallback_recommendations(
        self, client, *, seed_track: Track | None = None,
        lib: list[dict] | None = None, filters: dict | None = None,
    ) -> list[dict]:
        """Honest fallback: real VK recommendations by user_id and target_audio.

        Never falls back to audio.search with mood/chip words.
        """
        if client is None or not hasattr(client, "get_recommendations"):
            return []
        rows: list[dict] = []
        general = self._safe_recommendations(client, count=50, seed_track=None, filters=filters)
        if general:
            log.info(
                "VK Mix fallback: метод audio.getRecommendations (user_id=%s) вернул %d треков",
                getattr(getattr(client, "session", None), "user_id", "-"), len(general),
            )
            rows = self._dedup_rows(rows + general)
        seed = seed_track
        if seed is None:
            for row in lib or []:
                candidate = self.track_from_row(row)
                if candidate is not None:
                    seed = candidate
                    break
        if seed is not None:
            seeded = self._safe_recommendations(client, count=50, seed_track=seed, filters=filters)
            if seeded:
                log.info(
                    "VK Mix fallback: метод audio.getRecommendations (target_audio=%s) вернул %d треков",
                    seed.id, len(seeded),
                )
                rows = self._dedup_rows(rows + seeded)
        if not rows:
            log.info("VK Mix fallback: audio.getRecommendations не вернул треков")
        return rows

    def _tracks_to_rows(self, tracks: list[Track]) -> list[dict]:
        tracks = [t for t in (tracks or []) if isinstance(t, Track) and t.is_available]
        if not tracks:
            return []
        try:
            self.library_service.upsert_tracks(tracks)
        except Exception as e:
            log.debug("upsert рекомендаций не удался: %s", e)
        rows = [self.library_service._track_to_row(t) for t in tracks]
        return self.merge_db(rows)

    # ------------------------------------------------------------------ showcases

    def load_local_home(self, local: dict | None = None) -> dict[str, list[dict]]:
        local = local or self.load_local_snapshot()
        collections = self._smart_collections(local, recommendations=[], client=None)
        recent_grid = self._top_up(list(local["recent"][:10]), local["library"], 10)
        new_grid = self._top_up(list(local["new_local"][:10]), local["library"], 10)
        return {
            "collections": collections,
            "playlists": self._playlist_rows_with_subtitle(local["playlists"]),
            "recent": recent_grid,
            "new_tracks": new_grid,
        }

    def load_remote_home(self, client, *, local: dict | None = None) -> dict[str, list[dict]]:
        local = local or self.load_local_snapshot()
        # 1. Playlists (also persists fresh cover_url into playlists table).
        playlists = local["playlists"]
        if client is not None:
            try:
                pl_rows = self.library_service.get_playlists_cached(client)
                if pl_rows:
                    playlists = pl_rows
            except Exception as e:
                log.info("audio.getPlaylists для витрины не удался: %s", e)

        # 2. Recommendations for grids and smart collections.
        recommendations = self._safe_recommendations(client, count=50)

        # Re-read library AFTER network fetches and recommendations upsert so a
        # concurrent initial audio.get sync cannot leave us with a 1-track snapshot.
        try:
            fresh_lib = self.tracks_repo.list_recent(800)
        except Exception:
            fresh_lib = []
        lib_pool = self._dedup_rows(fresh_lib + list(local.get("library") or []))
        local = dict(local, library=lib_pool)

        # 3. Collections: real VK collections/mixes if available + smart local ones.
        collections = self._vk_collections(client, playlists)
        smart = self._smart_collections(local, recommendations=recommendations, client=client)
        topup_pool = self._dedup_rows(lib_pool + recommendations)
        used_ids: set[str] = set()
        merged_cols: list[dict] = []
        for col in collections + smart:
            key = str(col.get("id"))
            if key in used_ids or not col.get("rows"):
                continue
            used_ids.add(key)
            col["rows"] = self._top_up(col["rows"], topup_pool, 20)
            col["rows"] = self.merge_db(col["rows"])
            if not col.get("cover_url"):
                col["cover_url"] = next((r.get("cover_url") for r in col["rows"] if r.get("cover_url")), None)
            merged_cols.append(col)
            if len(merged_cols) >= 8:
                break

        # 4. Two 2x5 grids (no textual audio.search by chip/mood words).
        recent_grid = self._top_up(list(local["recent"][:10]), topup_pool, 10)
        new_pool = self._dedup_rows(recommendations)
        new_grid = self._top_up(new_pool[:10], topup_pool, 10)

        return {
            "collections": merged_cols,
            "playlists": self._playlist_rows_with_subtitle(playlists),
            "recent": self.merge_db(recent_grid),
            "new_tracks": self.merge_db(new_grid),
        }

    def _vk_collections(self, client, playlists: list[dict]) -> list[dict]:
        """Real VK collections / mixes if the account/token exposes them."""
        out: list[dict] = []

        # VK-owned mix/system playlists from audio.getPlaylists.
        mix_like = [
            p for p in playlists
            if str(p.get("kind")) in ("mix", "system") or "микс" in str(p.get("title", "")).lower()
        ]
        for p in mix_like[:4]:
            rows = self._fetch_playlist_rows(client, p)
            if rows:
                out.append({
                    "id": f"vkpl_{p.get('id')}",
                    "title": str(p.get("title") or "Подборка VK"),
                    "subtitle": "Подборка VK",
                    "cover_url": p.get("cover_url"),
                    "rows": rows,
                    "playlist": p,
                })

        # Real VK catalog (catalog.getAudio): sections, audios and playlists.
        # No textual audio.search is used for collections.
        if client is not None and len(out) < 6 and not getattr(self, "_catalog_unavailable", False):
            resp = None
            try:
                get_catalog = getattr(client, "get_catalog_audio", None)
                if callable(get_catalog):
                    resp = get_catalog(need_blocks=True)
                else:
                    call = getattr(client, "_call", None)
                    if callable(call):
                        resp = call("catalog.getAudio", {"need_blocks": 1})
            except Exception as e:
                code = getattr(e, "code", None)
                if code in (3, 5, 7, 15, 27):
                    self._catalog_unavailable = True
                log.info("VK: catalog.getAudio недоступен для подборок (%s, code=%s)", type(e).__name__, code)
                resp = None
            if isinstance(resp, dict):
                self._parse_catalog_blocks(client, resp, out, limit=8)
        return out

    def _parse_catalog_blocks(self, client, resp: dict, out: list[dict], *, limit: int = 6) -> None:
        if not isinstance(resp, dict):
            return

        # 1. Real catalog.getAudio top-level audios (VK recommendations section).
        if len(out) < limit and isinstance(resp.get("audios"), list) and resp.get("audios"):
            tracks = parse_tracks([x for x in resp["audios"] if isinstance(x, dict)], source="mix")
            if tracks:
                self.library_service.upsert_tracks(tracks)
                rows = self.merge_db([self.library_service._track_to_row(t) for t in tracks])[:50]
                if rows:
                    out.append({
                        "id": "vkcatalog_audios",
                        "title": "VK Музыка для вас",
                        "subtitle": "Рекомендации VK",
                        "cover_url": rows[0].get("cover_url"),
                        "rows": rows,
                    })

        # 2. Real catalog.getAudio recommended playlists with embedded preview audios.
        if len(out) < limit and isinstance(resp.get("recommended_playlists"), list):
            for rec in resp["recommended_playlists"]:
                if len(out) >= limit or not isinstance(rec, dict):
                    break
                audios = rec.get("audios") or []
                if not isinstance(audios, list) or not audios:
                    continue
                tracks = parse_tracks([x for x in audios if isinstance(x, dict)], source="playlist")
                if not tracks:
                    continue
                self.library_service.upsert_tracks(tracks)
                rows = self.merge_db([self.library_service._track_to_row(t) for t in tracks])[:50]
                if not rows:
                    continue
                title = str(rec.get("title") or rec.get("subtitle") or "Плейлист VK")
                out.append({
                    "id": f"vkcatalog_rec_{rec.get('id') or len(out)}",
                    "title": title,
                    "subtitle": "Подборка VK",
                    "cover_url": rec.get("cover_url") or rows[0].get("cover_url"),
                    "rows": rows,
                })

        # 3. Real playlists from catalog.getAudio (skip empty / fetch failures).
        if len(out) < limit and isinstance(resp.get("playlists"), list):
            parsed_pls = parse_playlists([x for x in resp["playlists"] if isinstance(x, dict)], kind="album")
            for p in parsed_pls[:4]:
                if len(out) >= limit:
                    break
                p_row = self._playlist_payload_row(p)
                rows = self._fetch_playlist_rows(client, p_row)
                if not rows:
                    continue
                out.append({
                    "id": f"vkpl_{p.id}",
                    "title": p.title,
                    "subtitle": "Плейлист VK",
                    "cover_url": p.cover_url,
                    "rows": rows,
                    "playlist": p_row,
                })

        blocks = resp.get("blocks") or resp.get("items") or []
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if len(out) >= limit or not isinstance(block, dict):
                break
            title = str(block.get("title") or block.get("name") or "").strip()
            if not title:
                continue
            pl_items = block.get("playlists")
            if isinstance(pl_items, list) and pl_items:
                parsed = parse_playlists([x for x in pl_items if isinstance(x, dict)], kind="album")[:2]
                for p in parsed:
                    if len(out) >= limit:
                        break
                    p_row = self._playlist_payload_row(p)
                    rows = self._fetch_playlist_rows(client, p_row)
                    if rows:
                        out.append({
                            "id": f"vkpl_{p.id}",
                            "title": title if len(parsed) == 1 else p.title,
                            "subtitle": "VK Музыка",
                            "cover_url": p.cover_url,
                            "rows": rows,
                            "playlist": p_row,
                        })
                continue
            aud_items = block.get("audios") or block.get("tracks")
            if isinstance(aud_items, list) and aud_items:
                tracks = parse_tracks([x for x in aud_items if isinstance(x, dict)], source="mix")
                if tracks:
                    self.library_service.upsert_tracks(tracks)
                    rows = self.merge_db([self.library_service._track_to_row(t) for t in tracks])[:50]
                    if rows:
                        out.append({
                            "id": f"vkb_{hashlib.sha1(title.encode('utf-8')).hexdigest()[:10]}_{len(out)}",
                            "title": title,
                            "subtitle": "Подборка VK",
                            "cover_url": rows[0].get("cover_url"),
                            "rows": rows,
                        })

    def _fetch_playlist_rows(self, client, p: dict) -> list[dict]:
        if client is None:
            return []
        from app.vk_client.models import Playlist

        def _int_or_none(value):
            if value in (None, ""):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        try:
            pl = Playlist(
                owner_id=int(p.get("owner_id") or 0),
                playlist_id=int(p.get("vk_playlist_id") or p.get("playlist_id") or 0),
                title=str(p.get("title") or "Плейлист"),
                access_key=p.get("access_key"),
                kind=str(p.get("kind") or "owned"),
                track_count=int(p.get("track_count") or 0),
                original_owner_id=_int_or_none(p.get("original_owner_id")),
                original_playlist_id=_int_or_none(p.get("original_playlist_id")),
                original_access_key=p.get("original_access_key"),
            )
            tracks = client.get_playlist_tracks(pl, count=100)
            if not tracks:
                return []
            self.library_service.upsert_tracks(tracks)
            try:
                self.library_service._cache_playlist_tracks(pl, tracks)
            except Exception:
                pass
            return self.merge_db([self.library_service._track_to_row(t) for t in tracks])
        except Exception as e:
            log.debug("Не удалось загрузить треки подборки %s: %s", p.get("title"), e)
            return []

    @staticmethod
    def _playlist_payload_row(p) -> dict:
        """Playlist row with all VK metadata needed by the preview card."""
        return {
            "id": p.id,
            "owner_id": p.owner_id,
            "vk_playlist_id": p.playlist_id,
            "title": p.title,
            "description": getattr(p, "description", ""),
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
        }

    @staticmethod
    def _playlist_rows_with_subtitle(rows: list[dict]) -> list[dict]:
        out = []
        for p in rows or []:
            item = dict(p)
            count = int(item.get("track_count") or 0)
            item["subtitle"] = f"{count} треков" if count else "Плейлист VK"
            out.append(item)
        return out

    def _smart_collections(self, local: dict, *, recommendations: list[dict], client) -> list[dict]:
        # Fallback pool combines library and recommendations so collections stay
        # rich (target 20 tracks) even when local history or library is tiny.
        library = self._dedup_rows(list(local["library"]) + list(recommendations))
        base_pool = self._dedup_rows(list(local["cached"]) + list(library))
        seed_base = _dt.date.today().isoformat()

        # 1. Плейлист дня
        day_pool = list(base_pool)
        random.Random(seed_base).shuffle(day_pool)
        col_day = self._make_collection("smart_day", "Плейлист дня", "Подборка на сегодня", day_pool, library)

        # 2. Слушали недавно (topped up with library/recommendations if history is short)
        recent_pool = list(local["recent"])
        col_recent = self._make_collection(
            "smart_recent", "Слушали недавно", "Ваша история прослушиваний", recent_pool, library
        )

        # 3. Похоже на любимое
        seed_row = (local["top_played"] or local["recent"] or library or [None])[0]
        seed_track = self.track_from_row(seed_row)
        similar = self._safe_recommendations(client, count=45, seed_track=seed_track) if seed_track else []
        fav_artist = str((seed_row or {}).get("artist") or "").strip().lower()
        same_artist = [r for r in library if fav_artist and str(r.get("artist", "")).lower() == fav_artist and r not in similar]
        col_similar = self._make_collection(
            "smart_similar", "Похоже на любимое", "По вашим любимым трекам", similar + same_artist, library
        )

        # 4. Новинки для вас
        recent_ids = {r["id"] for r in local["recent"][:60]}
        new_recs = [r for r in recommendations if r["id"] not in recent_ids]
        shuffled_lib = list(library)
        random.Random(f"{seed_base}:new").shuffle(shuffled_lib)
        col_new = self._make_collection("smart_new", "Новинки для вас", "Свежие треки и рекомендации", new_recs, shuffled_lib)

        # 5. Открытия (artists outside top library artists when possible)
        top_artists: dict[str, int] = {}
        for r in library[:300]:
            a = str(r.get("artist") or "").strip().lower()
            if a:
                top_artists[a] = top_artists.get(a, 0) + 1
        familiar = {a for a, _ in sorted(top_artists.items(), key=lambda kv: -kv[1])[:25]}
        discoveries = [r for r in recommendations if str(r.get("artist") or "").lower() not in familiar]
        disc_fallback = self._top_up(
            [r for r in discoveries if str(r.get("artist") or "").lower() not in familiar], library, 25
        )
        if len(discoveries) < 15:
            random.Random(f"{seed_base}:disc").shuffle(disc_fallback)
            discoveries = disc_fallback
        col_disc = self._make_collection("smart_disc", "Открытия", "Новые исполнители для вас", discoveries, disc_fallback)

        out = [col_day, col_recent, col_similar, col_new, col_disc]
        # 6. Бонус — локальный кэш, только если в кэше реально что-то лежит.
        if local["cached"]:
            out.append(self._make_collection(
                "smart_cached", "Слушайте офлайн", "Треки из кэша", local["cached"], library
            ))

        # Guarantee non-empty rows on every card by topping up from the library.
        result = []
        for col in out:
            col["rows"] = self._top_up(col["rows"], library, 20)[:60]
            col["rows"] = self.merge_db(col["rows"])
            if col["rows"]:
                if not col.get("cover_url"):
                    col["cover_url"] = next((r.get("cover_url") for r in col["rows"] if r.get("cover_url")), None)
                result.append(col)
        return result

    def _make_collection(self, cid: str, title: str, subtitle: str, primary: list[dict], fallback: list[dict]) -> dict:
        rows = self._top_up(self._dedup_rows(list(primary)), fallback, 20)
        cover = next((r.get("cover_url") for r in rows if r.get("cover_url")), None)
        return {"id": cid, "title": title, "subtitle": subtitle, "cover_url": cover, "rows": rows[:60]}

    # ------------------------------------------------------------------ VK Mix

    def build_mix_batch(
        self,
        client,
        *,
        mood: str = "default",
        familiarity: str | None = None,
        language: str | None = None,
        library_rows: list[dict] | None = None,
        exclude_ids: set[str] | None = None,
        seed_track: Track | None = None,
        variant: int = 0,
        count: int = 40,
        next_from: str | None = None,
    ) -> list[dict]:
        mood = mood if mood in MOODS else "default"
        familiarity = familiarity if familiarity in MIX_FAMILIARITY_VALUES else None
        language = language if language in MIX_LANGUAGE_VALUES else None
        exclude_ids = set(exclude_ids or ())
        lib = list(library_rows or []) or self.tracks_repo.list_recent(500)
        filters = {
            "mood": None if mood == "default" else mood,
            "familiarity": familiarity,
            "language": language,
        }
        self.last_mix_method = ""
        self.last_mix_track_count = 0
        self.last_mix_next_from = next_from

        # 1) Native VK Mix stream (audio.getStreamMixAudios / audio.getStreamMix
        #    / catalog.getAudio). Filters go as VK system option ids from
        #    audio.getStreamMixSettings — never as textual audio.search queries.
        stream_pool: list[dict] = []
        if client is not None:
            if next_from is None and variant == 0 and hasattr(client, "reset_stream_mix"):
                try:
                    client.reset_stream_mix()
                except Exception:
                    pass
            native_rows, native_method, native_next = self._call_native_mix(
                client, mood=mood, familiarity=familiarity, language=language,
                count=max(12, int(count)), next_from=next_from,
            )
            if native_rows:
                native_method = native_method or "audio.getStreamMixAudios"
                self.last_mix_method = native_method
                self.last_mix_next_from = native_next
                self.last_mix_track_count = len(native_rows)
                stream_pool = self._dedup_rows(native_rows)
                log.info(
                    "VK Mix: нативный поток через %s — %d треков (mood=%s, familiarity=%s, language=%s, next_from=%s)",
                    native_method, len(native_rows), mood, familiarity or "-", language or "-", native_next or "-",
                )

        # 2) Honest fallback: real VK recommendations by user_id and target_audio
        #    from the user's recent/library tracks. No audio.search with chip labels.
        if not stream_pool:
            rec_rows = self._mix_fallback_recommendations(
                client, seed_track=seed_track, lib=lib, filters=filters
            )
            stream_pool = self._dedup_rows(rec_rows)
            if stream_pool:
                self.last_mix_method = "audio.getRecommendations"
                self.last_mix_track_count = len(stream_pool)
                log.info(
                    "VK Mix: fallback на audio.getRecommendations — %d треков (mood=%s, familiarity=%s, language=%s)",
                    len(stream_pool), mood, familiarity or "-", language or "-",
                )

        # Shuffle user tracks (for energetic mood prefer matching title hints first).
        rng = random.Random(f"{mood}:{familiarity}:{language}:{variant}:{random.random()}")
        user_shuffled = list(lib)
        rng.shuffle(user_shuffled)
        if mood == "energetic":
            hints = ("remix", "dance", "club", "house", "pop")
            user_shuffled.sort(
                key=lambda r: 0 if any(h in str(r.get("title", "")).lower() for h in hints) else 1
            )

        # Local ranking + soft filtering: strict matches first (familiarity AND
        # language), then nearest fallbacks so the stream is never empty.
        history_ids = self._history_ids()
        stream_ranked = self._rank_mix_rows(
            stream_pool, familiarity=familiarity, language=language, history_ids=history_ids
        )
        user_ranked = self._rank_mix_rows(
            user_shuffled, familiarity=familiarity, language=language, history_ids=history_ids
        )

        if familiarity == "familiar":
            user_ratio = 0.45
        elif familiarity == "unfamiliar":
            user_ratio = 0.15
        elif familiarity == "new":
            user_ratio = 0.25
        else:
            user_ratio = 0.35 if mood == "default" else 0.25

        # Filter out already queued / played tracks (owner_id_audio_id).
        def _fresh(pool: list[dict]) -> list[dict]:
            return [r for r in pool if str(r.get("id")) not in exclude_ids]

        s_fresh = _fresh(stream_ranked)
        u_fresh = _fresh(user_ranked)

        batch: list[dict] = []
        used: set[str] = set()

        def take_from(pool: list[dict], n: int) -> None:
            for r in pool:
                if len(batch) >= count or n <= 0:
                    break
                rid = r["id"]
                if rid in used:
                    continue
                used.add(rid)
                batch.append(r)
                n -= 1

        # Interleave stream items and user tracks so the mix feels personal.
        while len(batch) < count and (s_fresh or u_fresh):
            before = len(batch)
            take_from(s_fresh, max(1, round(count * (1.0 - user_ratio) / 8)))
            take_from(u_fresh, max(1, round(count * user_ratio / 8)))
            if len(batch) == before:
                break

        if len(batch) < min(count, 10):
            extra = [r for r in (user_ranked or lib) if str(r.get("id")) not in exclude_ids]
            rng.shuffle(extra)
            take_from(extra, count - len(batch))

        return self.merge_db(batch[:count])

    # ------------------------------------------------------------------ helpers

    # ------------------------------------------------------- mix filters / ranking

    def _history_ids(self) -> set[str]:
        try:
            rows = self.tracks_repo.db.query_all(
                "SELECT DISTINCT track_id FROM listening_history ORDER BY id DESC LIMIT 500"
            )
            return {str(r["track_id"]) for r in rows if r.get("track_id")}
        except Exception:
            return set()

    def _row_in_library(self, row: dict) -> bool:
        if "in_library" in row and row.get("in_library") is not None:
            return bool(row.get("in_library"))
        src = str(row.get("source") or "").lower()
        if src in ("library", "local"):
            return True
        try:
            return bool(self.library_service.is_in_my_music(row))
        except Exception:
            return False

    def _row_is_familiar(self, row: dict, history_ids: set[str] | None = None) -> bool:
        if self._row_in_library(row):
            return True
        if str(row.get("id") or "") in (history_ids or set()):
            return True
        try:
            if int(row.get("play_count") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
        return bool(row.get("last_played_at"))

    @staticmethod
    def _row_text(row: dict) -> str:
        return f"{row.get('artist') or ''} {row.get('title') or ''}".lower()

    @classmethod
    def _is_instrumental(cls, row: dict, text: str | None = None) -> bool:
        low = text if text is not None else cls._row_text(row)
        if any(marker in low for marker in ("instrumental", "минус", "instrument", "minus")):
            return True
        if _OST_BEAT_RE.search(low):
            return True
        if row.get("instrumental") is True:
            return True
        # Explicit bool False (Python bool, not the DB's 0/1 integer) marks a
        # known no-lyrics/instrumental track supplied by tools/tests.
        if row.get("has_lyrics") is False:
            return True
        return False

    def _matches_language(self, row: dict, language: str | None) -> bool:
        if not language:
            return True
        text = self._row_text(row)
        has_cyr = bool(_CYRILLIC_RE.search(text))
        has_lat = bool(_LATIN_RE.search(text))
        if language == "russian":
            return has_cyr
        if language == "foreign":
            return has_lat and not has_cyr
        if language == "instrumental":
            return self._is_instrumental(row, text)
        return True

    @staticmethod
    def _parse_timestamp(value) -> float:
        if value is None:
            return 0.0
        if isinstance(value, (int, float)):
            try:
                return float(value)
            except (TypeError, ValueError):
                return 0.0
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return 0.0
            try:
                if re.fullmatch(r"-?\d+(\.\d+)?", s):
                    return float(s)
            except ValueError:
                pass
            try:
                return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
        return 0.0

    @classmethod
    def _freshness_key(cls, row: dict) -> tuple[float, float]:
        ts = max(
            cls._parse_timestamp(row.get("date_added")),
            cls._parse_timestamp(row.get("updated_at")),
            cls._parse_timestamp(row.get("created_at")),
            cls._parse_timestamp(row.get("added_at")),
        )
        year = 0.0
        raw_year = row.get("year")
        if raw_year is None and row.get("raw_json"):
            raw = row.get("raw_json")
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except Exception:
                    raw = None
            if isinstance(raw, dict):
                raw_year = raw.get("year") or raw.get("release_year")
        if raw_year is not None:
            try:
                year = float(raw_year)
            except (TypeError, ValueError):
                year = 0.0
        return ts, year

    def _rank_mix_rows(
        self,
        rows: list[dict] | None,
        *,
        familiarity: str | None = None,
        language: str | None = None,
        history_ids: set[str] | None = None,
    ) -> list[dict]:
        """Strict matches first, then nearest fallbacks; never drops rows.

        - familiar: in_library / history / played first
        - unfamiliar: in_library == 0 first
        - new: newest date_added / year first (sorting, not a hard filter)
        - russian / foreign / instrumental: matching script/markers first
        """
        history_ids = history_ids or set()
        fam = familiarity if familiarity in MIX_FAMILIARITY_VALUES else None
        lang = language if language in MIX_LANGUAGE_VALUES else None
        items = list(enumerate(rows or []))

        def match_score(row: dict) -> int:
            score = 0
            if fam == "familiar":
                score += 2 if self._row_is_familiar(row, history_ids) else 0
            elif fam == "unfamiliar":
                score += 2 if not self._row_in_library(row) else 0
            elif fam == "new":
                score += 2  # sorting only
            if lang:
                score += 2 if self._matches_language(row, lang) else 0
            return score

        def within_key(item: tuple[int, dict]):
            idx, row = item
            fresh = self._freshness_key(row)
            if fam == "new":
                return (-fresh[0], -fresh[1], idx)
            if fam == "familiar":
                in_lib = self._row_in_library(row)
                played = self._row_is_familiar(row, history_ids)
                try:
                    play_count = int(row.get("play_count") or 0)
                except (TypeError, ValueError):
                    play_count = 0
                return (0 if in_lib else 1, 0 if played else 1, -play_count, -fresh[0], idx)
            if fam == "unfamiliar":
                in_lib = self._row_in_library(row)
                played = self._row_is_familiar(row, history_ids)
                return (1 if in_lib else 0, 1 if played else 0, -fresh[0], idx)
            return (idx,)

        max_score = (2 if fam else 0) + (2 if lang else 0)
        strict = [it for it in items if match_score(it[1]) == max_score]
        relaxed = [it for it in items if match_score(it[1]) < max_score]
        strict.sort(key=within_key)
        relaxed.sort(key=lambda it: (-match_score(it[1]), within_key(it)))
        ordered = [row for _, row in strict] + [row for _, row in relaxed]
        return self._dedup_rows(ordered)

    @staticmethod
    def _dedup_rows(rows: list[dict]) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()
        for r in rows or []:
            rid = r.get("id")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            out.append(dict(r))
        return out

    def _top_up(self, rows: list[dict], fallback: list[dict], target: int) -> list[dict]:
        out = self._dedup_rows(rows)
        if len(out) >= target:
            return out[:target]
        have = {r["id"] for r in out}
        for r in fallback or []:
            rid = r.get("id")
            if rid and rid not in have:
                have.add(rid)
                out.append(dict(r))
                if len(out) >= target:
                    break
        return out[:target]
