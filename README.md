---
title: Universal Video Downloader
emoji: 📥
colorFrom: violet
colorTo: yellow
sdk: docker
app_port: 7860
pinned: false
license: mit
---

# Universal Video Downloader — Web Version

A premium web experience (sticky nav, hero tool panel, features /
how-it-works / FAQ sections, dedicated mobile layout with a fixed
bottom action bar): paste a video/playlist URL (or several URLs),
choose quality/format, optional audio-only with 7 audio formats
(M4A/MP3 320/192/128/OPUS/FLAC/WAV), an optional time-range clip,
Turbo (aria2c) when available, progress, status and a scrolling
log — in Arabic or English. Built with
FastAPI + yt-dlp + FFmpeg. Jobs run server-side and the finished file
(or one ZIP for playlists/multiple URLs) is served to the browser,
which saves it to its downloads folder.

## Run locally

```powershell
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8765
```

Then open http://127.0.0.1:8765

FFmpeg must be on PATH (or installed in the Docker image).

## API

| Endpoint | Description |
|---|---|
| `GET /` | Web UI (compact, Arabic/English) |
| `GET /health` | Status + yt-dlp version + ffmpeg/aria2 availability |
| `POST /api/info` | `{url}` → video info (formats, max height) or playlist info (entries) |
| `POST /api/download/jobs` | Create a job: `{urls, mode, quality, audio_format, turbo, fallback, clip_start, clip_end}` |
| `GET /api/download/jobs/{id}` | Job state, progress (percent/speed/ETA) and log lines |
| `POST /api/download/jobs/{id}/cancel` | Cancel a running job |
| `GET /api/download/jobs/{id}/file` | Fetch the finished file (single) or ZIP (batch) |
| `GET /api/download?url=&format=best|audio|<format_id>` | Legacy single-file download |

Guards: http(s) only, private/local addresses rejected, 250MB max
per file, 4-hour max duration (single videos), simple per-IP rate
limits (30 info/min, 10 downloads/min). Web caps: 20 URLs per job,
50 items total, first 30 items of a playlist (delivered as one ZIP);
a failing item in a batch is logged and skipped, the rest are still
delivered. Clips use a fast local trim for videos up to 20 minutes
(same as the desktop app) and yt-dlp download ranges beyond that.
Turbo needs aria2c: looked up via `ARIA2C_PATH`, PATH, `./bin/`,
the sibling desktop release bundle, or the Docker image's `aria2`
package; without it the UI shows "Turbo (Unavailable)" like the app.
It is off by default: enable it only for large single-file downloads
where the source caps per-connection speed. yt-dlp's concurrent
fragments are usually enough for fragmented streams (e.g. YouTube
DASH), and Turbo is skipped for audio/clip jobs.

## Deploy (Docker anywhere)

```powershell
docker build -t video-downloader .
docker run -p 8000:8000 video-downloader
```

### Render (free web service)

`render.yaml` is included. Push this folder to a GitHub repo, then in
Render choose *New Web Service → Build from Git repo* (or use the
Blueprint). The Docker image installs FFmpeg automatically.
Free instances sleep when idle, so the first request after a pause
can take ~1 minute to wake up.

### Cloudflare

Cloudflare Workers cannot run Python/yt-dlp/FFmpeg binaries, so the
download engine cannot run *in* Workers. To use Cloudflare anyway:

1. Deploy this app on any Docker host (Render/Koyeb/a VPS).
2. Point your domain's DNS to it; optionally proxy through
   Cloudflare (note: proxied downloads are subject to Cloudflare
   response-size limits — for large files use DNS-only/grey cloud).
3. A static landing page can additionally be hosted on Cloudflare
   Pages and link to the service.

## Ads (HilltopAds)

HilltopAds zones are live in `static/index.html` (top of the bottom
script, `HILLTOP_*` variables):

- **Popunder** (zone 7714217) — injected into `<head>`
- **In-Page Push** (zone 7714269; Hilltop's social-bar equivalent) —
  injected at the end of `<body>`
- **MultiTag Banner 300x250** (7714225, desktop) and **300x100**
  (7714249, mobile) — the viewport-appropriate one is injected into
  the `#adSlotTop` slot under the hero tool

Verification history: the production domain
`universal-video-downloader.onrender.com` (site 935610) is registered
in Hilltop with its verification meta already in `<head>` — click
**Verify site** there after deploying to Render. To unlock zone
creation immediately, the site was verified through a temporary
Cloudflare Tunnel domain (935612, meta verification) and the zones
above were created there; their key-based codes serve on any host
the page is deployed to. A static mirror of the page is deployed at
`https://universal-video-downloader-9rs.pages.dev` (Cloudflare
Pages, direct upload — note: the mirror is static only; `/api/*`
calls need the FastAPI backend host). Adult ads are off.

The Cloudflare Pages mirror
(`https://universal-video-downloader-9rs.pages.dev`, static upload of
`static/index.html`) is wired to the backend through `API_BASE` in
that copy only (public tunnel URL of the local FastAPI server; CORS
allows the Pages origin). The main copy keeps `API_BASE = ""`
(same-origin). If the tunnel restarts it gets a new URL — redeploy
the mirror with the new `API_BASE`, or deploy the backend to Render
and clear it.

## Tests

```powershell
python -m pytest -q    # or: python -m unittest via testclient-less run below
python -c "import test_app; test_app.test_health(); test_app.test_home_page(); test_app.test_localhost_rejected(); test_app.test_bad_scheme_rejected(); print('OK')"
```

## Legal note

Only download content you own or have the right to save. Respect
each site's terms of service and applicable copyright law.
