import logging
import random
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload

from app import schemas
from app.api.image_utils import extract_thumbnail_url, upscale_thumbnail
from app.core import security as auth
from app.crud import crud
from app.db import models
from app.db.database import SessionLocal, get_db
from app.services.cache import TTLCache
from app.services.normalize import artist_names, track_to_song
from app.services.rec_utils import (
    compute_user_song_profile,
    diversify_recommendations,
    is_artist_blocked,
    is_valid_song_duration,
    select_diverse_seeds,
    track_dedupe_key,
)
from app.services.youtube import yt

router = APIRouter(tags=["dashboard"])
logger = logging.getLogger("pkpmusic.dashboard")

CACHE_TTL = 30 * 60          # per-user dashboard freshness
STALE_TTL = 24 * 3600        # how long a stale dashboard may be served while refreshing
STALE_COOLDOWN = 60          # min seconds between history-triggered refreshes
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


def mark_dashboard_stale(user_id: int):
    """Keep cached sections for instant load, but mark them for background refresh."""
    cached = _user_cache.get(user_id)
    if not cached:
        return
    built_at, sections = cached
    if time.time() - built_at > STALE_COOLDOWN:
        _user_cache.set(user_id, (0.0, sections))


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

def _ai_section(
    db: Session,
    user_id: int,
    exclude_ids: Set[str] = frozenset(),
    exclude_keys: Set[Tuple[str, str]] = frozenset(),
    blocked_artist_keys: Set[str] = frozenset(),
):
    recs = crud.get_ai_recommendations(db, user_id=user_id)
    items = []
    seen_keys: Set[Tuple[str, str]] = set(exclude_keys)
    for r in recs:
        song = r.song
        if not song or song.id in exclude_ids:
            continue
        if is_artist_blocked(song.artist, blocked_artist_keys):
            continue
        dkey = track_dedupe_key(song.title, song.artist)
        if dkey[0] and dkey in seen_keys:
            continue
        if dkey[0]:
            seen_keys.add(dkey)
        items.append(
            schemas.DashboardItem(
                id=song.id,
                title=song.title or "Unknown",
                subtitle=song.artist or "",
                image_url=upscale_thumbnail(song.cover_art_url) if song.cover_art_url else None,
                type="song",
                reason=r.reason or None,
            )
        )
        if len(items) >= 12:
            break
    return schemas.DashboardSection(title="✨ AI Recommended for You", items=items) if items else None


def _friends_listening_section(
    db: Session,
    user_id: int,
    exclude_ids: Set[str] = frozenset(),
    exclude_keys: Set[Tuple[str, str]] = frozenset(),
    blocked_artist_keys: Set[str] = frozenset(),
):
    friendships = crud.get_friends(db, user_id=user_id)
    if not friendships:
        return None
    friend_names = {f.friend_id: f.friend.username for f in friendships if getattr(f, "friend", None)}
    friend_ids = list(friend_names.keys())
    if not friend_ids:
        return None

    # Prefer friends' favorites, then recent plays.
    favs = (
        db.query(models.Favorite)
        .options(joinedload(models.Favorite.song))
        .filter(models.Favorite.user_id.in_(friend_ids))
        .order_by(models.Favorite.id.desc())
        .limit(30)
        .all()
    )
    plays = (
        db.query(models.History)
        .options(joinedload(models.History.song))
        .filter(models.History.user_id.in_(friend_ids))
        .order_by(models.History.id.desc())
        .limit(40)
        .all()
    )

    items = []
    seen_ids: Set[str] = set(exclude_ids)
    seen_keys: Set[Tuple[str, str]] = set(exclude_keys)

    def _try_add(song, fname: str, verb: str):
        if not song or song.id in seen_ids:
            return
        if is_artist_blocked(song.artist, blocked_artist_keys):
            return
        dkey = track_dedupe_key(song.title, song.artist)
        if dkey[0] and dkey in seen_keys:
            return
        seen_ids.add(song.id)
        if dkey[0]:
            seen_keys.add(dkey)
        items.append(
            schemas.DashboardItem(
                id=song.id,
                title=song.title or "Unknown",
                subtitle=song.artist or "",
                image_url=upscale_thumbnail(song.cover_art_url) if song.cover_art_url else None,
                type="song",
                reason=f"{verb} by {fname}",
            )
        )

    for fav in favs:
        _try_add(fav.song, friend_names.get(fav.user_id, "a friend"), "Liked")
        if len(items) >= 12:
            break
    if len(items) < 12:
        for h in plays:
            _try_add(h.song, friend_names.get(h.user_id, "a friend"), "Played")
            if len(items) >= 12:
                break

    return schemas.DashboardSection(title="Friends Are Listening To", items=items) if items else None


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


def _recommended_section(
    seed_video_ids: List[str],
    seed_query: str,
    exclude_ids: Set[str] = frozenset(),
    exclude_keys: Set[Tuple[str, str]] = frozenset(),
    blocked_artist_keys: Set[str] = frozenset(),
    disliked_ids: Set[str] = frozenset(),
):
    seed_set = set(seed_video_ids)
    candidates: Dict[str, schemas.SongBase] = {}
    scores: Dict[str, float] = defaultdict(float)
    seed_hits: Dict[str, Set[str]] = defaultdict(set)

    # Sequential on purpose: this already runs inside _pool (nested submits could deadlock).
    for sid in seed_video_ids[:3]:
        tracks = _safe(lambda s=sid: (yt.get_watch_playlist(videoId=s, radio=True, limit=25) or {}).get("tracks"), []) or []
        for rank, t in enumerate(tracks):
            song = track_to_song(t)
            if not song or song.id in seed_set or song.id in disliked_ids or not is_valid_song_duration(song.duration_ms):
                continue
            if is_artist_blocked(song.artist, blocked_artist_keys):
                continue
            candidates.setdefault(song.id, song)
            if sid not in seed_hits[song.id]:
                seed_hits[song.id].add(sid)
                scores[song.id] += 1.0 / (1.0 + rank / 8.0)

    # Strong consensus boost when a track appears across multiple diverse seed radios.
    ranked_songs = sorted(
        candidates.values(),
        key=lambda s: scores[s.id] + (0.6 * (len(seed_hits[s.id]) - 1)),
        reverse=True,
    )

    def _filter_dedupe(song_list, blocked_ids, blocked_keys):
        out = []
        seen_ids = set(blocked_ids)
        seen_keys = set(blocked_keys)
        for s in song_list:
            if s.id in seen_ids or is_artist_blocked(s.artist, blocked_artist_keys):
                continue
            dkey = track_dedupe_key(s.title, s.artist)
            if dkey[0] and dkey in seen_keys:
                continue
            seen_ids.add(s.id)
            if dkey[0]:
                seen_keys.add(dkey)
            out.append(s)
        return out

    filtered = _filter_dedupe(ranked_songs, exclude_ids | disliked_ids | seed_set, exclude_keys)
    # If strict exclusion leaves very few results (e.g. tiny catalog), backfill excluding seeds + dislikes/blocks.
    if len(filtered) < 6 and ranked_songs:
        extra = _filter_dedupe(
            ranked_songs,
            seed_set | disliked_ids | {s.id for s in filtered},
            {track_dedupe_key(s.title, s.artist) for s in filtered if track_dedupe_key(s.title, s.artist)[0]},
        )
        filtered.extend(extra)

    if not filtered and seed_query:
        fallback_tracks = _safe(lambda: yt.search(seed_query, filter="songs", limit=15), []) or []
        fallback_songs = [
            s for s in (track_to_song(t) for t in fallback_tracks)
            if s and s.id not in seed_set and s.id not in disliked_ids and is_valid_song_duration(s.duration_ms)
        ]
        filtered = _filter_dedupe(fallback_songs, seed_set | disliked_ids, set())

    songs = diversify_recommendations(
        filtered,
        artist_fn=lambda s: s.artist,
        limit=15,
        max_per_artist=2,
        allow_overflow=True,
    )
    items = [
        schemas.DashboardItem(
            id=s.id,
            title=s.title,
            subtitle=s.artist,
            image_url=upscale_thumbnail(s.cover_art_url),
            type="song",
            reason=(
                "Matches several of your favorites"
                if len(seed_hits.get(s.id, ())) >= 2
                else "Similar to your recent listening"
            ),
        )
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
    favs = crud.get_favorites(db, user_id=user_id)
    history = crud.get_history(db, user_id=user_id, limit=200)
    playlists = crud.get_user_playlists(db, user_id=user_id, limit=50)
    playlist_items = [item for pl in playlists for item in (pl.items or [])]
    bookmarks_rows = crud.get_bookmarks(db, user_id=user_id)
    feedback_rows = crud.get_recommendation_feedback(db, user_id=user_id)

    profile = compute_user_song_profile(
        favorites=favs,
        playlist_songs=playlist_items,
        history=history,
        bookmarks=bookmarks_rows,
        feedback=feedback_rows,
        seed_limit=6,
        seed_max_per_artist=1,
        top_artist_limit=3,
    )

    ai = _safe(
        lambda: _ai_section(
            db, user_id, profile.excluded_ids, profile.excluded_keys, profile.blocked_artist_keys
        )
    )
    friends = _safe(
        lambda: _friends_listening_section(
            db, user_id, profile.excluded_ids, profile.excluded_keys, profile.blocked_artist_keys
        )
    )
    bookmarks = _safe(lambda: _bookmarks_section(db, user_id))

    seed_video_ids = select_diverse_seeds(
        [
            (sid, profile.song_weights.get(sid, 0.0), getattr(profile.songs_by_id.get(sid), "artist", "") or "")
            for sid in profile.top_seed_ids
        ],
        limit=3,
        max_per_artist=1,
    )
    seed_song = profile.songs_by_id.get(seed_video_ids[0]) if seed_video_ids else None
    seed_query = f"{seed_song.artist or ''} similar songs".strip() if seed_song and seed_song.artist else (
        f"{seed_song.title or ''}".strip() if seed_song else ""
    )

    seed_artists = profile.top_artists[:3]

    # Network-bound sections run concurrently (previously ~15 sequential YouTube calls).
    futures = {
        "recommended": (
            _pool.submit(
                _safe,
                lambda: _recommended_section(
                    seed_video_ids,
                    seed_query,
                    profile.excluded_ids,
                    profile.excluded_keys,
                    profile.blocked_artist_keys,
                    profile.disliked_ids,
                ),
            )
            if seed_video_ids else None
        ),
        "trending": _pool.submit(_safe, lambda: _global("trending", _trending_section)),
        "moods": _pool.submit(_safe, lambda: _global("moods", _moods_section)),
        "artists": _pool.submit(_safe, lambda: _global("top_artists", _top_artists_section)),
        "home": None if seed_artists else _pool.submit(_safe, lambda: _global("home_short", _home_sections), []),
    }
    artist_futures = [_pool.submit(_safe, (lambda a=a: _artist_playlists_section(a))) for a in seed_artists]

    def result(name):
        f = futures.get(name)
        return f.result() if f else None

    sections = [ai, friends, bookmarks, result("recommended"), result("trending"), result("moods")]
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


@router.post("/recommendations/feedback", response_model=schemas.RecommendationFeedbackResponse)
def add_recommendation_feedback(
    feedback: schemas.RecommendationFeedbackCreate,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Record dislike, not_interested, skip, or block_artist feedback."""
    if feedback.feedback_type == "block_artist":
        if not feedback.artist_name or not feedback.artist_name.strip():
            raise HTTPException(status_code=422, detail="artist_name is required when blocking an artist")
    else:
        if not feedback.song_id:
            raise HTTPException(status_code=422, detail="song_id is required for song feedback")
        if not crud.ensure_song(db, feedback.song_id, feedback.song):
            raise HTTPException(status_code=404, detail="Song not found and could not be fetched from YouTube")
    row = crud.add_recommendation_feedback(db, feedback, current_user.id)
    if feedback.feedback_type in ("dislike", "not_interested", "block_artist"):
        clear_dashboard_cache(current_user.id)
    else:
        mark_dashboard_stale(current_user.id)
    return row


@router.get("/recommendations/feedback", response_model=List[schemas.RecommendationFeedbackResponse])
def get_recommendation_feedback(
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """List the current user's recommendation feedback entries."""
    return crud.get_recommendation_feedback(db, current_user.id)


@router.delete("/recommendations/feedback/{feedback_id}")
def delete_recommendation_feedback(
    feedback_id: int,
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    """Undo a previous dislike, skip, not_interested, or block_artist entry."""
    if not crud.delete_recommendation_feedback(db, feedback_id, current_user.id):
        raise HTTPException(status_code=404, detail="Feedback entry not found")
    clear_dashboard_cache(current_user.id)
    return {"deleted": True}
