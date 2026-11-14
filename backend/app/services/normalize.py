"""Convert the many shapes of ytmusicapi track dicts into our ``SongBase`` schema."""
from typing import Any, Dict, Optional

from app import schemas
from app.api.image_utils import extract_thumbnail_url


def duration_ms(item: Dict[str, Any]) -> int:
    for key in ("duration_seconds", "lengthSeconds"):
        value = item.get(key)
        if value not in (None, ""):
            try:
                return int(value) * 1000
            except (TypeError, ValueError):
                pass
    for key in ("duration", "length"):
        value = item.get(key)
        if value:
            try:
                parts = [int(p) for p in str(value).split(":")]
            except ValueError:
                continue
            seconds = 0
            for p in parts:
                seconds = seconds * 60 + p
            return seconds * 1000
    return 0


def artist_names(item: Dict[str, Any], fallback: str = "Unknown Artist") -> str:
    artists = item.get("artists") or []
    names = [a.get("name") for a in artists if isinstance(a, dict) and a.get("name")]
    if names:
        return ", ".join(names)
    if isinstance(item.get("artist"), str) and item["artist"]:
        return item["artist"]
    return fallback


def track_to_song(item: Dict[str, Any], *, artist: Optional[str] = None, album: Optional[str] = None,
                  album_id: Optional[str] = None, cover: Optional[str] = None) -> Optional[schemas.SongBase]:
    if not isinstance(item, dict) or not item.get("videoId"):
        return None
    album_info = item.get("album") if isinstance(item.get("album"), dict) else {}
    return schemas.SongBase(
        id=item["videoId"],
        title=item.get("title") or "Unknown Title",
        artist=artist or artist_names(item),
        album=album or album_info.get("name"),
        album_id=album_id or album_info.get("id"),
        duration_ms=duration_ms(item),
        cover_art_url=extract_thumbnail_url(item) or cover,
    )
