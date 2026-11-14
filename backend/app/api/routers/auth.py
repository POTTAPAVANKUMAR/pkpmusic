import hmac
import threading
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import schemas
from app.crud import crud
from app.core import security as auth
from app.db.database import get_db
from app.db import models
from app.api.image_utils import shrink_data_url_image

router = APIRouter(prefix="/auth", tags=["auth"])

OTP_TTL_SECONDS = 15 * 60
MAX_OTP_ATTEMPTS = 5


class _RateLimiter:
    """Tiny in-memory sliding-window limiter (single-process deployment)."""

    def __init__(self, max_events: int, window_seconds: float):
        self.max_events = max_events
        self.window = window_seconds
        self._events = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Record an event; returns False if the key is over its limit."""
        now = time.time()
        with self._lock:
            q = self._events[key]
            while q and q[0] < now - self.window:
                q.popleft()
            if len(q) >= self.max_events:
                return False
            q.append(now)
            if len(self._events) > 10_000:  # bound memory
                for k in [k for k, v in self._events.items() if not v][:5_000]:
                    del self._events[k]
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


_login_limiter = _RateLimiter(max_events=10, window_seconds=5 * 60)
_otp_request_limiter = _RateLimiter(max_events=3, window_seconds=15 * 60)
_otp_attempts = _RateLimiter(max_events=MAX_OTP_ATTEMPTS, window_seconds=OTP_TTL_SECONDS)


def _client_ip(request: Request) -> str:
    return (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )


def _user_response(user: models.User) -> schemas.User:
    return schemas.User(
        id=user.id,
        username=user.username,
        email=user.email,
        profile_picture_url=user.profile_picture_url,
        is_active=user.is_active is not False,
        is_admin=user.is_admin,
    )


@router.post("/register", response_model=schemas.User)
def create_user(user: schemas.UserCreate, db: Session = Depends(get_db)):
    if crud.get_user_by_email(db, email=user.email):
        raise HTTPException(status_code=400, detail="Email already registered")
    if crud.get_user_by_username(db, user.username):
        raise HTTPException(status_code=400, detail="Username is already taken")
    try:
        created = crud.create_user(db=db, user=user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="Email or username already registered")
    return _user_response(created)


@router.post("/login", response_model=schemas.Token)
def login_for_access_token(user: schemas.UserLogin, request: Request, db: Session = Depends(get_db)):
    email = user.email.strip().lower()
    limiter_key = f"{_client_ip(request)}:{email}"
    if not _login_limiter.hit(limiter_key):
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Please wait a few minutes and try again.")

    db_user = crud.get_user_by_email(db, email=email)
    if not db_user or not auth.verify_password(user.password, db_user.hashed_password):
        raise HTTPException(
            status_code=401,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if db_user.is_active is False:
        raise HTTPException(status_code=403, detail="This account has been disabled")

    _login_limiter.reset(limiter_key)
    access_token = auth.create_access_token(
        data={"sub": db_user.email},
        expires_delta=auth.timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return {"access_token": access_token, "token_type": "bearer"}


@router.post("/forgot-password")
def forgot_password(req: schemas.ForgotPassword, request: Request, db: Session = Depends(get_db)):
    generic = {"message": "If that email is in our system, an OTP has been sent."}
    email = req.email.strip().lower()
    if not _otp_request_limiter.hit(f"{_client_ip(request)}:{email}"):
        raise HTTPException(status_code=429, detail="Too many reset requests. Please try again later.")

    db_user = crud.get_user_by_email(db, email=email)
    if not db_user:
        return generic

    otp = auth.generate_otp()
    crud.update_user_otp(db, db_user, otp, time.time() + OTP_TTL_SECONDS)
    _otp_attempts.reset(db_user.email)
    auth.send_otp_email(db_user.email, otp)
    return generic


@router.post("/verify-otp")
def verify_otp(req: schemas.VerifyOTP, db: Session = Depends(get_db)):
    db_user = crud.get_user_by_email(db, email=req.email)
    if not db_user or not db_user.otp_code or not db_user.otp_expires_at:
        raise HTTPException(status_code=400, detail="Invalid or expired code")

    if time.time() > db_user.otp_expires_at:
        crud.update_user_otp(db, db_user, None, None)
        raise HTTPException(status_code=400, detail="This code has expired. Please request a new one.")

    if not _otp_attempts.hit(db_user.email):
        # Brute-force protection: burn the code after too many wrong guesses.
        crud.update_user_otp(db, db_user, None, None)
        raise HTTPException(status_code=429, detail="Too many incorrect attempts. Please request a new code.")

    if not hmac.compare_digest(db_user.otp_code, req.otp.strip()):
        raise HTTPException(status_code=400, detail="Incorrect code")

    _otp_attempts.reset(db_user.email)
    crud.update_user_password(db, db_user, req.new_password)
    return {"message": "Password updated successfully"}


@router.put("/profile_picture", response_model=schemas.User)
def update_profile_picture(req: schemas.ProfilePictureUpdate, current_user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    # Clients send base64 data URLs; reject absurd payloads, then store a small thumbnail.
    if len(req.profile_picture_url) > 15_000_000:
        raise HTTPException(status_code=413, detail="Image is too large")
    picture = shrink_data_url_image(req.profile_picture_url)
    return _user_response(crud.update_profile_picture(db, current_user, picture))


@router.get("/me", response_model=schemas.User)
def get_me(current_user: models.User = Depends(auth.get_current_user)):
    return _user_response(current_user)
