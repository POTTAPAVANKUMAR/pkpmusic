import logging
import re
import time
from typing import List, Optional
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import schemas
from app.api.image_utils import extract_thumbnail_url, upscale_thumbnail
from app.core import security as auth
from app.crud import crud
from app.db import models
from app.db.database import get_db
from app.services import streaming
from app.services.cache import TTLCache
from app.services.normalize import duration_ms, track_to_song
from app.services.youtube import yt

router = APIRouter(tags=["songs"])
logger = logging.getLogger("pkpmusic.songs")

LYRICS_CACHE = TTLCache(maxsize=2000, ttl=24 * 3600)


def _upstream_error(what: str, e: Exception) -> HTTPException:
    logger.warning("%s failed: %s", what, e)
    return HTTPException(status_code=502, detail=f"Couldn't load {what} from YouTube Music. Please try again.")


# ------------------------------------------------------------------ Search

@router.get("/songs/", response_model=List[schemas.Song])
def read_songs(skip: int = 0, limit: int = Query(100, le=500), current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_songs(db, skip=skip, limit=limit)


@router.get("/search/yt", response_model=List[schemas.SongBase])
def search_youtube(query: str = Query(..., min_length=1, max_length=200)):
    try:
        results = yt.search(query.strip(), filter="songs", limit=20)
    except Exception as e:
        raise _upstream_error("search results", e)
    songs = []
    for r in results:
        song = track_to_song(r)
        if song:
            song.cover_art_url = upscale_thumbnail(song.cover_art_url)
            songs.append(song)
    return songs


@router.get("/search/yt/albums", response_model=List[schemas.AlbumSearchResult])
def search_youtube_albums(query: str = Query(..., min_length=1, max_length=200)):
    try:
        results = yt.search(query.strip(), filter="albums", limit=20)
    except Exception as e:
        raise _upstream_error("albums", e)
    return [
        schemas.AlbumSearchResult(
            browseId=r["browseId"],
            title=r.get("title") or "Unknown Title",
            artist=", ".join(a["name"] for a in r.get("artists") or [] if a.get("name")) or "Unknown",
            year=r.get("year"),
            cover_art_url=extract_thumbnail_url(r),
        )
        for r in results if r.get("browseId")
    ]


@router.get("/search/yt/artists", response_model=List[schemas.ArtistSearchResult])
def search_youtube_artists(query: str = Query(..., min_length=1, max_length=200)):
    try:
        results = yt.search(query.strip(), filter="artists", limit=20)
    except Exception as e:
        raise _upstream_error("artists", e)
    return [
        schemas.ArtistSearchResult(
            browseId=r["browseId"],
            artist=r.get("artist") or "Unknown Artist",
            cover_art_url=extract_thumbnail_url(r),
        )
        for r in results if r.get("browseId")
    ]


@router.get("/search/suggestions")
def get_search_suggestions(query: str = Query("", max_length=200)):
    if not query.strip():
        return []
    try:
        results = yt.get_search_suggestions(query.strip())
    except Exception as e:
        logger.info("Suggestions failed for %r: %s", query, e)
        return []
    return [res.get("text", "") if isinstance(res, dict) else res for res in results if res]


# ------------------------------------------------------------------ Streaming

@router.get("/stream/yt/{video_id}/prefetch")
async def prefetch_stream(video_id: str, video: bool = False, quality: str = "auto"):
    """Resolve and cache a stream URL ahead of time so the next track starts instantly."""
    streaming.validate_video_id(video_id)
    try:
        await streaming.resolve_stream_url(video_id, video=video, quality=quality)
    except streaming.StreamUnavailable as e:
        raise HTTPException(status_code=502, detail=f"Track unavailable: {str(e)[:160]}")
    return {"status": "ok"}


@router.api_route("/stream/yt/{video_id}", methods=["GET", "HEAD"])
async def stream_youtube(video_id: str, request: Request, video: bool = False, quality: str = "auto", redirect: bool = False):
    """Stream a track's audio (or muxed video) through the server.

    ``redirect=true`` returns a 302 to the raw googlevideo URL instead; that only works
    for clients on the same public IP as the server, so it's opt-in.
    """
    streaming.validate_video_id(video_id)
    if redirect:
        try:
            url = await streaming.resolve_stream_url(video_id, video=video, quality=quality)
        except streaming.StreamUnavailable as e:
            raise HTTPException(status_code=502, detail=f"Track unavailable: {str(e)[:160]}")
        return RedirectResponse(url=url)
    return await streaming.proxy_stream(request, video_id, video=video, quality=quality)


# ------------------------------------------------------------------ Lyrics

def sanitize_metadata_for_lyrics(title: str, artist: str):
    """Clean artist and title strings for external lyrics search engines."""
    clean_artist = artist.replace(" - Topic", "").replace("VEVO", "").replace(" Official", "").strip()
    for sep in (",", "&", " x ", " X "):
        if sep in clean_artist:
            clean_artist = clean_artist.split(sep)[0].strip()
    clean_artist = re.split(r"\s+(?:feat\.|ft\.|featuring)\s+", clean_artist, flags=re.IGNORECASE)[0].strip()

    clean_title = re.sub(r"[\(\[][^\)\]]*(?:video|audio|visualizer|lyric|remaster|version|explicit|prod\.)[^\)\]]*[\)\]]", "", title, flags=re.IGNORECASE)
    clean_title = re.sub(r"[\(\[].*?[\)\]]", "", clean_title)
    clean_title = re.split(r"\s+(?:feat\.|ft\.|featuring)\s+", clean_title, flags=re.IGNORECASE)[0]
    if " - " in clean_title and len(clean_title.split(" - ")[0].strip()) > 2:
        clean_title = clean_title.split(" - ")[0]
    clean_title = clean_title.strip()
    if not clean_title:
        clean_title = title.split("(")[0].split("[")[0].strip()
    return clean_title, clean_artist


def _lrclib_lookup(title: str, artist: str, duration_s: Optional[int]):
    headers = {"User-Agent": "PKPMusic/1.0 (https://github.com/pkpmusic)"}
    params = {"track_name": title, "artist_name": artist}
    if duration_s:
        params["duration"] = duration_s
    with httpx.Client(timeout=5.0, headers=headers) as client:
        r = client.get("https://lrclib.net/api/get", params=params)
        if r.status_code == 200:
            return r.json()
        # Exact match failed; fall back to fuzzy search and pick the best synced hit.
        r = client.get("https://lrclib.net/api/search", params={"track_name": title, "artist_name": artist})
        if r.status_code == 200:
            hits = r.json() or []
            synced = [h for h in hits if h.get("syncedLyrics")]
            if duration_s and synced:
                synced.sort(key=lambda h: abs((h.get("duration") or 0) - duration_s))
            return (synced or hits or [None])[0]
    return None


@router.get("/lyrics/{video_id}", response_model=schemas.LyricsResponse)
def get_lyrics(video_id: str):
    cached = LYRICS_CACHE.get(video_id)
    if cached:
        return cached

    def done(lyrics: str, source: str, synced: bool = False, ttl: Optional[float] = None):
        resp = schemas.LyricsResponse(lyrics=lyrics.strip(), source=source, isSynced=synced)
        LYRICS_CACHE.set(video_id, resp, ttl=ttl)
        return resp

    song_title = song_artist = None
    duration_s = None
    try:
        details = (yt.get_song(video_id) or {}).get("videoDetails", {}) or {}
        song_title = details.get("title")
        song_artist = details.get("author")
        duration_s = int(details.get("lengthSeconds") or 0) or None
    except Exception:
        pass

    clean_title = clean_artist = None
    if song_title and song_artist:
        clean_title, clean_artist = sanitize_metadata_for_lyrics(song_title, song_artist)

        # 1. LRCLIB first: it's the only source with time-synced lyrics.
        try:
            data = _lrclib_lookup(clean_title, clean_artist, duration_s)
            if data:
                if (data.get("syncedLyrics") or "").strip():
                    return done(data["syncedLyrics"], "LRCLIB (Synced)", True)
                plain_lrclib = (data.get("plainLyrics") or "").strip()
            else:
                plain_lrclib = ""
        except Exception as e:
            logger.info("LRCLIB lookup failed for %s - %s: %s", clean_title, clean_artist, e)
            plain_lrclib = ""
    else:
        plain_lrclib = ""

    # 2. Official YouTube Music lyrics (plain text).
    try:
        lyrics_id = (yt.get_watch_playlist(videoId=video_id, limit=1) or {}).get("lyrics")
        if lyrics_id:
            data = yt.get_lyrics(lyrics_id) or {}
            if (data.get("lyrics") or "").strip():
                return done(data["lyrics"], data.get("source") or "YouTube Music")
    except Exception:
        pass

    if plain_lrclib:
        return done(plain_lrclib, "LRCLIB")

    # 3. lyrics.ovh as a last resort.
    if clean_title and clean_artist:
        try:
            r = httpx.get(
                f"https://api.lyrics.ovh/v1/{quote(clean_artist, safe='')}/{quote(clean_title, safe='')}",
                headers={"User-Agent": "PKPMusic/1.0"},
                timeout=4.0,
            )
            if r.status_code == 200 and (r.json().get("lyrics") or "").strip():
                return done(r.json()["lyrics"], "Lyrics.ovh")
        except Exception:
            pass

    # Empty 200 so web clients don't log 404s; cache misses briefly so we retry later.
    return done("", "None", ttl=3600)


# ------------------------------------------------------------------ Artist / Album

def extract_duration_ms(item):  # kept for backwards compatibility with other modules
    return duration_ms(item)


@router.get("/artist/{channel_id}", response_model=schemas.ArtistDetail)
def get_artist(channel_id: str):
    try:
        artist = yt.get_artist(channel_id)
    except Exception as e:
        raise _upstream_error("this artist", e)

    artist_name = artist.get("name") or "Unknown"
    songs_section = artist.get("songs") or {}
    songs_list = songs_section.get("results") or []
    if songs_section.get("browseId"):
        try:
            songs_list = (yt.get_playlist(songs_section["browseId"], limit=100) or {}).get("tracks") or songs_list
        except Exception as e:
            logger.info("Artist songs playlist failed for %s: %s", channel_id, e)

    songs = []
    seen = set()
    for s in songs_list:
        song = track_to_song(s, artist=artist_name)
        if song and song.id not in seen:
            seen.add(song.id)
            song.cover_art_url = upscale_thumbnail(song.cover_art_url)
            songs.append(song)

    albums = list((artist.get("albums") or {}).get("results") or []) + list((artist.get("singles") or {}).get("results") or [])
    return schemas.ArtistDetail(
        name=artist_name,
        description=artist.get("description"),
        views=artist.get("views"),
        subscribers=artist.get("subscribers"),
        thumbnails=artist.get("thumbnails") or [],
        songs=songs,
        albums=albums,
    )


@router.get("/album/{browse_id}", response_model=schemas.AlbumDetail)
def get_album(browse_id: str):
    try:
        if browse_id.startswith(("VL", "PL", "RD", "OLAK")):
            album = yt.get_playlist(browse_id, limit=300)
        else:
            album = yt.get_album(browse_id)
    except Exception as e:
        raise _upstream_error("this album", e)

    album_cover = upscale_thumbnail(extract_thumbnail_url(album))
    album_artist = None
    if album.get("artists"):
        album_artist = ", ".join(a["name"] for a in album["artists"] if a.get("name"))
    songs = []
    for track in album.get("tracks") or []:
        song = track_to_song(track, album=album.get("title"), album_id=browse_id, cover=album_cover)
        if song:
            if song.artist == "Unknown Artist" and album_artist:
                song.artist = album_artist
            song.cover_art_url = upscale_thumbnail(song.cover_art_url) or album_cover
            songs.append(song)
    return schemas.AlbumDetail(
        title=album.get("title") or "Unknown",
        description=album.get("description") or "",
        trackCount=album.get("trackCount") or len(songs),
        thumbnails=album.get("thumbnails") or [],
        songs=songs,
    )


@router.get("/songs/{video_id}/album", response_model=dict)
def get_song_album(video_id: str, db: Session = Depends(get_db)):
    """Resolve album browse_id for a given song video ID."""
    db_song = crud.get_song(db, song_id=video_id)
    if db_song and db_song.album_id:
        return {"album_id": db_song.album_id, "album_name": db_song.album}

    def remember(album_id, album_name):
        if db_song:
            db_song.album_id = album_id
            if not db_song.album and album_name:
                db_song.album = album_name
            db.commit()
        return {"album_id": album_id, "album_name": album_name}

    try:
        tracks = (yt.get_watch_playlist(videoId=video_id, limit=5) or {}).get("tracks") or []
        if tracks and isinstance(tracks[0].get("album"), dict) and tracks[0]["album"].get("id"):
            return remember(tracks[0]["album"]["id"], tracks[0]["album"].get("name"))
    except Exception:
        pass

    title = db_song.title if db_song else None
    artist = db_song.artist if db_song else None
    if not title:
        try:
            details = (yt.get_song(video_id) or {}).get("videoDetails", {})
            title, artist = details.get("title"), details.get("author")
        except Exception:
            pass
    if title:
        try:
            results = yt.search(f"{title} {artist or ''}".strip(), filter="albums", limit=5)
        except Exception as e:
            raise _upstream_error("album info", e)
        if results and results[0].get("browseId"):
            return remember(results[0]["browseId"], results[0].get("title"))

    raise HTTPException(status_code=404, detail="Album not found for this song")


# ------------------------------------------------------------------ History & Favorites

@router.post("/history/", response_model=schemas.History)
def add_to_history(history: schemas.HistoryCreate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if not crud.ensure_song(db, history.song_id, history.song):
        raise HTTPException(status_code=404, detail="Song not found and could not be fetched from YouTube")
    row = crud.add_to_history(db, history, current_user.id)
    from app.api.routers.dashboard import mark_dashboard_stale
    mark_dashboard_stale(current_user.id)
    return row


@router.get("/history/", response_model=List[schemas.History])
def get_history(limit: int = Query(50, ge=1, le=500), current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_history(db, user_id=current_user.id, limit=limit)


@router.post("/favorites/", response_model=schemas.Favorite)
def add_favorite(favorite: schemas.FavoriteCreate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """Toggle a song in the user's Liked Songs."""
    if not crud.ensure_song(db, favorite.song_id, favorite.song):
        raise HTTPException(status_code=404, detail="Song not found and could not be fetched from YouTube")
    fav, _ = crud.add_favorite(db, favorite, current_user.id)
    from app.api.routers.dashboard import clear_dashboard_cache
    clear_dashboard_cache(current_user.id)
    return fav


@router.get("/favorites/", response_model=List[schemas.Favorite])
def get_favorites(current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_favorites(db, current_user.id)


# ------------------------------------------------------------------ Up next / related

@router.get("/upnext/{video_id}", response_model=List[schemas.SongBase])
def get_upnext(video_id: str):
    try:
        watch_playlist = yt.get_watch_playlist(videoId=video_id, limit=30)
    except Exception as e:
        raise _upstream_error("up next", e)
    songs = []
    for track in (watch_playlist or {}).get("tracks") or []:
        song = track_to_song(track)
        if song:
            song.cover_art_url = upscale_thumbnail(song.cover_art_url)
            songs.append(song)
    return songs


@router.get("/songs/{video_id}/related", response_model=dict)
@router.get("/{video_id}/related", response_model=dict)
def get_song_related(video_id: str):
    try:
        related_browse_id = (yt.get_watch_playlist(videoId=video_id) or {}).get("related")
    except Exception as e:
        raise _upstream_error("related songs", e)
    if not related_browse_id:
        raise HTTPException(status_code=404, detail="No related content found for this song")
    try:
        return {"related": yt.get_song_related(related_browse_id)}
    except Exception as e:
        raise _upstream_error("related songs", e)


@router.get("/songs/{video_id}/credits", response_model=dict)
@router.get("/{video_id}/credits", response_model=dict)
def get_song_credits(video_id: str, browse_id: str = None):
    try:
        return {"credits": yt.get_song_credits(browse_id or video_id)}
    except Exception as e:
        raise _upstream_error("credits", e)


@router.get("/songs/artist/{channel_id}/albums", response_model=dict)
@router.get("/artist/{channel_id}/albums", response_model=dict)
def get_artist_albums_endpoint(channel_id: str, params: str = ""):
    try:
        if not params:
            albums_info = (yt.get_artist(channel_id) or {}).get("albums") or {}
            if albums_info.get("browseId"):
                channel_id = albums_info["browseId"]
                params = albums_info.get("params", "")
            elif albums_info.get("results"):
                return {"albums": albums_info["results"]}
        return {"albums": yt.get_artist_albums(channel_id, params)}
    except Exception as e:
        raise _upstream_error("albums", e)
