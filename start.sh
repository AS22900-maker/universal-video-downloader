#!/usr/bin/env bash
# Cloudflare WARP (userspace WireGuard via wireproxy) is OPT-IN via
# USE_WARP_PROXY=1: on Railway its UDP data path is throttled (verified in
# container), and the startup check would delay every boot/wake. This
# script must NEVER prevent the app from starting.

export WARP_OK=0

if [ "${USE_WARP_PROXY:-0}" = "1" ]; then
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
    for i in 1 2 3; do
      if curl -fsS -m 6 --socks5 127.0.0.1:1080 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -q "warp=on"; then
        export WARP_OK=1
        echo "[start] Cloudflare WARP active (socks5://127.0.0.1:1080)"
        break
      fi
      sleep 2
    done
    if [ "$WARP_OK" = "0" ]; then
      echo "[start] WARP unavailable, using direct egress"
    fi
  fi
fi

cd /app || true
exec "$@"
