"""10-band equalizer model, presets and mpv audio-filter chain builder."""
from __future__ import annotations

import hashlib
from typing import Iterable

EQ_FREQUENCIES: tuple[int, ...] = (31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)
EQ_FREQ_LABELS: tuple[str, ...] = ("31", "62", "125", "250", "500", "1k", "2k", "4k", "8k", "16k")
EQ_CHART_FREQ_LABELS: tuple[str, ...] = ("31", "64", "125", "250", "500", "1k", "2k", "4k", "8k", "16k")
EQ_BAND_COUNT = len(EQ_FREQUENCIES)
EQ_MIN_DB = -12
EQ_MAX_DB = 12
DEFAULT_PRESET_ID = "flat"
CUSTOM_PRESET_ID = "custom"
USER_PRESET_PREFIX = "user:"
# Display order for the compact preset chips in the embedded Settings card.
EQ_CHIP_PRESET_IDS: tuple[str, ...] = (
    "flat", "bass", "rock", "vocal", "pop", "electronic", "jazz", "classical",
)

EQ_PRESETS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("flat", (0, 0, 0, 0, 0, 0, 0, 0, 0, 0)),
    ("bass", (6, 5, 4, 2, 0, 0, 0, 0, 0, 0)),
    ("rock", (4, 3, 1, -1, -2, -1, 1, 3, 4, 4)),
    ("pop", (-1, 1, 3, 4, 3, 1, -1, -1, 1, 2)),
    ("vocal", (-2, -2, -1, 1, 4, 5, 4, 2, 0, -1)),
    ("electronic", (5, 4, 1, 0, -1, 1, 0, 2, 4, 5)),
    ("jazz", (3, 2, 1, 2, -1, -1, 0, 1, 2, 3)),
    ("classical", (4, 3, 2, 1, -1, -1, 0, 2, 3, 4)),
)
EQ_PRESET_MAP: dict[str, tuple[int, ...]] = dict(EQ_PRESETS)
EQ_PRESET_ORDER: tuple[str, ...] = tuple(pid for pid, _bands in EQ_PRESETS) + (CUSTOM_PRESET_ID,)


def normalize_gain(value: object) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        num = 0
    return max(EQ_MIN_DB, min(EQ_MAX_DB, num))


def normalize_bands(bands: Iterable[object] | None) -> list[int]:
    raw = list(bands) if bands is not None else []
    out = [normalize_gain(raw[i]) if i < len(raw) else 0 for i in range(EQ_BAND_COUNT)]
    return out


def is_user_preset(preset: object) -> bool:
    return str(preset or "").strip().lower().startswith(USER_PRESET_PREFIX)


def _clean_preset_name(name: object) -> str:
    return " ".join(str(name or "").split())[:24].strip()


def _new_user_preset_id(name: str, existing_ids: set[str]) -> str:
    base = USER_PRESET_PREFIX + hashlib.sha1(name.casefold().encode("utf-8")).hexdigest()[:8]
    candidate = base
    suffix = 2
    while candidate in existing_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def clone_user_presets(presets: Iterable[dict] | None) -> list[dict]:
    out: list[dict] = []
    for p in presets or []:
        if not isinstance(p, dict):
            continue
        out.append({
            "id": str(p.get("id") or ""),
            "name": str(p.get("name") or ""),
            "bands": normalize_bands(p.get("bands")),
        })
    return out


def normalize_user_presets(raw: object) -> list[dict]:
    """Normalize persisted user presets into ``[{id, name, bands[10]}]``."""
    if not raw:
        return []
    entries: list[object]
    if isinstance(raw, dict):
        entries = [raw]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        return []
    out: list[dict] = []
    used_ids: set[str] = set()
    used_names: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = _clean_preset_name(entry.get("name"))
        if not name or name.casefold() in used_names:
            continue
        pid = str(entry.get("id") or "").strip()
        if not pid.startswith(USER_PRESET_PREFIX) or pid in used_ids:
            pid = _new_user_preset_id(name, used_ids)
        used_ids.add(pid)
        used_names.add(name.casefold())
        out.append({"id": pid, "name": name, "bands": normalize_bands(entry.get("bands"))})
    return out


def user_preset_by_id(presets: Iterable[dict] | None, preset_id: object) -> dict | None:
    pid = str(preset_id or "")
    for p in presets or []:
        if isinstance(p, dict) and str(p.get("id") or "") == pid:
            return p
    return None


def upsert_user_preset(presets: Iterable[dict] | None, name: object, bands: Iterable[object] | None) -> tuple[list[dict], dict]:
    """Create a user preset or update the existing one with the same name."""
    updated = clone_user_presets(presets) if presets is not None else []
    clean_name = _clean_preset_name(name) or "Preset"
    existing = next((p for p in updated if p["name"].casefold() == clean_name.casefold()), None)
    normalized_bands = normalize_bands(bands)
    if existing is not None:
        existing["bands"] = normalized_bands
        return updated, {"id": existing["id"], "name": existing["name"], "bands": list(normalized_bands)}
    used_ids = {p["id"] for p in updated}
    pid = _new_user_preset_id(clean_name, used_ids)
    preset = {"id": pid, "name": clean_name, "bands": normalized_bands}
    updated.append(preset)
    return updated, {"id": pid, "name": clean_name, "bands": list(normalized_bands)}


def remove_user_preset(presets: Iterable[dict] | None, preset_id: object) -> list[dict]:
    pid = str(preset_id or "")
    return [p for p in clone_user_presets(presets) if p["id"] != pid]


def normalize_preset(
    preset: object,
    bands: Iterable[object] | None = None,
    *,
    user_presets: Iterable[dict] | None = None,
) -> str:
    pid = str(preset or "").strip().lower()
    if pid == CUSTOM_PRESET_ID:
        return CUSTOM_PRESET_ID
    if pid in EQ_PRESET_MAP:
        return pid
    if pid.startswith(USER_PRESET_PREFIX):
        if user_presets is None or user_preset_by_id(user_presets, pid) is not None:
            return pid
    return DEFAULT_PRESET_ID


def bands_for_preset(preset: object, *, user_presets: Iterable[dict] | None = None) -> list[int]:
    pid = str(preset or "").strip().lower()
    if pid.startswith(USER_PRESET_PREFIX):
        found = user_preset_by_id(user_presets, pid)
        return normalize_bands(found.get("bands")) if found else [0] * EQ_BAND_COUNT
    if pid in EQ_PRESET_MAP:
        return list(EQ_PRESET_MAP[pid])
    return [0] * EQ_BAND_COUNT


def format_gain(value: object) -> str:
    gain = normalize_gain(value)
    return f"+{gain}" if gain > 0 else str(gain)


def build_af_chain(enabled: bool, bands: Iterable[object] | None) -> list[str]:
    """Return mpv audio filter strings for the 10-band equalizer.

    Non-zero bands only; when the max boost exceeds +3 dB a preamp volume filter
    attenuates by half of the maximum positive gain to avoid clipping.
    """
    gains = normalize_bands(bands)
    if not enabled or all(g == 0 for g in gains):
        return []
    filters: list[str] = []
    max_positive = max(0, max(gains))
    if max_positive > 3:
        filters.append(f"volume=volume=-{max_positive * 0.5:.1f}dB")
    for freq, gain in zip(EQ_FREQUENCIES, gains):
        if gain == 0:
            continue
        filters.append(f"equalizer=f={freq}:t=q:w=1.41:g={gain}")
    return filters


def build_af_string(enabled: bool, bands: Iterable[object] | None) -> str:
    return ",".join(build_af_chain(enabled, bands))
