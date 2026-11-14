import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("pkpmusic")

from app.api.routers import admin, auth, dashboard, playlists, podcasts, social, songs  # noqa: E402
from app.db import models  # noqa: E402
from app.db.database import SessionLocal, engine  # noqa: E402
from app.db.migrations import run_migrations, shrink_oversized_avatars  # noqa: E402
from app.services import streaming, websocket  # noqa: E402

models.Base.metadata.create_all(bind=engine)
run_migrations(engine)


async def _prewarm():
    """Warm shared caches (explore, trending, moods) so the first visitor isn't slow."""
    await asyncio.sleep(3)
    try:
        await asyncio.to_thread(dashboard.get_explore)
        db = SessionLocal()
        try:
            first_user = db.query(models.User).order_by(models.User.id.asc()).first()
            if first_user:
                await asyncio.to_thread(dashboard.get_dashboard_sync, first_user.id, db)
        finally:
            db.close()
        logger.info("Cache prewarm complete")
    except Exception as e:
        logger.warning("Cache prewarm failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.to_thread(shrink_oversized_avatars, SessionLocal)
    if config.ENABLE_SCHEDULER:
        from app.jobs.scheduler import start_scheduler, scheduler
        start_scheduler()
        prewarm = asyncio.create_task(_prewarm())
    else:
        scheduler = None
        prewarm = None
    try:
        yield
    finally:
        if prewarm and not prewarm.done():
            prewarm.cancel()
        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=False)
        await streaming.close_http_client()


app = FastAPI(
    title="PKP Music API",
    description="Backend for the PKP Music cross-platform music app.",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    # Auth uses bearer tokens, not cookies; credentials + "*" is invalid per the CORS spec.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Range", "Content-Length", "Accept-Ranges"],
    max_age=86400,
)


class TimingMiddleware:
    """Pure ASGI middleware (no response buffering, safe for long audio streams)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.perf_counter()

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                elapsed_ms = (time.perf_counter() - started) * 1000
                message.setdefault("headers", [])
                message["headers"] = list(message["headers"]) + [(b"server-timing", f"app;dur={elapsed_ms:.1f}".encode())]
                if elapsed_ms > 3000 and not scope["path"].startswith("/stream/"):
                    logger.info("Slow request %s %s took %.0f ms", scope["method"], scope["path"], elapsed_ms)
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(TimingMiddleware)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Something went wrong on our side. Please try again."})


app.include_router(auth.router)
app.include_router(playlists.router)
app.include_router(songs.router)
app.include_router(social.router)
app.include_router(dashboard.router)
app.include_router(podcasts.router)
app.include_router(websocket.router)
app.include_router(admin.router)


@app.get("/")
def read_root():
    return {"message": "Welcome to the PKP Music API"}


@app.get("/health")
def health():
    """Liveness/readiness probe used by Docker and uptime monitors."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    return JSONResponse(status_code=200 if db_ok else 503, content={"status": "ok" if db_ok else "degraded", "database": db_ok})
