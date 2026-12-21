import logging
import time
from typing import Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app import schemas
from app.db import models

logger = logging.getLogger("pkpmusic.crud")


# ---------------------------------------------------------------- Users

def get_user(db: Session, user_id: int):
    return db.query(models.User).filter(models.User.id == user_id).first()


def get_user_by_email(db: Session, email: str):
    if not email:
        return None
    email = email.strip()
    user = db.query(models.User).filter(models.User.email == email).first()
    if user is None:
        user = db.query(models.User).filter(func.lower(models.User.email) == email.lower()).first()
    return user


def get_user_by_username(db: Session, username: str):
    return db.query(models.User).filter(func.lower(models.User.username) == username.strip().lower()).first()


def create_user(db: Session, user: schemas.UserCreate):
    from app.core import security as auth  # local import avoids a circular import

    db_user = models.User(
        email=user.email.strip().lower(),
        username=user.username.strip(),
        hashed_password=auth.get_password_hash(user.password),
        is_active=True,
    )
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user


def update_user_otp(db: Session, user: models.User, otp_code: Optional[str], otp_expires_at: Optional[float]):
    user.otp_code = otp_code
    user.otp_expires_at = otp_expires_at
    db.commit()
    db.refresh(user)
    return user


def update_user_password(db: Session, user: models.User, new_password: str):
    from app.core import security as auth

    user.hashed_password = auth.get_password_hash(new_password)
    user.otp_code = None
    user.otp_expires_at = None
    db.commit()
    db.refresh(user)
    return user


def update_profile_picture(db: Session, user: models.User, profile_picture_url: str):
    user.profile_picture_url = profile_picture_url
    db.commit()
    db.refresh(user)
    return user


# ---------------------------------------------------------------- Songs

def get_songs(db: Session, skip: int = 0, limit: int = 100):
    return db.query(models.Song).offset(skip).limit(limit).all()


def get_song(db: Session, song_id: str):
    return db.query(models.Song).filter(models.Song.id == song_id).first()


def create_song(db: Session, song: schemas.SongCreate):
    db_song = models.Song(**song.model_dump())
    db.add(db_song)
    try:
        db.commit()
    except IntegrityError:
        # Another request inserted the same song concurrently; use that row.
        db.rollback()
        return get_song(db, song.id)
    db.refresh(db_song)
    return db_song


def ensure_song(db: Session, song_id: str, meta: Optional[schemas.SongBase] = None):
    """Return the Song row for ``song_id``, creating it if needed.

    Uses client-supplied metadata when present (no network), otherwise falls back to
    a YouTube lookup. Returns ``None`` if the song can't be resolved.
    """
    db_song = get_song(db, song_id)
    if db_song:
        # Opportunistically fill gaps (e.g. album info) from richer client metadata.
        if meta is not None:
            changed = False
            for field in ("album", "album_id", "cover_art_url", "duration_ms"):
                value = getattr(meta, field, None)
                if value and not getattr(db_song, field):
                    setattr(db_song, field, value)
                    changed = True
            if changed:
                db.commit()
        return db_song

    if meta is not None and meta.id == song_id and meta.title:
        return create_song(db, schemas.SongCreate(**meta.model_dump()))

    from app.services.youtube import yt
    from app.api.image_utils import upscale_thumbnail

    try:
        details = (yt.get_song(song_id) or {}).get("videoDetails", {}) or {}
    except Exception as e:
        logger.warning("Could not fetch song %s from YouTube: %s", song_id, e)
        return None
    if not details.get("title"):
        return None
    thumbnails = (details.get("thumbnail") or {}).get("thumbnails") or []
    return create_song(db, schemas.SongCreate(
        id=song_id,
        title=details.get("title", "Unknown"),
        artist=(details.get("author") or "Unknown").replace(" - Topic", ""),
        duration_ms=int(details.get("lengthSeconds") or 0) * 1000,
        cover_art_url=upscale_thumbnail(thumbnails[-1]["url"]) if thumbnails else None,
    ))


# ---------------------------------------------------------------- Playlists

def get_playlists(db: Session, skip: int = 0, limit: int = 100):
    return db.query(models.Playlist).offset(skip).limit(limit).all()


def get_user_playlists(db: Session, user_id: int, skip: int = 0, limit: int = 100):
    return (
        db.query(models.Playlist)
        .options(selectinload(models.Playlist.items).joinedload(models.PlaylistItem.song))
        .filter(models.Playlist.owner_id == user_id)
        .order_by(models.Playlist.id.asc())
        .offset(skip)
        .limit(limit)
        .all()
    )


def get_user_playlist(db: Session, playlist_id: int, user_id: int):
    return db.query(models.Playlist).filter(
        models.Playlist.id == playlist_id,
        models.Playlist.owner_id == user_id,
    ).first()


def create_user_playlist(db: Session, playlist: schemas.PlaylistCreate, user_id: int):
    db_playlist = models.Playlist(name=playlist.name, description=playlist.description, owner_id=user_id)
    db.add(db_playlist)
    db.commit()
    db.refresh(db_playlist)
    return db_playlist


def add_song_to_playlist(db: Session, playlist_id: int, item: schemas.PlaylistItemCreate):
    """Append a song to the end of a playlist. Adding a song already present is a no-op."""
    existing = db.query(models.PlaylistItem).filter(
        models.PlaylistItem.playlist_id == playlist_id,
        models.PlaylistItem.song_id == item.song_id,
    ).first()
    if existing:
        return existing
    max_pos = db.query(func.max(models.PlaylistItem.position)).filter(
        models.PlaylistItem.playlist_id == playlist_id
    ).scalar()
    db_item = models.PlaylistItem(
        playlist_id=playlist_id,
        song_id=item.song_id,
        position=(max_pos + 1) if max_pos is not None else 0,
    )
    db.add(db_item)
    db.commit()
    db.refresh(db_item)
    return db_item


def delete_user_playlist(db: Session, playlist_id: int, user_id: int):
    db_playlist = get_user_playlist(db, playlist_id, user_id)
    if not db_playlist:
        return False
    db.query(models.PlaylistItem).filter(models.PlaylistItem.playlist_id == playlist_id).delete(synchronize_session=False)
    db.delete(db_playlist)
    db.commit()
    return True


def remove_song_from_playlist(db: Session, playlist_id: int, song_id: str, user_id: int):
    if not get_user_playlist(db, playlist_id, user_id):
        return False
    item = db.query(models.PlaylistItem).filter(
        models.PlaylistItem.playlist_id == playlist_id,
        models.PlaylistItem.song_id == song_id,
    ).first()
    if not item:
        return False
    db.delete(item)
    db.commit()
    return True


# ---------------------------------------------------------------- History

def add_to_history(db: Session, history: schemas.HistoryCreate, user_id: int):
    played_at = history.played_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    db_history = models.History(
        song_id=history.song_id,
        played_at=played_at,
        user_id=user_id,
        duration_listened_ms=history.duration_listened_ms,
        completed=history.completed,
        source=history.source,
    )
    db.add(db_history)
    db.commit()
    db.refresh(db_history)
    return db_history


def get_history(db: Session, user_id: int, limit: int = 50):
    return (
        db.query(models.History)
        .options(joinedload(models.History.song))
        .filter(models.History.user_id == user_id)
        .order_by(models.History.id.desc())
        .limit(limit)
        .all()
    )


# ---------------------------------------------------------------- Favorites

def add_favorite(db: Session, favorite: schemas.FavoriteCreate, user_id: int):
    """Toggle a favourite. Returns ``(favorite_row, is_now_favorite)``."""
    existing = (
        db.query(models.Favorite)
        .options(joinedload(models.Favorite.song))
        .filter(models.Favorite.user_id == user_id, models.Favorite.song_id == favorite.song_id)
        .first()
    )
    if existing:
        # Snapshot the response before deleting; the row is detached after commit.
        snapshot = schemas.Favorite(
            id=existing.id,
            user_id=existing.user_id,
            song_id=existing.song_id,
            song=schemas.Song.model_validate(existing.song) if existing.song is not None
            else schemas.Song(id=existing.song_id, title="Unknown", artist="Unknown"),
        )
        db.delete(existing)
        db.commit()
        return snapshot, False

    db_fav = models.Favorite(song_id=favorite.song_id, user_id=user_id)
    db.add(db_fav)
    db.commit()
    db.refresh(db_fav)
    return db_fav, True


def get_favorites(db: Session, user_id: int):
    return (
        db.query(models.Favorite)
        .options(joinedload(models.Favorite.song))
        .filter(models.Favorite.user_id == user_id)
        .order_by(models.Favorite.id.desc())
        .all()
    )


# ---------------------------------------------------------------- Bookmarks

def add_bookmark(db: Session, bookmark: schemas.BookmarkCreate, user_id: int):
    existing = db.query(models.Bookmark).filter(
        models.Bookmark.user_id == user_id,
        models.Bookmark.item_id == bookmark.item_id,
    ).first()

    if existing:
        snapshot = schemas.BookmarkResponse.model_validate(existing)
        db.delete(existing)
        db.commit()
        return snapshot

    db_bookmark = models.Bookmark(**bookmark.model_dump(), user_id=user_id)
    db.add(db_bookmark)
    db.commit()
    db.refresh(db_bookmark)
    return db_bookmark


def get_bookmarks(db: Session, user_id: int):
    return db.query(models.Bookmark).filter(models.Bookmark.user_id == user_id).order_by(models.Bookmark.id.desc()).all()


# ---------------------------------------------------------------- Chat & Social

def search_users(db: Session, query: str, limit: int = 20):
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return (
        db.query(models.User)
        .filter(models.User.username.ilike(f"%{escaped}%", escape="\\"))
        .order_by(models.User.username.asc())
        .limit(limit)
        .all()
    )


def get_friendship(db: Session, user_id: int, friend_id: int):
    return db.query(models.Friendship).filter(
        models.Friendship.user_id == user_id,
        models.Friendship.friend_id == friend_id,
    ).first()


def are_friends(db: Session, user_id: int, friend_id: int) -> bool:
    return db.query(models.Friendship.id).filter(
        models.Friendship.user_id == user_id,
        models.Friendship.friend_id == friend_id,
        models.Friendship.status == "accepted",
    ).first() is not None


def send_friend_request(db: Session, user_id: int, friend_id: int):
    db_friendship = models.Friendship(user_id=user_id, friend_id=friend_id, status="pending", created_at=time.time())
    db.add(db_friendship)
    db.commit()
    db.refresh(db_friendship)
    return db_friendship


def accept_friend_request(db: Session, user_id: int, friend_id: int):
    """``user_id`` accepts the pending request that ``friend_id`` sent them."""
    db_friendship = db.query(models.Friendship).filter(
        models.Friendship.user_id == friend_id,
        models.Friendship.friend_id == user_id,
        models.Friendship.status == "pending",
    ).first()
    if not db_friendship:
        return None

    db_friendship.status = "accepted"
    reciprocal = get_friendship(db, user_id, friend_id)
    if reciprocal:
        reciprocal.status = "accepted"
    else:
        db.add(models.Friendship(user_id=user_id, friend_id=friend_id, status="accepted", created_at=time.time()))
    db.commit()
    db.refresh(db_friendship)
    return db_friendship


def _attach_users(db: Session, friendships, user_attr: str):
    ids = {getattr(f, user_attr) for f in friendships}
    users = {u.id: u for u in db.query(models.User).filter(models.User.id.in_(ids)).all()} if ids else {}
    result = []
    for f in friendships:
        u = users.get(getattr(f, user_attr))
        if u is None:  # dangling row (deleted account)
            continue
        f.friend = u
        result.append(f)
    return result


def get_friends(db: Session, user_id: int):
    friendships = db.query(models.Friendship).filter(
        models.Friendship.user_id == user_id,
        models.Friendship.status == "accepted",
    ).all()
    return _attach_users(db, friendships, "friend_id")


def get_pending_requests(db: Session, user_id: int):
    """Requests sent TO the user; ``friend`` is the sender."""
    requests = db.query(models.Friendship).filter(
        models.Friendship.friend_id == user_id,
        models.Friendship.status == "pending",
    ).order_by(models.Friendship.created_at.desc()).all()
    return _attach_users(db, requests, "user_id")


def save_message(db: Session, sender_id: int, receiver_id: int, content: str, message_type: str, timestamp: float):
    db_message = models.Message(
        sender_id=sender_id,
        receiver_id=receiver_id,
        content=content,
        message_type=message_type,
        timestamp=timestamp,
    )
    db.add(db_message)
    db.commit()
    db.refresh(db_message)
    return db_message


def get_chat_history(db: Session, user_id: int, friend_id: int, limit: int = 50, before: Optional[float] = None):
    """Newest-first page of the conversation (clients reverse for display)."""
    q = db.query(models.Message).filter(
        or_(
            and_(models.Message.sender_id == user_id, models.Message.receiver_id == friend_id),
            and_(models.Message.sender_id == friend_id, models.Message.receiver_id == user_id),
        )
    )
    if before is not None:
        q = q.filter(models.Message.timestamp < before)
    return q.order_by(models.Message.timestamp.desc(), models.Message.id.desc()).limit(limit).all()


# ---------------------------------------------------------------- AI Recommendations

def save_ai_recommendations(db: Session, user_id: int, recommendations: list):
    db.query(models.AIRecommendation).filter(models.AIRecommendation.user_id == user_id).delete(synchronize_session=False)
    now = time.time()
    for rec in recommendations:
        db.add(models.AIRecommendation(
            user_id=user_id,
            song_id=rec["song_id"],
            confidence_score=rec.get("confidence_score", 0.0),
            reason=rec.get("reason", ""),
            created_at=now,
        ))
    db.commit()


def get_ai_recommendations(db: Session, user_id: int):
    return (
        db.query(models.AIRecommendation)
        .options(joinedload(models.AIRecommendation.song))
        .filter(models.AIRecommendation.user_id == user_id)
        .order_by(models.AIRecommendation.confidence_score.desc(), models.AIRecommendation.id.asc())
        .all()
    )


# ---------------------------------------------------------------- ML Job Runs

def create_ml_job_run(db: Session):
    db_run = models.MLJobRun(status="Running", started_at=time.time())
    db.add(db_run)
    db.commit()
    db.refresh(db_run)
    return db_run


def update_ml_job_run(db: Session, run_id: int, status: str, users_processed: int, recs_generated: int, error_message: str = None):
    db_run = db.query(models.MLJobRun).filter(models.MLJobRun.id == run_id).first()
    if db_run:
        db_run.status = status
        db_run.users_processed = users_processed
        db_run.recommendations_generated = recs_generated
        db_run.error_message = error_message
        if status in ["Success", "Failed"]:
            db_run.completed_at = time.time()
        db.commit()
        db.refresh(db_run)
    return db_run


def get_ml_job_runs(db: Session, limit: int = 20):
    return db.query(models.MLJobRun).order_by(models.MLJobRun.started_at.desc()).limit(limit).all()


# ---------------------------------------------------------------- Recommendation Feedback

def add_recommendation_feedback(
    db: Session,
    feedback: schemas.RecommendationFeedbackCreate,
    user_id: int,
):
    """Record dislike/not_interested/block_artist (deduplicated) or skip events."""
    artist_clean = feedback.artist_name.strip() if feedback.artist_name else None
    if feedback.feedback_type in ("dislike", "not_interested", "block_artist"):
        q = db.query(models.RecommendationFeedback).filter(
            models.RecommendationFeedback.user_id == user_id,
            models.RecommendationFeedback.feedback_type == feedback.feedback_type,
        )
        if feedback.feedback_type == "block_artist":
            q = q.filter(func.lower(models.RecommendationFeedback.artist_name) == (artist_clean or "").lower())
        else:
            q = q.filter(models.RecommendationFeedback.song_id == feedback.song_id)
        existing = q.first()
        if existing:
            existing.created_at = time.time()
            db.commit()
            db.refresh(existing)
            return existing

    row = models.RecommendationFeedback(
        user_id=user_id,
        song_id=feedback.song_id,
        artist_name=artist_clean,
        feedback_type=feedback.feedback_type,
        created_at=time.time(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def get_recommendation_feedback(db: Session, user_id: int):
    return (
        db.query(models.RecommendationFeedback)
        .filter(models.RecommendationFeedback.user_id == user_id)
        .order_by(models.RecommendationFeedback.created_at.desc())
        .all()
    )


def delete_recommendation_feedback(db: Session, feedback_id: int, user_id: int) -> bool:
    row = (
        db.query(models.RecommendationFeedback)
        .filter(
            models.RecommendationFeedback.id == feedback_id,
            models.RecommendationFeedback.user_id == user_id,
        )
        .first()
    )
    if not row:
        return False
    db.delete(row)
    db.commit()
    return True
