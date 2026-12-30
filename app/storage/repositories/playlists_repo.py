from __future__ import annotations

from app.storage.db import Database

_UPSERT_PLAYLIST_SQL = """
    INSERT INTO playlists (
        id, owner_id, vk_playlist_id, title, description, cover_url, track_count, kind,
        access_key, position, is_following, in_library, owner_name, owner_photo, author,
        genre, year, plays, update_time, original_owner_id, original_playlist_id,
        original_access_key, followed_playlist_id, synced_at
    )
    VALUES (
        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), COALESCE(?, 0), ?, ?, ?, ?, ?, ?, ?,
        ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now')
    )
    ON CONFLICT(id) DO UPDATE SET
        owner_id=excluded.owner_id,
        vk_playlist_id=excluded.vk_playlist_id,
        title=excluded.title,
        description=excluded.description,
        cover_url=COALESCE(excluded.cover_url, playlists.cover_url),
        track_count=excluded.track_count,
        kind=excluded.kind,
        access_key=COALESCE(excluded.access_key, playlists.access_key),
        position=COALESCE(excluded.position, playlists.position),
        is_following=CASE WHEN ? IS NULL THEN playlists.is_following ELSE excluded.is_following END,
        in_library=CASE WHEN ? IS NULL THEN playlists.in_library ELSE excluded.in_library END,
        owner_name=CASE WHEN excluded.owner_name <> '' THEN excluded.owner_name ELSE playlists.owner_name END,
        owner_photo=COALESCE(excluded.owner_photo, playlists.owner_photo),
        author=CASE WHEN excluded.author <> '' THEN excluded.author ELSE playlists.author END,
        genre=CASE WHEN excluded.genre <> '' THEN excluded.genre ELSE playlists.genre END,
        year=COALESCE(excluded.year, playlists.year),
        plays=CASE WHEN excluded.plays > 0 THEN excluded.plays ELSE playlists.plays END,
        update_time=COALESCE(excluded.update_time, playlists.update_time),
        original_owner_id=COALESCE(excluded.original_owner_id, playlists.original_owner_id),
        original_playlist_id=COALESCE(excluded.original_playlist_id, playlists.original_playlist_id),
        original_access_key=COALESCE(excluded.original_access_key, playlists.original_access_key),
        followed_playlist_id=COALESCE(excluded.followed_playlist_id, playlists.followed_playlist_id),
        synced_at=excluded.synced_at,
        updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
"""


class PlaylistsRepository:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _opt_bool(value: bool | None) -> int | None:
        return None if value is None else (1 if value else 0)

    @classmethod
    def _upsert_params(
        cls,
        *,
        playlist_id: str,
        owner_id: int | None,
        vk_playlist_id: int | None,
        title: str,
        description: str = "",
        cover_url: str | None = None,
        track_count: int = 0,
        access_key: str | None = None,
        kind: str = "owned",
        position: int | None = None,
        is_following: bool | None = None,
        in_library: bool | None = None,
        owner_name: str = "",
        owner_photo: str | None = None,
        author: str = "",
        genre: str = "",
        year: int | None = None,
        plays: int = 0,
        update_time: int | None = None,
        original_owner_id: int | None = None,
        original_playlist_id: int | None = None,
        original_access_key: str | None = None,
        followed_playlist_id: int | None = None,
    ) -> tuple:
        opt_following = cls._opt_bool(is_following)
        opt_library = cls._opt_bool(in_library)
        return (
            playlist_id,
            owner_id,
            vk_playlist_id,
            title,
            description,
            cover_url,
            track_count,
            kind,
            access_key,
            position,
            opt_following,
            opt_library,
            owner_name or "",
            owner_photo,
            author or "",
            genre or "",
            year,
            int(plays or 0),
            update_time,
            original_owner_id,
            original_playlist_id,
            original_access_key,
            followed_playlist_id,
            opt_following,
            opt_library,
        )

    def upsert(
        self,
        *,
        playlist_id: str,
        owner_id: int | None,
        vk_playlist_id: int | None,
        title: str,
        description: str = "",
        cover_url: str | None = None,
        track_count: int = 0,
        access_key: str | None = None,
        kind: str = "owned",
        position: int | None = None,
        is_following: bool | None = None,
        in_library: bool | None = None,
        owner_name: str = "",
        owner_photo: str | None = None,
        author: str = "",
        genre: str = "",
        year: int | None = None,
        plays: int = 0,
        update_time: int | None = None,
        original_owner_id: int | None = None,
        original_playlist_id: int | None = None,
        original_access_key: str | None = None,
        followed_playlist_id: int | None = None,
    ) -> None:
        self.db.execute(
            _UPSERT_PLAYLIST_SQL,
            self._upsert_params(
                playlist_id=playlist_id, owner_id=owner_id, vk_playlist_id=vk_playlist_id,
                title=title, description=description, cover_url=cover_url, track_count=track_count,
                access_key=access_key, kind=kind, position=position, is_following=is_following,
                in_library=in_library, owner_name=owner_name, owner_photo=owner_photo,
                author=author, genre=genre, year=year, plays=plays, update_time=update_time,
                original_owner_id=original_owner_id, original_playlist_id=original_playlist_id,
                original_access_key=original_access_key,
                followed_playlist_id=followed_playlist_id,
            ),
        )

    def ensure_cached_playlist(
        self,
        *,
        playlist_id: str,
        owner_id: int | None,
        vk_playlist_id: int | None,
        title: str,
        kind: str = "playlist",
        access_key: str | None = None,
        track_count: int = 0,
        owner_name: str = "",
        author: str = "",
        genre: str = "",
        year: int | None = None,
        plays: int = 0,
        update_time: int | None = None,
        original_owner_id: int | None = None,
        original_playlist_id: int | None = None,
        original_access_key: str | None = None,
    ) -> None:
        """Insert a foreign playlist/album cache stub with in_library=0 if absent.

        Existing rows (own/followed playlists) are never overwritten.
        """
        self.db.execute(
            """
            INSERT OR IGNORE INTO playlists (
                id, owner_id, vk_playlist_id, title, description, cover_url, track_count, kind,
                access_key, position, is_following, in_library, owner_name, owner_photo, author,
                genre, year, plays, update_time, original_owner_id, original_playlist_id,
                original_access_key, followed_playlist_id, synced_at
            ) VALUES (
                ?, ?, ?, ?, '', NULL, ?, ?, ?, NULL, 0, 0, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL,
                strftime('%Y-%m-%dT%H:%M:%fZ','now')
            )
            """,
            (
                str(playlist_id),
                owner_id,
                vk_playlist_id,
                title or "Плейлист",
                int(track_count or 0),
                kind or "playlist",
                access_key,
                owner_name or "",
                author or "",
                genre or "",
                year,
                int(plays or 0),
                update_time,
                original_owner_id,
                original_playlist_id,
                original_access_key,
            ),
        )

    def replace_playlist_tracks(self, playlist_id: str, track_ids: list[str]) -> None:
        """Cache ordered playlist/album track ids for fast offline/fallback reopen."""
        pid = str(playlist_id)
        clean: list[tuple[str, str, int]] = []
        seen: set[str] = set()
        for pos, tid in enumerate(track_ids or []):
            sid = str(tid or "").strip()
            if not sid or sid in seen:
                continue
            seen.add(sid)
            clean.append((pid, sid, pos))
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (pid,))
            if clean:
                conn.executemany(
                    "INSERT OR REPLACE INTO playlist_tracks (playlist_id, track_id, position) VALUES (?, ?, ?)",
                    clean,
                )

    def _has_playlist_tracks_table(self) -> bool:
        try:
            return self.db.query_one(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'playlist_tracks'"
            ) is not None
        except Exception:
            return False

    def replace_all(self, rows: list[dict]) -> None:
        """Sync a full playlist snapshot: batch upsert + stale-row delete, one transaction."""
        rows = list(rows or [])
        params = [self._upsert_params(**row) for row in rows]
        keep = [str(row["playlist_id"]) for row in rows]
        has_cached_tracks = self._has_playlist_tracks_table()
        with self.db.transaction() as conn:
            if params:
                conn.executemany(_UPSERT_PLAYLIST_SQL, params)
            if keep:
                placeholders = ",".join("?" for _ in keep)
                # Keep only foreign playlist/album cache stubs that actually have
                # cached playlist_tracks; ordinary stale library rows are removed.
                if has_cached_tracks:
                    conn.execute(
                        f"DELETE FROM playlists WHERE id NOT IN ({placeholders}) "
                        "AND (COALESCE(in_library, 0) != 0 OR NOT EXISTS ("
                        "SELECT 1 FROM playlist_tracks pt WHERE pt.playlist_id = playlists.id))",
                        tuple(keep),
                    )
                else:
                    conn.execute(
                        f"DELETE FROM playlists WHERE id NOT IN ({placeholders})",
                        tuple(keep),
                    )
            else:
                if has_cached_tracks:
                    conn.execute(
                        "DELETE FROM playlists WHERE COALESCE(in_library, 0) != 0 "
                        "OR NOT EXISTS (SELECT 1 FROM playlist_tracks pt WHERE pt.playlist_id = playlists.id)"
                    )
                else:
                    conn.execute("DELETE FROM playlists")

    def get(self, playlist_id: str) -> dict | None:
        row = self.db.query_one("SELECT * FROM playlists WHERE id = ?", (str(playlist_id),))
        return dict(row) if row is not None else None

    def list_all(self) -> list[dict]:
        rows = self.db.query_all(
            "SELECT * FROM playlists ORDER BY position ASC"
        )
        return [dict(r) for r in rows]

    def set_library_state(
        self,
        playlist_id: str,
        *,
        in_library: bool,
        is_following: bool | None = None,
        followed_playlist_id: int | None = None,
    ) -> None:
        """Persist membership after follow/unfollow (local flag for UI checks)."""
        self.db.execute(
            """
            UPDATE playlists
            SET in_library = ?,
                is_following = COALESCE(?, is_following),
                followed_playlist_id = COALESCE(?, followed_playlist_id),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE id = ?
            """,
            (
                1 if in_library else 0,
                None if is_following is None else (1 if is_following else 0),
                followed_playlist_id,
                str(playlist_id),
            ),
        )

    def find_followed_copy(self, *, source_owner_id: int, source_playlist_id: int) -> dict | None:
        """Find the user's local copy of a followed foreign playlist."""
        try:
            rows = self.db.query_all(
                """
                SELECT * FROM playlists
                WHERE original_owner_id = ? AND original_playlist_id = ?
                ORDER BY position ASC
                """,
                (int(source_owner_id), int(source_playlist_id)),
            )
        except Exception:
            return None
        dicts = [dict(r) for r in rows or []]
        for row in dicts:
            if int(row.get("in_library") or 0) == 1:
                return row
        return dicts[0] if dicts else None

    def is_in_library(
        self,
        *,
        owner_id: int | None,
        vk_playlist_id: int | None,
        current_user_id: int | None = None,
    ) -> bool:
        """True if playlist is own / followed copy / marked in_library in SQLite."""
        if owner_id is None:
            return False
        try:
            oid = int(owner_id)
        except (TypeError, ValueError):
            return False
        if current_user_id:
            try:
                if oid == int(current_user_id):
                    return True
            except (TypeError, ValueError):
                pass
        if vk_playlist_id is None:
            return False
        try:
            vid = int(vk_playlist_id)
        except (TypeError, ValueError):
            return False
        row = self.get(f"{oid}_{vid}")
        if row is not None and int(row.get("in_library") or 0) == 1:
            return True
        copy = self.find_followed_copy(source_owner_id=oid, source_playlist_id=vid)
        return bool(copy is not None and int(copy.get("in_library") or 0) == 1)

    def delete_missing(self, keep_ids: list[str]) -> None:
        """Remove stale playlists not present in the latest full VK response.

        Called only after a successful full audio.getPlaylists fetch: an empty
        keep list means the user's VK library currently has no playlists, so
        stale followed copies/own rows must be removed as well.
        """
        keep = [str(i) for i in (keep_ids or []) if str(i or "").strip()]
        has_cached_tracks = self._has_playlist_tracks_table()
        with self.db.transaction() as conn:
            if not keep:
                if has_cached_tracks:
                    conn.execute(
                        "DELETE FROM playlists WHERE COALESCE(in_library, 0) != 0 "
                        "OR NOT EXISTS (SELECT 1 FROM playlist_tracks pt WHERE pt.playlist_id = playlists.id)"
                    )
                else:
                    conn.execute("DELETE FROM playlists")
                return
            placeholders = ",".join("?" for _ in keep)
            if has_cached_tracks:
                conn.execute(
                    f"DELETE FROM playlists WHERE id NOT IN ({placeholders}) "
                    "AND (COALESCE(in_library, 0) != 0 OR NOT EXISTS ("
                    "SELECT 1 FROM playlist_tracks pt WHERE pt.playlist_id = playlists.id))",
                    tuple(keep),
                )
            else:
                conn.execute(
                    f"DELETE FROM playlists WHERE id NOT IN ({placeholders})",
                    tuple(keep),
                )
