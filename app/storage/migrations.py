from __future__ import annotations

from app.storage.db import Database

MIGRATIONS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );

    CREATE TABLE IF NOT EXISTS tracks (
        id TEXT PRIMARY KEY,
        owner_id INTEGER NOT NULL DEFAULT 0,
        audio_id INTEGER NOT NULL DEFAULT 0,
        title TEXT NOT NULL,
        artist TEXT NOT NULL,
        duration_sec INTEGER NOT NULL DEFAULT 0,
        url TEXT,
        access_key TEXT,
        lyrics_id INTEGER,
        has_lyrics INTEGER NOT NULL DEFAULT 0,
        cover_url TEXT,
        cover_path TEXT,
        local_audio_path TEXT,
        cached_at TEXT,
        file_size_bytes INTEGER,
        last_played_at TEXT,
        play_count INTEGER NOT NULL DEFAULT 0,
        is_available INTEGER NOT NULL DEFAULT 1,
        source TEXT,
        raw_json TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE(owner_id, audio_id)
    );
    CREATE INDEX IF NOT EXISTS idx_tracks_last_played ON tracks(last_played_at);
    CREATE INDEX IF NOT EXISTS idx_tracks_cached ON tracks(cached_at) WHERE local_audio_path IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_tracks_artist_title ON tracks(artist COLLATE NOCASE, title COLLATE NOCASE);

    CREATE TABLE IF NOT EXISTS playlists (
        id TEXT PRIMARY KEY,
        owner_id INTEGER,
        vk_playlist_id INTEGER,
        title TEXT NOT NULL,
        description TEXT,
        cover_url TEXT,
        cover_path TEXT,
        track_count INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL DEFAULT 'owned',
        is_offline INTEGER NOT NULL DEFAULT 0,
        access_key TEXT,
        synced_at TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );

    CREATE TABLE IF NOT EXISTS playlist_tracks (
        playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
        track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
        position INTEGER NOT NULL,
        added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (playlist_id, track_id)
    );
    CREATE INDEX IF NOT EXISTS idx_playlist_tracks_order ON playlist_tracks(playlist_id, position);

    CREATE TABLE IF NOT EXISTS listening_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
        played_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        position_ms INTEGER NOT NULL DEFAULT 0,
        completed INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_history_played_at ON listening_history(played_at DESC);
    CREATE INDEX IF NOT EXISTS idx_history_track ON listening_history(track_id);

    CREATE TABLE IF NOT EXISTS playback_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        current_track_id TEXT REFERENCES tracks(id) ON DELETE SET NULL,
        position_ms INTEGER NOT NULL DEFAULT 0,
        volume INTEGER NOT NULL DEFAULT 80,
        shuffle_enabled INTEGER NOT NULL DEFAULT 0,
        repeat_mode TEXT NOT NULL DEFAULT 'off',
        queue_track_ids_json TEXT NOT NULL DEFAULT '[]',
        queue_index INTEGER NOT NULL DEFAULT -1,
        context_kind TEXT,
        context_id TEXT,
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    INSERT OR IGNORE INTO playback_state (id) VALUES (1);

    CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS lyrics_cache (
        track_id TEXT PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
        text TEXT NOT NULL DEFAULT '',
        timestamps_json TEXT NOT NULL DEFAULT '[]',
        language TEXT,
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
    CREATE INDEX IF NOT EXISTS idx_playlists_kind ON playlists(kind);
    CREATE INDEX IF NOT EXISTS idx_tracks_source ON tracks(source);
    """,
    """
    ALTER TABLE tracks ADD COLUMN date_added INTEGER;
    """,
    """
    ALTER TABLE tracks ADD COLUMN position INTEGER;
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tracks_library_order
        ON tracks(source, position ASC, date_added DESC, rowid DESC);
    """,
    # v6: playlists.position (order exactly as VK returns audio.getPlaylists)
    """
    SELECT 1;
    """,
    # v7: playlist membership flags + VK metadata (owner, follows, album info)
    """
    SELECT 1;
    """,
    # v8: query/sort indexes for library lists and playlist membership
    """
    SELECT 1;
    """,
]


def _column_names(conn, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _table_exists(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _ensure_playlist_columns(conn) -> None:
    """Idempotently add playlist/album identifiers on legacy and v8 databases."""
    if not _table_exists(conn, "playlists"):
        return
    cols = _column_names(conn, "playlists")
    for name, decl in (
        ("access_key", "TEXT"),
        ("original_owner_id", "INTEGER"),
        ("original_playlist_id", "INTEGER"),
        ("original_access_key", "TEXT"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE playlists ADD COLUMN {name} {decl}")
            cols.add(name)


def _apply_migration(conn, version: int, sql: str) -> None:
    # Idempotent safeguards for fresh/legacy DBs where columns/indexes may already exist.
    if version == 3:
        cols = _column_names(conn, "tracks")
        if "date_added" not in cols:
            conn.execute("ALTER TABLE tracks ADD COLUMN date_added INTEGER")
        return
    if version == 4:
        cols = _column_names(conn, "tracks")
        if "position" not in cols:
            conn.execute("ALTER TABLE tracks ADD COLUMN position INTEGER")
        return
    if version == 5:
        cols = _column_names(conn, "tracks")
        if "position" in cols and "date_added" in cols:
            try:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_tracks_library_order
                        ON tracks(source, position ASC, date_added DESC, rowid DESC)
                    """
                )
            except Exception:
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_tracks_library_order
                        ON tracks(source, position ASC, date_added DESC)
                    """
                )
        return
    if version == 6:
        cols = _column_names(conn, "playlists")
        if "position" not in cols:
            conn.execute("ALTER TABLE playlists ADD COLUMN position INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_playlists_position ON playlists(position ASC)"
        )
        return
    if version == 7:
        cols = _column_names(conn, "playlists")
        additions = (
            ("is_following", "INTEGER NOT NULL DEFAULT 0"),
            ("in_library", "INTEGER NOT NULL DEFAULT 0"),
            ("owner_name", "TEXT NOT NULL DEFAULT ''"),
            ("owner_photo", "TEXT"),
            ("author", "TEXT NOT NULL DEFAULT ''"),
            ("genre", "TEXT NOT NULL DEFAULT ''"),
            ("year", "INTEGER"),
            ("plays", "INTEGER NOT NULL DEFAULT 0"),
            ("update_time", "INTEGER"),
            ("original_owner_id", "INTEGER"),
            ("original_playlist_id", "INTEGER"),
            ("original_access_key", "TEXT"),
            ("followed_playlist_id", "INTEGER"),
        )
        for name, decl in additions:
            if name not in cols:
                conn.execute(f"ALTER TABLE playlists ADD COLUMN {name} {decl}")
        # Rows synced before v7 came from audio.getPlaylists for the current user:
        # they are own/followed playlists, i.e. already in the user's library.
        cols = _column_names(conn, "playlists")
        if "in_library" in cols:
            conn.execute("UPDATE playlists SET in_library = 1 WHERE in_library = 0")
        return
    if version == 8:
        # Library filter/sort (source ≈ in_library for tracks) + playlist membership.
        if _table_exists(conn, "tracks"):
            cols = _column_names(conn, "tracks")
            if {"source", "position", "date_added"}.issubset(cols):
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tracks_source_position_date "
                    "ON tracks(source, position, date_added DESC)"
                )
            if {"source", "date_added"}.issubset(cols):
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tracks_source_date_added "
                    "ON tracks(source, date_added DESC)"
                )
            if "date_added" in cols:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tracks_date_added ON tracks(date_added DESC)"
                )
        if _table_exists(conn, "playlists"):
            cols = _column_names(conn, "playlists")
            if {"in_library", "position"}.issubset(cols):
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_playlists_library_position "
                    "ON playlists(in_library, position)"
                )
        return
    conn.executescript(sql)


def apply_migrations(db: Database) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
        """
    )
    rows = db.query_all("SELECT version FROM schema_migrations ORDER BY version")
    applied = {int(r["version"]) for r in rows}

    for version, sql in enumerate(MIGRATIONS, start=1):
        if version in applied:
            continue
        with db.transaction() as conn:
            _apply_migration(conn, version, sql)
            conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (version,))
    # Safe schema evolution without bumping the historical max version: existing
    # v8 databases still receive playlist access_key/original_access_key columns.
    with db.transaction() as conn:
        _ensure_playlist_columns(conn)
