#!/usr/bin/env bash
set -e

# Start Cloudflare WARP (userspace WireGuard via wireproxy) in background.
# yt-dlp egress goes through socks5://127.0.0.1:1080 when WARP_OK=1;
# on any failure we fall back to direct egress (WARP_OK=0) so the app
# still starts.

export WARP_OK=0
mkdir -p /app/warp
cd /app/warp

if [ ! -f wgcf-profile.conf ]; then
  wgcf register --accept-tos >/dev/null 2>&1 || yes | wgcf register >/dev/null 2>&1 || true
  wgcf generate >/dev/null 2>&1 || true
  if [ -f wgcf-profile.conf ]; then
    printf "\n[Socks5]\nBindAddress = 127.0.0.1:1080\n" >> wgcf-profile.conf
  fi
fi

if [ -f wgcf-profile.conf ]; then
  wireproxy -c /app/warp/wgcf-profile.conf >/tmp/wireproxy.log 2>&1 &
  echo $! > /tmp/wireproxy.pid
  sleep 3
  if curl -fsS -m 15 --socks5 127.0.0.1:1080 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -q "warp=on"; then
    export WARP_OK=1
    echo "[start] Cloudflare WARP active (socks5://127.0.0.1:1080)"
  else
    echo "[start] WARP check failed, falling back to direct egress"
  fi
else
  echo "[start] WARP profile missing, falling back to direct egress"
fi

cd /app
exec "$@"
