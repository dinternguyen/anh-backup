#!/usr/bin/env bash
# Cài / cập nhật "anh" trên VPS (Debian/Kali). Chạy: sudo bash install.sh
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] || { echo "Chạy bằng sudo"; exit 1; }
DOMAIN="${ANH_DOMAIN:-anh.dinternguyen.com}"

echo "== gói hệ thống"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv curl >/dev/null
if ! command -v caddy >/dev/null; then
  apt-get install -y -qq caddy >/dev/null || {
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https gnupg >/dev/null
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq && apt-get install -y -qq caddy >/dev/null; }
fi

echo "== user + thư mục"
id anh >/dev/null 2>&1 || useradd --system --home /var/lib/anh --shell /usr/sbin/nologin anh
install -d -o anh -g anh -m 750 /var/lib/anh
install -d -o root -g anh -m 750 /etc/anh
install -d -m 755 /opt/anh
rm -rf /opt/anh/anhsrv
cp -r server/anhsrv server/requirements.txt /opt/anh/
mkdir -p /opt/anh/anhsrv/static && cp dashboard/index.html /opt/anh/anhsrv/static/dashboard.html

echo "== python venv"
[ -x /opt/anh/.venv/bin/python ] || python3 -m venv /opt/anh/.venv
/opt/anh/.venv/bin/pip install -q --upgrade pip
/opt/anh/.venv/bin/pip install -q -r /opt/anh/requirements.txt

if [ ! -f /etc/anh/config.toml ]; then
  sed "s#anh.dinternguyen.com#${DOMAIN}#g" deploy/config.example.toml > /etc/anh/config.toml
  echo "   tạo /etc/anh/config.toml (cần điền khóa Google/Dropbox)"
fi
chown root:anh /etc/anh/config.toml; chmod 640 /etc/anh/config.toml

echo "== systemd"
cp deploy/anh.service /etc/systemd/system/anh.service
systemctl daemon-reload
systemctl enable -q anh
systemctl restart anh

echo "== caddy (HTTPS tự động cho ${DOMAIN})"
for port in 80 443; do
  who=$(ss -ltnpH "sport = :$port" 2>/dev/null | grep -v caddy || true)
  [ -n "$who" ] && echo "   CẢNH BÁO: cổng $port đang bị chiếm: $who"
done
if ! grep -q "^${DOMAIN} " /etc/caddy/Caddyfile 2>/dev/null; then
  if grep -q "^:80" /etc/caddy/Caddyfile 2>/dev/null && [ "$(grep -vc '^\s*\(#\|$\)' /etc/caddy/Caddyfile)" -le 6 ]; then
    cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.orig   # Caddyfile mặc định -> thay
    : > /etc/caddy/Caddyfile
  fi
  sed "s#anh.dinternguyen.com#${DOMAIN}#" deploy/Caddyfile.anh >> /etc/caddy/Caddyfile
fi
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
systemctl enable -q caddy
systemctl reload caddy 2>/dev/null || systemctl restart caddy

if command -v ufw >/dev/null && ufw status | grep -q active; then ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; fi

sleep 2
curl -fsS http://127.0.0.1:8787/healthz >/dev/null && echo "== server chạy OK (127.0.0.1:8787)" || { journalctl -u anh -n 30 --no-pager; exit 1; }

cd /opt/anh   # để python tìm thấy anhsrv
if ! sudo -u anh ANH_CONFIG=/etc/anh/config.toml /opt/anh/.venv/bin/python -c \
     "from anhsrv.config import load; from anhsrv.db import DB; import sys; sys.exit(0 if DB(load().db_path).get('admin_password') else 1)"; then
  echo "== Đặt mật khẩu dashboard:"
  if [ -n "${ANH_ADMIN_PASSWORD:-}" ]; then
    sudo -u anh ANH_CONFIG=/etc/anh/config.toml ANH_ADMIN_PASSWORD="$ANH_ADMIN_PASSWORD" /opt/anh/.venv/bin/python -m anhsrv set-password
  else
    sudo -u anh ANH_CONFIG=/etc/anh/config.toml /opt/anh/.venv/bin/python -m anhsrv set-password
  fi
fi
echo
echo "Xong. Việc còn lại:"
echo " 1. Cloudflare DNS: A ${DOMAIN} -> $(curl -fsS4 https://ifconfig.me 2>/dev/null || echo IP-VPS), tắt proxy (mây xám)."
echo " 2. Điền khóa Google/Dropbox vào /etc/anh/config.toml rồi: sudo systemctl restart anh"
echo " 3. Mở https://dinternguyen.com/anh/dashboard/ (hoặc https://${DOMAIN}/dashboard/) để kết nối tài khoản + tạo token iPhone."
