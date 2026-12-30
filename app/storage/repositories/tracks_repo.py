from __future__ import annotations

import hashlib

from app.storage.db import Database

_UPSERT_VK_TRACK_SQL = """
    INSERT INTO tracks (
        id, owner_id, audio_id, title, artist, duration_sec, url, access_key,
        lyrics_id, has_lyrics, cover_url, is_available, source, date_added, position
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
        title = excluded.title,
        artist = excluded.artist,
        duration_sec = excluded.duration_sec,
        url = excluded.url,
        access_key = excluded.access_key,
        lyrics_id = excluded.lyrics_id,
        has_lyrics = excluded.has_lyrics,
        cover_url = COALESCE(excluded.cover_url, tracks.cover_url),
        is_available = excluded.is_available,
        source = CASE
            WHEN excluded.source IN ('library', 'local') THEN excluded.source
            WHEN tracks.source IN ('library', 'local') THEN tracks.source
            ELSE COALESCE(excluded.source, tracks.source)
        END,
        date_added = COALESCE(excluded.date_added, tracks.date_added),
        position = CASE
            WHEN excluded.position IS NOT NULL THEN excluded.position
            WHEN excluded.source = 'library' THEN tracks.position
            ELSE tracks.position
        END,
        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
"""


class TracksRepository:
    def __init__(self, db: Database):
        self.db = db

    def upsert_local_track(self, *, track_id: str, title: str, artist: str, duration_sec: int,
                           local_audio_path: str) -> None:
        # Local files have no VK owner/audio ids, but the table has UNIQUE(owner_id, audio_id).
        # Derive stable negative ids from the path hash so multiple local files don't collide.
        digest = hashlib.sha256(track_id.encode("utf-8")).digest()
        owner_id = -int.from_bytes(digest[:4], "big") - 1
        audio_id = int.from_bytes(digest[4:8], "big")
        self.db.execute(
            """
            INSERT INTO tracks (
                id, owner_id, audio_id, title, artist, duration_sec, local_audio_path, source, is_available
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'local', 1)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                artist = excluded.artist,
                duration_sec = excluded.duration_sec,
                local_audio_path = excluded.local_audio_path,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            """,
            (track_id, owner_id, audio_id, title, artist, duration_sec, local_audio_path),
        )

    @staticmethod
    def _vk_track_params(*, track_id: str, owner_id: int, audio_id: int, title: str, artist: str,
                         duration_sec: int, url: str | None, access_key: str | None, lyrics_id: int | None,
                         has_lyrics: bool, cover_url: str | None, is_available: bool, source: str | None,
                         date_added: int | None = None, position: int | None = None) -> tuple:
        return (
            track_id, owner_id, audio_id, title, artist, duration_sec, url, access_key,
            lyrics_id, 1 if has_lyrics else 0, cover_url, 1 if is_available else 0, source,
            date_added, position,
        )

    def upsert_vk_track(self, *, track_id: str, owner_id: int, audio_id: int, title: str, artist: str,
                        duration_sec: int, url: str | None, access_key: str | None, lyrics_id: int | None,
                        has_lyrics: bool, cover_url: str | None, is_available: bool, source: str | None,
                        date_added: int | None = None, position: int | None = None) -> None:
        self.db.execute(
            _UPSERT_VK_TRACK_SQL,
            self._vk_track_params(
                track_id=track_id, owner_id=owner_id, audio_id=audio_id, title=title, artist=artist,
                duration_sec=duration_sec, url=url, access_key=access_key, lyrics_id=lyrics_id,
                has_lyrics=has_lyrics, cover_url=cover_url, is_available=is_available, source=source,
                date_added=date_added, position=position,
            ),
        )

    def upsert_vk_tracks(self, rows: list[dict]) -> None:
        """Batch upsert a whole page/list of VK tracks in a single transaction."""
        if not rows:
            return
        params = [self._vk_track_params(**row) for row in rows]
        with self.db.transaction() as conn:
            conn.executemany(_UPSERT_VK_TRACK_SQL, params)

    def get_by_ids(self, ids: list[str]) -> list[dict]:
        if not ids:
            return []
        by_id: dict[str, dict] = {}
        # Chunk to stay well below SQLite's bound-parameter limit even on legacy builds.
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in self.db.query_all(f"SELECT * FROM tracks WHERE id IN ({placeholders})", tuple(chunk)):
                by_id[row["id"]] = dict(row)
        return [by_id[i] for i in ids if i in by_id]

    def list_recent(self, limit: int = 200) -> list[dict]:
        rows = self.db.query_all(
            """
            SELECT * FROM tracks
            ORDER BY COALESCE(last_played_at, updated_at, created_at) DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(r) for r in rows]

    def list_my_music(self, limit: int = 10000) -> list[dict]:
        rows = self.db.query_all(
            """
            SELECT * FROM tracks
            WHERE source IN ('library', 'local')
            ORDER BY
                CASE WHEN position IS NULL THEN 1 ELSE 0 END ASC,
                position ASC,
                CASE WHEN date_added IS NULL THEN 1 ELSE 0 END ASC,
                date_added DESC,
                rowid DESC
            LIMIT ?
            """,
            (int(limit),),
        )
        return [dict(r) for r in rows]

    def set_library_order(self, positions_by_track_id: dict[str, int]) -> None:
        if not positions_by_track_id:
            return
        params = [(int(position), str(track_id)) for track_id, position in positions_by_track_id.items()]
        sql = """
            UPDATE tracks
            SET position = ?,
                source = CASE WHEN source IN ('library', 'local') THEN source ELSE 'library' END,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ?
        """
        with self.db.transaction() as conn:
            conn.executemany(sql, params)

    def shift_library_positions(self, delta: int = 1) -> None:
        self.db.execute(
            """
            UPDATE tracks
            SET position = position + ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE source IN ('library', 'local')
              AND position IS NOT NULL
            """,
            (int(delta),),
        )

    def min_library_position(self) -> int | None:
        row = self.db.query_one(
            """
            SELECT MIN(position) AS min_pos
            FROM tracks
            WHERE source IN ('library', 'local')
              AND position IS NOT NULL
            """
        )
        if row is None:
            return None
        value = row["min_pos"]
        return int(value) if value is not None else None

    def mark_played(self, track_id: str) -> None:
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE tracks
                SET last_played_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    play_count = play_count + 1,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (track_id,),
            )
            if cur.rowcount:
                try:
                    conn.execute(
                        "INSERT INTO listening_history (track_id) VALUES (?)",
                        (track_id,),
                    )
                except Exception:
                    # Legacy DBs without history table must never break playback.
                    pass

    def set_cached_path(self, track_id: str, local_audio_path: str, file_size_bytes: int) -> None:
        self.db.execute(
            """
            UPDATE tracks
            SET local_audio_path = ?,
                cached_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                file_size_bytes = ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ?
            """,
            (local_audio_path, int(file_size_bytes), track_id),
        )

    def clear_cached_path(self, track_id: str) -> None:
        self.db.execute(
            """
            UPDATE tracks
            SET local_audio_path = NULL,
                cached_at = NULL,
                file_size_bytes = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ?
            """,
            (track_id,),
        )

    def list_cached(self) -> list[dict]:
        rows = self.db.query_all(
            """
            SELECT id, local_audio_path, file_size_bytes, last_played_at, cached_at
            FROM tracks
            WHERE local_audio_path IS NOT NULL
            """
        )
        return [dict(r) for r in rows]

    def list_library_identity_rows(self) -> list[dict]:
        rows = self.db.query_all(
            """
            SELECT id, owner_id, audio_id, title, artist, source
            FROM tracks
            WHERE source IN ('library', 'local')
            """
        )
        return [dict(r) for r in rows]

    def set_library_membership(self, track_id: str, in_library: bool) -> None:
        new_source = "library" if in_library else "catalog"
        if in_library:
            self.db.execute(
                """
                UPDATE tracks
                SET source = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (new_source, str(track_id)),
            )
        else:
            self.db.execute(
                """
                UPDATE tracks
                SET source = ?,
                    position = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ?
                """,
                (new_source, str(track_id)),
            )

    def set_library_membership_by_meta(self, artist: str, title: str, in_library: bool) -> None:
        new_source = "library" if in_library else "catalog"
        if in_library:
            self.db.execute(
                """
                UPDATE tracks
                SET source = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE lower(trim(artist)) = lower(trim(?))
                  AND lower(trim(title)) = lower(trim(?))
                  AND (? = 1 OR source = 'library')
                """,
                (new_source, artist or "", title or "", 1),
            )
        else:
            self.db.execute(
                """
                UPDATE tracks
                SET source = ?,
                    position = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE lower(trim(artist)) = lower(trim(?))
                  AND lower(trim(title)) = lower(trim(?))
                  AND (? = 1 OR source = 'library')
                """,
                (new_source, artist or "", title or "", 0),
            )
