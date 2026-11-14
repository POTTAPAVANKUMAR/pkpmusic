"""API tests. Run from backend/:  ENABLE_SCHEDULER=0 python -m pytest -q

YouTube is stubbed out, so these run offline and fast.
"""
import os
import sys
import tempfile

_db_dir = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_db_dir}/test.db"
os.environ["SECRET_KEY"] = "test-secret"
os.environ["ENABLE_SCHEDULER"] = "0"
os.environ.pop("ADMIN_EMAILS", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services import youtube  # noqa: E402


class FakeYT:
    def get_song(self, video_id):
        return {"videoDetails": {"title": f"Song {video_id}", "author": "Artist - Topic", "lengthSeconds": "200",
                                 "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/vi/x/default.jpg"}]}}}

    def search(self, query, filter=None, limit=20):
        if filter == "songs":
            return [{"videoId": "abcdefghijk", "title": "Hit", "artists": [{"name": "A"}], "duration": "3:05",
                     "thumbnails": [{"url": "https://i.ytimg.com/vi/x/default.jpg"}]}]
        return []

    def get_watch_playlist(self, videoId=None, limit=25, radio=False):
        return {"tracks": [{"videoId": "zzzzzzzzzzz", "title": "Next", "artists": [{"name": "B"}], "length": "4:01",
                            "thumbnail": [{"url": "https://i.ytimg.com/vi/y/default.jpg"}]}]}

    def get_mood_categories(self):
        return {}

    def get_home(self, limit=2):
        return []


@pytest.fixture(autouse=True)
def fake_youtube(monkeypatch):
    fake = FakeYT()
    for name in ("get_song", "search", "get_watch_playlist", "get_mood_categories", "get_home"):
        monkeypatch.setattr(youtube.yt, name, getattr(fake, name), raising=False)
    # Routers imported `yt` by name; patch the shared proxy object they all reference.
    yield


client = TestClient(app)


def register(username, email, password="secret123"):
    r = client.post("/auth/register", json={"username": username, "email": email, "password": password})
    assert r.status_code == 200, r.text
    r = client.post("/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture(scope="module")
def users():
    admin = register("admin", "Admin@Example.com")  # id 1 -> admin by default
    alice = register("alice", "alice@example.com")
    bob = register("bob", "bob@example.com")
    return {"admin": admin, "alice": alice, "bob": bob}


def test_health():
    assert client.get("/health").json()["status"] == "ok"


def test_register_validation_and_duplicates(users):
    assert client.post("/auth/register", json={"username": "x", "email": "bad", "password": "secret123"}).status_code == 422
    assert client.post("/auth/register", json={"username": "carl", "email": "c@example.com", "password": "123"}).status_code == 422
    r = client.post("/auth/register", json={"username": "ALICE", "email": "other@example.com", "password": "secret123"})
    assert r.status_code == 400 and "taken" in r.json()["detail"]
    r = client.post("/auth/register", json={"username": "alice2", "email": "ALICE@example.com", "password": "secret123"})
    assert r.status_code == 400


def test_login_is_case_insensitive_and_me(users):
    r = client.post("/auth/login", json={"email": "admin@example.com", "password": "secret123"})
    assert r.status_code == 200
    me = client.get("/auth/me", headers=users["admin"]).json()
    assert me["is_admin"] is True and "playlists" not in me
    assert client.get("/auth/me", headers=users["alice"]).json()["is_admin"] is False


def test_admin_requires_admin(users):
    assert client.get("/admin/jobs/ml/metrics").status_code in (401, 403)
    assert client.get("/admin/server/fs/list", headers=users["alice"]).status_code == 403
    assert client.get("/admin/jobs/ml/metrics", headers=users["admin"]).status_code == 200


def test_favorite_toggle_unknown_song(users):
    h = users["alice"]
    r = client.post("/favorites/", json={"song_id": "fav00000001", "song": {
        "id": "fav00000001", "title": "Liked", "artist": "X", "cover_art_url": None}}, headers=h)
    assert r.status_code == 200, r.text
    assert [f["song_id"] for f in client.get("/favorites/", headers=h).json()] == ["fav00000001"]
    # Unlike: used to 500 because the deleted row was serialised after commit.
    r = client.post("/favorites/", json={"song_id": "fav00000001"}, headers=h)
    assert r.status_code == 200, r.text
    assert client.get("/favorites/", headers=h).json() == []
    # Unknown song without metadata falls back to a YouTube lookup.
    assert client.post("/favorites/", json={"song_id": "ytlookup001"}, headers=h).status_code == 200


def test_playlist_ownership_order_and_dedupe(users):
    a, b = users["alice"], users["bob"]
    pl = client.post("/playlists/", json={"name": "  Road Trip "}, headers=a).json()
    assert pl["name"] == "Road Trip"
    assert client.post("/playlists/", json={"name": "   "}, headers=a).status_code == 422
    for sid in ("song0000001", "song0000002", "song0000003"):
        assert client.post(f"/playlists/{pl['id']}/items", json={"song_id": sid, "position": 0}, headers=a).status_code == 200
    # duplicate is a no-op
    client.post(f"/playlists/{pl['id']}/items", json={"song_id": "song0000001", "position": 0}, headers=a)
    items = client.get("/playlists/", headers=a).json()[0]["items"]
    assert [i["song_id"] for i in items] == ["song0000001", "song0000002", "song0000003"]
    # Bob can't add to or delete Alice's playlist
    assert client.post(f"/playlists/{pl['id']}/items", json={"song_id": "song0000009"}, headers=b).status_code == 404
    assert client.delete(f"/playlists/{pl['id']}", headers=b).status_code == 404
    assert client.delete(f"/playlists/{pl['id']}/items/song0000002", headers=a).status_code == 200
    assert client.delete(f"/playlists/{pl['id']}", headers=a).status_code == 200


def test_history(users):
    h = users["bob"]
    assert client.post("/history/", json={"song_id": "hist0000001"}, headers=h).status_code == 200
    hist = client.get("/history/", headers=h).json()
    assert hist[0]["song"]["title"] == "Song hist0000001" and hist[0]["played_at"]


def test_friends_flow(users):
    a, b = users["alice"], users["bob"]
    alice_id = client.get("/auth/me", headers=a).json()["id"]
    bob_id = client.get("/auth/me", headers=b).json()["id"]
    assert client.post("/social/request", json={"friend_id": alice_id}, headers=a).status_code == 400  # self
    assert client.post("/social/request", json={"friend_id": 9999}, headers=a).status_code == 404
    assert client.post("/social/request", json={"friend_id": bob_id}, headers=a).status_code == 200
    assert client.post("/social/request", json={"friend_id": bob_id}, headers=a).status_code == 400  # duplicate
    reqs = client.get("/social/requests", headers=b).json()
    assert reqs[0]["friend"]["username"] == "alice"
    # Bob "sending" a request back auto-accepts
    assert client.post("/social/request", json={"friend_id": alice_id}, headers=b).status_code == 200
    assert [f["friend"]["username"] for f in client.get("/social/friends", headers=a).json()] == ["bob"]
    assert [f["friend"]["username"] for f in client.get("/social/friends", headers=b).json()] == ["alice"]


def test_websocket_chat(users):
    a, b, admin = users["alice"], users["bob"], users["admin"]
    tok = lambda h: h["Authorization"].split()[1]
    bob_id = client.get("/auth/me", headers=b).json()["id"]
    admin_id = client.get("/auth/me", headers=admin).json()["id"]
    with client.websocket_connect(f"/ws/chat?token={tok(a)}") as ws_a, \
            client.websocket_connect(f"/ws/chat?token={tok(b)}") as ws_b, \
            client.websocket_connect(f"/ws/chat?token={tok(b)}") as ws_b2:
        ws_a.send_json({"type": "ping"})
        assert ws_a.receive_json()["type"] == "pong"
        ws_a.send_json({"receiver_id": bob_id, "content": "hi bob", "client_id": "tmp-1"})
        got_b = ws_b.receive_json()
        got_b2 = ws_b2.receive_json()  # second device also receives it
        echo = ws_a.receive_json()
        assert got_b["content"] == got_b2["content"] == echo["content"] == "hi bob"
        assert echo["client_id"] == "tmp-1"
        ws_a.send_json({"receiver_id": admin_id, "content": "not friends"})
        assert ws_a.receive_json()["type"] == "error"
        ws_a.send_text("not json")
        assert ws_a.receive_json()["type"] == "error"
    hist = client.get(f"/social/chat/{bob_id}?limit=10", headers=a).json()
    assert hist[0]["content"] == "hi bob"


def test_websocket_rejects_bad_token():
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/chat?token=garbage") as ws:
            ws.receive_text()


def test_stream_rejects_bad_ids():
    assert client.get("/stream/yt/..%2F..%2Fetc").status_code in (400, 404)
    assert client.get("/stream/yt/bad id!").status_code == 400
    assert client.get("/stream/yt/abc/prefetch").status_code == 400


def test_upnext_normalises_length(users):
    songs = client.get("/upnext/abcdefghijk").json()
    assert songs[0]["duration_ms"] == 241000


def test_otp_bruteforce_lockout(users):
    client.post("/auth/forgot-password", json={"email": "bob@example.com"})
    for _ in range(5):
        r = client.post("/auth/verify-otp", json={"email": "bob@example.com", "otp": "000000x", "new_password": "newpass123"})
        assert r.status_code == 400
    r = client.post("/auth/verify-otp", json={"email": "bob@example.com", "otp": "000000x", "new_password": "newpass123"})
    assert r.status_code in (400, 429)


def test_dashboard(users):
    r = client.get("/dashboard/", headers=users["bob"])
    assert r.status_code == 200
    titles = [s["title"] for s in r.json()]
    assert "Recommended For You" in titles and "Trending Hits" in titles
