#!/bin/sh
# One-time root setup on the server: run as  sudo sh ~/reader/deploy/install-root.sh read.example.com
# Adds the site to Caddy and installs the SMTP receiver on port 25, running as the user who ran sudo.
set -eu
domain=$1
home=$(getent passwd "$SUDO_USER" | cut -d: -f6)
sed -e "s|@USER@|$SUDO_USER|" -e "s|@HOME@|$home|g" "$home/reader/deploy/reader-smtp.service" > /etc/systemd/system/reader-smtp.service
systemctl daemon-reload
systemctl enable --now reader-smtp.service
if ! grep -q "^$domain" /etc/caddy/Caddyfile; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak.$(date +%F-%H%M%S)"
    cat >> /etc/caddy/Caddyfile <<CADDY

$domain {
  encode zstd gzip
  reverse_proxy 127.0.0.1:8651
}
CADDY
    caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
    systemctl reload caddy
fi
if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
    ufw allow 25/tcp
fi
systemctl --no-pager status reader-smtp.service | head -5
