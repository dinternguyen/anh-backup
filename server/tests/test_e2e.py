"""End-to-end: iPhone -> server -> Google Photos + Dropbox (giả lập bằng httpx.MockTransport)."""
import hashlib
import json
import os
import time
import urllib.parse

import httpx
import pytest
from fastapi.testclient import TestClient

from anhsrv import security, worker as worker_mod
from anhsrv.app import create_app
from anhsrv.config import Config
from anhsrv.providers import Dropbox, Google

JPEG = b"\xff\xd8\xff\xe0" + os.urandom(5000)
HEIC = b"\x00\x00\x00\x18ftypheic" + os.urandom(3000)


class Fake:
    def __init__(self):
        self.google_uploads = {}
        self.google_items = []
        self.dropbox_files = {}
        self.sessions = {}
        self.fail_batch = 0
        self.fail_dropbox = 0
        self.refresh_invalid = False
        self.calls = []
        self.n = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        u = req.url
        self.calls.append((req.method, u.host, u.path))
        if u.host == "oauth2.googleapis.com":
            f = urllib.parse.parse_qs(req.content.decode())
            if f["grant_type"][0] == "refresh_token" and self.refresh_invalid:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={
                "access_token": "g-at", "expires_in": 3600, "refresh_token": "g-rt",
                "scope": "openid email https://www.googleapis.com/auth/photoslibrary.appendonly"})
        if u.host == "openidconnect.googleapis.com":
            return httpx.Response(200, json={"email": "me@gmail.test"})
        if u.host == "www.googleapis.com" and u.path == "/drive/v3/about":
            return httpx.Response(200, json={"storageQuota": {"limit": "16106127360", "usage": "5368709120"}})
        if u.host == "photoslibrary.googleapis.com":
            assert req.headers["authorization"] == "Bearer g-at"
            if u.path == "/v1/uploads":
                if req.headers.get("x-goog-upload-protocol") == "raw":
                    self.n += 1
                    t = f"UT{self.n}"
                    self.google_uploads[t] = req.content
                    return httpx.Response(200, text=t)
                assert req.headers["x-goog-upload-command"] == "start"
                self.n += 1
                sid = f"s{self.n}"
                self.sessions[sid] = b""
                return httpx.Response(200, headers={
                    "x-goog-upload-url": f"https://photoslibrary.googleapis.com/v1/uploads/r/{sid}"})
            if u.path.startswith("/v1/uploads/r/"):
                sid = u.path.rsplit("/", 1)[1]
                assert int(req.headers["x-goog-upload-offset"]) == len(self.sessions[sid])
                self.sessions[sid] += req.content
                if "finalize" in req.headers["x-goog-upload-command"]:
                    self.google_uploads["UT-" + sid] = self.sessions[sid]
                    return httpx.Response(200, text="UT-" + sid)
                return httpx.Response(200)
            if u.path == "/v1/albums":
                return httpx.Response(200, json={"id": "ALB1"})
            if u.path == "/v1/mediaItems:batchCreate":
                if self.fail_batch:
                    self.fail_batch -= 1
                    return httpx.Response(503, text="backend error")
                b = json.loads(req.content)
                assert b["albumId"] == "ALB1"
                m = b["newMediaItems"][0]["simpleMediaItem"]
                data = self.google_uploads[m["uploadToken"]]
                self.google_items.append((m["fileName"], data))
                return httpx.Response(200, json={"newMediaItemResults": [{
                    "uploadToken": m["uploadToken"], "status": {"message": "Success"},
                    "mediaItem": {"id": f"MI{len(self.google_items)}"}}]})
        if u.host == "api.dropboxapi.com":
            if u.path == "/oauth2/token":
                return httpx.Response(200, json={"access_token": "d-at", "expires_in": 14400,
                                                 "refresh_token": "d-rt"})
            if u.path == "/2/users/get_current_account":
                return httpx.Response(200, json={"email": "me@dropbox.test"})
            if u.path == "/2/users/get_space_usage":
                return httpx.Response(200, json={"used": 1000, "allocation": {".tag": "individual", "allocated": 2147483648}})
        if u.host == "content.dropboxapi.com":
            assert req.headers["authorization"] == "Bearer d-at"
            raw = req.headers["dropbox-api-arg"]
            raw.encode("ascii")  # phải là ASCII
            arg = json.loads(raw)
            if self.fail_dropbox:
                self.fail_dropbox -= 1
                return httpx.Response(429, headers={"retry-after": "0"}, text="too_many_requests")
            if u.path == "/2/files/upload":
                self.dropbox_files[arg["path"]] = req.content
                return httpx.Response(200, json={"path_display": arg["path"]})
            if u.path == "/2/files/upload_session/start":
                self.n += 1
                self.sessions[f"d{self.n}"] = req.content
                return httpx.Response(200, json={"session_id": f"d{self.n}"})
            if u.path == "/2/files/upload_session/append_v2":
                c = arg["cursor"]
                assert c["offset"] == len(self.sessions[c["session_id"]])
                self.sessions[c["session_id"]] += req.content
                return httpx.Response(200, json=None)
            if u.path == "/2/files/upload_session/finish":
                c = arg["cursor"]
                assert c["offset"] == len(self.sessions[c["session_id"]])
                self.dropbox_files[arg["commit"]["path"]] = self.sessions[c["session_id"]] + req.content
                return httpx.Response(200, json={"path_display": arg["commit"]["path"]})
        return httpx.Response(404, text=f"unmocked {u}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_mod, "backoff", lambda a: 0)
    cfg = Config(data_dir=tmp_path, google_client_id="gid", google_client_secret="gs",
                 dropbox_app_key="dk", dropbox_app_secret="ds")
    fake = Fake()
    app = create_app(cfg, transport=httpx.MockTransport(fake))
    db = app.state.db
    db.set("admin_password", security.hash_password("matkhau123"))
    with TestClient(app) as c:
        yield c, fake, db, cfg


def login(c):
    r = c.post("/api/login", json={"password": "matkhau123"})
    assert r.status_code == 200
    return {"Authorization": "Bearer " + r.json()["token"]}


def connect(c, h, provider):
    url = c.post(f"/api/connect/{provider}", headers=h).json()["url"]
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert q["redirect_uri"][0] == f"https://anh.dinternguyen.com/oauth/{provider}/callback"
    r = c.get(f"/oauth/{provider}/callback", params={"state": q["state"][0], "code": "abc"},
              follow_redirects=False)
    assert r.status_code == 307 and f"connected={provider}" in r.headers["location"], r.headers["location"]


def wait(c, h, cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/api/stats", headers=h).json()
        if cond(s):
            return s
        time.sleep(0.1)
    raise AssertionError(s)


def device(c, h):
    t = c.post("/api/devices", headers=h, json={"name": "iPhone 16"}).json()["token"]
    return {"Authorization": "Bearer " + t}


def test_auth(env):
    c, *_ = env
    assert c.post("/api/login", json={"password": "sai"}).status_code == 401
    assert c.get("/api/stats").status_code == 401
    assert c.post("/api/upload", content=JPEG).status_code == 401
    assert c.get("/api/stats", headers={"Authorization": "Bearer x.y"}).status_code == 401


def test_full_flow(env):
    c, fake, db, cfg = env
    h = login(c)
    d = device(c, h)
    # gửi khi chưa kết nối: vào hàng đợi
    r = c.post("/api/upload?filename=IMG_0001.HEIC&key=k1&taken=2026-12-10T19:30:00%2B07:00",
               content=HEIC, headers=d)
    assert r.status_code == 201, r.text
    r2 = c.post("/api/upload", headers=d, files={"file": ("Ảnh đẹp.jpg", JPEG, "image/jpeg")},
                data={"key": "k2", "taken": "1765000000"})
    assert r2.status_code == 201, r2.text
    # trùng
    assert c.post("/api/upload?filename=x.heic", content=HEIC, headers=d).json()["status"] == "duplicate"
    assert c.get("/api/has", params={"key": "k1"}, headers=d).json() == {"has": True}
    assert c.get("/api/has", params={"sha256": hashlib.sha256(JPEG).hexdigest()}, headers=d).json()["has"]
    assert c.get("/api/has", params={"key": "nope"}, headers=d).json() == {"has": False}
    assert c.get("/api/has", params={"key": "k1", "format": "text"}, headers=d).text == "co"
    assert c.get("/api/has", params={"key": "nope", "format": "text"}, headers=d).text == "chua"
    s = c.get("/api/stats", headers=h).json()
    assert s["providers"]["google"] == {"pending": 2}
    # kết nối -> tự chạy
    connect(c, h, "google")
    connect(c, h, "dropbox")
    s = wait(c, h, lambda s: s["providers"]["google"].get("done") == 2 and s["providers"]["dropbox"].get("done") == 2)
    assert s["on_vps"] == 0
    sp = {a["provider"]: a["space"] for a in s["accounts"]}
    assert sp["google"] == {"used": 5368709120, "total": 16106127360}
    assert sp["dropbox"] == {"used": 1000, "total": 2147483648}
    assert not any(p.is_file() for p in cfg.inbox.rglob("*"))
    names = sorted(n for n, _ in fake.google_items)
    assert names == ["IMG_0001.HEIC", "Ảnh đẹp.jpg"]
    assert set(fake.dropbox_files) == {"/Ảnh iPhone/2026/12/IMG_0001.HEIC", "/Ảnh iPhone/2025/12/Ảnh đẹp.jpg"}
    assert fake.dropbox_files["/Ảnh iPhone/2026/12/IMG_0001.HEIC"] == HEIC
    accts = {a["provider"]: a for a in s["accounts"]}
    assert accts["google"]["account"] == "me@gmail.test" and accts["dropbox"]["ready"]
    items = c.get("/api/items", headers=h).json()
    assert {i["mime"] for i in items} == {"image/heic", "image/jpeg"}
    assert all(i["done_at"] for i in items)


def test_retry_and_fail(env, monkeypatch):
    c, fake, db, cfg = env
    h = login(c)
    d = device(c, h)
    connect(c, h, "google")
    connect(c, h, "dropbox")
    cfg.max_attempts = 3
    fake.fail_batch = 2       # Google lỗi 2 lần rồi được
    fake.fail_dropbox = 10    # Dropbox lỗi mãi -> failed sau 3 lần
    c.post("/api/upload?filename=a.jpg", content=JPEG, headers=d)
    s = wait(c, h, lambda s: s["providers"]["google"].get("done") == 1 and s["providers"]["dropbox"].get("failed") == 1)
    it = c.get("/api/items?filter=failed", headers=h).json()
    assert len(it) == 1 and "429" in it[0]["dropbox_error"] and it[0]["dropbox_attempts"] == 3
    assert it[0]["on_vps"]  # chưa xong đủ 2 nơi -> giữ file
    fake.fail_dropbox = 0
    assert c.post("/api/retry-all", headers=h).json()["changed"] == 1
    s = wait(c, h, lambda s: s["providers"]["dropbox"].get("done") == 1)
    assert s["on_vps"] == 0 and len(fake.google_items) == 1


def test_large_files_chunked(env, monkeypatch):
    c, fake, db, cfg = env
    monkeypatch.setattr(Google, "RAW_MAX", 1000)
    monkeypatch.setattr(Google, "CHUNK", 256 * 4)
    monkeypatch.setattr(Dropbox, "SINGLE_MAX", 1000)
    monkeypatch.setattr(Dropbox, "CHUNK", 700)
    h = login(c)
    d = device(c, h)
    connect(c, h, "google")
    connect(c, h, "dropbox")
    vid = b"\x00\x00\x00\x14ftypqt  " + os.urandom(5000)
    r = c.post("/api/upload?filename=IMG_0002.MOV", content=vid, headers=d)
    assert r.status_code == 201
    wait(c, h, lambda s: s["providers"]["google"].get("done") == 1 and s["providers"]["dropbox"].get("done") == 1)
    assert fake.google_items[0] == ("IMG_0002.MOV", vid)
    assert list(fake.dropbox_files.values()) == [vid]


def test_reconnect_needed(env):
    c, fake, db, cfg = env
    h = login(c)
    d = device(c, h)
    connect(c, h, "google")
    connect(c, h, "dropbox")
    acct = db.account("google")
    acct["expires_at"] = 0
    db.save_account("google", acct)
    fake.refresh_invalid = True
    c.post("/api/upload?filename=a.jpg", content=JPEG, headers=d)
    s = wait(c, h, lambda s: s["providers"]["dropbox"].get("done") == 1)
    g = {a["provider"]: a for a in s["accounts"]}["google"]
    assert g["needs_reconnect"]
    assert s["providers"]["google"] == {"pending": 1}
    it = c.get("/api/items", headers=h).json()[0]
    assert it["google_attempts"] == 0 and it["on_vps"]
    fake.refresh_invalid = False
    connect(c, h, "google")
    wait(c, h, lambda s: s["providers"]["google"].get("done") == 1 and s["on_vps"] == 0)


def test_skip_and_reject(env):
    c, fake, db, cfg = env
    h = login(c)
    d = device(c, h)
    r = c.post("/api/upload?filename=note.txt", content=b"hello", headers=d)
    assert r.status_code == 415
    iid = c.post("/api/upload?filename=a.jpg", content=JPEG, headers=d).json()["id"]
    c.post(f"/api/items/{iid}/skip?provider=google", headers=h)
    connect(c, h, "dropbox")
    wait(c, h, lambda s: s["providers"]["dropbox"].get("done") == 1 and s["on_vps"] == 0)
    assert fake.google_items == []


def test_bad_oauth_state(env):
    c, *_ = env
    r = c.get("/oauth/google/callback", params={"state": "forged", "code": "x"}, follow_redirects=False)
    assert "error=" in r.headers["location"]


def test_big_limits(env, monkeypatch):
    c, fake, db, cfg = env
    from anhsrv.providers import Google
    h = login(c)
    d = device(c, h)
    connect(c, h, "google")
    connect(c, h, "dropbox")
    # khai báo Content-Length vượt giới hạn -> 413 ngay, không ghi gì
    r = c.post("/api/upload?filename=a.MOV", content=b"x" * 10,
               headers={**d, "Content-Length": str(cfg.max_upload_mb * 1024 * 1024 + 1)})
    assert r.status_code == 413
    # video lớn hơn giới hạn Google -> Google bỏ qua, chỉ lên Dropbox, file VPS được dọn
    monkeypatch.setattr(Google, "VIDEO_MAX", 1000)
    vid = b"\x00\x00\x00\x14ftypqt  " + os.urandom(3000)
    r = c.post("/api/upload?filename=VLOG.MOV", content=vid, headers=d)
    assert r.status_code == 201
    wait(c, h, lambda s: s["providers"]["dropbox"].get("done") == 1)
    assert fake.google_items == []
    row = db.one("SELECT * FROM items")
    assert row["google_status"] == "skipped"


def test_disk_full(env, monkeypatch):
    c, fake, db, cfg = env
    import shutil as sh
    h = login(c)
    d = device(c, h)
    monkeypatch.setattr(sh, "disk_usage", lambda p: sh._ntuple_diskusage(100, 100, 10))
    r = c.post("/api/upload?filename=IMG_1.JPG", content=b"\xff\xd8\xff" + b"x" * 100, headers=d)
    assert r.status_code == 507


def test_full_disk_waits_for_backlog(env, monkeypatch):
    """Ổ đầy -> giữ yêu cầu mới tới khi file tồn đã lên cloud và bị xóa, rồi nhận tiếp."""
    c, fake, db, cfg = env
    import shutil as sh
    real = sh.disk_usage
    h = login(c)
    d = device(c, h)
    # chưa kết nối cloud -> file đầu tiên nằm chờ trên VPS
    r = c.post("/api/upload?filename=IMG_1.JPG", content=b"\xff\xd8\xff" + os.urandom(100), headers=d)
    assert r.status_code == 201
    free = {"v": 10}
    monkeypatch.setattr(sh, "disk_usage", lambda p: sh._ntuple_diskusage(100, 100, free["v"]))
    cfg.full_wait_s = 1
    r = c.post("/api/upload?filename=IMG_2.JPG", content=b"\xff\xd8\xff" + os.urandom(100), headers=d)
    assert r.status_code == 507
    st = c.get("/api/stats", headers=h).json()
    assert st["disk_full"] is True
    # có chỗ lại nhưng file tồn chưa lên cloud -> vẫn ngưng nhận
    monkeypatch.setattr(sh, "disk_usage", real)
    r = c.post("/api/upload?filename=IMG_3.JPG", content=b"\xff\xd8\xff" + os.urandom(100), headers=d)
    assert r.status_code == 507
    connect(c, h, "google")
    connect(c, h, "dropbox")
    wait(c, h, lambda s: s["providers"]["dropbox"].get("done") == 1 and s["providers"]["google"].get("done") == 1)
    cfg.full_wait_s = 30
    r = c.post("/api/upload?filename=IMG_3.JPG", content=b"\xff\xd8\xff" + os.urandom(100), headers=d)
    assert r.status_code == 201
    assert c.get("/api/stats", headers=h).json()["disk_full"] is False
