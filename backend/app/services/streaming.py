"""YouTube audio/video stream resolution (yt-dlp) and byte-range proxying.

Design notes
------------
* googlevideo URLs are IP-locked to the machine that extracted them, so clients cannot
  be redirected to them unless they share the server's public IP. We therefore proxy
  the bytes for every client (Range requests pass through, so seeking works).
* yt-dlp takes 1–5 s per extraction. Results are cached until shortly before the URL's
  own ``expire`` timestamp, and concurrent requests for the same track share a single
  extraction (the web player, iOS prefetch and a download can all race on one track).
* YouTube regularly breaks individual player clients, so extraction walks a small
  fallback chain of client configurations.
"""
import asyncio
import logging
import re
import time
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from app.core import config
from app.services.cache import TTLCache

logger = logging.getLogger("pkpmusic.streaming")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")

AUDIO_FORMAT = "140/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/18/bestaudio/best"
VIDEO_FORMATS = {
    "720p": "22/best[height<=720][ext=mp4]/18/best",
    "360p": "18/best[height<=360][ext=mp4]/best",
    "auto": "22/18/best[ext=mp4]/best",
}

# None = yt-dlp's own default client selection (best maintained). Muxed (audio+video)
# progressive formats are currently only served to some clients, hence video order.
AUDIO_CLIENT_CHAIN: List[Optional[str]] = [None, "youtube:player_client=android_vr", "youtube:player_client=ios,android,web"]
VIDEO_CLIENT_CHAIN: List[Optional[str]] = ["youtube:player_client=android_vr", None, "youtube:player_client=ios,android,web"]

_url_cache = TTLCache(maxsize=4000, ttl=3600)
_inflight: Dict[str, "asyncio.Future[str]"] = {}
_semaphore: Optional[asyncio.Semaphore] = None
_http_client: Optional[httpx.AsyncClient] = None


class StreamUnavailable(Exception):
    pass


def validate_video_id(video_id: str) -> str:
    if not VIDEO_ID_RE.match(video_id or ""):
        raise HTTPException(status_code=400, detail="Invalid video id")
    return video_id


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(config.YTDLP_MAX_CONCURRENCY)
    return _semaphore


def get_http_client() -> httpx.AsyncClient:
    """One pooled client for all proxied streams (keep-alive to googlevideo)."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=40),
            headers={"User-Agent": "Mozilla/5.0 (PKPMusic)"},
        )
    return _http_client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None:
        await _http_client.aclose()
        _http_client = None


def _cache_key(video_id: str, video: bool, quality: str) -> str:
    return f"{video_id}:video:{quality}" if video else f"{video_id}:audio"


def _ttl_for(url: str) -> float:
    try:
        expire = int(parse_qs(urlparse(url).query).get("expire", ["0"])[0])
    except (ValueError, TypeError):
        expire = 0
    if expire:
        # Leave a 10 minute margin so a song started from cache can finish.
        return max(300.0, min(expire - time.time() - 600, 5 * 3600))
    return 3600.0


async def _run_ytdlp(video_id: str, fmt: str, extractor_args: Optional[str]) -> str:
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist", "-f", fmt, "--print", "urls"]
    if extractor_args:
        cmd += ["--extractor-args", extractor_args]
    cmd.append(f"https://www.youtube.com/watch?v={video_id}")

    async with _get_semaphore():
        started = time.time()
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=config.YTDLP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise StreamUnavailable(f"yt-dlp timed out after {config.YTDLP_TIMEOUT_SECONDS:.0f}s")

    elapsed = time.time() - started
    if proc.returncode != 0:
        raise StreamUnavailable(stderr.decode(errors="ignore").strip()[-500:] or f"yt-dlp exited {proc.returncode}")
    for line in stdout.decode(errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("http"):
            logger.info("Resolved %s via %s in %.2fs", video_id, extractor_args or "default clients", elapsed)
            return line
    raise StreamUnavailable("yt-dlp returned no stream URL")


async def _extract(video_id: str, video: bool, quality: str) -> str:
    fmt = VIDEO_FORMATS.get(quality, VIDEO_FORMATS["auto"]) if video else AUDIO_FORMAT
    chain = VIDEO_CLIENT_CHAIN if video else AUDIO_CLIENT_CHAIN
    last_error: Optional[Exception] = None
    for extractor_args in chain:
        try:
            return await _run_ytdlp(video_id, fmt, extractor_args)
        except StreamUnavailable as e:
            last_error = e
            logger.warning("Extraction failed for %s with %s: %s", video_id, extractor_args or "default clients", e)
    raise StreamUnavailable(str(last_error))


async def resolve_stream_url(video_id: str, video: bool = False, quality: str = "auto", force: bool = False) -> str:
    key = _cache_key(video_id, video, quality)
    if not force:
        cached = _url_cache.get(key)
        if cached:
            return cached
        pending = _inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)

    loop = asyncio.get_running_loop()
    future: "asyncio.Future[str]" = loop.create_future()
    future.add_done_callback(lambda f: f.cancelled() or f.exception())  # mark exceptions retrieved
    _inflight[key] = future
    try:
        url = await _extract(video_id, video, quality)
        _url_cache.set(key, url, ttl=_ttl_for(url))
        future.set_result(url)
        return url
    except BaseException as e:
        if not future.done():
            future.set_exception(e if isinstance(e, Exception) else StreamUnavailable("cancelled"))
        raise
    finally:
        if _inflight.get(key) is future:
            del _inflight[key]


def invalidate(video_id: str, video: bool = False, quality: str = "auto") -> None:
    _url_cache.delete(_cache_key(video_id, video, quality))


_PASSTHROUGH_HEADERS = ("content-type", "content-length", "content-range", "content-encoding", "last-modified", "etag")


async def proxy_stream(request: Request, video_id: str, video: bool = False, quality: str = "auto") -> Response:
    client = get_http_client()
    forward = {k: request.headers[k] for k in ("range", "if-range") if k in request.headers}
    method = "HEAD" if request.method == "HEAD" else "GET"

    upstream = None
    for attempt in range(2):
        try:
            url = await resolve_stream_url(video_id, video, quality, force=attempt > 0)
        except StreamUnavailable as e:
            raise HTTPException(status_code=502, detail=f"This track is unavailable right now ({str(e)[:160]})")
        try:
            upstream = await client.send(client.build_request(method, url, headers=forward), stream=True)
        except httpx.HTTPError as e:
            logger.warning("Upstream connect error for %s: %s", video_id, e)
            upstream = None
            invalidate(video_id, video, quality)
            continue
        if upstream.status_code in (401, 403, 404, 410) and attempt == 0:
            # Cached URL expired or was revoked; re-extract once.
            logger.info("Upstream %s for %s; refreshing stream URL", upstream.status_code, video_id)
            await upstream.aclose()
            invalidate(video_id, video, quality)
            upstream = None
            continue
        break

    if upstream is None:
        raise HTTPException(status_code=502, detail="Could not reach the audio stream. Please try again.")
    if upstream.status_code >= 400 and upstream.status_code != 416:
        await upstream.aclose()
        raise HTTPException(status_code=502, detail=f"Upstream stream error ({upstream.status_code})")

    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
    for name in _PASSTHROUGH_HEADERS:
        if name in upstream.headers:
            headers[name.title()] = upstream.headers[name]
    media_type = upstream.headers.get("content-type", "video/mp4" if video else "audio/mp4")

    if method == "HEAD":
        await upstream.aclose()
        return Response(status_code=upstream.status_code, headers=headers, media_type=media_type)

    async def body():
        try:
            async for chunk in upstream.aiter_raw(chunk_size=64 * 1024):
                yield chunk
        except httpx.HTTPError as e:
            logger.info("Stream for %s ended early: %s", video_id, e)
        finally:
            await upstream.aclose()

    return StreamingResponse(body(), status_code=upstream.status_code, headers=headers, media_type=media_type)
