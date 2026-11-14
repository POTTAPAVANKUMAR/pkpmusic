from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, BackgroundTasks
from sqlalchemy.orm import Session
from typing import List
import csv
import io
from app import schemas
from app.crud import crud
from app.core import security as auth
from app.db.database import get_db, SessionLocal
from app.services.youtube import yt
from app.db import models
from app.api.image_utils import upscale_thumbnail
import logging

logger = logging.getLogger("pkpmusic.playlists")

router = APIRouter(prefix="/playlists", tags=["playlists"])

@router.post("/", response_model=schemas.Playlist)
def create_playlist(playlist: schemas.PlaylistCreate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.create_user_playlist(db, playlist, current_user.id)

@router.get("/", response_model=List[schemas.Playlist])
def get_playlists(skip: int = 0, limit: int = 100, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_user_playlists(db, current_user.id, skip=skip, limit=limit)

@router.post("/{playlist_id}/items", response_model=schemas.PlaylistItem)
def add_song_to_playlist(playlist_id: int, item: schemas.PlaylistItemCreate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if not crud.get_user_playlist(db, playlist_id, current_user.id):
        raise HTTPException(status_code=404, detail="Playlist not found")
    if not crud.ensure_song(db, item.song_id, item.song):
        raise HTTPException(status_code=404, detail="Song not found and could not be fetched from YouTube")
    return crud.add_song_to_playlist(db, playlist_id=playlist_id, item=item)

@router.delete("/{playlist_id}")
def delete_playlist(playlist_id: int, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    success = crud.delete_user_playlist(db, playlist_id=playlist_id, user_id=current_user.id)
    if not success:
        raise HTTPException(status_code=404, detail="Playlist not found or unauthorized")
    return {"message": "Playlist deleted successfully"}

@router.delete("/{playlist_id}/items/{song_id}")
def remove_song_from_playlist(playlist_id: int, song_id: str, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    success = crud.remove_song_from_playlist(db, playlist_id=playlist_id, song_id=song_id, user_id=current_user.id)
    if not success:
        raise HTTPException(status_code=404, detail="Song or playlist not found")
    return {"message": "Song removed from playlist"}

MAX_CSV_BYTES = 5 * 1024 * 1024

@router.post("/import/csv")
async def import_playlist_csv(background_tasks: BackgroundTasks, file: UploadFile = File(...), current_user: models.User = Depends(auth.get_current_user)):
    content = await file.read(MAX_CSV_BYTES + 1)
    if len(content) > MAX_CSV_BYTES:
        raise HTTPException(status_code=413, detail="CSV file is too large (max 5 MB)")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="CSV must be UTF-8 encoded")
    background_tasks.add_task(process_csv_import, text, user_id=current_user.id)
    return {"message": "Import process started in the background. Songs and playlists will gradually appear in your library."}


def process_csv_import(csv_text: str, user_id: int):
    db = SessionLocal()
    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        # Only this user's playlists (previously this matched other users' playlists by name).
        playlist_map = {p.name: p.id for p in crud.get_user_playlists(db, user_id, limit=1000)}
        favorite_ids = {f.song_id for f in crud.get_favorites(db, user_id=user_id)}
        playlist_song_ids = {}

        imported_count = 0
        for row in reader:
            title = (row.get("Track name") or row.get("Track Name") or row.get("Title") or row.get("title") or "").strip()
            artist = (row.get("Artist name") or row.get("Artist Name") or row.get("Artist") or row.get("artist") or "").strip()
            playlist_name = (row.get("Playlist name") or "").strip()
            if not title:
                continue
            try:
                results = yt.search(f"{title} {artist}".strip(), filter="songs", limit=5)
                top_hit = next((r for r in results if r.get("videoId")), None)
                if not top_hit:
                    continue
                video_id = top_hit["videoId"]
                album = top_hit.get("album") if isinstance(top_hit.get("album"), dict) else {}
                crud.ensure_song(db, video_id, schemas.SongBase(
                    id=video_id,
                    title=top_hit.get("title") or title,
                    artist=", ".join(a["name"] for a in top_hit.get("artists") or [] if a.get("name")) or artist or "Unknown",
                    album=album.get("name"),
                    album_id=album.get("id"),
                    duration_ms=(top_hit.get("duration_seconds") or 0) * 1000 or None,
                    cover_art_url=upscale_thumbnail(top_hit["thumbnails"][-1]["url"]) if top_hit.get("thumbnails") else None,
                ))

                if playlist_name in ("Library Songs", "My Likes", "Library Albums", ""):
                    if video_id not in favorite_ids:
                        crud.add_favorite(db, schemas.FavoriteCreate(song_id=video_id), user_id=user_id)
                        favorite_ids.add(video_id)
                else:
                    if playlist_name not in playlist_map:
                        new_p = crud.create_user_playlist(db, schemas.PlaylistCreate(name=playlist_name[:100]), user_id=user_id)
                        playlist_map[playlist_name] = new_p.id
                    pid = playlist_map[playlist_name]
                    if pid not in playlist_song_ids:
                        playlist_song_ids[pid] = {
                            i.song_id for i in db.query(models.PlaylistItem).filter(models.PlaylistItem.playlist_id == pid)
                        }
                    if video_id not in playlist_song_ids[pid]:
                        crud.add_song_to_playlist(db, playlist_id=pid, item=schemas.PlaylistItemCreate(song_id=video_id))
                        playlist_song_ids[pid].add(video_id)
                imported_count += 1
            except Exception as e:
                db.rollback()
                logger.warning("Error importing %r: %s", title, e)
        logger.info("CSV import for user %s complete: %d songs imported", user_id, imported_count)
    finally:
        db.close()
