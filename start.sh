#!/usr/bin/env bash
# Start Cloudflare WARP (userspace WireGuard via wireproxy) in background.
# yt-dlp egress goes through socks5://127.0.0.1:1080 when WARP_OK=1.
# This script must NEVER prevent the app from starting: no set -e, every
# WARP step is timeout-bounded and failure falls back to direct egress.

export WARP_OK=0
mkdir -p /app/warp
cd /app/warp || true

if [ ! -f wgcf-profile.conf ]; then
  timeout 30 wgcf register --accept-tos >/dev/null 2>&1 || true
  if [ ! -f wgcf-account.toml ]; then
    timeout 30 sh -c 'yes | wgcf register' >/dev/null 2>&1 || true
  fi
  timeout 30 wgcf generate >/dev/null 2>&1 || true
  if [ -f wgcf-profile.conf ] && ! grep -q "\[Socks5\]" wgcf-profile.conf; then
    printf "\n[Socks5]\nBindAddress = 127.0.0.1:1080\n" >> wgcf-profile.conf
  fi
fi

if [ -f wgcf-profile.conf ]; then
  wireproxy -c /app/warp/wgcf-profile.conf >/tmp/wireproxy.log 2>&1 &
  echo $! > /tmp/wireproxy.pid
  for i in 1 2 3 4 5 6; do
    if curl -fsS -m 10 --socks5 127.0.0.1:1080 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -q "warp=on"; then
      export WARP_OK=1
      echo "[start] Cloudflare WARP active (socks5://127.0.0.1:1080)"
      break
    fi
    sleep 3
  done
  if [ "$WARP_OK" = "0" ]; then
    echo "[start] WARP unavailable, using direct egress"
  fi
fi

cd /app || true
exec "$@"
