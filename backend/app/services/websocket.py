import asyncio
import json
import logging
import time
from collections import defaultdict
from typing import Dict, Set

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from app.core import security as auth
from app.crud import crud
from app.db.database import SessionLocal

router = APIRouter(tags=["websockets"])
logger = logging.getLogger("pkpmusic.ws")

MAX_MESSAGE_CHARS = 2_000_000  # allows small base64 images; text is capped separately
MAX_TEXT_CHARS = 4000
ALLOWED_TYPES = {"text", "image", "gif", "song_share", "song"}


class ConnectionManager:
    """Tracks every open socket per user so phone + browser both receive messages."""

    def __init__(self):
        self.active_connections: Dict[int, Set[WebSocket]] = defaultdict(set)

    async def connect(self, websocket: WebSocket, user_id: int):
        await websocket.accept()
        self.active_connections[user_id].add(websocket)

    def disconnect(self, websocket: WebSocket, user_id: int):
        sockets = self.active_connections.get(user_id)
        if sockets is not None:
            sockets.discard(websocket)
            if not sockets:
                self.active_connections.pop(user_id, None)

    def is_online(self, user_id: int) -> bool:
        return bool(self.active_connections.get(user_id))

    async def send_personal_message(self, message: str, receiver_id: int):
        for ws in list(self.active_connections.get(receiver_id, ())):
            try:
                await ws.send_text(message)
            except Exception:
                # Dead socket; drop it rather than failing the sender's loop.
                self.disconnect(ws, receiver_id)


manager = ConnectionManager()


def _load_user(token: str):
    db = SessionLocal()
    try:
        user = auth.get_current_user_from_token(token, db)
        if user is not None:
            db.expunge(user)
        return user
    finally:
        db.close()


def _persist(sender_id: int, receiver_id: int, content: str, message_type: str, timestamp: float):
    db = SessionLocal()
    try:
        if not crud.are_friends(db, sender_id, receiver_id):
            return None
        return crud.save_message(db, sender_id, receiver_id, content, message_type, timestamp).id
    finally:
        db.close()


async def _send_error(websocket: WebSocket, detail: str):
    try:
        await websocket.send_text(json.dumps({"type": "error", "detail": detail}))
    except Exception:
        pass


@router.websocket("/ws/chat")
async def websocket_endpoint(websocket: WebSocket, token: str = ""):
    user = await run_in_threadpool(_load_user, token) if token else None
    if not user:
        await websocket.close(code=1008)
        return

    await manager.connect(websocket, user.id)
    try:
        while True:
            data = await websocket.receive_text()
            if len(data) > MAX_MESSAGE_CHARS:
                await _send_error(websocket, "Message too large")
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                await _send_error(websocket, "Invalid JSON")
                continue
            if not isinstance(payload, dict):
                continue

            # Application-level keepalive (Cloudflare closes idle sockets after ~100 s).
            if payload.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong", "ts": time.time()}))
                continue

            receiver_id = payload.get("receiver_id")
            content = payload.get("content")
            message_type = payload.get("message_type") or "text"
            if not isinstance(receiver_id, int) or not isinstance(content, str) or not content.strip():
                continue
            if message_type not in ALLOWED_TYPES:
                message_type = "text"
            if message_type == "text" and len(content) > MAX_TEXT_CHARS:
                await _send_error(websocket, f"Messages are limited to {MAX_TEXT_CHARS} characters")
                continue

            timestamp = time.time()
            message_id = await run_in_threadpool(_persist, user.id, receiver_id, content, message_type, timestamp)
            if message_id is None:
                await _send_error(websocket, "You can only message friends")
                continue

            out = json.dumps({
                "id": message_id,
                "sender_id": user.id,
                "receiver_id": receiver_id,
                "content": content,
                "message_type": message_type,
                "timestamp": timestamp,
                # Echo the client's temporary id so it can reconcile its optimistic bubble.
                "client_id": payload.get("client_id"),
            })
            await manager.send_personal_message(out, receiver_id)
            if receiver_id != user.id:
                await manager.send_personal_message(out, user.id)
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("WebSocket error for user %s: %s", user.id, e)
    finally:
        manager.disconnect(websocket, user.id)
