"""Cấu hình: đọc từ /etc/anh/config.toml (hoặc biến môi trường ANH_CONFIG)."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    data_dir: Path = Path("/var/lib/anh")
    # URL công khai của chính server này (dùng làm redirect_uri OAuth)
    public_url: str = "https://anh.dinternguyen.com"
    # Trang dashboard (sau khi kết nối OAuth sẽ quay về đây)
    dashboard_url: str = "https://dinternguyen.com/anh/dashboard/"
    # Origin được phép gọi API từ trình duyệt (CORS)
    allowed_origins: list[str] = field(default_factory=lambda: ["https://dinternguyen.com"])

    google_client_id: str = ""
    google_client_secret: str = ""
    google_album: str = "iPhone backup"  # để trống = không đưa vào album

    dropbox_app_key: str = ""
    dropbox_app_secret: str = ""
    dropbox_root: str = "/Ảnh iPhone"  # thư mục gốc; ảnh vào <root>/YYYY/MM/

    timezone: str = "Asia/Ho_Chi_Minh"  # chia thư mục năm/tháng theo giờ này
    keep_local: bool = False  # giữ bản trên VPS sau khi đã lên cả hai nơi
    workers_per_provider: int = 3
    google_workers: int = 1   # Google Photos chặn ghi song song (429 concurrent write)
    dropbox_workers: int = 0  # 0 = dùng workers_per_provider
    max_attempts: int = 8
    max_upload_mb: int = 30720  # 30 GB (vlog dài)
    min_free_mb: int = 2048     # luôn chừa trống ít nhất 2 GB trên ổ VPS
    full_wait_s: int = 600      # ổ đầy: giữ yêu cầu của iPhone chờ tối đa 10 phút trước khi báo 507

    # Cho phép đổi endpoint khi test
    google_auth_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    google_token_url: str = "https://oauth2.googleapis.com/token"
    google_userinfo_url: str = "https://openidconnect.googleapis.com/v1/userinfo"
    google_photos_api: str = "https://photoslibrary.googleapis.com"
    google_drive_api: str = "https://www.googleapis.com/drive/v3"
    dropbox_auth_url: str = "https://www.dropbox.com/oauth2/authorize"
    dropbox_api: str = "https://api.dropboxapi.com"
    dropbox_content: str = "https://content.dropboxapi.com"

    @property
    def inbox(self) -> Path:
        return self.data_dir / "inbox"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "anh.db"


def load(path: str | None = None) -> Config:
    path = path or os.environ.get("ANH_CONFIG", "/etc/anh/config.toml")
    cfg = Config()
    p = Path(path)
    if p.exists():
        raw = tomllib.loads(p.read_text("utf-8"))
        for k, v in raw.items():
            if not hasattr(cfg, k):
                raise SystemExit(f"config.toml: khóa không hợp lệ '{k}'")
            if k == "data_dir":
                v = Path(v)
            setattr(cfg, k, v)
    cfg.public_url = cfg.public_url.rstrip("/")
    cfg.dropbox_root = "/" + cfg.dropbox_root.strip("/")
    return cfg
