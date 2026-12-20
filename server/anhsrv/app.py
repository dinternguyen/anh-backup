"""API: iPhone gửi ảnh lên, dashboard quản lý."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import shutil
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse

from . import security
from .config import Config, load
from .db import DB, PROVIDERS
from .providers import Dropbox, Google, UploadError
from .worker import Worker

log = logging.getLogger("anh")

mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")
mimetypes.add_type("video/quicktime", ".mov")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/x-adobe-dng", ".dng")

PROVIDER_LABEL = {"google": "Google Photos", "dropbox": "Dropbox"}
STATIC = Path(os.environ.get("ANH_STATIC", Path(__file__).parent / "static"))


def create_app(cfg: Config | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    cfg = cfg or load()
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    (cfg.inbox / ".tmp").mkdir(exist_ok=True)
    db = DB(cfg.db_path)
    state: dict = {"full": False}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = httpx.AsyncClient(timeout=httpx.Timeout(60, read=600, write=600), transport=transport)
        provs = {"google": Google(cfg, db, client), "dropbox": Dropbox(cfg, db, client)}
        worker = Worker(cfg, db, provs)
        state.update(client=client, providers=provs, worker=worker)
        worker.start()
        yield
        await worker.stop()
        await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db, app.state.cfg, app.state.s = db, cfg, state
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list({*cfg.allowed_origins, cfg.public_url}),
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
        max_age=86400,
    )

    # ---------- xác thực ----------
    def bearer(req: Request) -> str:
        h = req.headers.get("authorization", "")
        return h[7:].strip() if h.lower().startswith("bearer ") else ""

    def admin(req: Request) -> None:
        if not security.check_session(db, bearer(req)):
            raise HTTPException(401, "Cần đăng nhập")

    def device(req: Request) -> dict:
        tok = bearer(req) or req.query_params.get("token", "")
        r = db.one("SELECT * FROM devices WHERE token_hash=?", (security.device_hash(tok),)) if tok else None
        if not r:
            raise HTTPException(401, "Token thiết bị không hợp lệ")
        db.x("UPDATE devices SET last_seen=? WHERE id=?", (int(time.time()), r["id"]))
        return dict(r)

    fails: dict[str, list[float]] = {}

    @app.post("/api/login")
    async def login(req: Request):
        # sau Cloudflare: IP thật nằm ở CF-Connecting-IP (cổng 80/443 chỉ mở cho Cloudflare)
        ip = req.headers.get("cf-connecting-ip") or (req.client.host if req.client else "?")
        now = time.time()
        fails[ip] = [t for t in fails.get(ip, []) if t > now - 900]
        if len(fails[ip]) >= 10:
            raise HTTPException(429, "Sai quá nhiều lần, thử lại sau 15 phút")
        body = await req.json()
        if not security.check_password(str(body.get("password", "")), db.get("admin_password")):
            fails[ip].append(now)
            raise HTTPException(401, "Sai mật khẩu")
        fails.pop(ip, None)
        return {"token": security.make_session(db)}

    # ---------- iPhone ----------
    @app.get("/api/has")
    async def has(key: str = "", sha256: str = "", format: str = "", dev: dict = Depends(device)):
        r = None
        if sha256:
            r = db.one("SELECT id FROM items WHERE sha256=?", (sha256.lower(),))
        if not r and key:
            r = db.one("SELECT id FROM items WHERE asset_key=?", (key[:300],))
        if format == "text":  # cho Phím tắt iOS: so sánh chuỗi dễ hơn boolean JSON
            return PlainTextResponse("co" if r else "chua")
        return {"has": bool(r)}

    @app.post("/api/upload")
    async def upload(req: Request, dev: dict = Depends(device)):
        q = req.query_params
        ctype = req.headers.get("content-type", "")
        tmp = cfg.inbox / ".tmp" / secrets.token_hex(12)
        h = hashlib.sha256()
        size = 0
        limit = cfg.max_upload_mb * 1024 * 1024
        meta = {"filename": q.get("filename", ""), "key": q.get("key", ""), "taken": q.get("taken", ""),
                "mime": ""}
        reserve = cfg.min_free_mb * 1024 * 1024
        clen = int(req.headers.get("content-length") or 0)
        if clen > limit:
            raise HTTPException(413, f"File quá lớn (tối đa {cfg.max_upload_mb // 1024} GB)")
        tmp.parent.mkdir(parents=True, exist_ok=True)

        def disk_ok(more: int) -> None:
            if shutil.disk_usage(tmp.parent).free - more < reserve:
                state["full"] = True
                state["worker"].kick()
                raise HTTPException(507, "Ổ VPS đầy, đang đẩy file lên cloud, phím tắt chạy lại sau sẽ gửi tiếp")

        # Ổ đầy -> ngưng nhận cho tới khi mọi file đang nằm trên VPS đã lên cloud và được xóa.
        if not state["full"] and shutil.disk_usage(tmp.parent).free - clen < reserve:
            state["full"] = True
            log.warning("ổ VPS đầy: tạm ngưng nhận file mới")
        if state["full"]:
            state["worker"].kick()
            deadline = time.time() + cfg.full_wait_s
            while not _backlog_cleared():
                if time.time() > deadline or await req.is_disconnected():
                    raise HTTPException(507, "Ổ VPS đầy, đang đẩy file lên cloud, phím tắt chạy lại sau sẽ gửi tiếp")
                await asyncio.sleep(5)
            state["full"] = False
            log.info("đã đẩy hết file tồn trên VPS: nhận file tiếp")
        if shutil.disk_usage(tmp.parent).free - clen < reserve:
            raise HTTPException(507, "File lớn hơn chỗ trống của ổ VPS kể cả khi đã dọn hết")
        try:
            with tmp.open("wb") as out:
                if ctype.startswith("multipart/form-data"):
                    form = await req.form(max_part_size=10 * 1024 * 1024)
                    f = form.get("file")
                    if f is None or isinstance(f, str):
                        raise HTTPException(400, "Thiếu trường 'file'")
                    for k in ("filename", "key", "taken"):
                        if form.get(k) and isinstance(form.get(k), str):
                            meta[k] = form.get(k)
                    meta["filename"] = meta["filename"] or f.filename or ""
                    meta["mime"] = f.content_type or ""
                    while chunk := await f.read(1024 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise HTTPException(413, f"File quá lớn (tối đa {cfg.max_upload_mb // 1024} GB)")
                        if size % (256 * 1024 * 1024) < len(chunk):
                            disk_ok(0)
                        h.update(chunk)
                        out.write(chunk)
                    await form.close()
                else:
                    meta["mime"] = ctype.split(";")[0].strip()
                    async for chunk in req.stream():
                        size += len(chunk)
                        if size > limit:
                            raise HTTPException(413, f"File quá lớn (tối đa {cfg.max_upload_mb // 1024} GB)")
                        if size % (256 * 1024 * 1024) < len(chunk):
                            disk_ok(0)
                        h.update(chunk)
                        out.write(chunk)
            if size == 0:
                raise HTTPException(400, "File rỗng")
            return _store(tmp, h.hexdigest(), size, meta, dev)
        finally:
            tmp.unlink(missing_ok=True)

    def _backlog_cleared() -> bool:
        # còn file trên VPS đang chờ/đang lên cloud? (file 'failed' không tính, để khỏi kẹt mãi)
        r = db.one("SELECT COUNT(*) n FROM items WHERE local_path IS NOT NULL AND ("
                   + " OR ".join(f"{p}_status IN ('pending','uploading')" for p in PROVIDERS) + ")")
        return r["n"] == 0

    def _store(tmp: Path, sha: str, size: int, meta: dict, dev: dict) -> JSONResponse:
        name = _clean_name(meta["filename"]) or f"IMG_{int(time.time())}"
        mime = meta["mime"]
        if not mime or mime in ("application/octet-stream", "application/x-www-form-urlencoded"):
            mime = mimetypes.guess_type(name)[0] or _sniff(tmp)
        if not Path(name).suffix:
            ext = mimetypes.guess_extension(mime) or ""
            name += ".jpg" if ext == ".jpe" else ext
        if not (mime.startswith("image/") or mime.startswith("video/")):
            raise HTTPException(415, f"Không phải ảnh/video ({mime})")
        key = (meta["key"] or "")[:300] or None
        taken = _parse_time(meta["taken"], cfg.timezone)
        dest = cfg.inbox / sha[:2] / (sha + Path(name).suffix.lower())
        old = db.one("SELECT * FROM items WHERE sha256=?", (sha,))
        if old:
            if key and not old["asset_key"]:
                db.x("UPDATE items SET asset_key=? WHERE id=?", (key, old["id"]))
            # file đã bị xóa mà chưa lên đủ 2 nơi -> nhận lại file, thử lại
            need = [p for p in PROVIDERS if old[f"{p}_status"] not in ("done", "skipped")]
            if need and not (old["local_path"] and Path(old["local_path"]).exists()):
                dest.parent.mkdir(exist_ok=True)
                shutil.move(tmp, dest)
                sets = ", ".join(f"{p}_status='pending', {p}_attempts=0, {p}_next_at=0" for p in need)
                db.x(f"UPDATE items SET local_path=?, {sets} WHERE id=?", (str(dest), old["id"]))
                state["worker"].kick()
                return JSONResponse({"status": "requeued", "id": old["id"]})
            return JSONResponse({"status": "duplicate", "id": old["id"]})
        dest.parent.mkdir(exist_ok=True)
        shutil.move(tmp, dest)
        iid = db.ins(
            "INSERT INTO items(sha256,asset_key,filename,size,mime,taken_at,device_id,local_path,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (sha, key, name, size, mime, taken, dev["id"], str(dest), int(time.time())))
        if mime.startswith("video/") and size > Google.VIDEO_MAX:
            # Google Photos không nhận video > 20 GB: chỉ lưu Dropbox, để file trên VPS được dọn sau đó
            db.x("UPDATE items SET google_status='skipped', google_error=? WHERE id=?",
                 ("Video > 20 GB, Google Photos không nhận (chỉ lưu Dropbox)", iid))
        db.x("UPDATE devices SET uploads=uploads+1 WHERE id=?", (dev["id"],))
        state["worker"].kick()
        return JSONResponse({"status": "queued", "id": iid}, status_code=201)

    # ---------- dashboard ----------
    @app.get("/api/stats", dependencies=[Depends(admin)])
    async def stats():
        out: dict = {"providers": {}}
        for p in PROVIDERS:
            rows = db.q(f"SELECT {p}_status s, COUNT(*) n FROM items GROUP BY s")
            out["providers"][p] = {r["s"]: r["n"] for r in rows}
        t = db.one("SELECT COUNT(*) n, COALESCE(SUM(size),0) b, MAX(created_at) last FROM items")
        day = int(time.time()) - 86400
        d = db.one("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM items WHERE created_at>=?", (day,))
        local = db.one("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM items WHERE local_path IS NOT NULL")
        du = shutil.disk_usage(cfg.data_dir)
        out.update(total=t["n"], total_bytes=t["b"], last_upload=t["last"], today=d["n"], today_bytes=d["b"],
                   on_vps=local["n"], on_vps_bytes=local["b"], disk_free=du.free, disk_total=du.total,
                   uploading=len(state["worker"].active), disk_full=state["full"],
                   now=int(time.time()))
        out["accounts"] = _accounts()
        sp = await _spaces()
        for a in out["accounts"]:
            a["space"] = sp.get(a["provider"])
        return out

    async def _spaces() -> dict:
        """Dung lượng 2 nơi, lưu đệm 10 phút để dashboard làm mới liên tục không gọi API nhiều."""
        c = state.setdefault("space_cache", {})
        now = time.time()
        res = {}
        for p, prov in state["providers"].items():
            hit = c.get(p)
            if hit and now - hit[0] < 600:
                res[p] = hit[1]
                continue
            if not prov.ready:
                res[p] = None
                continue
            try:
                v = await prov.space()
            except Exception as e:  # không để lỗi dung lượng làm hỏng dashboard
                v = {"note": f"Không đọc được dung lượng ({str(e)[:80]})"}
            c[p] = (now if "used" in v else now - 480, v)  # lỗi thì thử lại sau 2 phút
            res[p] = v
        return res

    def _accounts() -> list[dict]:
        res = []
        for p, prov in state["providers"].items():
            a = prov.account or {}
            res.append({
                "provider": p, "label": PROVIDER_LABEL[p], "configured": prov.configured,
                "connected": bool(a.get("refresh_token")), "ready": prov.ready,
                "account": a.get("label", ""), "needs_reconnect": bool(a.get("needs_reconnect")),
                "error": a.get("last_error", ""), "redirect_uri": prov.redirect_uri(),
            })
        return res

    @app.get("/api/accounts", dependencies=[Depends(admin)])
    async def accounts():
        return _accounts()

    @app.get("/api/items", dependencies=[Depends(admin)])
    async def items(filter: str = "all", q: str = "", before: int = 0, limit: int = 50):
        where, args = [], []
        if filter == "failed":
            where.append("(google_status='failed' OR dropbox_status='failed')")
        elif filter == "queue":
            where.append("(google_status IN ('pending','uploading') OR dropbox_status IN ('pending','uploading'))")
        elif filter == "done":
            where.append("done_at IS NOT NULL")
        elif filter == "errors":
            where.append("(google_error IS NOT NULL OR dropbox_error IS NOT NULL)")
        if q:
            where.append("filename LIKE ?")
            args.append(f"%{q}%")
        if before:
            where.append("id<?")
            args.append(before)
        sql = ("SELECT i.*, d.name device FROM items i LEFT JOIN devices d ON d.id=i.device_id"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY i.id DESC LIMIT ?")
        rows = db.q(sql, (*args, max(1, min(limit, 200))))
        return [{k: r[k] for k in r.keys() if k not in ("local_path", "sha256")} | {
            "on_vps": bool(r["local_path"])} for r in rows]

    @app.post("/api/items/{iid}/retry", dependencies=[Depends(admin)])
    async def retry(iid: int, provider: str = ""):
        provs = [provider] if provider in PROVIDERS else list(PROVIDERS)
        n = 0
        for p in provs:
            n += db.x(f"UPDATE items SET {p}_status='pending', {p}_attempts=0, {p}_next_at=0 "
                      f"WHERE id=? AND {p}_status IN ('failed','pending','skipped')", (iid,))
        state["worker"].kick()
        return {"ok": True, "changed": n}

    @app.post("/api/items/{iid}/skip", dependencies=[Depends(admin)])
    async def skip(iid: int, provider: str):
        if provider not in PROVIDERS:
            raise HTTPException(400, "provider?")
        db.x(f"UPDATE items SET {provider}_status='skipped' WHERE id=? AND {provider}_status<>'done'", (iid,))
        state["worker"]._maybe_finish(iid)
        return {"ok": True}

    @app.post("/api/retry-all", dependencies=[Depends(admin)])
    async def retry_all():
        n = 0
        for p in PROVIDERS:
            n += db.x(f"UPDATE items SET {p}_status='pending', {p}_attempts=0, {p}_next_at=0 "
                      f"WHERE {p}_status='failed' OR ({p}_status='pending' AND {p}_next_at>0)")
        state["worker"].kick()
        return {"ok": True, "changed": n}

    @app.post("/api/connect/{provider}", dependencies=[Depends(admin)])
    async def connect(provider: str):
        prov = state["providers"].get(provider)
        if not prov:
            raise HTTPException(404)
        if not prov.configured:
            raise HTTPException(400, f"Chưa điền khóa {PROVIDER_LABEL[provider]} trong /etc/anh/config.toml")
        st = secrets.token_urlsafe(24)
        db.x("DELETE FROM oauth_states WHERE created_at<?", (int(time.time()) - 900,))
        db.x("INSERT INTO oauth_states(state,provider,created_at) VALUES(?,?,?)", (st, provider, int(time.time())))
        return {"url": prov.auth_url(st)}

    @app.post("/api/disconnect/{provider}", dependencies=[Depends(admin)])
    async def disconnect(provider: str):
        if provider not in PROVIDERS:
            raise HTTPException(404)
        db.drop_account(provider)
        state.get("space_cache", {}).pop(provider, None)
        return {"ok": True}

    @app.get("/oauth/{provider}/callback")
    async def oauth_cb(provider: str, request: Request, code: str = "", error: str = ""):
        st = request.query_params.get("state", "")
        back = cfg.dashboard_url
        sep = "&" if "?" in back else "?"
        row = db.one("SELECT * FROM oauth_states WHERE state=? AND provider=? AND created_at>?",
                     (st, provider, int(time.time()) - 900)) if st else None
        if not row:
            return RedirectResponse(f"{back}{sep}error=" + urllib.parse.quote("Phiên kết nối hết hạn, thử lại"))
        db.x("DELETE FROM oauth_states WHERE state=?", (st,))
        if error or not code:
            return RedirectResponse(f"{back}{sep}error=" + urllib.parse.quote(error or "Đã hủy"))
        prov = state["providers"][provider]
        try:
            acct = await prov.exchange(code)
        except (UploadError, httpx.HTTPError) as e:
            return RedirectResponse(f"{back}{sep}error=" + urllib.parse.quote(str(e)[:200]))
        db.save_account(provider, acct)
        state.get("space_cache", {}).pop(provider, None)
        # mở lại các ảnh đang chờ vì lỗi tài khoản
        db.x(f"UPDATE items SET {provider}_next_at=0 WHERE {provider}_status='pending'")
        state["worker"].kick()
        return RedirectResponse(f"{back}{sep}connected={provider}")

    @app.get("/api/devices", dependencies=[Depends(admin)])
    async def devices():
        return [dict(r) | {"token_hash": None} for r in db.q("SELECT * FROM devices ORDER BY id")]

    @app.post("/api/devices", dependencies=[Depends(admin)])
    async def add_device(req: Request):
        body = await req.json()
        name = str(body.get("name", "")).strip()[:60] or "iPhone"
        tok, th = security.new_device_token()
        iid = db.ins("INSERT INTO devices(name,token_hash,created_at) VALUES(?,?,?)", (name, th, int(time.time())))
        return {"id": iid, "name": name, "token": tok}

    @app.delete("/api/devices/{iid}", dependencies=[Depends(admin)])
    async def del_device(iid: int):
        db.x("DELETE FROM devices WHERE id=?", (iid,))
        return {"ok": True}

    # ---------- khác ----------
    @app.get("/healthz")
    async def healthz():
        return PlainTextResponse("ok")

    @app.get("/")
    async def root():
        return RedirectResponse(cfg.dashboard_url)

    @app.get("/dashboard/")
    async def dash():
        f = STATIC / "dashboard.html"
        if not f.exists():
            raise HTTPException(404)
        return FileResponse(f, headers={"Cache-Control": "no-store"})

    return app


def _clean_name(n: str) -> str:
    n = n.replace("\\", "/").split("/")[-1]
    n = re.sub(r"[\x00-\x1f\x7f]", "", n).strip().strip(".")
    return n[:200]


def _parse_time(s: str, tz: str = "Asia/Ho_Chi_Minh") -> int | None:
    s = (s or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{9,11}(\.\d+)?", s):
        return int(float(s))
    try:
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZoneInfo(tz))
        return int(d.timestamp())
    except ValueError:
        return None


def _sniff(p: Path) -> str:
    with p.open("rb") as f:
        b = f.read(32)
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[4:8] == b"ftyp":
        brand = b[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand == b"qt  ":
            return "video/quicktime"
        return "video/mp4"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"
