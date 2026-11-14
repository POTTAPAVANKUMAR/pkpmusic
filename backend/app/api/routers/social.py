from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List, Optional

from app import schemas
from app.crud import crud
from app.core import security as auth
from app.db.database import get_db
from app.db import models
from app.services.youtube import yt

router = APIRouter(prefix="/social", tags=["social"])

def _chat_user(u: models.User) -> schemas.ChatUser:
    return schemas.ChatUser(id=u.id, username=u.username, profile_picture_url=u.profile_picture_url)


@router.get("/search", response_model=List[schemas.ChatUser])
def search_users(q: str = Query("", max_length=64), current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    q = q.strip()
    if len(q) < 2:
        return []
    return [_chat_user(u) for u in crud.search_users(db, query=q) if u.id != current_user.id]


@router.get("/users", response_model=List[schemas.ChatUser])
def get_all_users(limit: int = Query(100, ge=1, le=500), current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    users = (
        db.query(models.User)
        .filter(models.User.id != current_user.id)
        .order_by(models.User.username.asc())
        .limit(limit)
        .all()
    )
    return [_chat_user(u) for u in users]


@router.post("/request", response_model=schemas.FriendshipResponse)
def send_friend_request(req: schemas.FriendshipCreate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if req.friend_id == current_user.id:
        raise HTTPException(status_code=400, detail="You can't add yourself as a friend")
    target = crud.get_user(db, req.friend_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    if crud.get_friendship(db, current_user.id, req.friend_id):
        raise HTTPException(status_code=400, detail="Friendship or request already exists")

    # If they already asked us, sending a request back simply accepts theirs.
    reverse = crud.get_friendship(db, req.friend_id, current_user.id)
    if reverse and reverse.status == "pending":
        crud.accept_friend_request(db, user_id=current_user.id, friend_id=req.friend_id)
        result = crud.get_friendship(db, current_user.id, req.friend_id)
    else:
        result = crud.send_friend_request(db, user_id=current_user.id, friend_id=req.friend_id)
    result.friend = target
    return result


@router.post("/accept", response_model=schemas.FriendshipResponse)
def accept_friend_request(req: schemas.FriendshipBase, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    result = crud.accept_friend_request(db, user_id=current_user.id, friend_id=req.friend_id)
    if not result:
        raise HTTPException(status_code=404, detail="Pending request not found")
    result.friend = crud.get_user(db, req.friend_id)
    return result


@router.post("/decline")
def decline_friend_request(req: schemas.FriendshipBase, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    pending = db.query(models.Friendship).filter(
        models.Friendship.user_id == req.friend_id,
        models.Friendship.friend_id == current_user.id,
        models.Friendship.status == "pending",
    ).first()
    if not pending:
        raise HTTPException(status_code=404, detail="Pending request not found")
    db.delete(pending)
    db.commit()
    return {"message": "Request declined"}


@router.get("/friends", response_model=List[schemas.FriendshipResponse])
def get_friends(current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_friends(db, user_id=current_user.id)


@router.get("/requests", response_model=List[schemas.FriendshipResponse])
def get_pending_requests(current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return crud.get_pending_requests(db, user_id=current_user.id)


@router.get("/chat/{friend_id}", response_model=List[schemas.MessageResponse])
def get_chat_history(
    friend_id: int,
    limit: int = Query(50, ge=1, le=200),
    before: Optional[float] = Query(None, description="Only messages older than this epoch timestamp"),
    current_user: models.User = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    return crud.get_chat_history(db, user_id=current_user.id, friend_id=friend_id, limit=limit, before=before)


@router.get("/yt/users/{channel_id}", response_model=dict)
def get_yt_user(channel_id: str):
    """
    Get a YouTube Music user's public profile.
    """
    try:
        user_info = yt.get_user(channel_id)
        return user_info
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/yt/users/{channel_id}/playlists", response_model=dict)
def get_yt_user_playlists(channel_id: str, params: str = ""):
    """
    Get a YouTube Music user's public playlists.
    """
    try:
        # get_user_playlists requires channel_id and params (from get_user response)
        playlists = yt.get_user_playlists(channel_id, params)
        return {"playlists": playlists}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/yt/users/{channel_id}/videos", response_model=dict)
def get_yt_user_videos(channel_id: str, params: str = ""):
    """
    Get a YouTube Music user's public videos.
    """
    try:
        videos = yt.get_user_videos(channel_id, params)
        return {"videos": videos}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

