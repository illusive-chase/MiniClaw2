"""Turn-aware injection: hold async results until the user is quiet."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class InjectorItem:
    key: str
    text: str
    queued_at: float


@dataclass
class TurnAwareInjector:
    """Queue asynchronous results and release them at a silence gap.

    - While the user is speaking, items queue.
    - When silent for at least ``quiet_seconds``, the oldest item is released.
    - Duplicate keys coalesce (same target/gate only announced once until
      released).
    """

    quiet_seconds: float = 0.4
    _queue: list[InjectorItem] = field(default_factory=list)
    _last_voice_at: float | None = None
    _released: set[str] = field(default_factory=set)

    @property
    def pending(self) -> list[InjectorItem]:
        return list(self._queue)

    def note_voice(self, now: float | None = None) -> None:
        self._last_voice_at = time.time() if now is None else now

    def enqueue(self, key: str, text: str, *, now: float | None = None) -> bool:
        moment = time.time() if now is None else now
        if key in self._released:
            return False
        if any(item.key == key for item in self._queue):
            return False
        self._queue.append(InjectorItem(key=key, text=text, queued_at=moment))
        return True

    def is_speaking(self, now: float | None = None) -> bool:
        if self._last_voice_at is None:
            return False
        moment = time.time() if now is None else now
        return moment - self._last_voice_at < self.quiet_seconds

    def poll(self, now: float | None = None) -> InjectorItem | None:
        moment = time.time() if now is None else now
        if not self._queue or self.is_speaking(moment):
            return None
        item = self._queue.pop(0)
        self._released.add(item.key)
        return item

    def clear(self) -> None:
        self._queue.clear()
