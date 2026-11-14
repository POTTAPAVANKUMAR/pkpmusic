"""Centralised runtime configuration, read once from environment variables."""
import logging
import os
import secrets

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("pkpmusic.config")


def _csv(name: str) -> list:
    raw = os.getenv(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./musicapp.db")

# JWT signing key. Never ship a hard-coded default: anyone who can read the repo
# could forge tokens (including admin tokens). If unset we generate an ephemeral
# key, which is fine for local development but logs everyone out on restart.
SECRET_KEY = os.getenv("SECRET_KEY") or ""
if not SECRET_KEY:
    SECRET_KEY = secrets.token_urlsafe(48)
    logger.warning(
        "SECRET_KEY is not set; using an ephemeral key. All sessions will be "
        "invalidated on restart. Set SECRET_KEY in the environment for production."
    )

ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", str(60 * 24 * 30)))

# Users allowed to use /admin (server hub, file explorer, ML jobs).
# Comma-separated emails. If empty, the first registered account (id == 1) is admin.
ADMIN_EMAILS = [e.lower() for e in _csv("ADMIN_EMAILS")]

# CORS: comma-separated list of origins, or "*" (default) for any origin.
CORS_ORIGINS = _csv("CORS_ORIGINS") or ["*"]

# Optional SMTP for password-reset OTP emails. If SMTP_HOST is unset the OTP is logged.
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER or "no-reply@pkpmusic.local")

# Streaming
YTDLP_MAX_CONCURRENCY = int(os.getenv("YTDLP_MAX_CONCURRENCY", "4"))
YTDLP_TIMEOUT_SECONDS = float(os.getenv("YTDLP_TIMEOUT_SECONDS", "40"))

# Background jobs (disable in tests)
ENABLE_SCHEDULER = os.getenv("ENABLE_SCHEDULER", "1") not in ("0", "false", "False")
