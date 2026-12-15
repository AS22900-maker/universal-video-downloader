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

# bgutil PO-token server (used by the yt-dlp plugin for YouTube datacenter IPs)
# Pinned to 2.0.2 — the same version as the pip plugin in requirements.txt.
# Floating on the default branch meant every cache-miss rebuild silently
# paired a possibly-newer server with the pip plugin (or failed outright).
RUN git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
 && cd /opt/bgutil/server && npm ci --no-audit --no-fund && npx tsc

WORKDIR /app
ENV PYTHONUNBUFFERED=1
ENV YT_DLP_POT_PROVIDER_URL=http://127.0.0.1:4416

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# الرفع عبر واجهة GitHub يضع index.html في الجذر أحياناً — وحّد المسار المتوقع للتطبيق
RUN if [ ! -f static/index.html ] && [ -f index.html ]; then mkdir -p static && cp index.html static/index.html; fi

EXPOSE 7860
# Supervise the POT server (restart it if node dies instead of silently
# losing PO tokens until the next deploy); uvicorn stays PID 1 via exec.
CMD ["sh", "-c", "(while true; do node /opt/bgutil/server/build/main.js; sleep 5; done) & exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-7860} --timeout-graceful-shutdown 10"]
