from __future__ import annotations

from typing import Any

from .models import Lyrics, Playlist, Track


def _pick_cover(item: dict[str, Any]) -> str | None:
    album = item.get("album") or {}
    thumb = album.get("thumb") or {}
    # common VK keys; pick largest-ish known
    for k in ("photo_1200", "photo_600", "photo_300", "photo_270", "photo_135", "photo_68"):
        v = thumb.get(k)
        if v:
            return str(v)
    return None


def parse_track(item: dict[str, Any], *, source: str = "library") -> Track | None:
    try:
        owner_id = int(item.get("owner_id"))
        audio_id = int(item.get("id") or item.get("audio_id"))
    except Exception:
        return None
    url = item.get("url") or None
    if isinstance(url, str):
        url = url.strip() or None
    date_raw = item.get("date")
    date_added: int | None = None
    if date_raw is not None:
        try:
            date_added = int(date_raw)
        except Exception:
            date_added = None
    return Track(
        owner_id=owner_id,
        audio_id=audio_id,
        title=str(item.get("title") or "Untitled"),
        artist=str(item.get("artist") or "Unknown artist"),
        duration_sec=int(item.get("duration") or 0),
        url=url,
        access_key=item.get("access_key") or None,
        lyrics_id=item.get("lyrics_id"),
        has_lyrics=bool(item.get("lyrics_id")),
        cover_url=_pick_cover(item),
        album_id=(item.get("album") or {}).get("id"),
        genre_id=item.get("genre_id"),
        date_added=date_added,
        is_available=not bool(item.get("is_hq") is False and url is None and item.get("content_restricted")),
        source=source,  # type: ignore[arg-type]
    )


def parse_tracks(items: list[dict[str, Any]], *, source: str = "library") -> list[Track]:
    out: list[Track] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        t = parse_track(item, source=source)
        if t:
            out.append(t)
    return out


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return default


def _int_or_none(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_original(item: dict[str, Any]) -> tuple[int | None, int | None, str | None]:
    original = item.get("original")
    if not isinstance(original, dict):
        return None, None, None
    return (
        _int_or_none(original.get("owner_id")),
        _int_or_none(original.get("playlist_id") or original.get("id")),
        _clean_opt_str(original.get("access_key")),
    )


def parse_playlist(item: dict[str, Any], *, kind: str = "owned") -> Playlist | None:
    try:
        owner_id = int(item.get("owner_id"))
        playlist_id = int(item.get("id") or item.get("playlist_id"))
    except Exception:
        return None
    photo = item.get("photo") or {}
    cover = None
    for k in ("photo_1200", "photo_600", "photo_300", "photo_270", "photo_135", "photo_68"):
        if photo.get(k):
            cover = str(photo[k])
            break
    genre_raw = item.get("genre") or item.get("genres") or ""
    if isinstance(genre_raw, dict):
        genre = str(genre_raw.get("name") or genre_raw.get("title") or "").strip()
    elif isinstance(genre_raw, (list, tuple)):
        parts = []
        for g in genre_raw:
            if isinstance(g, dict):
                g = g.get("name") or g.get("title") or ""
            if str(g).strip():
                parts.append(str(g).strip())
        genre = ", ".join(parts)
    else:
        genre = str(genre_raw or "").strip()
    year_val = item.get("year")
    try:
        year = int(year_val) if year_val not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    try:
        plays = int(item.get("plays") or item.get("play_count") or item.get("listens") or 0)
    except (TypeError, ValueError):
        plays = 0
    upd_val = item.get("update_time") or item.get("updated_at")
    try:
        updated_at = int(upd_val) if upd_val not in (None, "") else None
    except (TypeError, ValueError):
        updated_at = None

    album_type = str(item.get("album_type") or "").strip().lower()
    type_raw = item.get("type")
    is_album = str(type_raw) == "1" or album_type in ("main_only", "album", "single", "ep", "compilation")
    resolved_kind = "album" if (is_album and kind in ("owned", "playlist", "album")) else kind

    author = str(item.get("author") or item.get("artist") or "").strip()
    main_artists = item.get("main_artists")
    if isinstance(main_artists, list):
        names: list[str] = []
        for artist in main_artists:
            if isinstance(artist, dict):
                name = str(artist.get("name") or "").strip()
                if not name:
                    name = " ".join(
                        str(artist.get(k) or "").strip() for k in ("first_name", "last_name") if str(artist.get(k) or "").strip()
                    )
            else:
                name = str(artist or "").strip()
            if name:
                names.append(name)
        if names and (is_album or not author):
            author = ", ".join(names)

    is_following = _as_bool(item.get("is_following") if "is_following" in item else item.get("followed"), False)
    in_lib_raw = item.get("in_library", item.get("is_in_library"))
    in_library: bool | None
    if in_lib_raw is not None:
        in_library = _as_bool(in_lib_raw, False)
    elif is_following:
        in_library = True
    else:
        in_library = None

    original_owner_id, original_playlist_id, original_access_key = _parse_original(item)
    top_access_key = _clean_opt_str(item.get("access_key"))
    followed_playlist_id = None
    followed = item.get("followed")
    if isinstance(followed, dict):
        followed_playlist_id = _int_or_none(followed.get("playlist_id") or followed.get("id"))
    if is_following and followed_playlist_id is None:
        followed_playlist_id = playlist_id
    owner_name = str(item.get("owner_name") or item.get("owner_title") or "").strip()
    owner_photo = item.get("owner_photo") or item.get("owner_photo_url") or None
    return Playlist(
        owner_id=owner_id,
        playlist_id=playlist_id,
        title=str(item.get("title") or "Playlist"),
        description=str(item.get("description") or ""),
        cover_url=cover,
        track_count=int(item.get("count") or 0),
        access_key=top_access_key,
        kind=resolved_kind,  # type: ignore[arg-type]
        author=author,
        genre=genre,
        year=year,
        plays=plays,
        updated_at=updated_at,
        is_following=is_following,
        in_library=in_library,
        owner_name=owner_name,
        owner_photo=str(owner_photo) if owner_photo else None,
        original_owner_id=original_owner_id,
        original_playlist_id=original_playlist_id,
        original_access_key=original_access_key,
        followed_playlist_id=followed_playlist_id,
    )


def parse_playlists(items: list[dict[str, Any]], *, kind: str = "owned") -> list[Playlist]:
    out: list[Playlist] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        p = parse_playlist(item, kind=kind)
        if p:
            out.append(p)
    return out


def parse_lyrics(payload: dict[str, Any], *, track_id: str) -> Lyrics:
    # VK shapes vary; handle common cases defensively.
    text = ""
    timestamps: list[tuple[int, str]] = []
    lang = payload.get("language") if isinstance(payload, dict) else None
    if isinstance(payload, dict):
        if isinstance(payload.get("lyrics"), dict):
            inner = payload["lyrics"]
            text = str(inner.get("text") or "")
            # timestamps may be absent
            ts = inner.get("timestamps") or inner.get("lines")
            if isinstance(ts, list):
                for row in ts:
                    if isinstance(row, dict):
                        line = str(row.get("line") or row.get("text") or "")
                        begin = row.get("begin") or row.get("offset") or row.get("time")
                        if line:
                            try:
                                timestamps.append((int(begin or 0), line))
                            except Exception:
                                timestamps.append((0, line))
        elif isinstance(payload.get("text"), str):
            text = str(payload.get("text") or "")
    return Lyrics(track_id=track_id, text=text, timestamps=tuple(timestamps), language=str(lang) if lang else None)
