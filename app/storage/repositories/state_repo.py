from __future__ import annotations

import json
from dataclasses import dataclass

from app.storage.db import Database


@dataclass
class PlaybackState:
    current_track_id: str | None
    position_ms: int
    volume: int
    shuffle_enabled: bool
    repeat_mode: str
    queue_track_ids: list[str]
    queue_index: int
    context_kind: str | None = None
    context_id: str | None = None


class StateRepository:
    def __init__(self, db: Database):
        self.db = db

    def get_playback_state(self) -> PlaybackState:
        row = self.db.query_one("SELECT * FROM playback_state WHERE id = 1")
        assert row is not None
        volume_raw = row["volume"]
        queue_index_raw = row["queue_index"]
        return PlaybackState(
            current_track_id=row["current_track_id"],
            position_ms=int(row["position_ms"] or 0),
            volume=80 if volume_raw is None else int(volume_raw),
            shuffle_enabled=bool(row["shuffle_enabled"]),
            repeat_mode=row["repeat_mode"] or "off",
            queue_track_ids=json.loads(row["queue_track_ids_json"] or "[]"),
            queue_index=-1 if queue_index_raw is None else int(queue_index_raw),
            context_kind=(row["context_kind"] if "context_kind" in row.keys() else None),
            context_id=(row["context_id"] if "context_id" in row.keys() else None),
        )

    # ------------------------------------------------------------ app_settings

    def get_app_setting(self, key: str, default=None):
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except Exception:
            return default

    def set_app_setting(self, key: str, value) -> None:
        self.db.execute(
            """
            INSERT INTO app_settings (key, value_json, updated_at)
            VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (str(key), json.dumps(value, ensure_ascii=False)),
        )

    def get_mix_settings(self) -> dict:
        """Persisted VK Mix filter selection: mood / familiarity / language (None = any)."""
        raw = self.get_app_setting("mix_settings", {})
        if not isinstance(raw, dict):
            raw = {}
        out: dict[str, str | None] = {}
        for key in ("mood", "familiarity", "language"):
            value = raw.get(key)
            out[key] = str(value).strip() if isinstance(value, str) and value.strip() else None
        return out

    def save_mix_settings(self, settings: dict | None) -> None:
        settings = settings if isinstance(settings, dict) else {}
        payload: dict[str, str | None] = {}
        for key in ("mood", "familiarity", "language"):
            value = settings.get(key)
            payload[key] = str(value).strip() if isinstance(value, str) and value.strip() else None
        self.set_app_setting("mix_settings", payload)

    def save_playback_state(self, state: PlaybackState) -> None:
        self.db.execute(
            """
            UPDATE playback_state
            SET current_track_id = ?,
                position_ms = ?,
                volume = ?,
                shuffle_enabled = ?,
                repeat_mode = ?,
                queue_track_ids_json = ?,
                queue_index = ?,
                context_kind = ?,
                context_id = ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = 1
            """,
            (
                state.current_track_id,
                max(0, int(state.position_ms)),
                max(0, min(100, int(state.volume))),
                1 if state.shuffle_enabled else 0,
                state.repeat_mode,
                json.dumps(state.queue_track_ids, ensure_ascii=False),
                int(state.queue_index),
                state.context_kind,
                state.context_id,
            ),
        )
