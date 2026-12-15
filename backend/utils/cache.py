import os
import threading
import time
from collections import OrderedDict
from typing import Any, Optional, Tuple

CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
EMBEDDING_CACHE_MAX = int(os.getenv("EMBEDDING_CACHE_MAX", "512"))
RETRIEVAL_CACHE_MAX = int(os.getenv("RETRIEVAL_CACHE_MAX", "256"))
RESPONSE_CACHE_MAX = int(os.getenv("RESPONSE_CACHE_MAX", "256"))


class BoundedTTLCache:
    """Thread-safe LRU + TTL in-memory cache with zero external infrastructure dependencies."""

    def __init__(self, max_size: int = 256, ttl_seconds: int = 300):
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, Tuple[float, Any]] = OrderedDict()
        self.max_size = max(1, max_size)
        self.ttl_seconds = max(1, ttl_seconds)
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> Optional[Any]:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return None
            expires_at, value = entry
            if now > expires_at:
                self._data.pop(key, None)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def set(self, key: Any, value: Any, ttl_override: Optional[int] = None) -> None:
        ttl = ttl_override if ttl_override is not None else self.ttl_seconds
        expires_at = time.monotonic() + max(1, ttl)
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (expires_at, value)
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


embedding_cache = BoundedTTLCache(max_size=EMBEDDING_CACHE_MAX, ttl_seconds=3600)
retrieval_cache = BoundedTTLCache(max_size=RETRIEVAL_CACHE_MAX, ttl_seconds=CACHE_TTL_SECONDS)
response_cache = BoundedTTLCache(max_size=RESPONSE_CACHE_MAX, ttl_seconds=CACHE_TTL_SECONDS)

_corpus_version_lock = threading.Lock()
_corpus_version = 1


def get_corpus_version() -> int:
    with _corpus_version_lock:
        return _corpus_version


def bump_corpus_version() -> int:
    global _corpus_version
    with _corpus_version_lock:
        _corpus_version += 1
        retrieval_cache.clear()
        response_cache.clear()
        return _corpus_version
