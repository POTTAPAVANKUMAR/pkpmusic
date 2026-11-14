import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import schemas
from app.api.image_utils import extract_thumbnail_url, upscale_thumbnail
from app.core import security as auth
from app.crud import crud
from app.db import models
from app.db.database import SessionLocal, get_db
from app.services.cache import TTLCache
from app.services.normalize import artist_names, track_to_song
from app.services.youtube import yt

router = APIRouter(tags=["dashboard"])
logger = logging.getLogger("pkpmusic.dashboard")

CACHE_TTL = 30 * 60          # per-user dashboard freshness
STALE_TTL = 24 * 3600        # how long a stale dashboard may be served while refreshing
GLOBAL_TTL = 60 * 60         # sections that are the same for everyone

_user_cache = TTLCache(maxsize=1000, ttl=STALE_TTL)   # user_id -> (built_at, sections)
_global_cache = TTLCache(maxsize=32, ttl=GLOBAL_TTL)
_refreshing = set()
_refresh_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="dashboard")
# Separate executor for whole-dashboard refreshes: they fan out into _pool and wait,
# so running them inside _pool could exhaust it and deadlock.
_refresh_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dashboard-refresh")

# Back-compat: other modules import and call this.
dashboard_cache = _user_cache


def clear_dashboard_cache(user_id: int = None):
    if user_id is None:
        _user_cache.clear()
    else:
        _user_cache.delete(user_id)


# ---------------------------------------------------------------- global sections

def _global(key: str, builder):
    hit = _global_cache.get(key)
    if hit is not None:
        return hit
    value = builder()
    if value:  # don't pin empty/failed results for an hour
        _global_cache.set(key, value)
    return value


def _trending_section() -> Optional[schemas.DashboardSection]:
    tracks = yt.search("Top trending hits", filter="songs", limit=15)
    items = [
        schemas.DashboardItem(
            id=t["videoId"], title=t.get("title") or "Unknown",
            subtitle=artist_names(t, "Trending"), image_url=extract_thumbnail_url(t), type="song",
        )
        for t in tracks[:20] if isinstance(t, dict) and t.get("videoId")
    ]
    return schemas.DashboardSection(title="Trending Hits", items=items) if items else None


def _moods_section() -> Optional[schemas.DashboardSection]:
    moods = yt.get_mood_categories()
    items = []
    if isinstance(moods, dict):
        for group in moods.values():
            for mood in (group or [])[:5]:
                if isinstance(mood, dict) and mood.get("params"):
                    items.append(schemas.DashboardItem(id=mood["params"], title=mood.get("title") or "Mood", type="mood"))
            if len(items) > 15:
                break
    return schemas.DashboardSection(title="Moods & Genres", items=items) if items else None


def _top_artists_section() -> Optional[schemas.DashboardSection]:
    queries = ["top telugu artists", "top tamil artists", "top pop artists"]
    items, seen = [], set()
    # Sequential on purpose: this already runs inside _pool (nested submits could deadlock),
    # and the result is cached globally for an hour.
    for results in (_safe(lambda q=q: yt.search(q, filter="artists", limit=6), []) or [] for q in queries):
        for r in results:
            if r.get("browseId") and r["browseId"] not in seen:
                seen.add(r["browseId"])
                items.append(schemas.DashboardItem(
                    id=r["browseId"], title=r.get("artist") or "Unknown",
                    subtitle="Artist", image_url=extract_thumbnail_url(r), type="artist",
                ))
    random.shuffle(items)
    return schemas.DashboardSection(title="Top Artists", items=items) if items else None


def _home_sections(limit: int = 2, max_items: int = 10) -> List[schemas.DashboardSection]:
    sections = []
    for section in yt.get_home(limit=limit) or []:
        items = []
        for content in (section.get("contents") or [])[:max_items]:
            item = _home_item(content)
            if item:
                items.append(item)
        if items:
            sections.append(schemas.DashboardSection(title=section.get("title") or "Featured", items=items))
    return sections


def _home_item(content: dict) -> Optional[schemas.DashboardItem]:
    if not isinstance(content, dict):
        return None
    if content.get("videoId"):
        return schemas.DashboardItem(
            id=content["videoId"], title=content.get("title") or "Unknown",
            subtitle=artist_names(content, ""), image_url=extract_thumbnail_url(content), type="song",
        )
    if content.get("playlistId"):
        return schemas.DashboardItem(
            id=content["playlistId"], title=content.get("title") or "Unknown",
            subtitle=content.get("description") or artist_names(content, ""),
            image_url=extract_thumbnail_url(content), type="playlist",
        )
    if content.get("browseId"):
        bid = content["browseId"]
        return schemas.DashboardItem(
            id=bid, title=content.get("title") or "Unknown",
            subtitle=content.get("subtitle") or content.get("year") or artist_names(content, ""),
            image_url=extract_thumbnail_url(content),
            type="artist" if bid.startswith("UC") else "album",
        )
    return None


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as e:
        logger.info("Dashboard section failed: %s", e)
        return default


# ---------------------------------------------------------------- per-user sections

def _ai_section(db: Session, user_id: int):
    recs = crud.get_ai_recommendations(db, user_id=user_id)
    items = [
        schemas.DashboardItem(
            id=r.song.id, title=r.song.title or "Unknown", subtitle=r.song.artist or "",
            image_url=upscale_thumbnail(r.song.cover_art_url) if r.song.cover_art_url else None, type="song",
        )
        for r in recs[:12] if r.song
    ]
    return schemas.DashboardSection(title="✨ AI Recommended for You", items=items) if items else None


def _bookmarks_section(db: Session, user_id: int):
    bookmarks = crud.get_bookmarks(db, user_id=user_id)
    items = [
        schemas.DashboardItem(
            id=b.item_id, title=b.title, subtitle="Artist" if b.item_type == "artist" else "Album",
            image_url=b.cover_art_url, type=b.item_type,
        )
        for b in bookmarks
    ]
    return schemas.DashboardSection(title="Your Bookmarks", items=items) if items else None


def _recommended_section(seed_video_id: str, seed_query: str):
    songs = []
    tracks = _safe(lambda: (yt.get_watch_playlist(videoId=seed_video_id, radio=True, limit=25) or {}).get("tracks"), []) or []
    for t in tracks:
        s = track_to_song(t)
        if s and s.id != seed_video_id:
            songs.append(s)
        if len(songs) >= 15:
            break
    if not songs and seed_query:
        for t in _safe(lambda: yt.search(seed_query, filter="songs", limit=10), []) or []:
            s = track_to_song(t)
            if s and s.id != seed_video_id:
                songs.append(s)
    items = [
        schemas.DashboardItem(id=s.id, title=s.title, subtitle=s.artist, image_url=upscale_thumbnail(s.cover_art_url), type="song")
        for s in songs
    ]
    return schemas.DashboardSection(title="Recommended For You", items=items) if items else None


def _artist_playlists_section(artist: str):
    results = yt.search(artist, filter="playlists", limit=6)
    items = []
    for c in results[:12]:
        pid = c.get("playlistId") or c.get("browseId")
        if pid:
            items.append(schemas.DashboardItem(
                id=pid[2:] if pid.startswith("VL") else pid,
                title=c.get("title") or "Unknown", subtitle=c.get("author") or "",
                image_url=extract_thumbnail_url(c), type="playlist",
            ))
    return schemas.DashboardSection(title=f"Playlists for fans of {artist}", items=items) if items else None


def get_dashboard_sync(user_id: int, db: Session) -> List[schemas.DashboardSection]:
    # Cheap DB reads first.
    ai = _safe(lambda: _ai_section(db, user_id))
    bookmarks = _safe(lambda: _bookmarks_section(db, user_id))

    seed_video_id, seed_query = None, ""
    favs = crud.get_favorites(db, user_id=user_id)
    history = crud.get_history(db, user_id=user_id, limit=200)
    seed_song = favs[0].song if favs else (history[0].song if history else None)
    if seed_song:
        seed_video_id = seed_song.id
        seed_query = f"{seed_song.artist or ''} {seed_song.title or ''}".strip()

    seed_artists = []
    for h in history:
        if h.song and h.song.artist:
            first = h.song.artist.split(",")[0].strip()
            if first and first not in seed_artists:
                seed_artists.append(first)
            if len(seed_artists) >= 5:
                break

    # Network-bound sections run concurrently (previously ~15 sequential YouTube calls).
    futures = {
        "recommended": _pool.submit(_safe, lambda: _recommended_section(seed_video_id, seed_query)) if seed_video_id else None,
        "trending": _pool.submit(_safe, lambda: _global("trending", _trending_section)),
        "moods": _pool.submit(_safe, lambda: _global("moods", _moods_section)),
        "artists": _pool.submit(_safe, lambda: _global("top_artists", _top_artists_section)),
        "home": None if seed_artists else _pool.submit(_safe, lambda: _global("home_short", _home_sections), []),
    }
    artist_futures = [_pool.submit(_safe, (lambda a=a: _artist_playlists_section(a))) for a in seed_artists]

    def result(name):
        f = futures.get(name)
        return f.result() if f else None

    sections = [ai, bookmarks, result("recommended"), result("trending"), result("moods")]
    if seed_artists:
        sections.extend(f.result() for f in artist_futures)
    else:
        sections.extend(result("home") or [])
    sections.append(result("artists"))
    return [s for s in sections if s]


def _refresh_in_background(user_id: int):
    with _refresh_lock:
        if user_id in _refreshing:
            return
        _refreshing.add(user_id)

    def run():
        db = SessionLocal()
        try:
            _user_cache.set(user_id, (time.time(), get_dashboard_sync(user_id, db)))
        except Exception as e:
            logger.warning("Background dashboard refresh failed for %s: %s", user_id, e)
        finally:
            db.close()
            with _refresh_lock:
                _refreshing.discard(user_id)

    _refresh_pool.submit(run)


@router.get("/dashboard/", response_model=List[schemas.DashboardSection])
def get_dashboard(refresh: bool = False, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    cached = None if refresh else _user_cache.get(current_user.id)
    if cached:
        built_at, sections = cached
        if time.time() - built_at > CACHE_TTL:
            _refresh_in_background(current_user.id)  # serve stale instantly, refresh behind the scenes
        return sections

    sections = get_dashboard_sync(current_user.id, db)
    _user_cache.set(current_user.id, (time.time(), sections))
    return sections


@router.get("/moods/{params}", response_model=List[schemas.DashboardItem])
def get_mood_playlists(params: str):
    try:
        playlists = yt.get_mood_playlists(params)
    except Exception as e:
        logger.warning("Mood playlists failed: %s", e)
        raise HTTPException(status_code=502, detail="Couldn't load this mood right now. Please try again.")
    return [
        schemas.DashboardItem(
            id=p.get("playlistId") or p.get("videoId"), title=p.get("title") or "Unknown",
            subtitle=p.get("description") or p.get("subtitle") or "",
            image_url=extract_thumbnail_url(p), type="playlist",
        )
        for p in playlists if p.get("playlistId") or p.get("videoId")
    ]


@router.get("/dashboard/explore/", response_model=List[schemas.DashboardSection])
def get_explore():
    """Globally trending community playlists, new releases and moods (same for everyone)."""
    try:
        return _global("explore", lambda: _home_sections(limit=8, max_items=12))
    except Exception as e:
        logger.warning("Explore failed: %s", e)
        raise HTTPException(status_code=502, detail="Couldn't load Explore right now. Please try again.")


@router.post("/bookmarks/", response_model=schemas.BookmarkResponse)
def add_bookmark(bookmark: schemas.BookmarkCreate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    clear_dashboard_cache(current_user.id)
    return crud.add_bookmark(db, bookmark, current_user.id)


@router.get("/bookmarks/", response_model=List[schemas.BookmarkResponse])
def get_bookmarks(current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_bookmarks(db, current_user.id)
