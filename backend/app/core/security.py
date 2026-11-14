from datetime import datetime, timedelta
from typing import Optional
import logging
import secrets
import smtplib
from email.message import EmailMessage

from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core import config
from app.crud import crud
from app.db.database import get_db

logger = logging.getLogger("pkpmusic.security")

SECRET_KEY = config.SECRET_KEY
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = config.ACCESS_TOKEN_EXPIRE_MINUTES

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer()


def verify_password(plain_password, hashed_password):
    try:
        return pwd_context.verify(plain_password, hashed_password)
    except (ValueError, TypeError):
        return False


def get_password_hash(password):
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(minutes=15))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def _decode_email(token: str) -> Optional[str]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    email = payload.get("sub")
    return email if isinstance(email, str) else None


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    email = _decode_email(credentials.credentials)
    if email is None:
        raise credentials_exception
    user = crud.get_user_by_email(db, email=email)
    if user is None or user.is_active is False:
        raise credentials_exception
    return user


def get_current_admin(user=Depends(get_current_user)):
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user


def get_current_user_from_token(token: str, db: Session):
    email = _decode_email(token)
    if email is None:
        return None
    return crud.get_user_by_email(db, email=email)


def generate_otp() -> str:
    # Cryptographically secure 6-digit code
    return f"{secrets.randbelow(1_000_000):06d}"


def send_otp_email(email: str, otp: str) -> None:
    if not config.SMTP_HOST:
        logger.warning("SMTP not configured; password reset OTP for %s is %s", email, otp)
        return
    msg = EmailMessage()
    msg["Subject"] = "Your PKP Music password reset code"
    msg["From"] = config.SMTP_FROM
    msg["To"] = email
    msg.set_content(
        f"Your PKP Music verification code is {otp}.\n\n"
        "It expires in 15 minutes. If you didn't request this, you can ignore this email."
    )
    try:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=10) as smtp:
            smtp.starttls()
            if config.SMTP_USER:
                smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
            smtp.send_message(msg)
    except Exception as e:  # never leak SMTP failures to the client
        logger.error("Failed to send OTP email to %s: %s", email, e)
