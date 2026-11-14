"""Small thread-safe TTL + LRU cache used to avoid hammering YouTube Music.

The API runs as a single uvicorn worker (the websocket connection registry and these
caches live in-process), so an in-memory cache is the right trade-off here.
"""
import functools
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Hashable, Optional, Tuple

_MISSING = object()


class TTLCache:
    def __init__(self, maxsize: int = 512, ttl: float = 600):
        self.maxsize = maxsize
        self.ttl = ttl
        self._data: "OrderedDict[Hashable, Tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable, default: Any = None, allow_stale: bool = False) -> Any:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return default
            expires_at, value = entry
            if expires_at < time.time() and not allow_stale:
                del self._data[key]
                return default
            self._data.move_to_end(key)
            return value

    def is_fresh(self, key: Hashable) -> bool:
        with self._lock:
            entry = self._data.get(key)
            return entry is not None and entry[0] >= time.time()

    def set(self, key: Hashable, value: Any, ttl: Optional[float] = None) -> None:
        with self._lock:
            self._data[key] = (time.time() + (self.ttl if ttl is None else ttl), value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def delete(self, key: Hashable) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


def cached(cache: TTLCache, key_fn: Optional[Callable[..., Hashable]] = None):
    """Memoise a sync function's successful results in ``cache``.

    Exceptions are never cached, so a transient YouTube failure is retried next call.
    """

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = key_fn(*args, **kwargs) if key_fn else (fn.__name__, args, tuple(sorted(kwargs.items())))
            hit = cache.get(key, _MISSING)
            if hit is not _MISSING:
                return hit
            value = fn(*args, **kwargs)
            cache.set(key, value)
            return value

        wrapper.cache = cache  # type: ignore[attr-defined]
        return wrapper

    return decorator
