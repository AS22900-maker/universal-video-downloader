FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg aria2 curl ca-certificates xz-utils git \
 && curl -fsSL https://nodejs.org/dist/v22.14.0/node-v22.14.0-linux-x64.tar.xz -o /tmp/node.tar.xz \
 && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
 && rm /tmp/node.tar.xz \
 && rm -rf /var/lib/apt/lists/*

# Deno JS runtime (preferred by yt-dlp-ejs for YouTube JS challenges)
RUN curl -fsSL https://dl.deno.land/release/v2.1.4/deno-x86_64-unknown-linux-gnu.zip -o /tmp/deno.zip \
 && python3 -m zipfile -e /tmp/deno.zip /usr/local/bin/ \
 && chmod +x /usr/local/bin/deno \
 && rm /tmp/deno.zip \
 && deno --version

# Cloudflare WARP (wgcf + wireproxy, userspace SOCKS5) — yt-dlp egress via
# WARP instead of the Railway NAT range that YouTube bot-walls.
RUN WGCF_URL=$(curl -fsSL https://api.github.com/repos/ViRb3/wgcf/releases/latest \
      | grep -oE 'https://[^"]*wgcf_[0-9.]+_linux_amd64' | head -1) \
 && curl -fsSL -o /usr/local/bin/wgcf "$WGCF_URL" \
 && chmod +x /usr/local/bin/wgcf \
 && WIREPROXY_URL=$(curl -fsSL https://api.github.com/repos/pufferffish/wireproxy/releases/latest \
      | grep -oE 'https://[^"]*wireproxy_linux_amd64\.tar\.gz' | head -1) \
 && curl -fsSL -o /tmp/wireproxy.tar.gz "$WIREPROXY_URL" \
 && tar -xzf /tmp/wireproxy.tar.gz -C /tmp \
 && mv /tmp/wireproxy /usr/local/bin/wireproxy \
 && chmod +x /usr/local/bin/wireproxy \
 && rm -f /tmp/wireproxy.tar.gz \
 && wgcf --version && wireproxy -h 2>&1 | head -1 || true

# bgutil PO-token server (used by the yt-dlp plugin for YouTube datacenter IPs)
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
 && cd /opt/bgutil/server && npm ci --no-audit --no-fund && npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# الرفع عبر واجهة GitHub يضع index.html في الجذر أحياناً — وحّد المسار المتوقع للتطبيق
RUN if [ ! -f static/index.html ] && [ -f index.html ]; then mkdir -p static && cp index.html static/index.html; fi

COPY start.sh /app/start.sh
RUN chmod +x /app/start.sh

EXPOSE 7860
ENTRYPOINT ["/app/start.sh"]
CMD ["sh", "-c", "node /opt/bgutil/server/build/main.js & exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-7860}"]
