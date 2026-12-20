"""python -m anhsrv <lệnh>

  serve                 chạy server (systemd dùng lệnh này)
  set-password          đặt/đổi mật khẩu dashboard
  add-device <tên>      tạo token cho iPhone (cũng làm được trên dashboard)
  status                xem nhanh hàng đợi
"""
from __future__ import annotations

import getpass
import os
import sys

from . import security
from .config import load
from .db import DB, PROVIDERS


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    cfg = load()
    if cmd == "serve":
        import uvicorn
        from .app import create_app
        uvicorn.run(create_app(cfg), host=os.environ.get("ANH_HOST", "127.0.0.1"),
                    port=int(os.environ.get("ANH_PORT", "8787")), proxy_headers=True,
                    forwarded_allow_ips="127.0.0.1", log_level="info",
                    access_log=False)  # URL có token -> không ghi log truy cập
        return
    db = DB(cfg.db_path)
    if cmd == "set-password":
        pw = os.environ.get("ANH_ADMIN_PASSWORD", "")
        if not pw:
            pw = getpass.getpass("Mật khẩu dashboard mới: ")
            if pw != getpass.getpass("Nhập lại: "):
                sys.exit("Không khớp")
        if len(pw) < 8:
            sys.exit("Tối thiểu 8 ký tự")
        db.set("admin_password", security.hash_password(pw))
        security.rotate_secret(db)
        print("Đã lưu. Các phiên dashboard cũ đã bị đăng xuất.")
    elif cmd == "add-device":
        import time
        name = " ".join(sys.argv[2:]) or "iPhone"
        tok, th = security.new_device_token()
        db.ins("INSERT INTO devices(name,token_hash,created_at) VALUES(?,?,?)", (name, th, int(time.time())))
        print(f"Token cho '{name}' (chỉ hiện một lần):\n{tok}")
    elif cmd == "status":
        for p in PROVIDERS:
            rows = db.q(f"SELECT {p}_status s, COUNT(*) n FROM items GROUP BY s")
            print(p, {r["s"]: r["n"] for r in rows}, "kết nối" if db.account(p) else "CHƯA kết nối")
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
