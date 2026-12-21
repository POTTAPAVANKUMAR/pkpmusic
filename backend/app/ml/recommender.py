"""Hybrid recommendation pipeline combining:
1. Clean content similarity (separate artist + cleaned title/album TF-IDF + optional audio features)
2. Collaborative filtering (playlist & user engagement co-occurrence + friend favorites)
3. Multi-seed YouTube Music radio expansion with consensus scoring
4. Deduplication, duration filtering, artist diversity capping, and honest explanations

Designed for Raspberry Pi memory limits (never builds a full N x N similarity matrix).
"""
from collections import Counter, defaultdict
import logging
import math
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import linear_kernel
from sqlalchemy.orm import joinedload

from app import schemas
from app.api.image_utils import upscale_thumbnail
from app.crud import crud
from app.db import models
from app.db.database import SessionLocal
from app.services.normalize import track_to_song
from app.services.rec_utils import (
    clean_metadata_text,
    compute_user_song_profile,
    diversify_recommendations,
    is_artist_blocked,
    is_valid_song_duration,
    normalize_artist_key,
    primary_artist,
    primary_artist_key,
    select_diverse_seeds,
    split_artists,
    track_dedupe_key,
)
from app.services.youtube import yt

logger = logging.getLogger(__name__)

MAX_SEEDS_PER_USER = 12
MAX_YT_RADIO_SEEDS = 3
MAX_RECOMMENDATIONS = 20
MAX_PER_ARTIST = 2
MIN_CONFIDENCE_THRESHOLD = 0.08


def _artist_token_text(artist_str: Optional[str]) -> str:
    """Turn 'Anirudh, Arijit Singh - Topic' into stable token keys for exact artist similarity."""
    tokens = []
    for name in split_artists(artist_str):
        key = normalize_artist_key(name).replace(" ", "_")
        if key:
            tokens.append(key)
    return " ".join(tokens)


def _build_tfidf_matrix(texts: List[str], *, ngram_range=(1, 1), use_sublinear=False):
    if not texts:
        return None
    if not any(t.strip() for t in texts):
        return None
    try:
        vec = TfidfVectorizer(
            token_pattern=r"\S+",
            ngram_range=ngram_range,
            sublinear_tf=use_sublinear,
            min_df=1,
        )
        return vec.fit_transform(texts)
    except ValueError:
        return None


def _build_audio_matrix(songs: List[Any]) -> Tuple[Optional[np.ndarray], np.ndarray]:
    """Return L2-normalized standardized (bpm, energy, danceability) vectors and availability mask."""
    n = len(songs)
    raw = np.zeros((n, 3), dtype=np.float32)
    mask = np.zeros(n, dtype=bool)
    for i, s in enumerate(songs):
        bpm = getattr(s, "bpm", None)
        energy = getattr(s, "energy", None)
        dance = getattr(s, "danceability", None)
        if bpm is not None and energy is not None and dance is not None:
            raw[i] = [float(bpm), float(energy), float(dance)]
            mask[i] = True
    if mask.sum() < 2:
        return None, mask
    vals = raw[mask]
    mean = vals.mean(axis=0)
    std = vals.std(axis=0)
    std[std < 1e-6] = 1.0
    normed = np.zeros_like(raw)
    normed[mask] = (vals - mean) / std
    lengths = np.linalg.norm(normed[mask], axis=1, keepdims=True)
    lengths[lengths < 1e-6] = 1.0
    normed[mask] = normed[mask] / lengths
    return normed, mask


def _expand_candidates_from_youtube(
    seed_ids: List[str],
    seed_meta: Dict[str, Any],
    radio_cache: Dict[str, List[schemas.SongBase]],
    max_seeds: int = MAX_YT_RADIO_SEEDS,
) -> Tuple[Dict[str, schemas.SongBase], Dict[str, float], Dict[str, List[str]]]:
    """Fetch YouTube Music radio tracks for the user's top diverse seed songs.

    Returns ``(discovered_songs, radio_scores, seed_hits)`` where ``seed_hits`` maps
    each candidate ``song_id`` to the seed song IDs whose radio included it.
    """
    discovered: Dict[str, schemas.SongBase] = {}
    rank_scores: Dict[str, float] = defaultdict(float)
    seed_hits: Dict[str, List[str]] = defaultdict(list)

    chosen_seeds = seed_ids[:max_seeds]
    for seed_idx, seed_id in enumerate(chosen_seeds):
        if seed_id not in radio_cache:
            tracks_out: List[schemas.SongBase] = []
            try:
                watch = yt.get_watch_playlist(videoId=seed_id, radio=True, limit=25) or {}
                for t in watch.get("tracks") or []:
                    s = track_to_song(t)
                    if s and s.id != seed_id and is_valid_song_duration(s.duration_ms):
                        s.cover_art_url = upscale_thumbnail(s.cover_art_url)
                        tracks_out.append(s)
                # Pull curated "You might also like" tracks for the top seed.
                related_id = watch.get("related")
                if seed_idx == 0 and related_id:
                    try:
                        seen_out = {s.id for s in tracks_out}
                        for section in (yt.get_song_related(related_id) or []):
                            if not isinstance(section, dict):
                                continue
                            for item in (section.get("contents") or [])[:10]:
                                s = track_to_song(item)
                                if s and s.id != seed_id and s.id not in seen_out and is_valid_song_duration(s.duration_ms):
                                    s.cover_art_url = upscale_thumbnail(s.cover_art_url)
                                    tracks_out.append(s)
                                    seen_out.add(s.id)
                    except Exception as e:
                        logger.info("YT related expansion skipped for seed %s: %s", seed_id, e)
            except Exception as e:
                logger.info("YT radio expansion skipped for seed %s: %s", seed_id, e)
            radio_cache[seed_id] = tracks_out

        for rank, s in enumerate(radio_cache[seed_id]):
            if s.id == seed_id:
                continue
            discovered.setdefault(s.id, s)
            if seed_id not in seed_hits[s.id]:
                seed_hits[s.id].append(seed_id)
                # Higher radio rank scores higher; multiple seeds compound.
                rank_scores[s.id] += 1.0 / (1.0 + rank / 8.0)

    # Normalize radio scores and reward multi-seed consensus strongly.
    final_scores: Dict[str, float] = {}
    denom = max(1, len(chosen_seeds))
    for sid, raw_score in rank_scores.items():
        hits = len(seed_hits[sid])
        consensus_bonus = 0.25 * (hits - 1) if hits > 1 else 0.0
        final_scores[sid] = min(1.0, (raw_score / denom) * 0.9 + consensus_bonus)

    return discovered, final_scores, seed_hits


def _score_user_recommendations(
    *,
    user_id: int,
    songs: List[Any],
    song_to_idx: Dict[str, int],
    meta_matrix: Any,
    artist_matrix: Any,
    audio_matrix: Optional[np.ndarray],
    audio_mask: np.ndarray,
    profile: Any,
    user_song_sets: Dict[int, Dict[str, float]],
    playlist_song_sets: List[Set[str]],
    friend_ids: Set[int],
    usernames: Dict[int, str],
    radio_cache: Dict[str, List[schemas.SongBase]],
    enable_yt_expansion: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, schemas.SongBase]]:
    """Compute ranked, diverse, explained recommendations for a single user."""
    if not profile.top_seed_ids and not profile.bookmarked_artist_keys:
        return [], {}

    # 1. Local content similarity against weighted diverse seeds (k x N).
    seed_rows: List[int] = []
    seed_weights_list: List[float] = []
    seed_ids_indexed: List[str] = []
    for sid in profile.top_seed_ids:
        idx = song_to_idx.get(sid)
        w = profile.song_weights.get(sid, 0.0)
        if idx is not None and w > 0:
            seed_rows.append(idx)
            seed_weights_list.append(w)
            seed_ids_indexed.append(sid)

    n = len(songs)
    content_scores = np.zeros(n, dtype=np.float32)
    best_seed_idx = np.full(n, -1, dtype=np.int32)
    best_seed_sim = np.zeros(n, dtype=np.float32)

    if seed_rows:
        w_arr = np.array(seed_weights_list, dtype=np.float32)
        w_norm = w_arr / max(w_arr.sum(), 1e-6)

        artist_sims = (
            linear_kernel(artist_matrix[seed_rows], artist_matrix)
            if artist_matrix is not None else np.zeros((len(seed_rows), n), dtype=np.float32)
        )
        meta_sims = (
            linear_kernel(meta_matrix[seed_rows], meta_matrix)
            if meta_matrix is not None else np.zeros((len(seed_rows), n), dtype=np.float32)
        )
        combined_seed_sims = 0.55 * artist_sims + 0.45 * meta_sims

        if audio_matrix is not None:
            seed_has_audio = audio_mask[seed_rows]
            if seed_has_audio.any():
                audio_sims = np.dot(audio_matrix[seed_rows], audio_matrix.T)
                audio_sims = np.clip(audio_sims, 0.0, 1.0)
                both_mask = np.outer(seed_has_audio, audio_mask)
                combined_seed_sims = np.where(
                    both_mask,
                    0.45 * artist_sims + 0.30 * meta_sims + 0.25 * audio_sims,
                    combined_seed_sims,
                )

        content_scores = np.dot(w_norm, combined_seed_sims)
        # Track which single seed song best explains each candidate.
        arg_max = np.argmax(combined_seed_sims, axis=0)
        best_seed_idx = arg_max
        best_seed_sim = combined_seed_sims[arg_max, np.arange(n)]

    # 2. Collaborative filtering: playlist + other-user engagement co-occurrence.
    user_core_songs = {
        sid for sid, w in profile.song_weights.items() if w >= 1.5
    } or set(profile.song_weights.keys())
    collab_raw: Dict[str, float] = defaultdict(float)
    collab_seed_hits: Dict[str, int] = defaultdict(int)

    if user_core_songs:
        # Playlist co-occurrence (strong curation signal)
        for pset in playlist_song_sets:
            overlap = pset & user_core_songs
            if not overlap:
                continue
            strength = len(overlap) / math.sqrt(len(pset) * len(user_core_songs))
            for cand_id in pset - profile.excluded_ids:
                collab_raw[cand_id] += strength * 1.5
                collab_seed_hits[cand_id] += len(overlap)

        # User-based co-occurrence across other listeners
        for other_id, other_weights in user_song_sets.items():
            if other_id == user_id or not other_weights:
                continue
            other_songs = set(other_weights.keys())
            overlap = other_songs & user_core_songs
            if not overlap:
                continue
            sim = len(overlap) / math.sqrt(len(other_songs) * len(user_core_songs))
            is_friend = other_id in friend_ids
            weight_mult = 1.6 if is_friend else 1.0
            for cand_id in other_songs - profile.excluded_ids:
                cand_w = min(other_weights.get(cand_id, 1.0), 4.0) / 4.0
                collab_raw[cand_id] += sim * (0.5 + 0.5 * cand_w) * weight_mult
                collab_seed_hits[cand_id] += 1

    max_collab = max(collab_raw.values(), default=0.0)
    collab_scores = (
        {sid: val / max_collab for sid, val in collab_raw.items()}
        if max_collab > 0 else {}
    )

    # 3. Friend explicit affinity bonus
    friend_bonus: Dict[str, float] = defaultdict(float)
    friend_reason_name: Dict[str, str] = {}
    for fid in friend_ids:
        f_weights = user_song_sets.get(fid) or {}
        for sid, fw in f_weights.items():
            if sid in profile.excluded_ids or fw < 2.0:
                continue
            friend_bonus[sid] += 0.18
            if sid not in friend_reason_name and fid in usernames:
                friend_reason_name[sid] = usernames[fid]

    # 4. Bookmarked artist bonus
    max_artist_w = max(profile.artist_weights.values(), default=1.0)

    def _artist_affinity(artist_str: Optional[str]) -> Tuple[float, Optional[str]]:
        parts = split_artists(artist_str)
        best_val = 0.0
        best_name = None
        for idx, name in enumerate(parts):
            akey = normalize_artist_key(name)
            w = profile.artist_weights.get(akey, 0.0)
            if idx > 0:
                w *= 0.6
            if w > best_val:
                best_val = w
                best_name = profile.artist_display.get(akey, name)
        return min(1.0, best_val / max_artist_w), best_name

    # 5. Optional multi-seed YouTube Music radio candidate expansion
    discovered_yt: Dict[str, schemas.SongBase] = {}
    radio_scores: Dict[str, float] = {}
    radio_seed_hits: Dict[str, List[str]] = {}
    if enable_yt_expansion and profile.top_seed_ids:
        # Pick up to MAX_YT_RADIO_SEEDS strictly diverse seeds for YouTube radio.
        yt_seed_candidates = [
            (sid, profile.song_weights.get(sid, 0.0), getattr(profile.songs_by_id.get(sid), "artist", "") or "")
            for sid in profile.top_seed_ids
        ]
        yt_seeds = select_diverse_seeds(yt_seed_candidates, limit=MAX_YT_RADIO_SEEDS, max_per_artist=1)
        discovered_yt, radio_scores, radio_seed_hits = _expand_candidates_from_youtube(
            yt_seeds, profile.songs_by_id, radio_cache, max_seeds=MAX_YT_RADIO_SEEDS
        )

    # 6. Merge scores across local catalog + discovered YouTube candidates.
    candidates: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str]] = set(profile.excluded_keys)
    all_candidate_ids: Set[str] = set(song_to_idx.keys()) | set(discovered_yt.keys())

    for sid in all_candidate_ids:
        if sid in profile.excluded_ids:
            continue

        idx = song_to_idx.get(sid)
        song_obj = songs[idx] if idx is not None else discovered_yt.get(sid)
        if song_obj is None:
            continue

        duration = getattr(song_obj, "duration_ms", None)
        if not is_valid_song_duration(duration):
            continue

        title = getattr(song_obj, "title", None) or "Unknown Title"
        artist = getattr(song_obj, "artist", None) or "Unknown Artist"
        if is_artist_blocked(artist, profile.blocked_artist_keys):
            continue

        c_score = float(content_scores[idx]) if idx is not None else 0.0
        col_score = float(collab_scores.get(sid, 0.0))
        r_score = float(radio_scores.get(sid, 0.0))
        f_score = min(0.35, float(friend_bonus.get(sid, 0.0)))
        a_aff, a_name = _artist_affinity(artist)

        # Bookmarked artist extra boost (helps surface songs even before plays).
        bm_keys = {normalize_artist_key(n) for n in split_artists(artist)} & profile.bookmarked_artist_keys
        bm_score = 0.25 if bm_keys else 0.0

        # Blend signals smoothly so no single weak signal produces garbage.
        if enable_yt_expansion and radio_scores:
            total = (
                0.38 * r_score
                + 0.30 * c_score
                + 0.20 * col_score
                + 0.12 * a_aff
                + f_score
                + bm_score
            )
        else:
            total = (
                0.50 * c_score
                + 0.32 * col_score
                + 0.18 * a_aff
                + f_score
                + bm_score
            )

        if total < MIN_CONFIDENCE_THRESHOLD:
            continue

        # Build an accurate, human-readable reason based on the strongest contributor.
        reason = _build_reason(
            sid=sid,
            song_idx=idx,
            seed_ids_indexed=seed_ids_indexed,
            best_seed_idx=best_seed_idx,
            best_seed_sim=best_seed_sim,
            songs_by_id=profile.songs_by_id,
            r_score=r_score,
            radio_seed_hits=radio_seed_hits,
            c_score=c_score,
            col_score=col_score,
            f_score=f_score,
            friend_reason_name=friend_reason_name,
            bm_score=bm_score,
            artist_name=a_name,
        )

        candidates.append({
            "song_id": sid,
            "title": title,
            "artist": artist,
            "confidence_score": round(min(1.0, total), 4),
            "reason": reason,
        })

    candidates.sort(key=lambda r: r["confidence_score"], reverse=True)

    # Deduplicate by normalized (title, primary_artist) keeping highest score.
    deduped: List[Dict[str, Any]] = []
    for c in candidates:
        dkey = track_dedupe_key(c["title"], c["artist"])
        if dkey[0] and dkey in seen_keys:
            continue
        if dkey[0]:
            seen_keys.add(dkey)
        deduped.append(c)

    # Enforce per-artist diversity cap & prevent back-to-back same artist.
    diverse = diversify_recommendations(
        deduped,
        artist_fn=lambda c: c["artist"],
        limit=MAX_RECOMMENDATIONS,
        max_per_artist=MAX_PER_ARTIST,
        allow_overflow=False,
    )

    final_recs = [
        {
            "song_id": r["song_id"],
            "confidence_score": r["confidence_score"],
            "reason": r["reason"],
        }
        for r in diverse
    ]
    needed_yt = {r["song_id"]: discovered_yt[r["song_id"]] for r in diverse if r["song_id"] in discovered_yt}
    return final_recs, needed_yt


def _build_reason(
    *,
    sid: str,
    song_idx: Optional[int],
    seed_ids_indexed: List[str],
    best_seed_idx: np.ndarray,
    best_seed_sim: np.ndarray,
    songs_by_id: Dict[str, Any],
    r_score: float,
    radio_seed_hits: Dict[str, List[str]],
    c_score: float,
    col_score: float,
    f_score: float,
    friend_reason_name: Dict[str, str],
    bm_score: float,
    artist_name: Optional[str],
) -> str:
    hits = radio_seed_hits.get(sid) or []
    if len(hits) >= 2:
        return "Matches several of your recent favorites"
    if f_score > 0 and sid in friend_reason_name:
        return f"Liked by your friend {friend_reason_name[sid]}"
    if bm_score > 0 and artist_name:
        return f"Because you bookmarked {artist_name}"
    if col_score >= max(c_score, r_score) and col_score > 0.25:
        if artist_name:
            return f"Popular with listeners who like {artist_name}"
        return "Popular with listeners with similar taste"
    if r_score >= c_score and hits:
        seed_song = songs_by_id.get(hits[0])
        seed_artist = primary_artist(getattr(seed_song, "artist", None)) if seed_song else ""
        seed_title = getattr(seed_song, "title", None) if seed_song else None
        if seed_artist:
            return f"Similar vibe to {seed_artist}"
        if seed_title:
            return f"Because you listened to {seed_title}"
    if song_idx is not None and seed_ids_indexed:
        si = int(best_seed_idx[song_idx])
        if 0 <= si < len(seed_ids_indexed) and float(best_seed_sim[song_idx]) > 0.1:
            seed_song = songs_by_id.get(seed_ids_indexed[si])
            seed_artist = primary_artist(getattr(seed_song, "artist", None)) if seed_song else ""
            if seed_artist:
                return f"Similar to your listens to {seed_artist}"
    if artist_name:
        return f"Based on your interest in {artist_name}"
    return "Recommended from your listening history"


def run_ml_pipeline(enable_yt_expansion: bool = True):
    logger.info("Starting Hybrid ML Recommendation Pipeline...")

    db = SessionLocal()
    job_run = crud.create_ml_job_run(db)
    users_processed = 0
    recs_generated = 0
    now_ts = time.time()

    try:
        songs = db.query(models.Song).all()
        if not songs:
            logger.info("No songs found in DB. Exiting ML pipeline.")
            crud.update_ml_job_run(db, job_run.id, "Success", users_processed, recs_generated)
            return

        # Precompute content matrices once for all users (k x N per user, low RAM).
        meta_texts = [clean_metadata_text(s.title, s.album) for s in songs]
        artist_texts = [_artist_token_text(s.artist) for s in songs]
        meta_matrix = _build_tfidf_matrix(meta_texts, ngram_range=(1, 2), use_sublinear=True)
        artist_matrix = _build_tfidf_matrix(artist_texts, ngram_range=(1, 1), use_sublinear=False)
        audio_matrix, audio_mask = _build_audio_matrix(songs)
        song_to_idx = {s.id: i for i, s in enumerate(songs)}

        # Bulk-load engagement tables once (avoids N+1 queries per user).
        users = db.query(models.User).all()
        usernames = {u.id: u.username for u in users}

        favs_by_user: Dict[int, List[models.Favorite]] = defaultdict(list)
        for fav in db.query(models.Favorite).options(joinedload(models.Favorite.song)).all():
            favs_by_user[fav.user_id].append(fav)

        playlists = (
            db.query(models.Playlist)
            .options(joinedload(models.Playlist.items).joinedload(models.PlaylistItem.song))
            .all()
        )
        playlist_items_by_user: Dict[int, List[models.PlaylistItem]] = defaultdict(list)
        playlist_song_sets: List[Set[str]] = []
        for pl in playlists:
            pset: Set[str] = set()
            for item in pl.items:
                playlist_items_by_user[pl.owner_id].append(item)
                pset.add(item.song_id)
            if len(pset) >= 2:
                playlist_song_sets.append(pset)

        bookmarks_by_user: Dict[int, List[models.Bookmark]] = defaultdict(list)
        for bm in db.query(models.Bookmark).all():
            bookmarks_by_user[bm.user_id].append(bm)

        feedback_by_user: Dict[int, List[models.RecommendationFeedback]] = defaultdict(list)
        for fb in db.query(models.RecommendationFeedback).all():
            feedback_by_user[fb.user_id].append(fb)

        history_by_user: Dict[int, List[models.History]] = defaultdict(list)
        for h in (
            db.query(models.History)
            .options(joinedload(models.History.song))
            .order_by(models.History.id.desc())
            .all()
        ):
            if len(history_by_user[h.user_id]) < 500:
                history_by_user[h.user_id].append(h)

        friends_by_user: Dict[int, Set[int]] = defaultdict(set)
        for fr in db.query(models.Friendship).filter(models.Friendship.status == "accepted").all():
            friends_by_user[fr.user_id].add(fr.friend_id)

        # Build per-user taste profiles once so collaborative filtering can share them.
        profiles = {}
        user_song_sets: Dict[int, Dict[str, float]] = {}
        for user in users:
            prof = compute_user_song_profile(
                favorites=favs_by_user.get(user.id, ()),
                playlist_songs=playlist_items_by_user.get(user.id, ()),
                history=history_by_user.get(user.id, ()),
                bookmarks=bookmarks_by_user.get(user.id, ()),
                feedback=feedback_by_user.get(user.id, ()),
                now=now_ts,
                seed_limit=MAX_SEEDS_PER_USER,
                seed_max_per_artist=2,
            )
            profiles[user.id] = prof
            user_song_sets[user.id] = prof.song_weights

        radio_cache: Dict[str, List[schemas.SongBase]] = {}
        persisted_yt_ids: Set[str] = set(song_to_idx.keys())

        for user in users:
            users_processed += 1
            profile = profiles[user.id]
            recs, discovered_to_save = _score_user_recommendations(
                user_id=user.id,
                songs=songs,
                song_to_idx=song_to_idx,
                meta_matrix=meta_matrix,
                artist_matrix=artist_matrix,
                audio_matrix=audio_matrix,
                audio_mask=audio_mask,
                profile=profile,
                user_song_sets=user_song_sets,
                playlist_song_sets=playlist_song_sets,
                friend_ids=friends_by_user.get(user.id, set()),
                usernames=usernames,
                radio_cache=radio_cache,
                enable_yt_expansion=enable_yt_expansion,
            )

            # Persist only newly discovered YouTube tracks that actually made the cut.
            failed_yt_ids: Set[str] = set()
            for sid, song_meta in discovered_to_save.items():
                if sid not in persisted_yt_ids:
                    if crud.ensure_song(db, sid, song_meta) is not None:
                        persisted_yt_ids.add(sid)
                    else:
                        failed_yt_ids.add(sid)
            if failed_yt_ids:
                recs = [r for r in recs if r["song_id"] not in failed_yt_ids]

            if recs:
                crud.save_ai_recommendations(db, user.id, recs)
                recs_generated += len(recs)
                logger.info("Generated %d hybrid recommendations for user %d", len(recs), user.id)

            crud.update_ml_job_run(db, job_run.id, "Running", users_processed, recs_generated)

        crud.update_ml_job_run(db, job_run.id, "Success", users_processed, recs_generated)

        try:
            from app.api.routers.dashboard import clear_dashboard_cache
            clear_dashboard_cache()
        except Exception as e:
            logger.error("Error clearing dashboard cache: %s", e)
    except Exception as e:
        logger.exception("Error in ML pipeline: %s", e)
        crud.update_ml_job_run(db, job_run.id, "Failed", users_processed, recs_generated, str(e))
    finally:
        db.close()
        logger.info("Hybrid ML Pipeline finished: %d users, %d recommendations.", users_processed, recs_generated)
