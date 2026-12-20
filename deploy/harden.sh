#!/usr/bin/env bash
# Khóa chặt VPS: SSH chỉ bằng key, fail2ban, tường lửa chỉ mở 22/80/443,
# Caddy chỉ cho đi qua các đường dẫn của app. Chạy: sudo bash harden.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Cần chạy bằng sudo"; exit 1; }
DOMAIN=anh.dinternguyen.com
TS=$(date +%Y%m%d-%H%M%S)

echo "== Các cổng đang mở trước khi khóa"
ss -tulnH | awk '{print $1, $5}' | sort -u

echo "== 1. SSH: chỉ đăng nhập bằng key"
# Phải có ít nhất 1 key của user đăng nhập, nếu không sẽ tự khóa mình ở ngoài
U=${SUDO_USER:-dinternguyen}
AK=$(getent passwd "$U" | cut -d: -f6)/.ssh/authorized_keys
[ -s "$AK" ] || { echo "!! $AK trống, dừng để không bị khóa ngoài"; exit 1; }
install -d /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/00-anh-harden.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
PermitEmptyPasswords no
MaxAuthTries 3
LoginGraceTime 30
X11Forwarding no
EOF
mkdir -p /run/sshd && chmod 755 /run/sshd   # sshd -t cần thư mục này (Kali chạy ssh qua socket)
pa() { sshd -T 2>/dev/null | awk 'tolower($1)=="passwordauthentication"{print $2}'; }
if [ "$(pa)" != "no" ]; then
  # có file/dòng khác bật mật khẩu trước file của mình -> tắt luôn ở đó (giữ bản sao)
  for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; do
    [ "$f" = /etc/ssh/sshd_config.d/00-anh-harden.conf ] && continue
    if grep -qiE '^\s*(PasswordAuthentication|KbdInteractiveAuthentication|ChallengeResponseAuthentication)\s+yes' "$f"; then
      cp "$f" "$f.bak-$TS"
      sed -i -E 's/^\s*(PasswordAuthentication|KbdInteractiveAuthentication|ChallengeResponseAuthentication)\s+yes/\1 no/I' "$f"
      echo "sửa $f (bản cũ $f.bak-$TS)"
    fi
  done
fi
if ! sshd -t || [ "$(pa)" != "no" ]; then
  echo "-- chẩn đoán:"; sshd -t 2>&1 | head -5
  sshd -T 2>&1 | grep -iE 'passwordauth|kbdinteractive|permitroot' | head
  grep -rniE 'passwordauth|^include' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/ 2>/dev/null | head
  rm -f /etc/ssh/sshd_config.d/00-anh-harden.conf
  for b in /etc/ssh/sshd_config.bak-$TS /etc/ssh/sshd_config.d/*.bak-$TS; do [ -e "$b" ] && mv "$b" "${b%.bak-$TS}"; done
  echo "!! Cấu hình SSH không áp dụng được, đã hoàn tác"; exit 1
fi
systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
echo "ok: tắt đăng nhập bằng mật khẩu (phiên đang mở không bị ngắt)"

echo "== 2. fail2ban"
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq fail2ban python3-systemd >/dev/null
cat > /etc/fail2ban/jail.d/anh.local <<'EOF'
[DEFAULT]
bantime = 1h
findtime = 10m
maxretry = 5
backend = systemd

[sshd]
enabled = true
EOF
systemctl enable -q --now fail2ban
systemctl restart fail2ban
echo "ok: fail2ban $(systemctl is-active fail2ban)"

echo "== 3. Tường lửa: chỉ mở 22, 80, 443"
command -v nft >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nftables >/dev/null
install -d /etc/anh
cat > /etc/anh/firewall.nft <<'EOF'
table inet anh_fw
delete table inet anh_fw
table inet anh_fw {
  chain input {
    type filter hook input priority 0; policy drop;
    iif lo accept
    ct state established,related accept
    ct state invalid drop
    ip protocol icmp accept
    ip6 nexthdr ipv6-icmp accept
    tcp dport { 22, 80, 443 } accept
  }
}
EOF
nft -f /etc/anh/firewall.nft
cat > /etc/systemd/system/anh-firewall.service <<'EOF'
[Unit]
Description=Tuong lua anh (chi mo 22/80/443)
Before=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/anh/firewall.nft
ExecStop=/usr/sbin/nft delete table inet anh_fw

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q anh-firewall
systemctl start anh-firewall
echo "ok: tường lửa bật (giữ khi khởi động lại)"

echo "== 4. Caddy: chỉ cho đi qua đường dẫn của app"
cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak-$TS"
python3 - "$DOMAIN" <<'PY'
import re, sys
d = sys.argv[1]
p = "/etc/caddy/Caddyfile"
s = open(p).read()
block = d + """ {
	@app path / /healthz /dashboard /dashboard/ /api/* /oauth/*
	handle @app {
		request_body {
			max_size 31GB
		}
		reverse_proxy 127.0.0.1:8787 {
			transport http {
				read_timeout 12h
				write_timeout 12h
			}
		}
	}
	handle {
		respond 404
	}
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options nosniff
		Referrer-Policy no-referrer
		-Server
	}
}
"""
m = re.search(r"(?ms)^" + re.escape(d) + r" \{.*?^\}\n?", s)
s = s[:m.start()] + block + s[m.end():] if m else s.rstrip() + "\n\n" + block
open(p, "w").write(s)
PY
if caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
  systemctl reload caddy
  echo "ok: Caddy đã nạp cấu hình mới"
else
  cp "/etc/caddy/Caddyfile.bak-$TS" /etc/caddy/Caddyfile
  echo "!! Caddyfile mới lỗi, đã trả lại bản cũ"
fi

echo "== 5. Không ghi token vào log"
systemctl restart anh
sleep 2

echo "== Kiểm tra"
echo "anh: $(systemctl is-active anh)  caddy: $(systemctl is-active caddy)  fail2ban: $(systemctl is-active fail2ban)"
echo "ssh mật khẩu: $(sshd -T | awk 'tolower($1)=="passwordauthentication"{print $2}')"
echo "healthz: $(curl -s -m 10 https://$DOMAIN/healthz)"
echo "đường dẫn lạ: $(curl -s -o /dev/null -w '%{http_code}' -m 10 https://$DOMAIN/.env)"
echo "== xong"
