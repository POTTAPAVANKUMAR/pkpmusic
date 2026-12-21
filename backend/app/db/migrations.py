"""Idempotent schema upgrades for existing databases.

``Base.metadata.create_all`` creates missing tables but never alters existing ones, which
previously required running ALTER TABLE by hand on the Pi (see DEPLOYMENT.md). This
module adds any missing nullable columns and the indexes the hot queries rely on.
Safe to run on every startup for both SQLite and PostgreSQL.
"""
import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger("pkpmusic.migrations")

# table -> {column: SQL type}; columns must be nullable (or have a default) to add safely.
_COLUMNS = {
    "users": {
        "otp_code": "VARCHAR",
        "otp_expires_at": "FLOAT",
        "profile_picture_url": "VARCHAR",
        "is_active": "BOOLEAN",
    },
    "songs": {
        "album_id": "VARCHAR",
        "bpm": "FLOAT",
        "energy": "FLOAT",
        "danceability": "FLOAT",
    },
    "history": {
        "duration_listened_ms": "INTEGER",
        "completed": "BOOLEAN",
        "source": "VARCHAR",
    },
}

_INDEXES = [
    ("ix_history_user_id_id", "history", "user_id, id"),
    ("ix_favorites_user_song", "favorites", "user_id, song_id"),
    ("ix_playlist_items_playlist", "playlist_items", "playlist_id, position"),
    ("ix_playlists_owner", "playlists", "owner_id"),
    ("ix_bookmarks_user_item", "bookmarks", "user_id, item_id"),
    ("ix_friendships_user_status", "friendships", "user_id, status"),
    ("ix_friendships_friend_status", "friendships", "friend_id, status"),
    ("ix_messages_pair_ts", "messages", "sender_id, receiver_id, timestamp"),
    ("ix_ai_recs_user", "ai_recommendations", "user_id"),
    ("ix_rec_feedback_user", "recommendation_feedback", "user_id, feedback_type"),
]


def run_migrations(engine: Engine) -> None:
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    with engine.begin() as conn:
        for table, columns in _COLUMNS.items():
            if table not in existing_tables:
                continue
            present = {c["name"] for c in inspector.get_columns(table)}
            for column, sql_type in columns.items():
                if column not in present:
                    logger.info("Adding missing column %s.%s", table, column)
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))

        for name, table, cols in _INDEXES:
            if table in existing_tables:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})"))


def shrink_oversized_avatars(session_factory) -> None:
    """One-off cleanup: downscale avatars stored as multi-MB base64 data URLs."""
    from app.api.image_utils import shrink_data_url_image
    from app.db import models

    db = session_factory()
    try:
        users = db.query(models.User).filter(models.User.profile_picture_url.like("data:image%")).all()
        changed = 0
        for user in users:
            if len(user.profile_picture_url or "") > 120_000:
                smaller = shrink_data_url_image(user.profile_picture_url)
                if len(smaller) < len(user.profile_picture_url):
                    user.profile_picture_url = smaller
                    changed += 1
        if changed:
            db.commit()
            logger.info("Downscaled %d oversized profile pictures", changed)
    except Exception as e:
        db.rollback()
        logger.warning("Avatar cleanup skipped: %s", e)
    finally:
        db.close()
