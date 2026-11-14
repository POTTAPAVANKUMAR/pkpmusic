"""Shared YouTube Music client with transparent response caching.

Every ytmusicapi call is a network round-trip of 0.3–3 s. Most of the data (artists,
albums, playlists, moods, lyrics) changes rarely, so caching it makes the app feel
instant on repeat visits and keeps us well clear of YouTube rate limits.
"""
import copy
import logging
from typing import Any

from ytmusicapi import YTMusic

from app.services.cache import TTLCache

logger = logging.getLogger("pkpmusic.youtube")

MINUTE = 60
HOUR = 60 * MINUTE

# method name -> TTL in seconds
_CACHE_TTLS = {
    "search": 15 * MINUTE,
    "get_search_suggestions": HOUR,
    "get_artist": 6 * HOUR,
    "get_artist_albums": 6 * HOUR,
    "get_album": 12 * HOUR,
    "get_playlist": 2 * HOUR,
    "get_song": 24 * HOUR,
    "get_watch_playlist": HOUR,
    "get_lyrics": 24 * HOUR,
    "get_mood_categories": 24 * HOUR,
    "get_mood_playlists": 6 * HOUR,
    "get_home": 30 * MINUTE,
    "get_song_related": 6 * HOUR,
    "get_song_credits": 24 * HOUR,
    "get_user": HOUR,
    "get_user_playlists": HOUR,
    "get_user_videos": HOUR,
    "get_channel": HOUR,
    "get_channel_episodes": HOUR,
    "get_podcast": HOUR,
    "get_episode": HOUR,
    "get_episodes_playlist": HOUR,
}

_cache = TTLCache(maxsize=2048, ttl=HOUR)


def _freeze(value: Any):
    if isinstance(value, dict):
        return tuple(sorted((k, _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


class CachedYTMusic:
    """Drop-in proxy for ``YTMusic`` that memoises read-only calls."""

    def __init__(self):
        self._client = YTMusic()

    def __getattr__(self, name: str):
        attr = getattr(self._client, name)
        ttl = _CACHE_TTLS.get(name)
        if ttl is None or not callable(attr):
            return attr

        def call(*args, **kwargs):
            key = (name, _freeze(args), _freeze(kwargs))
            hit = _cache.get(key, None)
            if hit is not None:
                # Callers occasionally mutate results; never hand out the cached object.
                return copy.deepcopy(hit)
            result = attr(*args, **kwargs)
            if result:  # don't pin empty/None responses (often transient failures)
                _cache.set(key, result, ttl=ttl)
            return copy.deepcopy(result)

        return call

    def clear_cache(self):
        _cache.clear()


yt = CachedYTMusic()
