from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass
class QueueItem:
    track_id: str
    title: str
    artist: str
    duration_sec: int = 0
    source: str | None = None
    local_audio_path: str | None = None
    url: str | None = None
    access_key: str | None = None
    context_id: str | None = None


class PlayQueue:
    def __init__(self) -> None:
        self._items: list[QueueItem] = []
        self._order: list[int] = []
        self._pos: int = -1
        self.shuffle = False
        self.repeat_mode = "off"  # off|all|one

    @property
    def items(self) -> list[QueueItem]:
        return list(self._items)

    @property
    def current(self) -> QueueItem | None:
        idx = self._current_item_index()
        return self._items[idx] if idx is not None else None

    @property
    def current_index(self) -> int:
        return self._pos

    def _current_item_index(self) -> int | None:
        if 0 <= self._pos < len(self._order):
            return self._order[self._pos]
        return None

    def set_items(self, items: list[QueueItem], *, start_track_id: str | None = None) -> None:
        self._items = list(items)
        self._rebuild_order(keep_current=False)
        if start_track_id:
            for pos, item_idx in enumerate(self._order):
                if self._items[item_idx].track_id == start_track_id:
                    self._pos = pos
                    return
        self._pos = 0 if self._order else -1

    def _rebuild_order(self, keep_current: bool = True) -> None:
        current_id = self.current.track_id if keep_current and self.current else None
        indices = list(range(len(self._items)))
        if self.shuffle:
            current_idx = self._index_by_track_id(current_id) if current_id else None
            rest = [i for i in indices if i != current_idx]
            random.shuffle(rest)
            self._order = ([current_idx] + rest) if current_idx is not None else rest
            self._pos = 0 if self._order else -1
        else:
            self._order = indices
            if current_id is None:
                self._pos = 0 if self._order else -1
            else:
                self._pos = next((p for p, i in enumerate(self._order) if self._items[i].track_id == current_id), 0 if self._order else -1)

    def _index_by_track_id(self, track_id: str | None) -> int | None:
        if not track_id:
            return None
        for i, item in enumerate(self._items):
            if item.track_id == track_id:
                return i
        return None

    def set_shuffle(self, enabled: bool) -> None:
        if self.shuffle == enabled:
            return
        self.shuffle = enabled
        self._rebuild_order(keep_current=True)

    def next(self, manual: bool = False) -> QueueItem | None:
        """Advance the queue.

        ``manual=False`` is the automatic EOF path: in repeat-one mode it
        returns the current track again.  A manual Next (``manual=True``)
        ignores repeat-one and advances to the next queue item, wrapping from
        the last item to the first one while keeping the repeat mode intact.
        """
        if not self._order:
            return None
        if not manual and self.repeat_mode == "one":
            return self.current
        if self._pos < len(self._order) - 1:
            self._pos += 1
            return self.current
        if manual or self.repeat_mode == "all":
            self._pos = 0
            return self.current
        return None

    def prev(self, manual: bool = False) -> QueueItem | None:
        """Go to the previous queue item.

        A manual Prev in repeat-one mode behaves like a normal previous-track
        command (wrapping from the first item to the last), without changing
        the repeat mode.  Other repeat modes keep their existing behaviour.
        """
        if not self._order:
            return None
        if self._pos > 0:
            self._pos -= 1
        elif self.repeat_mode == "all" or (manual and self.repeat_mode == "one"):
            self._pos = len(self._order) - 1
        return self.current

    def jump_to(self, order_pos: int) -> QueueItem | None:
        if 0 <= order_pos < len(self._order):
            self._pos = order_pos
            return self.current
        return None

    def move(self, from_pos: int, to_pos: int) -> None:
        if not (0 <= from_pos < len(self._order) and 0 <= to_pos < len(self._order)):
            return
        current_item_idx = self._current_item_index()
        item = self._order.pop(from_pos)
        self._order.insert(to_pos, item)
        if current_item_idx is not None:
            self._pos = self._order.index(current_item_idx)

    def play_next(self, item: QueueItem) -> None:
        self._insert(item, self._pos + 1)

    def add_to_end(self, item: QueueItem) -> None:
        self._insert(item, len(self._order))

    def _insert(self, item: QueueItem, order_pos: int) -> None:
        existing = self._index_by_track_id(item.track_id)
        if existing is None:
            self._items.append(item)
            existing = len(self._items) - 1
        if existing in self._order:
            old_pos = self._order.index(existing)
            self._order.pop(old_pos)
            if old_pos < order_pos:
                order_pos -= 1
            if old_pos == self._pos:
                self._pos = min(order_pos, len(self._order))
        order_pos = max(0, min(order_pos, len(self._order)))
        self._order.insert(order_pos, existing)
        if self._pos < 0:
            self._pos = 0

    def ordered_items(self) -> list[QueueItem]:
        return [self._items[i] for i in self._order]

    def snapshot_ids(self) -> list[str]:
        return [self._items[i].track_id for i in self._order]

    def reorder(self, new_track_ids: list[str]) -> bool:
        id_to_index = {item.track_id: i for i, item in enumerate(self._items)}
        new_order = [id_to_index[tid] for tid in new_track_ids if tid in id_to_index]
        if len(new_order) != len(self._order):
            return False
        current_item_idx = self._current_item_index()
        self._order = new_order
        if current_item_idx is not None and current_item_idx in self._order:
            self._pos = self._order.index(current_item_idx)
        return True
