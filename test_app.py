from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from main import app

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "yt_dlp" in body
    assert "ffmpeg" in body
    assert "aria2" in body


def test_home_page():
    r = client.get("/")
    assert r.status_code == 200
    assert "محمّل الفيديوهات" in r.text


def test_localhost_rejected():
    r = client.post("/api/info", json={"url": "http://127.0.0.1:8765/health"})
    assert r.status_code == 400


def test_bad_scheme_rejected():
    r = client.post("/api/info", json={"url": "file:///etc/passwd"})
    assert r.status_code == 400


def test_audio_format_opts():
    fmt, pps = main._audio_format_opts("m4a")
    assert fmt == "ba[ext=m4a]/ba/ba/b"
    assert pps is None
    fmt, pps = main._audio_format_opts("mp3-320")
    assert pps[0]["preferredcodec"] == "mp3"
    assert pps[0]["preferredquality"] == "320"
    fmt, pps = main._audio_format_opts("opus")
    assert "opus" in fmt
    fmt, pps = main._audio_format_opts("flac")
    assert pps[0]["preferredcodec"] == "flac"
    fmt, pps = main._audio_format_opts("wav")
    assert pps[0]["preferredcodec"] == "wav"


def test_video_format_opts():
    fmt, sort = main._video_format_opts(1080, False, "lower")
    # AVC1-MP4-first chain (reliable from datacenter IPs), capped at target.
    assert fmt.startswith("bestvideo[ext=mp4][vcodec^=avc1][protocol!=m3u8_native]+bestaudio[ext=m4a]")
    assert fmt.endswith("/bestvideo*+bestaudio/best")
    assert sort == ["res:1080"]
    fmt, sort = main._video_format_opts(720, True, "higher")
    assert sort is None
    assert "height<=735" in fmt  # 720 + 15 window
    assert fmt.endswith("/best")


def test_job_validation():
    # clip end must exceed start
    r = client.post("/api/download/jobs", json={
        "urls": ["https://example.com/video"],
        "mode": "video", "quality": 720,
        "clip_start": 10, "clip_end": 10,
    })
    assert r.status_code == 400
    # unknown audio format
    r = client.post("/api/download/jobs", json={
        "urls": ["https://example.com/video"],
        "mode": "audio", "audio_format": "bogus",
    })
    assert r.status_code == 400
    # local/private addresses rejected like every other endpoint
    r = client.post("/api/download/jobs", json={
        "urls": ["http://127.0.0.1:8765/health"],
    })
    assert r.status_code == 400


class _FakeYDL:
    payload = {}

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        # Playlist sampling recursively extracts entry URLs: answer those
        # with a plain video so the fake cannot recurse forever.
        if self.payload.get("_type") == "playlist" and "playlist" not in url:
            return {
                "title": "entry", "duration": 30,
                "formats": [{
                    "format_id": "e1", "ext": "mp4", "width": 640, "height": 360,
                    "vcodec": "avc", "acodec": "aac", "url": "https://cdn.example.com/e.mp4",
                }],
            }
        return dict(self.payload)


def test_info_playlist_shape():
    _FakeYDL.payload = {
        "_type": "playlist",
        "title": "قائمة تجريبية",
        "playlist_count": 3,
        "entries": [
            {"title": f"فيديو {i}", "duration": 60 * i, "url": f"https://example.com/watch?v={i}"}
            for i in range(1, 4)
        ],
    }
    with patch.object(main.yt_dlp, "YoutubeDL", _FakeYDL):
        data = main._extract_info_sync("https://example.com/playlist?list=x")
    assert data["type"] == "playlist"
    assert data["playlist_count"] == 3
    assert len(data["entries"]) == 3
    assert data["formats"] == []


def test_info_single_max_height():
    _FakeYDL.payload = {
        "title": "فيديو مفرد",
        "duration": 120,
        "formats": [
            {"format_id": "1", "ext": "mp4", "width": 1920, "height": 1080,
             "vcodec": "avc", "acodec": "aac", "url": "https://cdn.example.com/a.mp4"},
            {"format_id": "2", "ext": "mp4", "width": 1280, "height": 720,
             "vcodec": "avc", "acodec": "aac", "url": "https://cdn.example.com/b.mp4"},
        ],
    }
    with patch.object(main.yt_dlp, "YoutubeDL", _FakeYDL):
        data = main._extract_info_sync("https://example.com/watch?v=1")
    assert data["type"] == "video"
    assert data["max_height"] == 1080
    assert data["available_heights"] == [1080, 720]


def test_no_oversized_filesize_override():
    # Regression guard: clip/separate paths used to allow 1.5GB files,
    # which fills the small web container's disk and kills the server.
    src = main.Path(main.__file__).read_text(encoding="utf-8")
    assert "1_500_000_000" not in src
    assert '"max_filesize": MAX_FILESIZE' in src
    assert 'raw_opts["max_filesize"] = MAX_FILESIZE' in src


def test_yt_proxy_env_applied():
    import os
    with patch.dict(os.environ, {"YT_PROXY": "socks5://user:pass@127.0.0.1:1080"}):
        opts = main._ydl_opts()
    assert opts.get("proxy") == "socks5://user:pass@127.0.0.1:1080"


def test_bot_error_message_is_friendly():
    def _raise(url):
        raise RuntimeError("ERROR: [youtube] x: Sign in to confirm you're not a bot")

    with patch.object(main, "_extract_info_sync", _raise):
        r = client.post("/api/info", json={"url": "https://www.youtube.com/watch?v=x"})
    assert r.status_code == 400
    err = r.json()["error"]
    assert "يوتيوب" in err
    assert "Sign in to confirm" not in err


def test_hostname_resolving_private_rejected():
    # A public-looking name that resolves to a private address must be
    # rejected too, not only literal IPs.
    fake = [(None, None, None, None, ("10.0.0.5", 0))]
    with patch.object(main.socket, "getaddrinfo", return_value=fake):
        r = client.post("/api/info", json={"url": "http://internal.example.com/video"})
    assert r.status_code == 400


def test_security_headers():
    r = client.get("/health")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "Strict-Transport-Security" in r.headers


def test_head_home():
    r = client.head("/")
    assert r.status_code == 200


def test_prune_removes_job_dir():
    import tempfile
    import time
    from pathlib import Path

    d = Path(tempfile.mkdtemp(prefix="udl-prune-test-"))
    (d / "result.bin").write_bytes(b"x")
    jid = "test-prune-job"
    with main._jobs_lock:
        main._jobs[jid] = {
            "id": jid, "state": "done", "dir": str(d),
            "created_at": time.time() - 3600, "finished_at": time.time() - 3600,
        }
    main._prune_old_jobs()
    assert jid not in main._jobs
    assert not d.exists()
