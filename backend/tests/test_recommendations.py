"""Unit and integration tests for the hybrid recommendation engine and dashboard ranking.

Run from backend/:  ENABLE_SCHEDULER=0 python -m pytest -q
"""
from types import SimpleNamespace
import os
import sys
import tempfile

_db_dir = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_db_dir}/test_recs.db")
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("ENABLE_SCHEDULER", "0")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from app.api.routers import dashboard  # noqa: E402
from app.crud import crud  # noqa: E402
from app.db import models  # noqa: E402
from app.db.database import Base, SessionLocal, engine  # noqa: E402
from app.ml.recommender import run_ml_pipeline  # noqa: E402
from app.services import youtube  # noqa: E402
from app.services.rec_utils import (  # noqa: E402
    clean_title_for_matching,
    compute_user_song_profile,
    diversify_recommendations,
    is_valid_song_duration,
    primary_artist,
    split_artists,
    track_dedupe_key,
)


def _song(sid, title, artist, album=None, duration_ms=200_000):
    return SimpleNamespace(id=sid, title=title, artist=artist, album=album, duration_ms=duration_ms)


def test_noise_stripping_and_dedupe_key():
    assert clean_title_for_matching("Naatu Naatu (Official Lyric Video) | RRR") == "naatu naatu"
    assert clean_title_for_matching("Naatu Naatu [Full Audio] - 4K") == "naatu naatu"
    assert track_dedupe_key("Naatu Naatu (Official Video)", "Rahul Sipligunj - Topic") == (
        track_dedupe_key("Naatu Naatu [Lyrics]", "Rahul Sipligunj, Kaala Bhairava")
    )
    # Non-Latin Unicode titles (including Indic vowel signs/matras) survive intact.
    assert clean_title_for_matching("నాటు నాటు (Official Video)") == "నాటు నాటు"


def test_artist_splitting_and_primary():
    assert split_artists("Anirudh Ravichander, Arijit Singh feat. Jonita - Topic") == [
        "Anirudh Ravichander",
        "Arijit Singh",
        "Jonita",
    ]
    assert primary_artist("A. R. Rahman - Topic") == "A. R. Rahman"
    assert primary_artist("Unknown Artist") == ""


def test_duration_filter():
    assert is_valid_song_duration(None) is True
    assert is_valid_song_duration(0) is True
    assert is_valid_song_duration(200_000) is True
    assert is_valid_song_duration(20_000) is False      # intro/snippet
    assert is_valid_song_duration(25 * 60_000) is False  # jukebox


def test_user_profile_weights_and_diverse_seeds():
    s1 = _song("s1", "Track 1", "Artist A")
    s2 = _song("s2", "Track 2", "Artist A")
    s3 = _song("s3", "Track 3", "Artist B")
    s4 = _song("s4", "Track 4", "Artist C")

    favs = [SimpleNamespace(song_id="s1", song=s1)]
    playlists = [SimpleNamespace(song_id="s3", song=s3)]
    history = [
        SimpleNamespace(song_id="s2", song=s2, played_at="2026-12-20T12:00:00Z"),
        SimpleNamespace(song_id="s4", song=s4, played_at="2026-01-01T12:00:00Z"),
    ]
    bookmarks = [SimpleNamespace(item_type="artist", title="Artist B")]

    prof = compute_user_song_profile(
        favs,
        playlists,
        history,
        bookmarks,
        now=1797768000.0,  # ~2026-12-20T12:00:00Z
        seed_limit=3,
        seed_max_per_artist=1,
    )
    assert prof.song_weights["s1"] > prof.song_weights["s3"] > prof.song_weights["s4"]
    # Artist A must not occupy two seed slots when max_per_artist=1.
    assert "s1" in prof.top_seed_ids and "s3" in prof.top_seed_ids
    assert prof.top_artists[0] == "Artist B"  # playlist + bookmark boost
    assert {"s1", "s2", "s3", "s4"} == prof.excluded_ids


def test_diversify_recommendations_caps_and_avoids_clumping():
    items = [
        {"id": "1", "artist": "Artist A"},
        {"id": "2", "artist": "Artist A"},
        {"id": "3", "artist": "Artist A"},
        {"id": "4", "artist": "Artist B"},
        {"id": "5", "artist": "Artist C"},
    ]
    out = diversify_recommendations(items, artist_fn=lambda x: x["artist"], limit=5, max_per_artist=2)
    assert len(out) == 4  # 3rd Artist A track dropped when allow_overflow=False
    assert sum(1 for x in out if x["artist"] == "Artist A") == 2
    for prev, cur in zip(out, out[1:]):
        assert prev["artist"] != cur["artist"]


def test_hybrid_ml_pipeline_end_to_end(monkeypatch):
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        # Clean tables so test is idempotent.
        for tbl in (
            models.AIRecommendation,
            models.MLJobRun,
            models.Favorite,
            models.History,
            models.PlaylistItem,
            models.Playlist,
            models.Bookmark,
            models.Friendship,
            models.Song,
            models.User,
        ):
            db.query(tbl).delete()
        db.commit()

        u1 = models.User(username="rec_u1", email="rec_u1@example.com", hashed_password="x")
        u2 = models.User(username="rec_u2", email="rec_u2@example.com", hashed_password="x")
        db.add_all([u1, u2])
        db.commit()
        db.refresh(u1)
        db.refresh(u2)

        # Friends
        db.add(models.Friendship(user_id=u1.id, friend_id=u2.id, status="accepted", created_at=1.0))

        songs = [
            models.Song(id="seed_a1", title="Midnight Sky (Official Lyric Video)", artist="Artist A", album="Night", duration_ms=200_000),
            models.Song(id="seed_b1", title="Golden Hour", artist="Artist B", album="Sun", duration_ms=210_000),
            models.Song(id="dup_a1", title="Midnight Sky [Full Audio]", artist="Artist A - Topic", album="Night", duration_ms=200_000),
            models.Song(id="junk_noise", title="Unrelated (Official Lyric Video)", artist="Artist Z", album="Other", duration_ms=200_000),
            models.Song(id="artist_a2", title="Starlight", artist="Artist A", album="Night", duration_ms=200_000),
            models.Song(id="artist_a3", title="Moonbeam", artist="Artist A", album="Night", duration_ms=200_000),
            models.Song(id="artist_a4", title="Eclipse", artist="Artist A", album="Night", duration_ms=200_000),
            models.Song(id="friend_pick", title="Ocean Breeze", artist="Artist C", album="Wave", duration_ms=200_000),
            models.Song(id="jukebox_long", title="Nonstop Artist A Hits", artist="Artist A", duration_ms=40 * 60_000),
        ]
        db.add_all(songs)
        db.commit()

        # User 1 favorites seed_a1 and plays seed_b1
        db.add(models.Favorite(user_id=u1.id, song_id="seed_a1"))
        db.add(models.History(user_id=u1.id, song_id="seed_b1", played_at="2026-12-20T10:00:00Z"))

        # User 2 (friend) shares seed_a1 in a playlist with friend_pick and also favorites friend_pick
        pl = models.Playlist(name="Chill", description="", owner_id=u2.id)
        db.add(pl)
        db.commit()
        db.refresh(pl)
        db.add_all([
            models.PlaylistItem(playlist_id=pl.id, song_id="seed_a1", position=0),
            models.PlaylistItem(playlist_id=pl.id, song_id="friend_pick", position=1),
            models.Favorite(user_id=u2.id, song_id="friend_pick"),
        ])
        db.commit()

        # Fake YT radio returns a consensus hit present in BOTH seed radios.
        def fake_watch_playlist(videoId=None, radio=False, limit=25):
            if videoId == "seed_a1":
                return {"tracks": [
                    {"videoId": "yt_consensus", "title": "Bridge Song", "artists": [{"name": "Artist D"}], "length": "3:30"},
                    {"videoId": "yt_single_a", "title": "Solo A", "artists": [{"name": "Artist E"}], "length": "3:10"},
                ]}
            if videoId == "seed_b1":
                return {"tracks": [
                    {"videoId": "yt_consensus", "title": "Bridge Song", "artists": [{"name": "Artist D"}], "length": "3:30"},
                ]}
            return {"tracks": []}

        monkeypatch.setattr(youtube.yt, "get_watch_playlist", fake_watch_playlist, raising=False)

        run_ml_pipeline(enable_yt_expansion=True)

        recs = crud.get_ai_recommendations(db, u1.id)
        rec_ids = [r.song_id for r in recs]

        # Played/favorited seeds, duplicate lyric upload, and long jukebox are excluded.
        assert "seed_a1" not in rec_ids
        assert "seed_b1" not in rec_ids
        assert "dup_a1" not in rec_ids
        assert "jukebox_long" not in rec_ids

        # Noise-only "(Official Lyric Video)" match should NOT sneak in.
        assert "junk_noise" not in rec_ids

        # Multi-seed YT consensus hit and friend favorite must be surfaced with honest reasons.
        assert "yt_consensus" in rec_ids
        assert "friend_pick" in rec_ids
        reasons_by_id = {r.song_id: r.reason for r in recs}
        assert "several" in reasons_by_id["yt_consensus"].lower()
        assert "friend" in reasons_by_id["friend_pick"].lower()

        # Artist A capped at max 2 recommendations.
        artist_a_recs = [r for r in recs if r.song and r.song.artist == "Artist A"]
        assert len(artist_a_recs) <= 2

        # Consensus song was persisted into the songs table automatically.
        assert crud.get_song(db, "yt_consensus") is not None

        # Dashboard _ai_section filters out a song as soon as the user plays it later.
        sec = dashboard._ai_section(db, u1.id, exclude_ids={"yt_consensus"})
        assert sec is not None
        assert "yt_consensus" not in [i.id for i in sec.items]
    finally:
        db.close()


def test_dashboard_recommended_consensus_and_dedupe(monkeypatch):
    def fake_watch_playlist(videoId=None, radio=False, limit=25):
        if videoId == "seed1":
            return {"tracks": [
                {"videoId": "dup_1", "title": "Song X (Official Video)", "artists": [{"name": "Artist X"}], "length": "3:20"},
                {"videoId": "dup_2", "title": "Song X [Lyrics]", "artists": [{"name": "Artist X - Topic"}], "length": "3:20"},
                {"videoId": "both_hit", "title": "Shared Hit", "artists": [{"name": "Artist Y"}], "length": "3:45"},
                {"videoId": "already_played", "title": "Old Song", "artists": [{"name": "Artist Z"}], "length": "3:00"},
                {"videoId": "too_long", "title": "Mega Jukebox", "artists": [{"name": "Mix"}], "length": "45:00"},
            ]}
        if videoId == "seed2":
            return {"tracks": [
                {"videoId": "only_2", "title": "Track 2", "artists": [{"name": "Artist W"}], "length": "3:15"},
                {"videoId": "both_hit", "title": "Shared Hit", "artists": [{"name": "Artist Y"}], "length": "3:45"},
            ]}
        return {"tracks": []}

    monkeypatch.setattr(youtube.yt, "get_watch_playlist", fake_watch_playlist, raising=False)

    sec = dashboard._recommended_section(
        ["seed1", "seed2"],
        "Artist X similar songs",
        exclude_ids={"already_played"},
        exclude_keys=set(),
    )
    assert sec is not None
    ids = [i.id for i in sec.items]
    assert ids[0] == "both_hit"  # multi-seed consensus wins top spot
    assert "too_long" not in ids
    # Duplicate Song X uploads collapsed to a single entry.
    assert len([i for i in ids if i in ("dup_1", "dup_2")]) == 1
    reasons = {i.id: i.reason for i in sec.items}
    assert "several" in (reasons["both_hit"] or "").lower()


def test_feedback_skips_and_completion_weighting():
    s_done = _song("done", "Completed", "Good Artist")
    s_plain = _song("plain", "Plain", "Good Artist")
    s_skip = _song("skip", "Skipped", "Bad Vibe")
    s_disliked = _song("disliked", "Disliked", "Good Artist")
    s_blocked = _song("blocked", "Blocked Track", "Blocked Artist")

    history = [
        SimpleNamespace(song_id="done", song=s_done, played_at="2026-12-20T12:00:00Z", duration_listened_ms=180_000, completed=True),
        SimpleNamespace(song_id="plain", song=s_plain, played_at="2026-12-20T12:00:00Z"),
        SimpleNamespace(song_id="skip", song=s_skip, played_at="2026-12-20T12:00:00Z", duration_listened_ms=10_000, completed=False),
        SimpleNamespace(song_id="disliked", song=s_disliked, played_at="2026-12-20T12:00:00Z", duration_listened_ms=150_000, completed=True),
        SimpleNamespace(song_id="blocked", song=s_blocked, played_at="2026-12-20T12:00:00Z", duration_listened_ms=150_000, completed=True),
    ]
    feedback = [
        SimpleNamespace(feedback_type="dislike", song_id="disliked", artist_name=None),
        SimpleNamespace(feedback_type="block_artist", song_id=None, artist_name="Blocked Artist"),
    ]
    prof = compute_user_song_profile([], [], history, [], feedback, now=1797768000.0)
    assert "done" in prof.song_weights and "plain" in prof.song_weights
    assert prof.song_weights["done"] > prof.song_weights["plain"]
    assert "skip" not in prof.song_weights  # early skip never becomes a positive seed
    assert "disliked" not in prof.song_weights
    assert "blocked" not in prof.song_weights
    assert "blocked artist" in prof.blocked_artist_keys
    assert prof.top_artists == ["Good Artist"]


def test_ml_pipeline_respects_blocks_and_get_song_related(monkeypatch):
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        for tbl in (
            models.AIRecommendation,
            models.RecommendationFeedback,
            models.MLJobRun,
            models.Favorite,
            models.History,
            models.PlaylistItem,
            models.Playlist,
            models.Bookmark,
            models.Friendship,
            models.Song,
            models.User,
        ):
            db.query(tbl).delete()
        db.commit()

        u = models.User(username="fb_user", email="fb_user@example.com", hashed_password="x")
        f = models.User(username="fb_friend", email="fb_friend@example.com", hashed_password="x")
        db.add_all([u, f])
        db.commit()
        db.refresh(u)
        db.refresh(f)
        db.add(models.Friendship(user_id=u.id, friend_id=f.id, status="accepted", created_at=1.0))

        db.add_all([
            models.Song(id="s_seed", title="Seed Song", artist="Seed Artist", duration_ms=200_000),
            models.Song(id="s_blocked", title="Nope Song", artist="Nope Artist", duration_ms=200_000),
            models.Song(id="s_friend_ok", title="Cool Friend Track", artist="Friend Artist", duration_ms=200_000),
        ])
        db.commit()
        db.add(models.Favorite(user_id=u.id, song_id="s_seed"))
        db.add(models.Favorite(user_id=f.id, song_id="s_blocked"))
        db.add(models.Favorite(user_id=f.id, song_id="s_friend_ok"))
        db.add(models.RecommendationFeedback(user_id=u.id, artist_name="Nope Artist", feedback_type="block_artist", created_at=1.0))
        db.commit()

        def fake_watch(videoId=None, radio=False, limit=25):
            return {
                "tracks": [{"videoId": "yt_blk", "title": "Blocked YT", "artists": [{"name": "Nope Artist"}], "length": "3:00"}],
                "related": "REL_ID",
            }

        def fake_related(browse_id):
            assert browse_id == "REL_ID"
            return [{"title": "You might also like", "contents": [
                {"videoId": "yt_rel_1", "title": "Curated Gem", "artists": [{"name": "Rel Artist"}], "length": "3:25"},
            ]}]

        monkeypatch.setattr(youtube.yt, "get_watch_playlist", fake_watch, raising=False)
        monkeypatch.setattr(youtube.yt, "get_song_related", fake_related, raising=False)

        run_ml_pipeline(enable_yt_expansion=True)
        recs = crud.get_ai_recommendations(db, u.id)
        rec_ids = [r.song_id for r in recs]
        assert "yt_rel_1" in rec_ids
        assert "s_blocked" not in rec_ids
        assert "yt_blk" not in rec_ids

        # Friends Are Listening To shelf skips blocked artist and surfaces reason.
        friends_sec = dashboard._friends_listening_section(
            db, u.id, exclude_ids=set(), exclude_keys=set(), blocked_artist_keys={"nope artist"}
        )
        assert friends_sec is not None
        assert [i.id for i in friends_sec.items] == ["s_friend_ok"]
        assert friends_sec.items[0].reason == "Liked by fb_friend"
    finally:
        db.close()


def test_feedback_api_endpoints_and_history_quality(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setattr(
        youtube.yt,
        "get_song",
        lambda vid: {"videoDetails": {"title": f"Song {vid}", "author": "Artist", "lengthSeconds": "200"}},
        raising=False,
    )
    client = TestClient(app)

    r = client.post("/auth/register", json={"username": "fbapi", "email": "fbapi@example.com", "password": "secret123"})
    assert r.status_code == 200
    tok = client.post("/auth/login", json={"email": "fbapi@example.com", "password": "secret123"}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}

    # Validation checks
    assert client.post("/recommendations/feedback", json={"feedback_type": "invalid"}, headers=h).status_code == 422
    assert client.post("/recommendations/feedback", json={"feedback_type": "block_artist"}, headers=h).status_code == 422
    assert client.post("/recommendations/feedback", json={"feedback_type": "dislike"}, headers=h).status_code == 422

    # Create & dedupe dislike
    r1 = client.post("/recommendations/feedback", json={"feedback_type": "dislike", "song_id": "fb_s1"}, headers=h)
    r2 = client.post("/recommendations/feedback", json={"feedback_type": "dislike", "song_id": "fb_s1"}, headers=h)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]

    # Block artist
    rb = client.post("/recommendations/feedback", json={"feedback_type": "block_artist", "artist_name": "Spam Artist"}, headers=h)
    assert rb.status_code == 200

    # List & delete
    listed = client.get("/recommendations/feedback", headers=h).json()
    assert len(listed) == 2
    assert client.delete(f"/recommendations/feedback/{rb.json()['id']}", headers=h).status_code == 200
    assert len(client.get("/recommendations/feedback", headers=h).json()) == 1

    # History stores optional play-quality fields
    hr = client.post(
        "/history/",
        json={"song_id": "fb_h1", "duration_listened_ms": 185000, "completed": True, "source": "ai_recommendation"},
        headers=h,
    )
    assert hr.status_code == 200
    body = hr.json()
    assert body["duration_listened_ms"] == 185000
    assert body["completed"] is True
    assert body["source"] == "ai_recommendation"
