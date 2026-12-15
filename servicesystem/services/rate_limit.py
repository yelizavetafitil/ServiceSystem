"""Small in-process limiter for login and registration."""
from __future__ import annotations

import time
from collections import defaultdict

_HITS: dict[str, list[float]] = defaultdict(list)


def too_many(key: str, *, limit: int, window_sec: int) -> bool:
    now = time.monotonic()
    hits = _HITS[key]
    hits[:] = [t for t in hits if now - t < window_sec]
    return len(hits) >= limit


def hit(key: str) -> None:
    _HITS[key].append(time.monotonic())


def clear(key: str) -> None:
    _HITS.pop(key, None)
