# anh: backup ảnh iPhone → Google Photos + Dropbox

```
iPhone (Phím tắt) ──HTTPS──> anh.dinternguyen.com (VPS: Caddy → anhsrv :8787)
                                   ├─ song song ─> Google Photos (Library API, appendonly)
                                   └─ song song ─> Dropbox (/Ảnh iPhone/YYYY/MM/)
dinternguyen.com/anh/dashboard/ (tĩnh, cPanel) ──gọi API──> anh.dinternguyen.com
```

- Mỗi ảnh có trạng thái riêng cho từng nơi: chờ → đang tải → xong / lỗi. Lỗi tạm (mạng, 429, 5xx)
  tự thử lại với backoff 30 s → 6 h, tối đa 8 lần; lỗi hẳn thì nằm ở mục **Lỗi** để bấm **Thử lại** / **Bỏ qua**.
- Lên đủ 2 nơi thì xóa bản trên VPS (đổi `keep_local = true` nếu muốn giữ).
- Trùng nội dung (SHA‑256) hoặc trùng key từ Phím tắt thì bỏ qua.
- Tài khoản hết hạn/thu hồi: ảnh giữ ở hàng đợi, dashboard báo **cần kết nối lại**.

## Cài trên VPS

```
sudo bash deploy/install.sh
```
Cài python venv + Caddy, tạo user `anh`, dịch vụ systemd `anh`, HTTPS tự động cho `anh.dinternguyen.com`
(DNS A trỏ IP VPS, **mây xám / DNS only** để không bị giới hạn 100 MB của Cloudflare).
Config: `/etc/anh/config.toml` (mẫu: `deploy/config.example.toml`). Sửa xong: `sudo systemctl restart anh`.

Lệnh hữu ích:
```
sudo -u anh ANH_CONFIG=/etc/anh/config.toml /opt/anh/.venv/bin/python -m anhsrv set-password
sudo -u anh ANH_CONFIG=/etc/anh/config.toml /opt/anh/.venv/bin/python -m anhsrv status
journalctl -u anh -f
```

## Google Photos (bạn tự làm, ~5 phút)

1. https://console.cloud.google.com/ → tạo project (vd. `anh-backup`).
2. **APIs & Services → Library** → bật **Photos Library API**.
3. **Google Auth Platform / OAuth consent screen** → External → điền tên app, email.
   Data access → thêm scope `.../auth/photoslibrary.appendonly`.
   Audience → **Publish app** (In production). Nếu để "Testing", Google thu hồi quyền sau 7 ngày.
   Màn hình đồng ý sẽ cảnh báo "app chưa xác minh": bấm Nâng cao → Tiếp tục (app của chính bạn).
4. **Clients → Create client → Web application**.
   Authorized redirect URI: `https://anh.dinternguyen.com/oauth/google/callback`
5. Đưa Client ID + Client secret vào `google_client_id` / `google_client_secret` trong config, restart.
6. Dashboard → **Kết nối Google Photos**.

Từ 3/2025 Google chỉ cho app *tải lên* và quản lý ảnh do chính app tạo, điều này đủ cho backup.
Ảnh được gom vào album `iPhone backup` (đổi bằng `google_album`). Ảnh tải qua API được tính vào dung
lượng Google của bạn ở chất lượng gốc.

## Dropbox

App ở https://www.dropbox.com/developers/apps → Settings: Redirect URI
`https://anh.dinternguyen.com/oauth/dropbox/callback`; Permissions: `files.content.write`,
`account_info.read` → Submit. Key/secret vào `dropbox_app_key` / `dropbox_app_secret`.
Nếu app loại *App folder* thì ảnh nằm trong `Apps/<tên app>/Ảnh iPhone/`.

## iPhone

Xem `HUONG-DAN-PHIM-TAT.md`. API cho thiết bị (header `Authorization: Bearer <token>`):

| | |
|---|---|
| `GET /api/has?key=…` / `?sha256=…` (`&format=text` → `co`/`chua`) | đã có chưa |
| `POST /api/upload?filename=…&taken=…&key=…` body = file | gửi ảnh (cũng nhận multipart field `file`) |

## Dashboard trên cPanel

Upload `dashboard/index.html` thành `public_html/anh/dashboard/index.html`.
Cũng xem được trực tiếp ở `https://anh.dinternguyen.com/dashboard/`.

## Test

```
cd server && python -m pytest -q tests     # giả lập Google + Dropbox bằng httpx.MockTransport
```
