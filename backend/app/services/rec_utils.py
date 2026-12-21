"""Pure helper utilities shared by the offline ML recommender and real-time dashboard.

Designed to stay dependency-free and Unicode-safe (handles Telugu, Tamil, Hindi,
and other non-Latin titles/artists alongside English tracks).
"""
from __future__ import annotations

import math
import re
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, TypeVar

T = TypeVar("T")

MIN_SONG_DURATION_MS = 45_000       # skip snippets/intros under 45 s
MAX_SONG_DURATION_MS = 12 * 60_000  # skip full-album jukeboxes / podcasts over 12 min

_ARTIST_SUFFIX_RE = re.compile(r"\s*[-–—]\s*topic\s*$|vevo\s*$", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:,|&|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\bx\b)\s*", re.IGNORECASE)

# Parenthetical/bracketed tags commonly added by YouTube uploaders.
_NOISE_BRACKET_RE = re.compile(
    r"[\(\[\{][^)\]\}]*\b("
    r"official|video|audio|lyric|lyrics|lyrical|full\s+song|full\s+video|full\s+audio|"
    r"hd|4k|8k|hq|uhd|mp3|visualizer|music\s+video|video\s+song|motion\s+picture|"
    r"soundtrack|ost|bgm|from\s+[\"']?|feat\.?|ft\.?|featuring|prod\.?|remaster(?:ed)?|"
    r"album\s+version|radio\s+edit|clean|explicit|promo|teaser|trailer|jukebox|"
    r"telugu|tamil|hindi|malayalam|kannada|english|punjabi"
    r")\b[^)\]\}]*[\)\]\}]",
    re.IGNORECASE,
)

# Pipe/dash trailing uploader noise (e.g. "Song Title | Official Lyric Video | Movie").
_NOISE_PIPE_RE = re.compile(r"\s*[\|•].*$")

_NOISE_WORDS = frozenset({
    "official", "video", "audio", "lyric", "lyrics", "lyrical", "full", "song",
    "songs", "music", "hd", "4k", "8k", "hq", "uhd", "mp3", "visualizer",
    "version", "extended", "explicit", "clean", "remaster", "remastered",
    "original", "motion", "picture", "soundtrack", "from", "feat", "ft",
    "featuring", "prod", "by", "the", "and", "of", "in", "on", "to", "for",
    "with", "a", "an", "ost", "bgm", "movie", "film", "album", "single", "ep",
    "deluxe", "bonus", "track", "promo", "teaser", "trailer", "jukebox",
    "release", "new", "latest", "hit", "hits", "superhit", "trending", "topic",
})

_GENERIC_ARTISTS = frozenset({"", "unknown", "unknown artist", "various artists", "trending", "artist"})


def _unicode_words(text: str) -> List[str]:
    """Split text into lowercase tokens keeping letters, combining marks (Indic matras), and digits."""
    norm = unicodedata.normalize("NFC", text).lower()
    chars = [ch if unicodedata.category(ch)[0] in ("L", "M", "N") else " " for ch in norm]
    return [tok for tok in "".join(chars).split() if tok]


def split_artists(artist_str: Optional[str]) -> List[str]:
    """Return cleaned individual artist names preserving order."""
    if not artist_str:
        return []
    cleaned = _ARTIST_SUFFIX_RE.sub("", artist_str).strip()
    parts = [_ARTIST_SUFFIX_RE.sub("", p).strip() for p in _ARTIST_SPLIT_RE.split(cleaned)]
    out: List[str] = []
    seen: Set[str] = set()
    for p in parts:
        key = normalize_artist_key(p)
        if key and key not in seen and key not in _GENERIC_ARTISTS:
            seen.add(key)
            out.append(p)
    return out


def normalize_artist_key(artist_str: Optional[str]) -> str:
    """Canonical lowercase key for an artist name (safe for Indic and other non-Latin scripts)."""
    if not artist_str:
        return ""
    cleaned = _ARTIST_SUFFIX_RE.sub("", artist_str).strip()
    return " ".join(_unicode_words(cleaned))


def primary_artist(artist_str: Optional[str]) -> str:
    """Return the first non-generic display artist name, or empty string."""
    parts = split_artists(artist_str)
    if parts:
        return parts[0]
    raw = _ARTIST_SUFFIX_RE.sub("", (artist_str or "")).strip()
    return "" if raw.lower() in _GENERIC_ARTISTS else raw


def primary_artist_key(artist_str: Optional[str]) -> str:
    """Return the canonical key of the primary artist."""
    return normalize_artist_key(primary_artist(artist_str))


def clean_title_for_matching(title: Optional[str]) -> str:
    """Strip YouTube boilerplate tokens from a song title while keeping style words."""
    if not title:
        return ""
    raw = title.strip()
    cleaned = _NOISE_PIPE_RE.sub("", raw)
    cleaned = _NOISE_BRACKET_RE.sub(" ", cleaned)
    # Remove trailing "- Official Audio" / "- Lyric Video" fragments.
    cleaned = re.sub(
        r"\s*[-–—]\s*(?:official|lyric(?:s|al)?|audio|video|full\s+song|music\s+video|visualizer).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    tokens = [
        tok for tok in _unicode_words(cleaned)
        if tok and tok not in _NOISE_WORDS and not (tok.isdigit() and len(tok) == 4)
    ]
    if tokens:
        return " ".join(tokens)
    # Fallback so titles made solely of filtered words don't become empty.
    return " ".join(_unicode_words(raw))


def clean_metadata_text(title: Optional[str], album: Optional[str] = None) -> str:
    """Build clean text features from title + album (without artist noise)."""
    parts = [clean_title_for_matching(title)]
    if album:
        cleaned_album = _NOISE_BRACKET_RE.sub(" ", album)
        album_tokens = [
            tok for tok in _unicode_words(cleaned_album)
            if tok and tok not in _NOISE_WORDS
        ]
        if album_tokens:
            parts.append(" ".join(album_tokens))
    text = " ".join(p for p in parts if p).strip()
    return text or "music"


def track_dedupe_key(title: Optional[str], artist: Optional[str]) -> Tuple[str, str]:
    """Canonical key to collapse duplicate uploads (lyric video vs official audio)."""
    return (clean_title_for_matching(title), primary_artist_key(artist))


def is_valid_song_duration(duration_ms: Optional[int]) -> bool:
    """Return True if duration is unknown or within normal single-track bounds."""
    if not duration_ms or duration_ms <= 0:
        return True
    return MIN_SONG_DURATION_MS <= duration_ms <= MAX_SONG_DURATION_MS


def parse_iso_timestamp(value: Optional[str]) -> Optional[float]:
    """Parse ISO-8601 timestamp string (e.g. '2026-12-20T16:00:00Z') to epoch seconds."""
    if not value:
        return None
    try:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def recency_weight(
    played_at: Optional[str],
    now: Optional[float] = None,
    rank: int = 0,
    half_life_days: float = 14.0,
) -> float:
    """Compute exponential recency decay in (0, 1]. Falls back to rank decay."""
    now_ts = time.time() if now is None else now
    ts = parse_iso_timestamp(played_at)
    if ts is not None:
        age_days = max(0.0, (now_ts - ts) / 86400.0)
        return math.pow(0.5, age_days / max(half_life_days, 1.0))
    # Fallback when played_at is missing/unparseable: smooth decay by recency index.
    return 1.0 / (1.0 + max(0, rank) / 15.0)


def select_diverse_seeds(
    scored_items: Sequence[Tuple[str, float, str]],
    limit: int = 5,
    max_per_artist: int = 1,
) -> List[str]:
    """Select top-scoring seed song IDs while enforcing per-artist diversity.

    ``scored_items`` is a sequence of ``(song_id, score, artist_str)`` tuples.
    If enforcing ``max_per_artist`` leaves fewer than ``limit`` items, remaining
    highest-scored unique IDs backfill the list.
    """
    ordered = sorted(scored_items, key=lambda x: x[1], reverse=True)
    selected: List[str] = []
    selected_set: Set[str] = set()
    artist_counts: Counter = Counter()
    overflow: List[str] = []

    for sid, _score, artist in ordered:
        if sid in selected_set:
            continue
        akey = primary_artist_key(artist)
        if akey and artist_counts[akey] >= max_per_artist:
            overflow.append(sid)
            continue
        selected.append(sid)
        selected_set.add(sid)
        if akey:
            artist_counts[akey] += 1
        if len(selected) >= limit:
            return selected

    for sid in overflow:
        if len(selected) >= limit:
            break
        if sid not in selected_set:
            selected.append(sid)
            selected_set.add(sid)
    return selected


def diversify_recommendations(
    items: Sequence[T],
    artist_fn: Callable[[T], Optional[str]],
    limit: int = 20,
    max_per_artist: int = 2,
    allow_overflow: bool = False,
) -> List[T]:
    """Cap tracks per artist and avoid placing the same artist back-to-back.

    Input ``items`` should already be sorted from highest to lowest score.
    """
    picked: List[T] = []
    overflow: List[T] = []
    artist_counts: Counter = Counter()

    for item in items:
        akey = primary_artist_key(artist_fn(item))
        if akey and artist_counts[akey] >= max_per_artist:
            overflow.append(item)
            continue
        picked.append(item)
        if akey:
            artist_counts[akey] += 1
        if len(picked) >= limit:
            break

    if allow_overflow and len(picked) < limit:
        picked.extend(overflow[: limit - len(picked)])

    # Greedy anti-clumping pass: reorder only to avoid consecutive same-artist items.
    result: List[T] = []
    remaining = list(picked)
    last_artist = ""
    while remaining:
        chosen_idx = 0
        if last_artist:
            for idx, candidate in enumerate(remaining):
                ckey = primary_artist_key(artist_fn(candidate))
                if not ckey or ckey != last_artist:
                    chosen_idx = idx
                    break
        chosen = remaining.pop(chosen_idx)
        result.append(chosen)
        last_artist = primary_artist_key(artist_fn(chosen))
    return result


def is_artist_blocked(artist_str: Optional[str], blocked_artist_keys: Set[str]) -> bool:
    """Return True if any credited artist on a track matches the user's blocked artists."""
    if not blocked_artist_keys or not artist_str:
        return False
    return any(normalize_artist_key(a) in blocked_artist_keys for a in split_artists(artist_str))


@dataclass
class UserTasteProfile:
    song_weights: Dict[str, float] = field(default_factory=dict)
    artist_weights: Dict[str, float] = field(default_factory=dict)
    artist_display: Dict[str, str] = field(default_factory=dict)
    played_ids: Set[str] = field(default_factory=set)
    excluded_ids: Set[str] = field(default_factory=set)
    excluded_keys: Set[Tuple[str, str]] = field(default_factory=set)
    disliked_ids: Set[str] = field(default_factory=set)
    blocked_artist_keys: Set[str] = field(default_factory=set)
    skip_counts: Dict[str, int] = field(default_factory=dict)
    bookmarked_artist_keys: Set[str] = field(default_factory=set)
    songs_by_id: Dict[str, Any] = field(default_factory=dict)
    top_seed_ids: List[str] = field(default_factory=list)
    top_artists: List[str] = field(default_factory=list)


EARLY_SKIP_MS = 30_000
COMPLETED_PLAY_MS = 90_000


def compute_user_song_profile(
    favorites: Iterable[Any],
    playlist_songs: Iterable[Any],
    history: Iterable[Any],
    bookmarks: Iterable[Any] = (),
    feedback: Iterable[Any] = (),
    *,
    now: Optional[float] = None,
    seed_limit: int = 12,
    seed_max_per_artist: int = 2,
    top_artist_limit: int = 5,
) -> UserTasteProfile:
    """Build a weighted user taste profile from favorites, playlists, history, bookmarks, and feedback.

    Accepts ORM rows (with ``.song`` attached) or plain Song objects for ``playlist_songs``.
    ``history`` should be ordered newest-first.
    """
    profile = UserTasteProfile()
    now_ts = time.time() if now is None else now
    song_weights: Dict[str, float] = defaultdict(float)
    artist_weights: Dict[str, float] = defaultdict(float)
    play_counts: Counter = Counter()
    history_quality_sum: Dict[str, float] = defaultdict(float)
    skip_counts: Counter = Counter()

    # 0. Explicit negative feedback first so blocked artists/disliked songs never become seeds.
    for fb in feedback or ():
        ftype = (getattr(fb, "feedback_type", None) or "").lower()
        fsid = getattr(fb, "song_id", None)
        fartist = getattr(fb, "artist_name", None)
        if ftype in ("dislike", "not_interested") and fsid:
            profile.disliked_ids.add(fsid)
            profile.excluded_ids.add(fsid)
        elif ftype == "block_artist" and fartist:
            akey = normalize_artist_key(fartist)
            if akey:
                profile.blocked_artist_keys.add(akey)
        elif ftype == "skip" and fsid:
            skip_counts[fsid] += 1

    def _register_song(song: Any, exclude: bool = True):
        if song is None or not getattr(song, "id", None):
            return
        profile.songs_by_id[song.id] = song
        if exclude:
            profile.excluded_ids.add(song.id)
            dkey = track_dedupe_key(getattr(song, "title", None), getattr(song, "artist", None))
            if dkey[0]:
                profile.excluded_keys.add(dkey)

    def _add_artist_weight(artist_str: Optional[str], weight: float):
        parts = split_artists(artist_str)
        if not parts:
            return
        for idx, name in enumerate(parts):
            akey = normalize_artist_key(name)
            if not akey or akey in profile.blocked_artist_keys:
                continue
            # Primary artist gets full weight; featured artists share reduced credit.
            share = weight if idx == 0 else weight * 0.5
            artist_weights[akey] += share
            profile.artist_display.setdefault(akey, name)

    # 1. Explicit favorites (strongest positive signal)
    for fav in favorites or ():
        song = getattr(fav, "song", None)
        sid = getattr(fav, "song_id", None) or getattr(song, "id", None)
        if not sid:
            continue
        _register_song(song, exclude=True)
        profile.excluded_ids.add(sid)
        if sid in profile.disliked_ids:
            continue
        song_weights[sid] += 3.0
        if song is not None:
            _add_artist_weight(getattr(song, "artist", None), 3.0)

    # 2. Curated playlists (strong positive signal)
    for entry in playlist_songs or ():
        song = getattr(entry, "song", entry)
        sid = getattr(entry, "song_id", None) or getattr(song, "id", None)
        if not sid:
            continue
        _register_song(song, exclude=True)
        profile.excluded_ids.add(sid)
        if sid in profile.disliked_ids:
            continue
        song_weights[sid] += 2.0
        if song is not None:
            _add_artist_weight(getattr(song, "artist", None), 2.0)

    # 3. Listening history (recency-decayed + log-capped repeat affinity + completion/skip quality)
    for rank, h in enumerate(history or ()):
        song = getattr(h, "song", None)
        sid = getattr(h, "song_id", None) or getattr(song, "id", None)
        if not sid:
            continue
        _register_song(song, exclude=True)
        profile.played_ids.add(sid)
        profile.excluded_ids.add(sid)

        listened_ms = getattr(h, "duration_listened_ms", None)
        completed = getattr(h, "completed", None)
        is_early_skip = (completed is False) and (listened_ms is not None and listened_ms < EARLY_SKIP_MS)
        if is_early_skip:
            skip_counts[sid] += 1
            continue

        play_counts[sid] += 1
        rw = recency_weight(getattr(h, "played_at", None), now=now_ts, rank=rank)
        quality_mult = 1.0
        if completed is True or (listened_ms is not None and listened_ms >= COMPLETED_PLAY_MS):
            quality_mult = 1.35
        elif listened_ms is not None and listened_ms < EARLY_SKIP_MS:
            quality_mult = 0.25
        history_quality_sum[sid] += rw * quality_mult

    for sid, count in play_counts.items():
        if sid in profile.disliked_ids:
            continue
        avg_quality = history_quality_sum[sid] / count
        repeat_boost = min(math.log1p(count), 2.5)
        w = (0.6 + avg_quality) * repeat_boost
        # Penalize tracks the user repeatedly skips.
        if skip_counts.get(sid):
            w = max(0.0, w - 1.2 * skip_counts[sid])
        if w <= 0:
            continue
        song_weights[sid] += w
        song = profile.songs_by_id.get(sid)
        if song is not None:
            _add_artist_weight(getattr(song, "artist", None), w)

    # 4. Bookmarked artists (explicit taste signal, unless blocked)
    for b in bookmarks or ():
        if getattr(b, "item_type", None) == "artist":
            title = getattr(b, "title", None)
            akey = normalize_artist_key(title)
            if akey and akey not in _GENERIC_ARTISTS and akey not in profile.blocked_artist_keys:
                profile.bookmarked_artist_keys.add(akey)
                artist_weights[akey] += 4.0
                profile.artist_display.setdefault(akey, title.strip())

    # Remove blocked artists' songs from positive seeds too.
    cleaned_song_weights: Dict[str, float] = {}
    for sid, w in song_weights.items():
        song = profile.songs_by_id.get(sid)
        if sid in profile.disliked_ids:
            continue
        if song is not None and is_artist_blocked(getattr(song, "artist", None), profile.blocked_artist_keys):
            continue
        cleaned_song_weights[sid] = w

    profile.song_weights = cleaned_song_weights
    profile.artist_weights = dict(artist_weights)
    profile.skip_counts = dict(skip_counts)

    seed_candidates = [
        (sid, w, getattr(profile.songs_by_id.get(sid), "artist", "") or "")
        for sid, w in cleaned_song_weights.items()
        if sid in profile.songs_by_id and w > 0
    ]
    profile.top_seed_ids = select_diverse_seeds(
        seed_candidates,
        limit=seed_limit,
        max_per_artist=seed_max_per_artist,
    )

    ranked_artists = sorted(artist_weights.items(), key=lambda kv: kv[1], reverse=True)
    profile.top_artists = [
        profile.artist_display[akey]
        for akey, _ in ranked_artists[:top_artist_limit]
        if akey in profile.artist_display
    ]
    return profile
