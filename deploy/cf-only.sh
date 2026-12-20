#!/usr/bin/env bash
# Chỉ cho Cloudflare vào cổng 80/443 (SSH và cổng khác giữ nguyên). Chạy: sudo bash cf-only.sh
# Gỡ: sudo nft delete table inet anh_cf ; sudo systemctl disable --now anh-cf-firewall
set -euo pipefail
command -v nft >/dev/null || apt-get install -y -qq nftables >/dev/null
v4=$(curl -fsS https://www.cloudflare.com/ips-v4 | tr '\n' ',' | sed 's/,$//')
v6=$(curl -fsS https://www.cloudflare.com/ips-v6 | tr '\n' ',' | sed 's/,$//')
[ -n "$v4" ] && [ -n "$v6" ] || { echo "Không tải được danh sách IP Cloudflare"; exit 1; }
nft delete table inet anh_cf 2>/dev/null || true
nft -f - <<NFT
table inet anh_cf {
  set cf4 { type ipv4_addr; flags interval; elements = { $v4 } }
  set cf6 { type ipv6_addr; flags interval; elements = { $v6 } }
  chain input {
    type filter hook input priority -5; policy accept;
    iif lo accept
    tcp dport { 80, 443 } ip saddr @cf4 accept
    tcp dport { 80, 443 } ip6 saddr @cf6 accept
    tcp dport { 80, 443 } drop
  }
}
NFT
install -m 755 "$0" /usr/local/sbin/anh-cf-only.sh 2>/dev/null || true
cat > /etc/systemd/system/anh-cf-firewall.service <<UNIT
[Unit]
Description=anh: chi cho Cloudflare vao cong 80/443
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/anh-cf-only.sh
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload; systemctl enable -q anh-cf-firewall
echo "OK: 80/443 chỉ nhận từ Cloudflare ($(echo "$v4" | tr ',' '\n' | wc -l) dải v4)."
