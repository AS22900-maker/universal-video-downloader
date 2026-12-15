"""Web video downloader: FastAPI + yt-dlp + ffmpeg.

POST /api/info  -> title/duration/formats for a URL
GET  /api/download?url=...&format=best|audio|<format_id> -> media file
GET  /            -> static frontend (static/index.html)
GET  /health
"""

import asyncio
import itertools
import importlib
import ipaddress
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

try:
    from yt_dlp.utils import DownloadCancelled, download_range_func
except Exception:  # pragma: no cover
    class DownloadCancelled(Exception):
        pass

    download_range_func = None

BASE = Path(__file__).resolve().parent
STATIC_DIR = BASE / "static" if (BASE / "static").is_dir() else BASE
# Single per-file cap used by EVERY download path (jobs, clips, separate
# tracks, legacy endpoint). The web container has ~1GB RAM and limited
# ephemeral disk, so the old 1.5GB overrides on clip/separate paths could
# fill the disk / OOM-kill the whole server mid-job. Override with
# MAX_FILE_MB only on hosts with real disk headroom.
MAX_FILESIZE = int(os.environ.get("MAX_FILE_MB", "250")) * 1024 * 1024
MAX_DURATION = 4 * 3600
RATE_LIMITS = {"info": (30, 60), "download": (10, 60)}  # (requests, window seconds) per IP
_hits = {}

app = FastAPI(title="Universal Video Downloader")

# The static Cloudflare Pages mirror (different origin) calls this API
# cross-origin; local origins are included for development.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://universal-video-downloader-9rs.pages.dev",
        "http://127.0.0.1:8765",
        "http://localhost:8765",
    ],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# The single-page frontend is ~100KB of inline HTML/CSS/JS; compress it.
class _NoGzipDownloadMiddleware(GZipMiddleware):
    """GZip for the page/API, but never for media downloads (already
    compressed; gzipping them only burns CPU under parallel jobs)."""

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path", "").startswith("/api/download"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


app.add_middleware(_NoGzipDownloadMiddleware, minimum_size=1024)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# --- XHamster extractor fix (same patch as the desktop app) ---
# yt-dlp 2026.12.06 predates upstream PR #18213 (merged 2026-12-09) which
# handles XHamster's new token format. Applied only while the installed
# extractor has no _TABLE (the old extractor); auto-disabled on newer ones.
_XHAMSTER_PATCH_LOCK = threading.Lock()
_XHAMSTER_TABLE = (
    "mK5kEwoGMevnTQcqLdYz-jt394J6xy_10hSIPAROBW8lCUrZiHVDp2gNufsbX7aF"
)
_XHAMSTER_KEY = 1237489019
_XHAMSTER_ORDER = [4, 5, 1, 0, 2, 3]
_XH_M32 = 0xFFFFFFFF


def _xh_imul(a, b):
    return (a * b) & _XH_M32


class _XHamsterByteGenerator:
    def __init__(self, algo_id, seed):
        self._algorithm = getattr(self, f"_algo{algo_id}")
        self._s = ((int(seed) + 2**31) % 2**32) - 2**31

    @staticmethod
    def _rotate_l(x, n):
        n %= 32
        return ((x << n) | (x >> (32 - n))) & _XH_M32

    def _algo0(self, s):
        s = self._s = (s + 0x8164D35D) & _XH_M32
        e = _xh_imul(s ^ (s >> 15), 0x37C82373)
        e = _xh_imul(e ^ (e >> 13), 0x0A4955D1)
        return e ^ (e >> 16)

    def _algo1(self, s):
        s = self._s = (_xh_imul(s, 0xC2569A5D) + 0x0299B133) & _XH_M32
        return (s ^ (s >> 17)) >> (((s >> 28) + 8) % 32)

    def _algo2(self, s):
        s = self._s = (s + 0x697D0BB7) & _XH_M32
        e = (s ^ (s << 7)) & _XH_M32
        return _xh_imul(e ^ (e >> 11), 0xFB43A483) >> 19

    def _algo3(self, s):
        s = self._s = (s + 0xE5939839) & _XH_M32
        e = ((self._rotate_l(s, 11) ^ s) + 0x2965C351) & _XH_M32
        return _xh_imul(e ^ (e >> 12), 0x0228CE65) >> 21

    def _algo4(self, s):
        s = self._s = (_xh_imul(s, 0xAADAD1E9) + 0xEC5E86A1) & _XH_M32
        return self._rotate_l(s ^ (s >> 13), 32 - (s >> 27))

    def _algo5(self, s):
        s = self._s = (s + 0xA645B893) & _XH_M32
        e = _xh_imul(s, 0x6A077C9D)
        e = _xh_imul(e ^ (e >> 16), 0xD6EA4269)
        return ((e ^ (e >> 12)) + (s >> 7)) >> 8

    def __next__(self):
        return self._algorithm(self._s) & 0xFF


def _xh_decipher_format_url(self, format_url, format_id):
    def warn(msg):
        try:
            self.report_warning(msg)
        except Exception:
            pass

    if not isinstance(format_url, str) or not format_url:
        warn(f'Skipping format "{format_id}": Invalid token')
        return None
    if format_url.startswith(("http://", "https://")):
        return format_url
    if format_url.startswith("//"):
        return "https:" + format_url

    table = _XHAMSTER_TABLE
    try:
        parts = []
        for i in range(0, len(format_url), 4):
            group = format_url[i : i + 4]
            value = 0
            for ch in group.ljust(4, table[0]):
                idx = table.find(ch)
                if idx < 0:
                    raise ValueError(f"char not in table: {ch!r}")
                value = value * 64 + idx
            parts.append(value.to_bytes(3, "big")[: len(group) - 1])
        byte_data = b"".join(parts)
    except Exception:
        warn(f'Skipping format "{format_id}": Invalid token')
        return None

    if len(byte_data) <= 4:
        warn(f'Skipping format "{format_id}": Invalid token')
        return None

    seed = int.from_bytes(byte_data[-4:], byteorder="little") ^ _XHAMSTER_KEY
    algo_id = _XHAMSTER_ORDER[(_xh_imul(seed, 0xE8980BA3) >> 16) % 6]
    try:
        gen = _XHamsterByteGenerator(algo_id, seed + _XHAMSTER_KEY)
        output = bytes(b ^ next(gen) for b in byte_data[:-4])[:-1]
        text = output.decode("utf-8")
    except Exception:
        warn(f'Skipping format "{format_id}": Unable to decipher URL')
        return None

    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("//"):
        return "https:" + text
    warn(f'Skipping format "{format_id}": Unable to decipher URL')
    return None


def ensure_xhamster_fix():
    """Apply the XHamster patch to the old extractor only (once)."""
    try:
        module = importlib.import_module("yt_dlp.extractor.xhamster")
        cls = module.XHamsterIE
    except Exception:
        return False
    if hasattr(cls, "_TABLE"):
        return False
    with _XHAMSTER_PATCH_LOCK:
        if getattr(cls, "_ud_xhamster_patched", False) or hasattr(cls, "_TABLE"):
            return True
        try:
            cls._TABLE = _XHAMSTER_TABLE
            cls._KEY = _XHAMSTER_KEY
            cls._ORDER = list(_XHAMSTER_ORDER)
            cls._decipher_format_url = _xh_decipher_format_url
            cls._ud_xhamster_patched = True
        except Exception:
            return False
    return True


ensure_xhamster_fix()


_HITS_LOCK = threading.Lock()


def _client_ip(request: Request) -> str:
    """Real visitor IP behind Railway's proxy.

    The edge proxy appends the client address to X-Forwarded-For; the last
    entry is the one added by the trusted proxy (entries a client may have
    forged itself sit earlier in the list). Falls back to the socket peer
    for local/dev requests without the header.
    """
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _rate_limit(request: Request, kind: str):
    limit, window = RATE_LIMITS[kind]
    ip = _client_ip(request)
    now = time.time()
    with _HITS_LOCK:
        bucket = [t for t in _hits.get(ip, []) if now - t < window]
        if len(bucket) >= limit:
            raise HTTPException(status_code=429, detail="Too many requests, please wait a minute.")
        bucket.append(now)
        _hits[ip] = bucket
        # Keep the per-IP map bounded: drop buckets that have been idle
        # for an hour once it grows past a sane size.
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]:
                _hits.pop(k, None)


def _validate_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Please enter a valid http(s) URL.")
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="Local addresses are not allowed.")
    def _ensure_public(addr: str):
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return
        # is_global rejects private, loopback, link-local, reserved,
        # multicast, unspecified and shared (CGNAT) ranges in one check.
        if not ip.is_global:
            raise HTTPException(status_code=400, detail="Local/private addresses are not allowed.")

    try:
        _ensure_public(host)  # literal IPv4/IPv6
    except HTTPException:
        raise
    except Exception:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        infos = []
    # Every resolved address (A and AAAA) must be public, not just the
    # first IPv4 one: a hostname with one private record must not pass.
    for info in infos:
        _ensure_public(str(info[4][0]))
    return url


class InfoRequest(BaseModel):
    url: str


class JobRequest(BaseModel):
    urls: list[str]
    mode: str = "video"  # video | audio
    quality: int = 1080  # target height (video mode)
    audio_format: str = "mp3-128"
    audio_language: str | None = None  # dubbed-track language code, e.g. "ar"
    turbo: bool = False
    fallback: str = "lower"  # lower | higher (batch/playlist only)
    clip_start: int | None = None
    clip_end: int | None = None


# --- Desktop-app parity constants (same lists/semantics as D:\work\app.py) ---
VIDEO_STANDARDS = [2160, 1440, 1080, 720, 480, 360, 240, 144]
AUDIO_FORMAT_KEYS = ("m4a", "mp3-320", "mp3-192", "mp3-128", "opus", "flac", "wav")
MAX_PLAYLIST_ITEMS = 30  # web cap per playlist (downloaded as one ZIP)
MAX_JOB_URLS = 20
MAX_TOTAL_ITEMS = 50


def _find_ffmpeg():
    return shutil.which("ffmpeg")


def _js_runtimes_opts():
    # Same idea as the desktop app: use deno/node for JS challenges if present.
    opts = {}
    deno = shutil.which("deno")
    if deno:
        opts["deno"] = {"path": deno}
    node = shutil.which("node")
    if node:
        opts["node"] = {"path": node}
    return opts


_ARIA2C_EXE = None
_ARIA2C_SEARCHED = False


def _aria2c_candidates():
    env = None
    import os

    env = os.getenv("ARIA2C_PATH")
    cands = []
    if env:
        cands.append(env)
    found = shutil.which("aria2c")
    if found:
        cands.append(found)
    cands += [
        str(BASE / "bin" / "aria2c.exe"),
        str(BASE / "bin" / "aria2c"),
        str(BASE / "aria2c.exe"),
        str(BASE / "aria2c"),
        # Desktop app's own folder on this machine (its _find_binary checks
        # the app dir first, which is why Turbo works there).
        r"D:\work\aria2c.exe",
        r"D:\work\UniversalMediaDownloader\bin\aria2c.exe",
    ]
    return cands


def _aria2c_available() -> bool:
    """True if aria2c exists on PATH, in the project, or in the release bundle."""
    for c in _aria2c_candidates():
        try:
            if c and Path(c).is_file():
                return True
        except Exception:
            pass
    bundle = BASE.parent / "universal-downloader-release" / "ffmpeg-bundle.zip"
    try:
        if bundle.is_file():
            with zipfile.ZipFile(bundle) as zf:
                return any(n.replace("\\", "/").endswith("aria2c.exe") for n in zf.namelist())
    except Exception:
        pass
    return False


def _get_aria2c_exe():
    """Locate aria2c, extracting bin/aria2c.exe from the sibling release bundle if needed."""
    global _ARIA2C_EXE, _ARIA2C_SEARCHED
    if _ARIA2C_SEARCHED:
        return _ARIA2C_EXE
    _ARIA2C_SEARCHED = True
    for c in _aria2c_candidates():
        try:
            if c and Path(c).is_file():
                _ARIA2C_EXE = c
                return _ARIA2C_EXE
        except Exception:
            pass
    bundle = BASE.parent / "universal-downloader-release" / "ffmpeg-bundle.zip"
    try:
        if bundle.is_file():
            with zipfile.ZipFile(bundle) as zf:
                member = next(
                    (n for n in zf.namelist() if n.replace("\\", "/").endswith("bin/aria2c.exe")),
                    None,
                )
                if member:
                    dest_dir = Path(tempfile.gettempdir()) / "udl-aria2"
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / "aria2c.exe"
                    if not dest.is_file():
                        dest.write_bytes(zf.read(member))
                    _ARIA2C_EXE = str(dest)
                    return _ARIA2C_EXE
    except Exception:
        pass
    return None


_COOKIE_FILE = None
_COOKIE_HASH = None
_COOKIE_LOCK = threading.Lock()


def _parse_cookie_lines(_txt):
    """Parse Netscape cookie lines tolerantly (tabs or whitespace fields)."""
    _out = {}
    for _ln in _txt.splitlines():
        _body = _ln[len("#HttpOnly_"):] if _ln.startswith("#HttpOnly_") else _ln
        if not _body or _body.startswith("#"):
            continue
        _parts = _body.split("\t")
        if len(_parts) < 7:
            _ws = _body.split()
            if len(_ws) >= 7:
                _parts = _ws
            else:
                continue
        _out[(_parts[0].lstrip("."), _parts[5], _parts[2])] = "\t".join(_parts[:7])
    return _out


def _normalize_cookie_env(raw):
    """Accept every way YOUTUBE_COOKIES may arrive and return Netscape lines.

    Handles: real newlines, literal \\n / \\t escapes, whitespace-separated
    fields, and raw Cookie-header format ("SID=..; HSID=..; LOGIN_INFO=..").
    """
    raw = (raw or "").lstrip("\ufeff").strip()
    if "\\n" in raw:
        raw = raw.replace("\\n", "\n")
    if "\\t" in raw:
        raw = raw.replace("\\t", "\t")
    if raw and "\t" not in raw and ";" in raw and "=" in raw:
        _pairs = []
        for _chunk in raw.replace("\n", ";").split(";"):
            _chunk = _chunk.strip()
            if _chunk and "=" in _chunk:
                _pairs.append(_chunk)
        if _pairs:
            _lines = []
            for _dom in (".youtube.com", ".google.com"):
                for _p in _pairs:
                    _n, _v = _p.split("=", 1)
                    _lines.append(
                        f"{_dom}\tTRUE\t/\tTRUE\t2000000000\t{_n.strip()}\t{_v.strip()}"
                    )
            return "\n".join(_lines)
    return "\n".join(_l for _l in raw.splitlines() if _l.strip())


def _cookie_file():
    """Optional server-side YouTube cookies (netscape format) from env.

    Set YOUTUBE_COOKIES to the cookies.txt content (e.g. in Railway env
    vars). Returns a snapshot file path, or None when unset/invalid.

    Robustness (fixes the recurring "'yt_cookies.txt' does not look like a
    Netscape format cookies file"): the canonical cookie file is only ever
    written atomically (tempfile + os.replace) under a lock, and yt-dlp
    receives a fresh disposable snapshot copy per call — yt-dlp rewrites
    its cookiefile in place (truncate-then-write), so sharing one path
    across threads lets a load observe an empty/partial file. The returned
    snapshot is verified loadable before it is handed out.
    """
    global _COOKIE_FILE, _COOKIE_HASH
    raw = _normalize_cookie_env(os.environ.get("YOUTUBE_COOKIES", ""))
    if not raw:
        return None
    import hashlib as _hashlib
    digest = _hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()
    with _COOKIE_LOCK:
        try:
            _vol = Path("/data")
            base_dir = _vol if _vol.is_dir() else Path(tempfile.gettempdir())
            canonical = base_dir / "yt_cookies.txt"
            _merged = _parse_cookie_lines(raw)
            try:
                if canonical.is_file():
                    for _k, _v in _parse_cookie_lines(
                        canonical.read_text(encoding="utf-8", errors="ignore")
                    ).items():
                        _merged[_k] = _v
            except Exception:
                pass
            # Merge back cookies yt-dlp rotated into the previous snapshot
            # (it saves on close) so the session stays fresher longer.
            # Tolerant parse: a mid-save snapshot just yields fewer lines.
            _prev_snap = _COOKIE_FILE
            if _prev_snap:
                try:
                    _pp = Path(_prev_snap)
                    if _pp.is_file() and _pp != canonical:
                        for _k, _v in _parse_cookie_lines(
                            _pp.read_text(encoding="utf-8", errors="ignore")
                        ).items():
                            _merged[_k] = _v
                except Exception:
                    pass
            if not _merged:
                return None
            _content = (
                "# Netscape HTTP Cookie File\n" + "\n".join(_merged.values()) + "\n"
            )

            def _atomic_write(_dest, _data):
                _tmp = _dest.with_name(f".{_dest.name}.{os.getpid()}.tmp")
                _tmp.write_text(_data, encoding="utf-8")
                os.replace(_tmp, _dest)

            try:
                _cur = (
                    canonical.read_text(encoding="utf-8", errors="ignore")
                    if canonical.is_file()
                    else None
                )
            except Exception:
                _cur = None
            if _cur != _content:
                _atomic_write(canonical, _content)
            # Disposable per-call snapshot: yt-dlp may rewrite it freely.
            snap = base_dir / f"yt_cookies_run_{uuid.uuid4().hex[:12]}.txt"
            _atomic_write(snap, _content)
            # Opportunistic cleanup of stale snapshots (in-flight saves recreate if needed).
            try:
                _now = time.time()
                for _old in base_dir.glob("yt_cookies_run_*.txt"):
                    try:
                        if _now - _old.stat().st_mtime > 3600:
                            _old.unlink(missing_ok=True)
                    except Exception:
                        pass
            except Exception:
                pass
            # Verify the snapshot really loads as Netscape format.
            import http.cookiejar as _cj

            _jar = _cj.MozillaCookieJar(str(snap))
            _jar.load(ignore_discard=True, ignore_expires=True)
            if len(_jar) == 0:
                return None
            _COOKIE_FILE = str(snap)
            _COOKIE_HASH = digest
            return _COOKIE_FILE
        except Exception:
            return None


# visionos first (best format catalogue from a datacenter IP in practice);
# mweb/web_embedded are extra no-cookie fallbacks from 2026 field reports.
# Every attempt is still IP-scored, so rotation only helps intermittently.
_YT_CLIENT_SETS = [["visionos"], ["android_vr"], ["tv"], ["web_embedded"], ["tv_downgraded"], ["default", "mweb"], ["mweb"], ["web_creator"], ["ios"], ["android"], ["web"]]


def _is_bot_error(exc):
    s = str(exc)
    return ("Sign in to confirm" in s or "not a bot" in s or "confirm you" in s
            or "Please sign in" in s or "needs to be reloaded" in s
            or "new_player_ytcfg" in s)


def _is_buryable_error(exc):
    """Failure classes that must never reach the visitor: bot walls and
    cookie-file/scope errors. These are retried server-side (rotating
    clients and cookie modes) until success or explicit user cancel."""
    s = str(exc)
    if _is_bot_error(exc):
        return True
    low = s.lower()
    return ("does not look like a Netscape" in s
            or "فشل دمج" in s
            or "no longer valid" in s
            or "timed out" in low or "timeout" in low
            or "connection reset" in low
            or "http error 403" in low or "403 client error" in low
            or "forbidden" in low
            or "rate-limited" in low or "rate limited" in low
            or "try again later" in low
            or "this video is unavailable" in low or "video is unavailable" in low
            or "isn't available" in low
            or "requested format is not available" in low
            or "format is not available" in low
            or "please sign in" in low
            or "page needs to be reloaded" in low
            or "only images are available" in low)


_PLAYER_GATE_LOCK = threading.Lock()
_LAST_PLAYER_TS = 0.0


def _pot_invalidate():
    """Re-roll a bad cached PO integrity token (bgutil issue #285: about
    half of minted integrity tokens make googlevideo answer 403 for ~12h
    per server process; /invalidate_it + /invalidate_caches forces a fresh
    mint on the next token request). Best-effort, never fatal."""
    for _path in ("/invalidate_it", "/invalidate_caches"):
        try:
            _req = urllib.request.Request("http://127.0.0.1:4416" + _path, data=b"", method="POST")
            with urllib.request.urlopen(_req, timeout=5) as _resp:
                _resp.read(256)
        except Exception:
            pass


def _player_gate():
    """Stagger YoutubeDL creations globally (min 2s apart) so parallel
    jobs don't burst the session/IP player endpoints simultaneously —
    bursts trip YouTube's per-session rate limit (up to an hour)."""
    global _LAST_PLAYER_TS
    with _PLAYER_GATE_LOCK:
        _now = time.time()
        _wait = max(0.0, (_LAST_PLAYER_TS + 2.0) - _now)
        _LAST_PLAYER_TS = max(_now, _LAST_PLAYER_TS + 2.0)
    if _wait:
        time.sleep(_wait)


def _ydl_opts(extra=None, clients=None, use_auth=True):
    _player_gate()
    opts = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 3,
        "max_filesize": MAX_FILESIZE,
        "js_runtimes": _js_runtimes_opts(),
        # Force IPv4 (--force-ipv4): cloud IPv6 ranges get flagged by YouTube
        # far more often, and some hosts fail only over IPv6.
        "source_address": "0.0.0.0",
    }
    # Anonymous (no-cookies) YouTube extraction from datacenter IPs hits
    # intermittent "Sign in to confirm you're not a bot" walls that vary
    # per client/request. Default is visionos alone (full formats incl.
    # dubbed + 2160p, minimal requests). Callers that catch a bot error
    # pass clients= the next set from _YT_CLIENT_SETS (android_vr/ios,
    # whose PO tokens come from the bgutil server in the Docker CMD) —
    # fallback only engages on failure, so the success path costs the
    # same as before. tv_samsung is deliberately excluded (its error
    # responses poison the merged result). With YOUTUBE_COOKIES env set,
    # authenticated defaults are used instead. Other sites ignore this.
    cookie_file = _cookie_file() if use_auth else None
    if cookie_file:
        opts["cookiefile"] = cookie_file
        if clients:
            # Authenticated cycle still varies clients (authed defaults can
            # crash/fail on some videos; visionos-first is the reliable one).
            opts["extractor_args"] = {"youtube": {"player_client": clients}}
            if clients == ["web"]:
                opts["extractor_args"]["youtube"]["webpage_client"] = ["web_safari"]
                opts["extractor_args"]["youtube"]["player_skip"] = ["webpage"]
            if any(c in ("tv", "web_embedded", "tv_downgraded") for c in clients):
                # Fewer HTTP calls per attempt = less rate-limit pressure.
                opts["extractor_args"]["youtube"]["player_skip"] = ["webpage"]
    else:
        opts["extractor_args"] = {"youtube": {"player_client": clients or ["visionos"]}}
        if clients == ["web"]:
            # The web client unauthenticated hits a yt-dlp UnboundLocalError
            # when the webpage client is also web; using the safari webpage
            # client avoids that path (PO token + EJS JS runtime still apply).
            opts["extractor_args"]["youtube"]["webpage_client"] = ["web_safari"]
            opts["extractor_args"]["youtube"]["player_skip"] = ["webpage"]
        if any(c in ("tv", "web_embedded", "tv_downgraded") for c in (clients or [])):
            opts["extractor_args"]["youtube"]["player_skip"] = ["webpage"]
        # Persistent VISITOR cookies (no auth): seeded from youtube.com
        # responses and reused across extractions so requests look like a
        # returning visitor instead of a fresh bot every time. Best-effort:
        # concurrent writes may occasionally lose an update, never fatal.
        try:
            opts["cookiefile"] = str(Path(tempfile.gettempdir()) / "yt_visitor_cookies.txt")
        except Exception:
            pass

    # Point the bgutil plugin at the local PO server explicitly (it also
    # auto-discovers 127.0.0.1:4416; explicit is immune to env overrides).
    opts.setdefault("extractor_args", {}).setdefault(
        "youtubepot-bgutilhttp", {"base_url": "http://127.0.0.1:4416"}
    )
    # Include SABR-protocol variants as fallbacks (the SABR fork build
    # downloads them natively; https formats still win when present).
    opts["extractor_args"].setdefault("youtube", {})["formats"] = "duplicate"

    # Optional generic egress proxy (http(s)/socks5 URL with credentials,
    # e.g. "socks5://user:pass@host:port"). YouTube bot-walls datacenter
    # IPs per-link regardless of player client — a clean proxy IP or
    # YOUTUBE_COOKIES (above) are the two routes that clear the wall.
    _proxy = os.environ.get("YT_PROXY", "").strip()
    if _proxy and "proxy" not in opts:
        opts["proxy"] = _proxy
    if extra:
        opts.update(extra)
    return opts


_MEDIA_EXTS = {
    "mp4", "webm", "mkv", "mov", "m4v", "avi", "wmv", "flv", "ts", "mts",
    "m2ts", "3gp", "mp3", "m4a", "opus", "ogg", "flac", "wav", "aac",
    "m3u8", "mpd",
}


def _check_direct_media(info):
    """Reject direct-file (generic extractor) links that are not media
    (e.g. APK/ZIP app files) with a clear message instead of letting
    ffmpeg fail cryptically on them."""
    if not isinstance(info, dict):
        return
    extractor = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    if extractor != "generic":
        return
    ext = str(info.get("ext") or "").lower().lstrip(".")
    path = urlparse(str(info.get("url") or "")).path.lower()
    path_ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    for cand in (ext, path_ext):
        if cand and cand != "unknown" and cand not in _MEDIA_EXTS:
            raise ValueError(
                "هذا الرابط ملف تطبيق أو أرشيف وليس فيديو أو صوت. "
                "الصق رابط فيديو مباشراً (mp4/webm) أو رابط صفحة فيديو."
            )


def _extract_info_sync_raw(url: str):
    # extract_flat=in_playlist (same as desktop analysis): playlist entries
    # come back lightweight, single videos still get full formats.
    # On a bot-wall error, cycle to the next player client and retry —
    # the wall is intermittent per client/request, so this recovers most
    # failures without a redeploy.
    info = None
    _last_ex = None
    # Never fail on the first wall: cycle every player client WITH operator
    # auth cookies, then every client WITHOUT them (persistent visitor
    # cookies), then re-try the two most reliable authenticated clients.
    # The wall is intermittent per client/session, so the expanded cycle
    # recovers the overwhelming majority of failures inside this request.
    _cycle_start = time.time()
    # Interleave auth/visitor per client: when the operator session dies
    # ("Please sign in"), no-cookie clients (tv/web_embedded need no PO
    # token) get tried within the first seconds instead of after every
    # authenticated client has failed.
    # Cookieless-first (Cobalt model): no-PO visitor clients (tv,
    # web_embedded, android_vr) run before any authenticated attempt, so
    # the single operator session is only spent when anonymous extraction
    # from this IP is already being refused.
    _attempts = [
        (["visionos"], False),
        (["tv"], False),
        (["web_embedded"], False),
        (["android_vr"], False),
    ]
    for _c in _YT_CLIENT_SETS:
        _attempts.append((_c, True))
        _attempts.append((_c, False))
    _attempts += [(_YT_CLIENT_SETS[0], False), (_YT_CLIENT_SETS[0], True)]
    _attempts *= 2
    for _clients, _auth in _attempts:
        try:
            with yt_dlp.YoutubeDL(_ydl_opts({"extract_flat": "in_playlist", "extractor_retries": 1}, clients=_clients, use_auth=_auth)) as ydl:
                info = ydl.extract_info(url, download=False)
            break
        except Exception as _ex:
            _last_ex = _ex
            _low = str(_ex).lower()
            if "rate-limited" in _low or "rate limited" in _low:
                # Session capped for up to an hour: further cycles only
                # extend it. Surface quickly instead of spinning.
                raise
            if not _is_buryable_error(_ex):
                raise
            if time.time() - _cycle_start > 20:
                # Hard budget: surface the failure instead of spinning for
                # minutes (the measured worst case was ~140s of cycling).
                raise
            if "403" in _low:
                _pot_invalidate()
            time.sleep(1)
    else:
        raise _last_ex
    if not info:
        raise ValueError("Could not read this link. Check the URL and try again.")
    _check_direct_media(info)
    entries = info.get("entries")
    if info.get("_type") == "playlist" or entries is not None:
        try:
            sliced = list(itertools.islice(iter(entries), 201))
        except TypeError:
            sliced = list(entries)[:201] if entries else []
        raw_count = info.get("playlist_count")
        count = int(raw_count) if raw_count is not None else len(sliced)
        clean_entries = []
        for e in sliced[:200]:
            if isinstance(e, dict):
                clean_entries.append({
                    "title": e.get("title"),
                    "duration": e.get("duration"),
                    "url": e.get("webpage_url") or e.get("url"),
                })
        # Cap the offered qualities by a real sample (first entry) so a
        # playlist whose videos top out at e.g. 480p doesn't offer fake 4K.
        _sample_max = None
        _sample_heights = []
        try:
            _try_urls = []
            for _e in clean_entries[:3]:
                _eu = _e.get("url")
                if _eu and _eu not in _try_urls:
                    _try_urls.append(_eu)
            _seen_h = set()
            for _su in _try_urls:
                try:
                    _sample = _extract_info_sync_raw(_su)
                except Exception:
                    continue
                if _sample.get("type") == "video":
                    _mh = _sample.get("max_height")
                    if _mh and (_sample_max is None or _mh > _sample_max):
                        _sample_max = _mh
                    for _h in (_sample.get("available_heights") or []):
                        _seen_h.add(_h)
            _sample_heights = sorted(_seen_h, reverse=True)
        except Exception:
            pass
        return {
            "type": "playlist",
            "title": info.get("title"),
            "playlist_count": count,
            "entries": clean_entries,
            "truncated": count > len(clean_entries),
            "duration": None,
            "thumbnail": info.get("thumbnail"),
            "uploader": info.get("uploader"),
            "max_height": _sample_max,
            "available_heights": _sample_heights,
            "formats": [],
            "audio_languages": [],
        }
    duration = info.get("duration")
    if duration and duration > MAX_DURATION:
        raise ValueError("This media is longer than 4 hours and cannot be processed here.")

    # Clean list for the UI: drop storyboards/junk, drop audio-only rows
    # (covered by the dedicated MP3 card), and keep a single best format
    # per resolution height, sorted highest first.
    by_height = {}
    for f in info.get("formats") or []:
        fid = str(f.get("format_id") or "")
        if not fid or not f.get("url"):
            continue
        ext = (f.get("ext") or "").lower()
        note = (f.get("format_note") or "").lower()
        if ext == "mhtml" or "storyboard" in note:
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if vcodec == "none":
            continue
        height = f.get("height")
        if not height:
            continue
        size = f.get("filesize") or f.get("filesize_approx")
        score = (
            1 if acodec != "none" else 0,
            1 if ext == "mp4" else 0,
            1 if size else 0,
            f.get("tbr") or 0,
            f.get("fps") or 0,
        )
        entry = {
            "format_id": fid,
            "ext": f.get("ext"),
            "width": f.get("width"),
            "height": height,
            "vcodec": f.get("vcodec"),
            "acodec": f.get("acodec"),
            "filesize": int(size) if size else None,
        }
        current = by_height.get(height)
        if current is None or score > current[0]:
            by_height[height] = (score, entry)
    formats = [e for _, e in sorted(by_height.values(), key=lambda x: x[1]["height"], reverse=True)][:10]

    # Dubbed/multi-language audio tracks (when the video has them): distinct
    # languages across audio formats, original track flagged via format_note.
    langs = {}
    for f in info.get("formats") or []:
        if (f.get("vcodec") or "none") != "none" or (f.get("acodec") or "none") == "none":
            continue
        code = f.get("language")
        if not code:
            continue
        note = str(f.get("format_note") or "")
        is_orig = "original" in note.lower()
        label = note.split(",")[0].replace(" original (default)", "").replace(" (original)", "").strip() or code
        cur = langs.get(code)
        if cur is None or is_orig:
            langs[code] = {"code": code, "label": label, "original": is_orig}
    audio_languages = sorted(langs.values(), key=lambda x: (not x["original"], x["label"]))
    if len(audio_languages) == 1:
        audio_languages[0]["original"] = True

    return {
        "type": "video",
        "title": info.get("title"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader"),
        "formats": formats,
        "max_height": max(by_height) if by_height else None,
        "available_heights": sorted(by_height.keys(), reverse=True),
        "audio_languages": audio_languages,
    }


# Short-TTL cache for analysis results: repeat checks of the same link
# (page reopens, refreshes) reuse the first extraction instead of hitting
# YouTube again — every avoided extraction extends the egress IP's life.
_INFO_CACHE = {}
_INFO_CACHE_TTL = 1800
# Cap concurrent LIVE extractions: a burst of visitors queues here instead
# of smashing YouTube from one egress IP in the same second (which trips
# the bot wall for everyone). Cache hits never wait on this.
_EXTRACT_SLOTS = threading.BoundedSemaphore(3)

# --- Usage/error logging (privacy-safe: NO urls, titles or IPs stored) ---
# Counters + a bounded ring buffer of classified events, mirrored as
# JSON lines to stdout (visible in Railway Logs; reviewed on demand).
_START_TS = time.time()
_LOG_LOCK = threading.Lock()
_LOG_EVENTS = []
_STATS = {"info_ok": 0, "info_fail": 0, "jobs_created": 0, "jobs_done": 0,
          "jobs_error": 0, "bot_wall": 0, "downloads_bytes": 0}


def _err_cat(exc):
    s = str(exc)
    if _is_bot_error(s):
        return "bot_wall"
    low = s.lower()
    if "login" in low or "cookies" in low or "auth" in low:
        return "auth"
    if "403" in s or "forbidden" in low:
        return "http_403"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "invalid" in low or "not available" in low:
        return "invalid"
    return "other"


def _log_event(etype, cat="", meta=None):
    ev = {"ts": int(time.time()), "type": etype}
    if cat:
        ev["cat"] = cat
    if meta:
        ev["meta"] = meta
    with _LOG_LOCK:
        _LOG_EVENTS.append(ev)
        if len(_LOG_EVENTS) > 300:
            del _LOG_EVENTS[:len(_LOG_EVENTS) - 300]
        if etype in _STATS:
            _STATS[etype] += 1
        if cat == "bot_wall":
            _STATS["bot_wall"] += 1
        if meta and etype == "jobs_done" and isinstance(meta.get("bytes"), int):
            _STATS["downloads_bytes"] += meta["bytes"]
    try:
        import json as _json
        print(_json.dumps(ev, ensure_ascii=False), flush=True)
    except Exception:
        pass


def _extract_info_sync(url: str):
    key = (url or "").strip()
    hit = _INFO_CACHE.get(key)
    if hit and time.time() - hit[0] < _INFO_CACHE_TTL:
        return hit[1]
    _EXTRACT_SLOTS.acquire()
    try:
        # Re-check cache after waiting for a slot: a stampede of identical
        # links extracts once, the rest reuse the fresh cache entry.
        hit = _INFO_CACHE.get(key)
        if hit and time.time() - hit[0] < _INFO_CACHE_TTL:
            return hit[1]
        data = _extract_info_sync_raw(url)
    finally:
        _EXTRACT_SLOTS.release()
    if len(_INFO_CACHE) > 500:
        _INFO_CACHE.clear()
    _INFO_CACHE[key] = (time.time(), data)
    return data


def _is_safe_format_id(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value or ""))


def _lookup_codecs(url: str, fid: str):
    try:
        with yt_dlp.YoutubeDL(_ydl_opts({"quiet": True, "no_warnings": True})) as ydl:
            info = ydl.extract_info(url, download=False)
        for f in (info or {}).get("formats") or []:
            if str(f.get("format_id")) == fid:
                return ((f.get("vcodec") or "none"), (f.get("acodec") or "none"))
    except Exception:
        pass
    return None


def _download_sync(url: str, requested: str):
    # Legacy single-file endpoint shares the one-heavy-job slot with jobs.
    _JOB_SLOTS.acquire()
    try:
        return _download_sync_inner(url, requested)
    finally:
        _JOB_SLOTS.release()


def _download_sync_inner(url: str, requested: str):
    tmpdir = Path(tempfile.mkdtemp(prefix="udl-"))
    opts = _ydl_opts({
        "outtmpl": str(tmpdir / "%(title).80s.%(ext)s"),
        "quiet": False,
        "no_warnings": False,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "merge_output_format": "mp4",
    })
    if requested == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "0",
        }]
    elif requested and requested != "best":
        if not _is_safe_format_id(requested):
            raise ValueError("Invalid format selection.")
        codecs = _lookup_codecs(url, requested)
        if codecs and codecs[0] == "none":
            opts["format"] = requested
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }]
        elif codecs and codecs[1] == "none":
            opts["format"] = f"{requested}+bestaudio/best"
        else:
            opts["format"] = requested
    else:
        opts["format"] = "bestvideo*+bestaudio/best[ext=mp4]/bestvideo+bestaudio/best"

    with yt_dlp.YoutubeDL(opts) as ydl:
        rc = ydl.download([url])
    if rc != 0:
        raise ValueError("Download failed for this link. The site may block direct downloads.")

    candidates = [
        p for p in tmpdir.iterdir()
        if p.is_file() and p.suffix.lower() not in (".part", ".ytdl", ".temp")
    ]
    if not candidates:
        raise ValueError("No file was produced for this link.")
    return max(candidates, key=lambda p: p.stat().st_size)


def _cleanup(path: Path):
    try:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except Exception:
        pass


# ============ Download jobs (desktop-parity engine) ============
# Frontend POSTs /api/download/jobs, polls status (progress + log lines),
# then fetches the finished file. Supports: target-quality cap, nearest-higher
# fallback for batches, 7 audio formats, time-range clipping (fast local trim
# for videos <= 20 min like the desktop app, download_ranges otherwise),
# playlists (first MAX_PLAYLIST_ITEMS items, delivered as one ZIP),
# multiple URLs, aria2c turbo when available, and cancellation.

_jobs = {}
_jobs_lock = threading.Lock()

# Exactly one heavy job at a time on the small web container (Railway plan
# caps the replica at 1GB RAM). Parallel jobs each spawn yt-dlp + ffmpeg /
# aria2 and together OOM-kill the whole server process — the site then
# "breaks" mid-download until Railway restarts it. Extra jobs wait here
# (in their own worker thread) instead of running concurrently.
try:
    _JOB_CONCURRENCY = max(1, min(8, int(os.environ.get("JOB_CONCURRENCY", "8"))))
except Exception:
    _JOB_CONCURRENCY = 8
_JOB_SLOTS = threading.Semaphore(_JOB_CONCURRENCY)
# Bound the number of live job threads (running + waiting for a slot) so a
# flood of requests cannot spawn unbounded threads. Extra jobs are refused.
try:
    MAX_ACTIVE_JOBS = max(1, int(os.environ.get("MAX_ACTIVE_JOBS", "20")))
except Exception:
    MAX_ACTIVE_JOBS = 20


def _fmt_hms(sec):
    try:
        sec = int(round(float(sec)))
    except Exception:
        sec = 0
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def _fmt_speed(bps):
    try:
        bps = float(bps or 0)
    except Exception:
        return ""
    if bps <= 0:
        return ""
    if bps < 1024:
        return f"{bps:.0f} B/s"
    if bps < 1024 * 1024:
        return f"{bps / 1024:.1f} KiB/s"
    return f"{bps / 1048576:.2f} MiB/s"


def _job_log(job, msg):
    line = str(msg).strip()
    if not line:
        return
    with _jobs_lock:
        job["log"].append(line)
        if len(job["log"]) > 300:
            job["log"] = job["log"][-300:]


def _audio_format_opts(key, lang=None):
    """(format_str, postprocessors|None) — same mapping as desktop get_format_options."""
    lf = f"[language={lang}]" if lang else ""
    if key == "m4a":
        return f"ba{lf}[ext=m4a]/ba{lf}/ba/b", None
    if key == "opus":
        return f"ba{lf}[ext=opus]/ba{lf}/ba/b", [{"key": "FFmpegExtractAudio", "preferredcodec": "opus"}]
    if key == "flac":
        return f"ba{lf}/ba/b", [{"key": "FFmpegExtractAudio", "preferredcodec": "flac"}]
    if key == "wav":
        return f"ba{lf}/ba/b", [{"key": "FFmpegExtractAudio", "preferredcodec": "wav"}]
    kbps = {"mp3-320": "320", "mp3-192": "192"}.get(key, "128")
    return f"ba{lf}/ba/b", [{
        "key": "FFmpegExtractAudio",
        "preferredcodec": "mp3",
        "preferredquality": kbps,
    }]


def _video_format_opts(target, batch, fallback, lang=None):
    """(format_str, format_sort|None) — desktop semantics: cap at target,
    or nearest-at-or-above chain for batch/playlist with fallback=higher."""
    if batch and fallback == "higher":
        standards = sorted(VIDEO_STANDARDS)
        idx = standards.index(target) if target in standards else 5
        filters = []
        for i in range(idx, len(standards)):
            curr = standards[i]
            prev = standards[i - 1] if i > 0 else 0
            c_lim = curr + 15
            p_lim = prev + 15 if prev > 0 else 0
            # NOTE: yt-dlp filters cannot compare field-to-field
            # ([width>=?height] is invalid). Height window first
            # (landscape), then width window (portrait) per ascending tier,
            # which yields the nearest standard at-or-above target.
            filters.append(
                f"bestvideo*[height<={c_lim}][height>{p_lim}]+bestaudio"
                f"/bestvideo*[width<={c_lim}][width>{p_lim}]+bestaudio"
                f"/best[height<={c_lim}][height>{p_lim}]"
                f"/best[width<={c_lim}][width>{p_lim}]"
            )
        t_lim = target + 15
        filters.append(
            f"bestvideo*[height<={t_lim}]+bestaudio"
            f"/bestvideo*[width<={t_lim}]+bestaudio"
            f"/bestvideo*+bestaudio/best"
        )
        joined = "/".join(filters)
        if lang:
            joined = joined.replace("+bestaudio", f"+bestaudio[language={lang}]")
        return joined, None
    # Prefer classic AVC1 MP4 + M4A: those direct URLs download reliably
    # from datacenter IPs, while AV01/VP9 URLs often 403 there and yt-dlp
    # then falls back to an audio-only file. Full chain keeps fallbacks.
    aud = f"bestaudio[language={lang}]" if lang else "bestaudio"
    target_i = int(target)
    if target_i >= 1440:
        # True >=1440p on YouTube exists only as VP9/AV01 (AVC1 tops out at
        # 1080p). Prefer a real height at/above target instead of silently
        # capping at 1080p AVC1. If the high-res download fails on the
        # server (datacenter 403s), _download_one_item retries with the
        # AVC1 chain below and logs the downgrade.
        return (
            f"bestvideo[height>={target_i}]+{aud}"
            "/bestvideo*+bestaudio/best"
        ), [f"res:{target_i}"]
    return (
        f"bestvideo[ext=mp4][vcodec^=avc1][protocol!=m3u8_native]+{aud}[ext=m4a]"
        f"/bestvideo[ext=mp4][protocol!=m3u8_native]+{aud}"
        "/bestvideo*+bestaudio/best"
    ), [f"res:{target_i}"]


def _safe_dirname(name):
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", str(name or "Playlist")).strip(" .")
    return (cleaned[:60] or "Playlist")


def _make_zip(files, zip_path: Path, base_dir: Path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            f = Path(f)
            try:
                arc = f.relative_to(base_dir)
            except ValueError:
                arc = Path(f.name)
            zf.write(f, arc)
    return zip_path


class _JobLogger:
    def __init__(self, job):
        self.job = job

    def debug(self, msg):
        m = re.search(r"Downloading (?:video|item) (\d+) of (\d+)", str(msg), re.IGNORECASE)
        if m:
            with _jobs_lock:
                self.job["progress"]["item"] = int(m.group(1))
                self.job["progress"]["total_items"] = int(m.group(2))

    def info(self, msg):
        self.debug(msg)

    def warning(self, msg):
        if self.job.get("cancel"):
            return
        clean = re.sub(r"\x1b\[[0-9;]*m", "", str(msg)).strip()
        # Visitor-facing log hygiene: suppress internal cookie/auth and
        # player-response noise (still recorded server-side via _log_event).
        _hide = ("cookies are no longer valid", "No title found in player responses",
                 "provided YouTube account cookies")
        if clean and "JavaScript runtime" not in clean and not any(h in clean for h in _hide):
            _job_log(self.job, f"[تنبيه] {clean[:220]}")

    def error(self, msg):
        if self.job.get("cancel"):
            return
        clean = re.sub(r"\x1b\[[0-9;]*m", "", str(msg)).strip()
        if clean:
            _job_log(self.job, f"[خطأ] {clean[:260]}")


def _job_progress_hook(job):
    def hook(d):
        if job.get("cancel"):
            raise DownloadCancelled("USER_CANCELLED")
        fn = d.get("filename")
        if d.get("status") == "finished" and fn and not _is_intermediate_name(fn):
            _job_log(job, f"[اكتمل] {Path(fn).name}")
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            dl = d.get("downloaded_bytes") or 0
            with _jobs_lock:
                p = job["progress"]
                p["percent"] = round(dl * 100.0 / total, 1) if total else None
                p["downloaded"] = int(dl)
                p["total"] = int(total) if total else 0
                p["speed"] = _fmt_speed(d.get("speed") or 0)
                eta = d.get("eta")
                p["eta"] = _fmt_hms(eta) if eta else ""
    return hook


def _aria2_watcher(job, out_dir, stop_event):
    """Live progress for aria2 turbo downloads: yt-dlp's external
    downloader only reports at finish, so poll output file sizes."""
    _last_sz = 0
    _last_t = time.time()
    while not stop_event.wait(1.0):
        try:
            _sz = 0
            for _p in Path(out_dir).rglob("*"):
                if _p.is_file() and _p.suffix.lower() != ".aria2":
                    try:
                        _sz += _p.stat().st_size
                    except OSError:
                        pass
            _now = time.time()
            _dt = _now - _last_t
            if _dt > 0 and _sz >= _last_sz:
                _spd = (_sz - _last_sz) / _dt
                with _jobs_lock:
                    _pr = job["progress"]
                    _pr["downloaded"] = int(_sz)
                    if _spd >= 10240:
                        _pr["speed"] = _fmt_speed(_spd)
            _last_sz = _sz
            _last_t = _now
        except Exception:
            pass


def _walk_files(base: Path):
    if not base.exists():
        return set()
    return {p for p in base.rglob("*") if p.is_file()}


# yt-dlp merged-download intermediates are named "Title.f<formatid>.<ext>"
# (e.g. .f401.mp4 video-only, .f251-16.webm audio-only). They must never be
# delivered as the final result when a merged/final file exists — and if
# ONLY intermediates exist, the merge failed and callers must error out
# instead of silently delivering e.g. an audio-only track as "the video".
_INTERMEDIATE_RE = re.compile(r"\.f\d+[-\d]*\.[^.]+$", re.IGNORECASE)


def _is_intermediate_name(path):
    return bool(_INTERMEDIATE_RE.search(Path(path).name))


def _new_media_files(before, after):
    out = []
    for p in after - before:
        if p.suffix.lower() in (".part", ".ytdl", ".temp", ".aria2"):
            continue
        out.append(p)
    finals = [p for p in out if not _is_intermediate_name(p)]
    chosen = finals if finals else out
    return sorted(chosen, key=lambda p: p.stat().st_size, reverse=True)


def _run_ffmpeg_trim(job, cmd, timeout_sec=600):
    """Run an ffmpeg trim that stays responsive to cancellation.

    Polls every 2s: kills ffmpeg immediately when the user cancels
    (instead of blocking up to the full subprocess timeout), and
    enforces an overall deadline. Returns (returncode, stderr_text).
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.time() + timeout_sec
    while True:
        if job.get("cancel"):
            try:
                proc.kill()
            except Exception:
                pass
            raise DownloadCancelled("USER_CANCELLED")
        try:
            _, err = proc.communicate(timeout=2)
            return proc.returncode, (err or b"").decode("utf-8", errors="ignore")
        except subprocess.TimeoutExpired:
            if time.time() > deadline:
                try:
                    proc.kill()
                except Exception:
                    pass
                raise ValueError("انتهت مهلة معالجة المقطع — جرّب مقطعاً أقصر")
            continue


def _download_separate(job, url, directory, fmt, fmt_sort=None):
    """Download a single (video-only or audio-only) format into directory."""
    directory.mkdir(parents=True, exist_ok=True)
    # Dedicated dir: clear leftovers from any previous attempt. A stale
    # .part from a failed format (different size/URL) makes yt-dlp resume
    # with a bad Range request -> HTTP 416 on the retry/downgrade attempt.
    for _p in list(directory.iterdir()):
        if _p.is_file():
            try:
                _p.unlink()
            except OSError:
                pass
    opts = _ydl_opts({
        "outtmpl": str(directory / "%(title).80s.%(ext)s"),
        "quiet": False,
        "no_warnings": False,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "max_filesize": MAX_FILESIZE,
        "progress_hooks": [_job_progress_hook(job)],
        "logger": _JobLogger(job),
        "format": fmt,
    }, clients=(job.get("cfg") or {}).get("_clients"))
    if fmt_sort:
        opts["format_sort"] = fmt_sort
    before = _walk_files(directory)
    with yt_dlp.YoutubeDL(opts) as ydl:
        rc = ydl.download([url])
    if job.get("cancel"):
        raise DownloadCancelled("USER_CANCELLED")
    if rc != 0:
        raise ValueError("فشل تحميل أحد مسارات الوسائط")
    got = _new_media_files(before, _walk_files(directory))
    if not got:
        raise ValueError("لم يُنتج أي ملف")
    return got[0]


def _mux_video_audio(job, cfg, url, dest_dir, ffmpeg_exe):
    """Download video-only + dubbed-audio-only separately, then mux via ffmpeg.

    A merged-format download (bestvideo+bestaudio[language=X]) gets HTTP 403
    from datacenter egress for dubbed tracks, while each track alone
    downloads fine — so for language jobs we mux manually with ffmpeg -c copy.
    """
    lang = cfg.get("audio_language")
    dest_dir.mkdir(parents=True, exist_ok=True)
    v_dir = dest_dir / "_v"
    a_dir = dest_dir / "_a"
    if int(cfg["quality"]) >= 1440:
        # Real >=1440p is VP9/AV01 only (AVC1 caps at 1080p) — don't cap silently.
        vfmt = f"bestvideo[height>={int(cfg['quality'])}]/bestvideo*"
    else:
        vfmt = (
            "bestvideo[ext=mp4][vcodec^=avc1][protocol!=m3u8_native]"
            "/bestvideo[ext=mp4][protocol!=m3u8_native]/bestvideo*"
        )
    afmt = f"bestaudio[language={lang}][ext=m4a]/bestaudio[language={lang}]"

    def _dl_retry(fn):
        last = None
        for attempt in range(2):
            try:
                return fn()
            except DownloadCancelled:
                raise
            except Exception as ex:
                last = ex
                if job.get("cancel"):
                    raise DownloadCancelled("USER_CANCELLED")
                if attempt == 0:
                    time.sleep(3)
        raise last

    v_file = None
    if int(cfg["quality"]) >= 1440:
        # Real >=1440p ladder: AV01 -> VP9 -> AV01 again. Egress blocks
        # (403/bot-wall) are intermittent per request/format, so cycling
        # codecs and retrying succeeds often where a single attempt fails.
        # Only after the ladder is exhausted do we downgrade (logged).
        _q = int(cfg["quality"])
        _ladder = [
            f"bestvideo[height>={_q}][vcodec^=av01]/bestvideo[height>={_q}]",
            f"bestvideo[height>={_q}][vcodec^=vp09]/bestvideo[height>={_q}]",
            f"bestvideo[height>={_q}]",
        ]
        _last_ex = None
        for _chain in _ladder:
            try:
                v_file = _download_separate(job, url, v_dir, _chain, [f"res:{_q}"])
                break
            except DownloadCancelled:
                raise
            except Exception as _ex:
                _last_ex = _ex
                if job.get("cancel"):
                    raise DownloadCancelled("USER_CANCELLED")
                time.sleep(3)
        if v_file is None:
            _job_log(job, "[تنبيه] تعذر تحميل مسار الفيديو بدقة 4K من الخادم بعد كل المحاولات — الدمج بأعلى صيغة AVC1 متاحة (حتى 1080p) مع الصوت المدبلج")
            _avc1_vfmt = (
                "bestvideo[ext=mp4][vcodec^=avc1][protocol!=m3u8_native]"
                "/bestvideo[ext=mp4][protocol!=m3u8_native]/bestvideo*"
            )
            v_file = _dl_retry(lambda: _download_separate(job, url, v_dir, _avc1_vfmt, ["res:1080"]))
    else:
        v_file = _dl_retry(lambda: _download_separate(job, url, v_dir, vfmt, [f"res:{int(cfg['quality'])}"]))
    a_file = _dl_retry(lambda: _download_separate(job, url, a_dir, afmt))
    stem = re.sub(r"\.f\d+[-\d]*$", "", v_file.stem) or v_file.stem
    if v_file.suffix.lower() == ".mp4" and a_file.suffix.lower() in (".m4a", ".mp4"):
        ext = ".mp4"
    else:
        ext = ".mkv"
    merged = dest_dir / (stem + ext)
    cmd = [ffmpeg_exe, "-y", "-i", str(v_file), "-i", str(a_file),
           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(merged)]
    rc_code, err_text = _run_ffmpeg_trim(job, cmd, timeout_sec=900)
    if job.get("cancel"):
        raise DownloadCancelled("USER_CANCELLED")
    shutil.rmtree(v_dir, ignore_errors=True)
    shutil.rmtree(a_dir, ignore_errors=True)
    if rc_code != 0 or not merged.exists() or merged.stat().st_size == 0:
        raise ValueError(f"فشل دمج مسار الصوت المدبلج: {(err_text or '').strip()[-200:]}")
    return merged


def _download_one_item(job, cfg, url, out_dir: Path, known_info=None):
    """Download one single-video URL into out_dir; returns produced file paths."""
    mode = cfg["mode"]
    is_audio = mode == "audio"
    clip = cfg.get("clip")  # (start, end) | None
    turbo_ok = bool(cfg.get("turbo")) and not is_audio and not clip

    info = None
    duration = None
    if known_info:
        # Reuse the worker's probe result instead of extracting again —
        # every extra extraction burns the egress IP faster (bot walls).
        info = known_info
        if info.get("duration"):
            duration = int(round(float(info["duration"])))
    else:
        try:
            _EXTRACT_SLOTS.acquire()
            try:
                with yt_dlp.YoutubeDL(_ydl_opts({"extract_flat": "in_playlist", "socket_timeout": 60}, clients=cfg.get("_clients"), use_auth=not cfg.get("_force_visitor"))) as ydl:
                    info = ydl.extract_info(url, download=False) or {}
            finally:
                _EXTRACT_SLOTS.release()
            if info.get("duration"):
                duration = int(round(float(info["duration"])))
        except Exception:
            info = None
    if info:
        _check_direct_media(info)

    if clip and duration:
        s_sec, e_sec = clip
        if s_sec >= duration or e_sec > duration:
            raise ValueError(
                f"وقت الاقتطاع المطلوب ({_fmt_hms(e_sec)}) يتجاوز مدة الفيديو ({_fmt_hms(duration)})"
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    if is_audio:
        fmt_str, pps = _audio_format_opts(cfg["audio_format"], cfg.get("audio_language"))
        fmt_sort = None
    else:
        fmt_str, fmt_sort = _video_format_opts(cfg["quality"], cfg.get("_batch", False), cfg.get("fallback", "lower"), cfg.get("audio_language"))
        pps = None

    # Always trim locally (full source + ffmpeg trim): the download_ranges
    # path delegates downloading to ffmpeg itself, which hangs/403s and
    # ignores cancellation on some formats. Local path is slower for very
    # long sources but reliable and cancel-responsive throughout.
    ffmpeg_exe = _find_ffmpeg()
    local_clip = bool(clip and ffmpeg_exe)

    if local_clip and not ffmpeg_exe:
        raise ValueError("أداة ffmpeg مطلوبة لإتمام عملية الاقتطاع وهي غير متوفرة على الخادم")

    opts = _ydl_opts({
        "outtmpl": str(out_dir / "%(title).80s.%(ext)s"),
        "quiet": False,
        "no_warnings": False,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "merge_output_format": "mp4/mkv" if not is_audio else None,
        "socket_timeout": 60,
        "progress_hooks": [_job_progress_hook(job)],
        "logger": _JobLogger(job),
    }, clients=cfg.get("_clients"), use_auth=not cfg.get("_force_visitor"))
    if fmt_sort:
        opts["format_sort"] = fmt_sort

    _turbo_active = False
    if turbo_ok:
        aria2 = _get_aria2c_exe()
        if aria2:
            _turbo_active = True
            opts["external_downloader"] = {"http": aria2, "https": aria2}
            opts["external_downloader_args"] = {
                "default": ["-s", "16", "-x", "16", "-k", "1M", "-j", "16"]
            }
            opts.pop("concurrent_fragment_downloads", None)
            _job_log(job, "[نظام] وضع التوربو: تم تفعيل Aria2c لتسريع التحميل")
        else:
            _job_log(job, "[تنبيه] وضع التوربو مطلوب لكن Aria2c غير متوفر — تم التحميل بالمحرك العادي")

    if local_clip:
        # Fast path (same as desktop): download the raw source at full speed,
        # defer audio conversion, then trim+convert locally with one ffmpeg call.
        src_dir = out_dir / "_src"
        src_dir.mkdir(parents=True, exist_ok=True)
        raw_opts = dict(opts)
        raw_opts["max_filesize"] = MAX_FILESIZE
        raw_opts["outtmpl"] = str(src_dir / "%(title).80s.%(ext)s")
        raw_opts.pop("postprocessors", None)
        source = None
        if not is_audio and cfg.get("audio_language") and not cfg.get("_batch") and ffmpeg_exe:
            try:
                _job_log(job, "[نظام] تنزيل مسار الصوت المدبلج ودمجه يدوياً مع الفيديو...")
                source = _mux_video_audio(job, cfg, url, src_dir, ffmpeg_exe)
            except DownloadCancelled:
                raise
            except Exception as mux_ex:
                if job.get("cancel"):
                    raise DownloadCancelled("USER_CANCELLED")
                _job_log(job, f"[تنبيه] فشل الدمج اليدوي — المحاولة بالطريقة المدمجة: {str(mux_ex)[:120]}")
                source = None
        if source is None:
            if is_audio:
                _lang = cfg.get("audio_language")
                _lf = f"[language={_lang}]" if _lang else ""
                raw_opts["format"] = {
                    "m4a": f"ba{_lf}[ext=m4a]/ba{_lf}/ba/b",
                    "opus": f"ba{_lf}[ext=opus]/ba{_lf}/ba/b",
                }.get(cfg["audio_format"], f"ba{_lf}/ba/b")
                raw_opts.pop("merge_output_format", None)
            else:
                raw_opts["format"] = fmt_str
            before = _walk_files(src_dir)
            try:
                with yt_dlp.YoutubeDL(raw_opts) as ydl:
                    rc = ydl.download([url])
            except Exception:
                if job.get("cancel"):
                    raise DownloadCancelled("USER_CANCELLED")
                if is_audio or int(cfg.get("quality") or 0) < 1440:
                    raise
                # High-res (VP9/AV01) source failed on this egress — retry
                # with the reliable AVC1 chain (max 1080p) and say so.
                _job_log(job, "[تنبيه] تعذر تحميل الدقة العالية من الخادم — إعادة المحاولة بنفس الدقة أولاً")
                for _p in list(src_dir.iterdir()):
                    if _p.is_file():
                        try:
                            _p.unlink()
                        except OSError:
                            pass
                time.sleep(3)
                try:
                    with yt_dlp.YoutubeDL(dict(raw_opts)) as ydl:
                        rc = ydl.download([url])
                except Exception:
                    if job.get("cancel"):
                        raise DownloadCancelled("USER_CANCELLED")
                    _job_log(job, "[تنبيه] تعذرت الدقة العالية مجدداً — إعادة المحاولة بأعلى صيغة AVC1 متاحة (حتى 1080p)")
                    raw_opts["format"] = _video_format_opts(1080, False, "lower", cfg.get("audio_language"))[0]
                    with yt_dlp.YoutubeDL(raw_opts) as ydl:
                        rc = ydl.download([url])
            if job.get("cancel"):
                raise DownloadCancelled("USER_CANCELLED")
            if rc != 0:
                raise ValueError("تعذر تجهيز ملف المصدر للاقتطاع")
            got = _new_media_files(before, _walk_files(src_dir))
            if not got:
                raise ValueError("تعذر تجهيز ملف المصدر للاقتطاع")
            source = got[0]
            if _is_intermediate_name(source):
                # yt-dlp left separate tracks (its merge postprocessor did
                # not combine them). Mux the pair ourselves with ffmpeg
                # -c copy instead of failing the job.
                _vids = [p for p in got if p.suffix.lower() in (".mp4", ".webm", ".mkv")]
                _auds = [p for p in got if p.suffix.lower() in (".m4a", ".mp4", ".opus", ".mp3", ".aac", ".ogg")]
                _muxed = None
                if _vids and _auds and ffmpeg_exe:
                    _stem = re.sub(r"\.f\d+[-\d]*$", "", _vids[0].stem) or _vids[0].stem
                    _ext = ".mp4" if (_vids[0].suffix.lower() == ".mp4" and _auds[0].suffix.lower() in (".m4a", ".mp4")) else ".mkv"
                    _cand = src_dir / (_stem + _ext)
                    _rc2, _err2 = _run_ffmpeg_trim(job, [ffmpeg_exe, "-y", "-i", str(_vids[0]), "-i", str(_auds[0]), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(_cand)], timeout_sec=900)
                    if _rc2 == 0 and _cand.exists() and _cand.stat().st_size > 0:
                        _muxed = _cand
                if _muxed is not None:
                    _job_log(job, "[نظام] تم دمج مسارَي الفيديو والصوت يدوياً قبل الاقتطاع")
                    source = _muxed
                else:
                    raise ValueError("فشل دمج مسارَي الفيديو والصوت قبل الاقتطاع — أعد المحاولة")
        s_sec, e_sec = clip
        clip_dur = e_sec - s_sec
        if is_audio:
            key = cfg["audio_format"]
            if key == "mp3-320":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "libmp3lame", "-b:a", "320k", str(out_dir / (source.stem + ".mp3"))]
            elif key == "mp3-192":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out_dir / (source.stem + ".mp3"))]
            elif key == "mp3-128":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "libmp3lame", "-b:a", "128k", str(out_dir / (source.stem + ".mp3"))]
            elif key == "flac":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "flac", str(out_dir / (source.stem + ".flac"))]
            elif key == "wav":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "pcm_s16le", str(out_dir / (source.stem + ".wav"))]
            else:  # m4a / opus native copy
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "copy", str(out_dir / source.name)]
        else:
            cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                   "-c", "copy", "-avoid_negative_ts", "make_zero", str(out_dir / source.name)]
        final_path = Path(cmd[-1])
        rc_code, err_text = _run_ffmpeg_trim(job, cmd)
        if job.get("cancel"):
            raise DownloadCancelled("USER_CANCELLED")
        shutil.rmtree(src_dir, ignore_errors=True)
        if rc_code != 0 or not final_path.exists() or final_path.stat().st_size == 0:
            err = err_text.strip()
            raise ValueError(f"فشل قص المقطع: {err[-250:]}" if err else "فشل قص المقطع")
        return [final_path]

    # Dubbed-audio video jobs (no clip): mux manually — merged-format
    # download of dubbed tracks hits HTTP 403 on datacenter egress.
    if not is_audio and cfg.get("audio_language") and not cfg.get("_batch") and ffmpeg_exe and not clip:
        try:
            _job_log(job, "[نظام] تنزيل مسار الصوت المدبلج ودمجه يدوياً مع الفيديو...")
            return [_mux_video_audio(job, cfg, url, out_dir, ffmpeg_exe)]
        except DownloadCancelled:
            raise
        except Exception as mux_ex:
            if job.get("cancel"):
                raise DownloadCancelled("USER_CANCELLED")
            _job_log(job, f"[تنبيه] فشل الدمج اليدوي — المحاولة بالطريقة المدمجة: {str(mux_ex)[:120]}")

    # Normal path (clip via download_ranges when >20 min or duration unknown)
    opts["format"] = fmt_str
    if pps:
        opts["postprocessors"] = pps
    if clip and download_range_func is not None:
        s_sec, e_sec = clip
        opts["download_ranges"] = download_range_func(None, [(s_sec, e_sec)])
        opts["force_keyframes_at_cuts"] = False
        # Fail fast so the local-trim fallback engages instead of hanging
        # in long retry loops (which also ignore cancellation).
        opts["retries"] = 2
        opts["fragment_retries"] = 2
    _watch_stop = None
    if _turbo_active:
        _watch_stop = threading.Event()
        threading.Thread(target=_aria2_watcher, args=(job, out_dir, _watch_stop), daemon=True).start()
    before = _walk_files(out_dir)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            rc = ydl.download([url])
        if job.get("cancel"):
            raise DownloadCancelled("USER_CANCELLED")
        if rc != 0:
            raise ValueError("فشل التحميل لهذا الرابط — قد يحظر الموقع التنزيل المباشر")
    except DownloadCancelled:
        raise
    except Exception as dl_ex:
        if job.get("cancel"):
            raise DownloadCancelled("USER_CANCELLED")
        if not is_audio and int(cfg.get("quality") or 0) >= 1440 and not clip:
            # Real >=1440p (VP9/AV01) failed on this egress — retry once
            # with the reliable AVC1 chain (max 1080p) instead of failing,
            # and log the downgrade instead of silently capping quality.
            # One immediate retry of the real high-res download first:
            # egress blocks (403/bot-wall) are intermittent per request.
            try:
                time.sleep(3)
                with yt_dlp.YoutubeDL(dict(opts)) as ydl:
                    rc_r = ydl.download([url])
                if job.get("cancel"):
                    raise DownloadCancelled("USER_CANCELLED")
                if rc_r == 0:
                    got_r = _new_media_files(before, _walk_files(out_dir))
                    if got_r and not _is_intermediate_name(got_r[0]):
                        return got_r[:1]
            except DownloadCancelled:
                raise
            except Exception:
                pass
            _job_log(job, "[تنبيه] تعذر تحميل الدقة العالية (4K) من الخادم بعد المحاولات — إعادة المحاولة بأعلى صيغة AVC1 متاحة (حتى 1080p)")
            fb_opts = dict(opts)
            fb_opts["format"] = _video_format_opts(1080, False, "lower", cfg.get("audio_language"))[0]
            try:
                with yt_dlp.YoutubeDL(fb_opts) as ydl:
                    rc_fb = ydl.download([url])
                if job.get("cancel"):
                    raise DownloadCancelled("USER_CANCELLED")
                if rc_fb == 0:
                    got_fb = _new_media_files(before, _walk_files(out_dir))
                    if got_fb and not _is_intermediate_name(got_fb[0]):
                        return got_fb[:1]
            except DownloadCancelled:
                raise
            except Exception:
                pass
            raise dl_ex
        if not (clip and download_range_func is not None):
            raise
        # download_ranges failed (often ffmpeg opening the CDN URL -> 403):
        # fall back to downloading the full source and trimming locally.
        _job_log(job, "[تنبيه] فشل قص النطاقات — إعادة المحاولة بالقص المحلي الكامل")
        src_dir = out_dir / "_src"
        src_dir.mkdir(parents=True, exist_ok=True)
        raw_opts = dict(opts)
        raw_opts.pop("download_ranges", None)
        raw_opts.pop("force_keyframes_at_cuts", None)
        raw_opts.pop("postprocessors", None)
        raw_opts["outtmpl"] = str(src_dir / "%(title).80s.%(ext)s")
        before_src = _walk_files(src_dir)
        with yt_dlp.YoutubeDL(raw_opts) as ydl:
            rc2 = ydl.download([url])
        if job.get("cancel"):
            raise DownloadCancelled("USER_CANCELLED")
        if rc2 != 0:
            raise dl_ex
        got_src = _new_media_files(before_src, _walk_files(src_dir))
        if not got_src:
            raise dl_ex
        source = got_src[0]
        if _is_intermediate_name(source):
            raise dl_ex
        s_sec, e_sec = clip
        clip_dur = e_sec - s_sec
        if is_audio:
            key = cfg["audio_format"]
            if key in ("mp3-320", "mp3-192", "mp3-128"):
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "libmp3lame", "-b:a", key.split("-")[1] + "k", str(out_dir / (source.stem + ".mp3"))]
            elif key == "flac":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "flac", str(out_dir / (source.stem + ".flac"))]
            elif key == "wav":
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "pcm_s16le", str(out_dir / (source.stem + ".wav"))]
            else:
                cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                       "-vn", "-c:a", "copy", str(out_dir / source.name)]
        else:
            cmd = [ffmpeg_exe, "-y", "-ss", str(s_sec), "-i", str(source), "-t", str(clip_dur),
                   "-c", "copy", "-avoid_negative_ts", "make_zero", str(out_dir / source.name)]
        final_path = Path(cmd[-1])
        rc_code, err_text = _run_ffmpeg_trim(job, cmd)
        shutil.rmtree(src_dir, ignore_errors=True)
        if rc_code != 0 or not final_path.exists() or final_path.stat().st_size == 0:
            raise dl_ex
        return [final_path]
    finally:
        if _watch_stop is not None:
            _watch_stop.set()
    got = _new_media_files(before, _walk_files(out_dir))
    if not got:
        raise ValueError("لم يُنتج أي ملف لهذا الرابط")
    if _is_intermediate_name(got[0]):
        # Only yt-dlp intermediates remain (merge never happened) — never
        # deliver e.g. an audio-only track as the requested video.
        raise ValueError("فشل دمج مسارَي الفيديو والصوت في ملف واحد — أعد المحاولة")
    return got[:1]


def _job_worker(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None:
        return
    cfg = job["cfg"]
    jobdir = Path(job["dir"])
    if not _JOB_SLOTS.acquire(blocking=False):
        _job_log(job, "[نظام] الخادم مشغول بمهمة أخرى — هذه المهمة في الانتظار ودورها قادم تلقائياً")
        _JOB_SLOTS.acquire()
    try:
        _job_log(job, "[تحضير] جاري تجهيز واستخراج بيانات الروابط...")
        queue = []  # (url, playlist_title|None)
        saw_playlist = False
        playlist_title = None
        for u in cfg["urls"]:
            if job.get("cancel"):
                raise DownloadCancelled("USER_CANCELLED")
            pl_info = None
            try:
                _EXTRACT_SLOTS.acquire()
                try:
                    with yt_dlp.YoutubeDL(_ydl_opts({"extract_flat": "in_playlist", "socket_timeout": 60}, clients=cfg.get("_clients"), use_auth=not cfg.get("_force_visitor"))) as ydl:
                        pl_info = ydl.extract_info(u, download=False) or {}
                finally:
                    _EXTRACT_SLOTS.release()
            except Exception:
                pl_info = None
            entries = (pl_info or {}).get("entries")
            if pl_info and (pl_info.get("_type") == "playlist" or entries is not None):
                saw_playlist = True
                playlist_title = pl_info.get("title") or "Playlist"
                raw_count = pl_info.get("playlist_count")
                try:
                    sliced = list(itertools.islice(iter(entries), MAX_PLAYLIST_ITEMS + 1))
                except TypeError:
                    sliced = list(entries)[: MAX_PLAYLIST_ITEMS + 1]
                if raw_count is not None and int(raw_count) > MAX_PLAYLIST_ITEMS:
                    _job_log(job, f"[قائمة تشغيل] {str(playlist_title)[:60]} — سيتم تحميل أول {MAX_PLAYLIST_ITEMS} عنصر كحزمة ZIP في نسخة الويب (العدد الكلي {int(raw_count)})")
                for e in sliced[:MAX_PLAYLIST_ITEMS]:
                    if isinstance(e, dict):
                        eu = e.get("webpage_url") or e.get("url")
                        if eu:
                            queue.append((eu, playlist_title, None))
            else:
                queue.append((u, None, pl_info))
        if len(queue) > MAX_TOTAL_ITEMS:
            _job_log(job, f"[تنبيه] تم اقتصار العناصر على أول {MAX_TOTAL_ITEMS} عنصر")
            queue = queue[:MAX_TOTAL_ITEMS]
        if not queue:
            raise ValueError("لا توجد عناصر قابلة للتحميل في الروابط المدخلة")
        cfg["_batch"] = bool(saw_playlist or len(cfg["urls"]) > 1 or len(queue) > 1)
        with _jobs_lock:
            job["progress"]["total_items"] = len(queue)
            job["is_batch"] = cfg["_batch"]

        files = []
        failed = 0
        for idx, (item_url, pl_title, item_info) in enumerate(queue, start=1):
            if job.get("cancel"):
                raise DownloadCancelled("USER_CANCELLED")
            with _jobs_lock:
                job["progress"]["item"] = idx
                job["progress"]["total_items"] = len(queue)
            _job_log(job, f"[{idx}/{len(queue)}] جاري المعالجة: {item_url[:70]}")
            out_dir = jobdir / _safe_dirname(pl_title) if pl_title else jobdir / "items"
            # Attempts cycle player clients on bot-wall errors (visionos ->
            # android_vr -> ios -> web); other errors get one batch retry.
            # 6 authenticated clients + 6 visitor-cookie clients per cycle;
            # bot/cookie failures then bury-retry (see below) instead of failing.
            attempts = len(_YT_CLIENT_SETS) * 2
            _generic_retry_used = False
            attempt = 0
            while True:
                attempt += 1
                try:
                    got = _download_one_item(job, cfg, item_url, out_dir, item_info)
                    files.extend(got)
                    break
                except DownloadCancelled:
                    raise
                except Exception as item_ex:
                    if job.get("cancel"):
                        raise DownloadCancelled("USER_CANCELLED")
                    if _is_buryable_error(item_ex):
                        if "403" in str(item_ex):
                            _pot_invalidate()
                        _cur = cfg.get("_clients")
                        _nxt = None
                        if _cur is None:
                            _nxt = _YT_CLIENT_SETS[1]
                        else:
                            for _i, _set in enumerate(_YT_CLIENT_SETS):
                                if _set == _cur and _i + 1 < len(_YT_CLIENT_SETS):
                                    _nxt = _YT_CLIENT_SETS[_i + 1]
                                    break
                        if _nxt is None and not cfg.get("_force_visitor") and attempt < attempts:
                            cfg["_force_visitor"] = True
                            cfg["_clients"] = _YT_CLIENT_SETS[0]
                            _job_log(job, f"[{idx}/{len(queue)}] [تنبيه] استمر جدار الحماية مع المصادقة — إعادة المحاولة بكوكيز زائر وعميل بديل ({_YT_CLIENT_SETS[0][0]})")
                            time.sleep(3)
                            if job.get("cancel"):
                                raise DownloadCancelled("USER_CANCELLED")
                            continue
                        if attempt >= attempts:
                            # Bury this failure class completely: reset the
                            # cycle and keep retrying until success/cancel.
                            cfg["_force_visitor"] = False
                            cfg["_clients"] = None
                            attempt = 0
                            _job_log(job, f"[{idx}/{len(queue)}] [تنبيه] يوتيوب ما زال يحجب الخادم — نواصل إعادة المحاولة تلقائياً حتى ينجح التحميل")
                            time.sleep(60 if ("rate-limited" in str(item_ex).lower() or "rate limited" in str(item_ex).lower()) else 10)
                            if job.get("cancel"):
                                raise DownloadCancelled("USER_CANCELLED")
                            continue
                        if _nxt is not None and attempt < attempts:
                            cfg["_clients"] = _nxt
                            _job_log(job, f"[{idx}/{len(queue)}] [تنبيه] جدار حماية يوتيوب على العميل الحالي — إعادة المحاولة بعميل تشغيل بديل ({_nxt[0]})")
                            time.sleep(3)
                            if job.get("cancel"):
                                raise DownloadCancelled("USER_CANCELLED")
                            continue
                    elif cfg["_batch"] and not _generic_retry_used and attempt < attempts:
                        _generic_retry_used = True
                        _job_log(job, f"[{idx}/{len(queue)}] [تنبيه] إعادة المحاولة بعد خطأ عابر: {str(item_ex)[:160]}")
                        time.sleep(3)
                        if job.get("cancel"):
                            raise DownloadCancelled("USER_CANCELLED")
                        continue
                    failed += 1
                    _job_log(job, f"[{idx}/{len(queue)}] [خطأ] {str(item_ex)[:220]}")
                    if not cfg["_batch"]:
                        raise
                    break

        if not files:
            raise ValueError(f"فشل تحميل جميع العناصر ({failed} عناصر)")
        if failed:
            _job_log(job, f"[اكتمل جزئياً] نجح {len(queue) - failed} عنصر، فشل {failed} عنصر — سيتم تسليم الناجحات")
        if len(files) == 1:
            job["result_path"] = str(files[0])
            job["download_name"] = files[0].name
        else:
            zip_name = (f"{_safe_dirname(playlist_title)[:40]}.zip" if playlist_title and saw_playlist else "downloads.zip")
            zip_path = _make_zip(files, jobdir / "bundle.zip", jobdir)
            job["result_path"] = str(zip_path)
            job["download_name"] = zip_name
        with _jobs_lock:
            job["state"] = "done"
            job["progress"]["percent"] = 100.0
        _job_log(job, f"[اكتمل] تم تجهيز الملف بنجاح: {job['download_name']}")
        _log_event("jobs_done", meta={"mode": cfg.get("mode"), "quality": cfg.get("quality"),
                                      "turbo": bool(cfg.get("turbo")), "files": len(files),
                                      "bytes": int(sum(_f.stat().st_size for _f in files if _f.exists())),
                                      "partial": bool(failed),
                                      "dur_s": int(time.time() - job.get("created_at", time.time()))})
    except DownloadCancelled:
        with _jobs_lock:
            job["state"] = "cancelled"
        _job_log(job, "[إلغاء] تم إيقاف التحميل وإلغاء العملية")
        shutil.rmtree(jobdir, ignore_errors=True)
    except Exception as exc:
        if job.get("cancel"):
            with _jobs_lock:
                job["state"] = "cancelled"
            _job_log(job, "[إلغاء] تم إيقاف التحميل وإلغاء العملية")
            shutil.rmtree(jobdir, ignore_errors=True)
        else:
            with _jobs_lock:
                job["state"] = "error"
                job["error"] = str(exc)[:300]
            _job_log(job, f"[خطأ] {str(exc)[:260]}")
            _log_event("jobs_error", cat=_err_cat(exc))
            shutil.rmtree(jobdir, ignore_errors=True)
    finally:
        with _jobs_lock:
            job["finished_at"] = time.time()
        _JOB_SLOTS.release()


def _prune_old_jobs():
    now = time.time()
    dirs = []
    with _jobs_lock:
        old = [
            jid for jid, j in _jobs.items()
            if j["state"] in ("done", "error", "cancelled")
            and now - (j.get("finished_at") or j["created_at"]) > 600
        ]
        for jid in old:
            job = _jobs.pop(jid, None)
            if job and job.get("dir"):
                dirs.append(job["dir"])
    # Delete outside the lock: an abandoned job (result never downloaded)
    # otherwise keeps its files on disk until the container restarts.
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


def _cleanup_job(job_id):
    with _jobs_lock:
        job = _jobs.pop(job_id, None)
    if job:
        shutil.rmtree(job.get("dir", ""), ignore_errors=True)


@app.post("/api/download/jobs")
async def create_job(payload: JobRequest, request: Request):
    urls = [u.strip() for u in (payload.urls or []) if u and u.strip()]
    if not urls:
        raise HTTPException(status_code=400, detail="الصق رابط فيديو واحداً على الأقل")
    if len(urls) > MAX_JOB_URLS:
        raise HTTPException(status_code=400, detail=f"الحد الأقصى {MAX_JOB_URLS} روابط في المهمة الواحدة")
    clean_urls = [_validate_url(u) for u in urls]
    if payload.mode not in ("video", "audio"):
        raise HTTPException(status_code=400, detail="Invalid mode")
    if payload.audio_format not in AUDIO_FORMAT_KEYS:
        raise HTTPException(status_code=400, detail="Invalid audio format")
    if payload.fallback not in ("lower", "higher"):
        raise HTTPException(status_code=400, detail="Invalid fallback")
    quality = int(payload.quality or 1080)
    if quality < 100 or quality > 4320:
        raise HTTPException(status_code=400, detail="Invalid quality")
    audio_language = (payload.audio_language or "").strip() or None
    if audio_language is not None and not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]+)?", audio_language):
        audio_language = None
    clip = None
    if payload.clip_start is not None or payload.clip_end is not None:
        if payload.clip_start is None or payload.clip_end is None:
            raise HTTPException(status_code=400, detail="حدّد وقت بداية ونهاية الاقتطاع معاً")
        s_sec, e_sec = int(payload.clip_start), int(payload.clip_end)
        if s_sec < 0 or e_sec <= s_sec:
            raise HTTPException(status_code=400, detail="وقت النهاية يجب أن يكون أكبر من وقت البداية!")
        clip = (s_sec, e_sec)

    _rate_limit(request, "download")
    # Refuse new work instead of corrupting jobs when the ephemeral disk
    # is nearly full (a full disk previously surfaced as opaque failures
    # and could wedge the server). One 250MB file + merge copy fits in
    # the 512MB headroom required here.
    try:
        if shutil.disk_usage(tempfile.gettempdir()).free < 512 * 1024 * 1024:
            raise HTTPException(status_code=503, detail="مساحة تخزين الخادم ممتلئة مؤقتاً — حاول بعد قليل")
    except HTTPException:
        raise
    except Exception:
        pass
    _prune_old_jobs()
    with _jobs_lock:
        active_jobs = sum(1 for j in _jobs.values() if j["state"] == "running")
    if active_jobs >= MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=503, detail="الخادم مشغول بعدد كبير من المهام الآن — حاول بعد قليل")
    job_id = uuid.uuid4().hex
    jobdir = Path(tempfile.mkdtemp(prefix="udl-job-"))
    job = {
        "id": job_id,
        "state": "running",
        "cfg": {
            "urls": clean_urls,
            "mode": payload.mode,
            "quality": quality,
            "audio_format": payload.audio_format,
            "audio_language": audio_language,
            "turbo": bool(payload.turbo),
            "fallback": payload.fallback,
            "clip": clip,
        },
        "dir": str(jobdir),
        "created_at": time.time(),
        "finished_at": None,
        "cancel": False,
        "error": None,
        "result_path": None,
        "download_name": None,
        "is_batch": False,
        "progress": {"percent": None, "downloaded": 0, "total": 0, "speed": "", "eta": "", "item": 0, "total_items": 0},
        "log": [],
    }
    with _jobs_lock:
        _jobs[job_id] = job
    threading.Thread(target=_job_worker, args=(job_id,), daemon=True).start()
    _log_event("jobs_created", meta={"mode": payload.mode, "quality": quality,
                                     "turbo": bool(payload.turbo),
                                     "lang": audio_language or "orig",
                                     "urls": len(clean_urls)})
    return {"job_id": job_id, "state": "queued"}


@app.get("/api/download/jobs/{job_id}")
def job_status(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        return {
            "state": job["state"],
            "progress": dict(job["progress"]),
            "log": list(job["log"]),
            "error": job["error"],
            "download_name": job["download_name"],
            "is_batch": job["is_batch"],
        }


@app.post("/api/download/jobs/{job_id}/cancel")
def job_cancel(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if job["state"] in ("running", "queued"):
            job["cancel"] = True
            return {"state": "cancelling"}
        return {"state": job["state"]}


@app.get("/api/download/jobs/{job_id}/file")
def job_file(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if job["state"] != "done" or not job["result_path"]:
            raise HTTPException(status_code=409, detail=f"Job not ready (state={job['state']})")
        path = Path(job["result_path"])
        name = job["download_name"] or path.name
    if not path.is_file():
        raise HTTPException(status_code=410, detail="File no longer available")
    media_type = "application/zip" if path.suffix.lower() == ".zip" else (mimetypes.guess_type(path.name)[0] or "application/octet-stream")
    return FileResponse(
        path,
        media_type=media_type,
        filename=name,
        background=BackgroundTask(_cleanup_job, job_id),
    )


@app.get("/c1e0c1c570ae0806dfb1.txt")
def hilltop_verify_file():
    # HilltopAds ownership verification file for the Railway domain.
    return PlainTextResponse("c1e0c1c570ae0806dfb190062644b94c35a73b38")


@app.get("/favicon.ico")
@app.get("/apple-touch-icon.png")
def site_icon(request: Request):
    name = "favicon.ico" if request.url.path.endswith(".ico") else "apple-touch-icon.png"
    for base in (STATIC_DIR, BASE):
        p = base / name
        if p.is_file():
            return FileResponse(p, media_type="image/x-icon" if name.endswith(".ico") else "image/png")
    return PlainTextResponse("", status_code=404)


@app.get("/")
def home():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health():
    try:
        disk_free_mb = shutil.disk_usage(tempfile.gettempdir()).free // (1024 * 1024)
    except Exception:
        disk_free_mb = None
    try:
        with socket.create_connection(("127.0.0.1", 4416), timeout=1):
            pot_ok = True
    except Exception:
        pot_ok = False
    return {
        "status": "ok",
        "yt_dlp": yt_dlp.version.__version__,
        "ffmpeg": bool(_find_ffmpeg()),
        "aria2": _aria2c_available(),
        "pot": pot_ok,
        "disk_free_mb": disk_free_mb,
    }


@app.get("/robots.txt")
def robots_txt(request: Request):
    from fastapi.responses import PlainTextResponse
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    body = f"User-agent: *\nAllow: /\n\nSitemap: {base}/sitemap.xml\n"
    return PlainTextResponse(body)


@app.get("/sitemap.xml")
def sitemap_xml(request: Request):
    from fastapi.responses import PlainTextResponse
    import datetime as _dt
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    today = _dt.date.today().isoformat()
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{base}/</loc><lastmod>{today}</lastmod>"
        "<changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
        "</urlset>\n"
    )
    return PlainTextResponse(body, media_type="application/xml")


@app.post("/api/info")
async def info_endpoint(payload: InfoRequest, request: Request):
    _rate_limit(request, "info")
    url = _validate_url(payload.url)
    try:
        data = await asyncio.to_thread(_extract_info_sync, url)
    except HTTPException:
        raise
    except Exception as exc:  # yt-dlp errors carry user-readable messages
        _low = str(exc).lower()
        if _is_bot_error(exc) or "rate-limited" in _low or "rate limited" in _low:
            _log_event("info_fail", cat="bot_wall")
            # Raw yt-dlp text ("Sign in to confirm you're not a bot...") reads
            # like the site itself is broken. Name the real cause instead:
            # YouTube throttles this server's datacenter IP for this link.
            return JSONResponse(status_code=400, content={
                "error": "يوتيوب يحظر طلبات هذا الخادم حالياً لهذا الرابط (حماية ضد البوتات تجاه عناوين مراكز البيانات). "
                         "جرّب رابطاً آخر، أو أعد المحاولة بعد بضع دقائق."})
        _log_event("info_fail", cat=_err_cat(exc))
        return JSONResponse(status_code=400, content={"error": str(exc)[:300]})
    _log_event("info_ok", meta={"type": data.get("type")})
    return data


@app.get("/api/download")
async def download_endpoint(request: Request, url: str = Query(...), format: str = Query("best")):
    _rate_limit(request, "download")
    url = _validate_url(url)
    try:
        filepath = await asyncio.to_thread(_download_sync, url, format)
    except HTTPException:
        raise
    except Exception as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)[:300]})
    media_type = mimetypes.guess_type(filepath.name)[0] or "application/octet-stream"
    return FileResponse(
        filepath,
        media_type=media_type,
        filename=filepath.name,
        background=BackgroundTask(_cleanup, filepath),
    )
