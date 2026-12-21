from pydantic import BaseModel, Field, field_validator
from typing import List, Optional
import re

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

class SongBase(BaseModel):
    id: str # YouTube ID
    title: str
    artist: str
    album: Optional[str] = None
    album_id: Optional[str] = None
    duration_ms: Optional[int] = None
    cover_art_url: Optional[str] = None
    bpm: Optional[float] = None
    energy: Optional[float] = None
    danceability: Optional[float] = None

class BookmarkBase(BaseModel):
    item_id: str
    item_type: str # 'album' or 'artist'
    title: str
    cover_art_url: Optional[str] = None

class BookmarkCreate(BookmarkBase):
    pass

class BookmarkResponse(BookmarkBase):
    id: int
    user_id: int
    
    class Config:
        from_attributes = True

class SongCreate(SongBase):
    pass

class Song(SongBase):
    class Config:
        from_attributes = True

class PlaylistItemBase(BaseModel):
    song_id: str
    position: int

class PlaylistItemCreate(BaseModel):
    song_id: str = Field(min_length=1, max_length=64)
    # Ignored by the server (items are always appended); kept for client compatibility.
    position: Optional[int] = None
    # Optional metadata so the server doesn't need a YouTube round-trip for unknown songs.
    song: Optional[SongBase] = None

class PlaylistItem(PlaylistItemBase):
    id: int
    playlist_id: int
    song: Song

    class Config:
        from_attributes = True

class PlaylistBase(BaseModel):
    name: str
    description: Optional[str] = None

class PlaylistCreate(PlaylistBase):
    name: str = Field(min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Playlist name cannot be empty")
        return v

class Playlist(PlaylistBase):
    id: int
    owner_id: int
    items: List[PlaylistItem] = []

    class Config:
        from_attributes = True

class HistoryBase(BaseModel):
    song_id: str
    played_at: str
    duration_listened_ms: Optional[int] = None
    completed: Optional[bool] = None
    source: Optional[str] = None

class HistoryCreate(BaseModel):
    song_id: str = Field(min_length=1, max_length=64)
    played_at: Optional[str] = None
    duration_listened_ms: Optional[int] = Field(default=None, ge=0, le=86_400_000)
    completed: Optional[bool] = None
    source: Optional[str] = Field(default=None, max_length=64)
    song: Optional[SongBase] = None

class History(HistoryBase):
    id: int
    user_id: int
    song: Song

    class Config:
        from_attributes = True

class FavoriteBase(BaseModel):
    song_id: str

class FavoriteCreate(FavoriteBase):
    song: Optional[SongBase] = None

class Favorite(FavoriteBase):
    id: int
    user_id: int
    song: Song

    class Config:
        from_attributes = True

class UserBase(BaseModel):
    username: str
    email: str
    profile_picture_url: Optional[str] = None

class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    email: str = Field(max_length=254)
    password: str = Field(min_length=6, max_length=128)

    @field_validator("username")
    @classmethod
    def clean_username(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Username must be at least 2 characters")
        return v

    @field_validator("email")
    @classmethod
    def clean_email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL_RE.match(v):
            raise ValueError("Please enter a valid email address")
        return v

class User(UserBase):
    id: int
    is_active: Optional[bool] = True
    is_admin: bool = False

    class Config:
        from_attributes = True

class DashboardItem(BaseModel):
    id: str # YouTube ID or category ID
    title: str
    subtitle: Optional[str] = None
    image_url: Optional[str] = None
    type: str # "song", "playlist", "mood"
    reason: Optional[str] = None

class DashboardSection(BaseModel):
    title: str
    items: List[DashboardItem]

class LyricsResponse(BaseModel):
    lyrics: str
    source: str
    isSynced: bool = False

class ArtistDetail(BaseModel):
    name: str
    description: Optional[str] = None
    views: Optional[str] = None
    subscribers: Optional[str] = None
    thumbnails: List[dict] = []
    songs: List[SongBase] = []
    albums: List[dict] = []

class AlbumDetail(BaseModel):
    title: str
    description: Optional[str] = None
    trackCount: int
    thumbnails: List[dict] = []
    songs: List[SongBase] = []

class AlbumSearchResult(BaseModel):
    browseId: str
    title: str
    artist: str
    year: Optional[str] = None
    cover_art_url: Optional[str] = None

class ArtistSearchResult(BaseModel):
    browseId: str
    artist: str
    cover_art_url: Optional[str] = None

class Token(BaseModel):
    access_token: str
    token_type: str

class TokenData(BaseModel):
    email: Optional[str] = None

class UserLogin(BaseModel):
    email: str
    password: str

class ForgotPassword(BaseModel):
    email: str

class VerifyOTP(BaseModel):
    email: str
    otp: str
    new_password: str = Field(min_length=6, max_length=128)

class ProfilePictureUpdate(BaseModel):
    profile_picture_url: str

# --- Chat & Social Schemas ---

class ChatUser(BaseModel):
    id: int
    username: str
    profile_picture_url: Optional[str] = None

    class Config:
        from_attributes = True

class FriendshipBase(BaseModel):
    friend_id: int

class FriendshipCreate(FriendshipBase):
    pass

class FriendshipResponse(BaseModel):
    id: int
    user_id: int
    friend_id: int
    status: str
    created_at: float
    friend: ChatUser

class MessageBase(BaseModel):
    receiver_id: int
    content: str
    message_type: str = "text"

class MessageCreate(MessageBase):
    pass

class MessageResponse(MessageBase):
    id: int
    sender_id: int
    timestamp: float

    class Config:
        from_attributes = True


# --- Recommendation Feedback Schemas ---

FEEDBACK_TYPES = ("dislike", "skip", "not_interested", "block_artist")

class RecommendationFeedbackCreate(BaseModel):
    feedback_type: str = Field(min_length=1, max_length=32)
    song_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    artist_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    song: Optional[SongBase] = None

    @field_validator("feedback_type")
    @classmethod
    def validate_feedback_type(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in FEEDBACK_TYPES:
            raise ValueError(f"feedback_type must be one of: {', '.join(FEEDBACK_TYPES)}")
        return v

class RecommendationFeedbackResponse(BaseModel):
    id: int
    user_id: int
    song_id: Optional[str] = None
    artist_name: Optional[str] = None
    feedback_type: str
    created_at: float

    class Config:
        from_attributes = True
