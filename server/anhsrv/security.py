"""Mật khẩu admin, phiên dashboard, token thiết bị."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from .db import DB


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(pw: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt, h = stored.split("$")
    got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(got, base64.b64decode(h))


def _secret(db: DB) -> bytes:
    s = db.get("secret")
    if not s:
        s = secrets.token_hex(32)
        db.set("secret", s)
    return bytes.fromhex(s)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_session(db: DB, days: int = 30) -> str:
    body = _b64(json.dumps({"exp": int(time.time()) + days * 86400}).encode())
    sig = _b64(hmac.new(_secret(db), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def check_session(db: DB, tok: str) -> bool:
    try:
        body, sig = tok.split(".")
        good = _b64(hmac.new(_secret(db), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return False
        pad = "=" * (-len(body) % 4)
        return json.loads(base64.urlsafe_b64decode(body + pad))["exp"] > time.time()
    except Exception:
        return False


def rotate_secret(db: DB) -> None:
    """Đăng xuất mọi phiên dashboard (khi đổi mật khẩu)."""
    db.set("secret", secrets.token_hex(32))


def new_device_token() -> tuple[str, str]:
    tok = "anh_" + secrets.token_urlsafe(32)
    return tok, hashlib.sha256(tok.encode()).hexdigest()


def device_hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()
