"""Google Photos (Library API, scope appendonly) và Dropbox."""
from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .config import Config
from .db import DB

UA = "anh-backup/1.0"


class UploadError(Exception):
    """Lỗi tải lên. permanent=True: thử lại cũng vô ích (file hỏng, quá cỡ...)."""

    def __init__(self, msg: str, permanent: bool = False, retry_after: int | None = None):
        super().__init__(msg)
        self.permanent = permanent
        self.retry_after = retry_after


class AuthError(UploadError):
    """Tài khoản cần kết nối lại."""


def _short(r: httpx.Response) -> str:
    t = r.text.strip().replace("\n", " ")
    return f"HTTP {r.status_code}: {t[:300]}"


def _classify(r: httpx.Response) -> UploadError:
    ra = r.headers.get("retry-after")
    retry_after = int(ra) if ra and ra.isdigit() else None
    if r.status_code == 401:
        return AuthError(_short(r))
    if r.status_code == 429 or r.status_code >= 500:
        return UploadError(_short(r), retry_after=retry_after)
    return UploadError(_short(r), permanent=r.status_code in (400, 413, 415))


class Provider:
    name = ""

    def __init__(self, cfg: Config, db: DB, client: httpx.AsyncClient):
        self.cfg, self.db, self.http = cfg, db, client
        self._lock = asyncio.Lock()

    # --- cấu hình ---
    @property
    def configured(self) -> bool:
        raise NotImplementedError

    @property
    def account(self) -> dict | None:
        return self.db.account(self.name)

    @property
    def ready(self) -> bool:
        a = self.account
        return bool(a and a.get("refresh_token") and not a.get("needs_reconnect"))

    def redirect_uri(self) -> str:
        return f"{self.cfg.public_url}/oauth/{self.name}/callback"

    # --- token ---
    async def _refresh(self, acct: dict) -> dict:
        raise NotImplementedError

    async def token(self, force: bool = False) -> str:
        async with self._lock:
            acct = self.account
            if not acct or not acct.get("refresh_token"):
                raise AuthError("Chưa kết nối tài khoản")
            if acct.get("needs_reconnect"):
                raise AuthError("Tài khoản cần kết nối lại")
            if force or not acct.get("access_token") or acct.get("expires_at", 0) < time.time() + 120:
                try:
                    acct = await self._refresh(acct)
                except AuthError as e:
                    acct["needs_reconnect"] = True
                    acct["last_error"] = str(e)
                    self.db.save_account(self.name, acct)
                    raise
                self.db.save_account(self.name, acct)
            return acct["access_token"]

    async def _token_post(self, url: str, data: dict) -> dict:
        r = await self.http.post(url, data=data, headers={"User-Agent": UA})
        if r.status_code == 400 and "invalid_grant" in r.text:
            raise AuthError("Refresh token hết hạn hoặc bị thu hồi: cần kết nối lại")
        if r.status_code >= 400:
            raise _classify(r)
        return r.json()

    async def upload(self, path: Path, item: dict) -> str:
        raise NotImplementedError

    async def space(self) -> dict:
        """{'used': bytes, 'total': bytes|None} hoặc {'note': '...'}"""
        return {}


class Google(Provider):
    name = "google"
    SCOPES = ("openid email https://www.googleapis.com/auth/photoslibrary.appendonly "
              "https://www.googleapis.com/auth/drive.file")  # drive.file: chỉ để đọc dung lượng
    CHUNK = 16 * 1024 * 1024  # bội số của 256 KiB
    RAW_MAX = 8 * 1024 * 1024  # nhỏ để khỏi đọc cả file vào RAM (VPS chỉ 2 GB)
    VIDEO_MAX = 20 * 1024 ** 3  # giới hạn video của Google Photos

    @property
    def configured(self) -> bool:
        return bool(self.cfg.google_client_id and self.cfg.google_client_secret)

    def auth_url(self, state: str) -> str:
        q = {
            "client_id": self.cfg.google_client_id,
            "redirect_uri": self.redirect_uri(),
            "response_type": "code",
            "scope": self.SCOPES,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        return self.cfg.google_auth_url + "?" + urllib.parse.urlencode(q)

    async def exchange(self, code: str) -> dict:
        j = await self._token_post(self.cfg.google_token_url, {
            "code": code,
            "client_id": self.cfg.google_client_id,
            "client_secret": self.cfg.google_client_secret,
            "redirect_uri": self.redirect_uri(),
            "grant_type": "authorization_code",
        })
        if "photoslibrary.appendonly" not in j.get("scope", ""):
            raise UploadError("Bạn chưa tick quyền tải ảnh lên Google Photos ở màn hình đồng ý", permanent=True)
        acct = {
            "refresh_token": j.get("refresh_token"),
            "access_token": j["access_token"],
            "expires_at": time.time() + int(j.get("expires_in", 3600)),
        }
        if not acct["refresh_token"]:
            raise UploadError("Google không trả refresh_token, hãy thử kết nối lại", permanent=True)
        try:
            u = await self.http.get(self.cfg.google_userinfo_url,
                                    headers={"Authorization": f"Bearer {acct['access_token']}"})
            if u.status_code == 200:
                acct["label"] = u.json().get("email", "")
        except httpx.HTTPError:
            pass
        old = self.account or {}
        if old.get("label") == acct.get("label") and old.get("album_id"):
            acct["album_id"] = old["album_id"]
        return acct

    async def _refresh(self, acct: dict) -> dict:
        j = await self._token_post(self.cfg.google_token_url, {
            "refresh_token": acct["refresh_token"],
            "client_id": self.cfg.google_client_id,
            "client_secret": self.cfg.google_client_secret,
            "grant_type": "refresh_token",
        })
        acct["access_token"] = j["access_token"]
        acct["expires_at"] = time.time() + int(j.get("expires_in", 3600))
        return acct

    async def space(self) -> dict:
        tok = await self.token()
        r = await self.http.get(f"{self.cfg.google_drive_api}/about", params={"fields": "storageQuota"},
                                headers={"Authorization": f"Bearer {tok}", "User-Agent": UA})
        if r.status_code == 403 and ("SERVICE_DISABLED" in r.text or "has not been used" in r.text):
            return {"note": "Chưa bật Google Drive API trong Google Cloud"}
        if r.status_code == 403 and ("insufficient" in r.text.lower() or "scope" in r.text.lower()):
            return {"note": "Kết nối lại Google để xem dung lượng"}
        if r.status_code >= 400:
            raise _classify(r)
        q = r.json().get("storageQuota", {})
        lim = int(q["limit"]) if q.get("limit") else None
        return {"used": int(q.get("usage", 0)), "total": lim}

    async def _album_id(self, tok: str) -> str | None:
        if not self.cfg.google_album:
            return None
        acct = self.account or {}
        if acct.get("album_id"):
            return acct["album_id"]
        async with self._lock:
            acct = self.account or {}
            if acct.get("album_id"):
                return acct["album_id"]
            r = await self.http.post(f"{self.cfg.google_photos_api}/v1/albums",
                                     headers={"Authorization": f"Bearer {tok}"},
                                     json={"album": {"title": self.cfg.google_album}})
            if r.status_code >= 400:
                raise _classify(r)
            acct["album_id"] = r.json()["id"]
            self.db.save_account(self.name, acct)
            return acct["album_id"]

    async def _upload_bytes(self, tok: str, path: Path, item: dict) -> str:
        base = f"{self.cfg.google_photos_api}/v1/uploads"
        h = {"Authorization": f"Bearer {tok}", "X-Goog-Upload-Content-Type": item["mime"]}
        size = item["size"]
        if size <= self.RAW_MAX:
            r = await self.http.post(base, content=path.read_bytes(), headers={
                **h, "Content-Type": "application/octet-stream", "X-Goog-Upload-Protocol": "raw"})
            if r.status_code >= 400:
                raise _classify(r)
            return r.text.strip()
        r = await self.http.post(base, headers={
            **h, "X-Goog-Upload-Command": "start", "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Raw-Size": str(size), "Content-Length": "0"})
        if r.status_code >= 400:
            raise _classify(r)
        url = r.headers.get("x-goog-upload-url")
        if not url:
            raise UploadError("Google không trả X-Goog-Upload-URL")
        off = 0
        with path.open("rb") as f:
            while True:
                chunk = f.read(self.CHUNK)
                last = off + len(chunk) >= size
                r = await self.http.post(url, content=chunk, headers={
                    "Authorization": f"Bearer {tok}",
                    "X-Goog-Upload-Command": "upload, finalize" if last else "upload",
                    "X-Goog-Upload-Offset": str(off)})
                if r.status_code >= 400:
                    raise _classify(r)
                off += len(chunk)
                if last:
                    return r.text.strip()

    async def upload(self, path: Path, item: dict) -> str:
        is_video = item["mime"].startswith("video/")
        if not is_video and item["size"] > 200 * 1024 * 1024:
            raise UploadError("Ảnh > 200 MB, Google Photos không nhận", permanent=True)
        if is_video and item["size"] > self.VIDEO_MAX:
            raise UploadError("Video > 20 GB, Google Photos không nhận (Dropbox vẫn lưu)", permanent=True)
        tok = await self.token()
        try:
            upload_token = await self._upload_bytes(tok, path, item)
        except AuthError:
            tok = await self.token(force=True)
            upload_token = await self._upload_bytes(tok, path, item)
        body: dict = {"newMediaItems": [{
            "simpleMediaItem": {"fileName": item["filename"], "uploadToken": upload_token}}]}
        album = await self._album_id(tok)
        if album:
            body["albumId"] = album
        r = await self.http.post(f"{self.cfg.google_photos_api}/v1/mediaItems:batchCreate",
                                 headers={"Authorization": f"Bearer {tok}"}, json=body)
        if r.status_code >= 400:
            # album bị xóa phía Google: tạo lại lần sau
            if album and r.status_code in (400, 403, 404) and "album" in r.text.lower():
                acct = self.account or {}
                acct.pop("album_id", None)
                self.db.save_account(self.name, acct)
                raise UploadError("Album không còn, sẽ tạo lại: " + _short(r))
            raise _classify(r)
        res = (r.json().get("newMediaItemResults") or [{}])[0]
        st = res.get("status") or {}
        if st.get("code") not in (None, 0):
            # INVALID_ARGUMENT(3) / file hỏng -> vĩnh viễn; còn lại thử lại
            raise UploadError(f"Google: {st.get('message', st)}", permanent=st.get("code") == 3)
        return (res.get("mediaItem") or {}).get("id", "ok")


class Dropbox(Provider):
    name = "dropbox"
    SINGLE_MAX = 8 * 1024 * 1024
    CHUNK = 16 * 1024 * 1024

    @property
    def configured(self) -> bool:
        return bool(self.cfg.dropbox_app_key and self.cfg.dropbox_app_secret)

    def auth_url(self, state: str) -> str:
        q = {
            "client_id": self.cfg.dropbox_app_key,
            "redirect_uri": self.redirect_uri(),
            "response_type": "code",
            "token_access_type": "offline",
            "state": state,
        }
        return self.cfg.dropbox_auth_url + "?" + urllib.parse.urlencode(q)

    async def exchange(self, code: str) -> dict:
        j = await self._token_post(f"{self.cfg.dropbox_api}/oauth2/token", {
            "code": code,
            "grant_type": "authorization_code",
            "client_id": self.cfg.dropbox_app_key,
            "client_secret": self.cfg.dropbox_app_secret,
            "redirect_uri": self.redirect_uri(),
        })
        acct = {
            "refresh_token": j.get("refresh_token"),
            "access_token": j["access_token"],
            "expires_at": time.time() + int(j.get("expires_in", 14400)),
        }
        if not acct["refresh_token"]:
            raise UploadError("Dropbox không trả refresh_token", permanent=True)
        try:
            u = await self.http.post(f"{self.cfg.dropbox_api}/2/users/get_current_account",
                                     headers={"Authorization": f"Bearer {acct['access_token']}"})
            if u.status_code == 200:
                acct["label"] = u.json().get("email", "")
        except httpx.HTTPError:
            pass
        return acct

    async def space(self) -> dict:
        tok = await self.token()
        r = await self.http.post(f"{self.cfg.dropbox_api}/2/users/get_space_usage",
                                 headers={"Authorization": f"Bearer {tok}", "User-Agent": UA})
        if r.status_code >= 400:
            raise _classify(r)
        j = r.json()
        al = j.get("allocation", {})
        return {"used": int(j.get("used", 0)), "total": int(al["allocated"]) if al.get("allocated") else None}

    async def _refresh(self, acct: dict) -> dict:
        j = await self._token_post(f"{self.cfg.dropbox_api}/oauth2/token", {
            "refresh_token": acct["refresh_token"],
            "grant_type": "refresh_token",
            "client_id": self.cfg.dropbox_app_key,
            "client_secret": self.cfg.dropbox_app_secret,
        })
        acct["access_token"] = j["access_token"]
        acct["expires_at"] = time.time() + int(j.get("expires_in", 14400))
        return acct

    def target_path(self, item: dict) -> str:
        ts = item.get("taken_at") or item["created_at"]
        d = datetime.fromtimestamp(ts, ZoneInfo(self.cfg.timezone))
        name = item["filename"].replace("/", "_").replace("\\", "_")
        return f"{self.cfg.dropbox_root}/{d:%Y}/{d:%m}/{name}"

    def _client_modified(self, item: dict) -> str:
        ts = item.get("taken_at") or item["created_at"]
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _call(self, tok: str, endpoint: str, arg: dict, data: bytes) -> httpx.Response:
        return await self.http.post(f"{self.cfg.dropbox_content}/2/{endpoint}", content=data, headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/octet-stream",
            # ensure_ascii: tên file tiếng Việt phải escape \\uXXXX trong header
            "Dropbox-API-Arg": json.dumps(arg, ensure_ascii=True)})

    async def _do_upload(self, tok: str, path: Path, item: dict) -> str:
        commit = {"path": self.target_path(item), "mode": "add", "autorename": True,
                  "mute": True, "client_modified": self._client_modified(item)}
        if item["size"] <= self.SINGLE_MAX:
            r = await self._call(tok, "files/upload", commit, path.read_bytes())
            if r.status_code >= 400:
                raise _classify(r)
            return r.json().get("path_display", commit["path"])
        with path.open("rb") as f:
            first = f.read(self.CHUNK)
            r = await self._call(tok, "files/upload_session/start", {"close": False}, first)
            if r.status_code >= 400:
                raise _classify(r)
            sid, off = r.json()["session_id"], len(first)
            while off < item["size"]:
                chunk = f.read(self.CHUNK)
                if off + len(chunk) >= item["size"]:
                    break_chunk = chunk
                    break
                r = await self._call(tok, "files/upload_session/append_v2",
                                     {"cursor": {"session_id": sid, "offset": off}, "close": False}, chunk)
                if r.status_code >= 400:
                    raise _classify(r)
                off += len(chunk)
            else:
                break_chunk = b""
            r = await self._call(tok, "files/upload_session/finish",
                                 {"cursor": {"session_id": sid, "offset": off}, "commit": commit}, break_chunk)
            if r.status_code >= 400:
                raise _classify(r)
            return r.json().get("path_display", commit["path"])

    async def upload(self, path: Path, item: dict) -> str:
        tok = await self.token()
        try:
            return await self._do_upload(tok, path, item)
        except AuthError:
            tok = await self.token(force=True)
            return await self._do_upload(tok, path, item)
