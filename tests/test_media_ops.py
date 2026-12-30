import base64
import http.client
import json
import os
import sys
from contextlib import contextmanager
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from media_api import Api, ApiError
from media_cleanup import CleanupError, apply, file_state, inspect, manager_id, related_torrents
from media_dashboard import HOOK_LIMIT, make_server, status


@contextmanager
def running(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    with server:
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=3)


def request(port, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_dashboard_routes_and_bounded_advisory_events():
    calls = []
    def sample(api):
        calls.append(api)
        return {"jellyfin": [{"title": "A film", "state": "Playing"}]}

    server = make_server(("127.0.0.1", 0), object(), "preview", "hook", "demo.invalid", sample)
    with running(server) as port:
        auth = {"Authorization": "Basic " + base64.b64encode(b"media:preview").decode()}
        hook = {"X-Media-Ops-Token": "hook"}
        assert request(port, "GET", "/api/status")[0] == 401
        assert request(port, "GET", "/api/status", headers={**auth, "Host": "foreign.invalid"})[0] == 403
        code, page = request(port, "GET", "/", headers=auth)
        assert code == 200 and b"Media operations" in page
        assert request(port, "POST", "/hooks/radarr", b"{}", auth)[0] == 403
        assert request(port, "POST", "/hooks/unknown", b"{}", hook)[0] == 404
        assert request(port, "POST", "/hooks/radarr", b"[1]", hook)[0] == 400
        assert request(port, "POST", "/hooks/radarr", b" " * (HOOK_LIMIT + 1), hook)[0] == 413
        assert request(port, "POST", "/hooks/radarr", b'{"eventType":"unknown"}', hook)[0] == 204
        assert calls == []
        for i in range(51):
            body = json.dumps({"eventType": "Download", "movie": {"title": f"Film {i}"}, "secret": "not stored"})
            assert request(port, "POST", "/hooks/radarr", body, hook)[0] == 204
        assert request(port, "POST", "/hooks/seerr", b'{"notification_type":"MEDIA_AVAILABLE","subject":"<b>A title</b>"}', hook)[0] == 204
        code, body = request(port, "GET", "/api/status", headers=auth)
        payload = json.loads(body)
        assert code == 200 and len(payload["events"]) == 50
        assert payload["events"][0]["event"] == "Marked available by Seerr"
        assert payload["events"][0]["title"] == "<b>A title</b>"
        assert payload["events"][-1]["title"] == "Film 2" and b"not stored" not in body
        assert payload["watch"] == "https://jellyfin.demo.invalid"
        assert request(port, "GET", "/api/status", headers=auth)[0] == 200 and len(calls) == 1


@pytest.mark.parametrize("login_status", [200, 204])
def test_live_status_with_fixture_http_apis(monkeypatch, tmp_path, login_status):
    visits = []
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    replies = {"/radarr/queue": {"records": [{"movie": {"title": "Importing film"},
                                             "trackedDownloadState": "importing"}], "totalRecords": 1},
               "/radarr/calendar": [{"title": "Upcoming film", "digitalRelease": "2010-01-01",
                                     "physicalRelease": tomorrow}],
               "/sonarr/queue": {"records": [], "totalRecords": 0}, "/sonarr/calendar": [],
               "/jellyfin/Sessions": [{"NowPlayingItem": {"Name": "A film"}, "TranscodingInfo": {"Codec": "h264"}}],
               "/qbt/torrents/info": [{"name": "Fixture download", "state": "downloading", "progress": .5}]}

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.path == "/qbt/auth/login"
            assert parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()) == {"username": ["fixture"], "password": ["fixture"]}
            visits.append(self.path)
            self.send_response(login_status)
            cookie = "QBT_SID_8080" if login_status == 204 else "SID"
            self.send_header("Set-Cookie", f"{cookie}=dummy; Path=/")
            self.end_headers()
            if login_status == 200:
                self.wfile.write(b"Ok.")

        def do_GET(self):
            path = urlsplit(self.path).path
            visits.append(path)
            if path.startswith("/qbt/"):
                assert self.headers["Cookie"] in {"QBT_SID_8080=dummy", "SID=dummy"}
            elif path.startswith("/jellyfin/"):
                assert self.headers["Authorization"] == 'MediaBrowser Token="fixture"'
            else:
                assert self.headers["X-Api-Key"] == "fixture"
            if path in {"/seerr/request", "/seerr/redirect"}:
                self.send_response(503 if path.endswith("request") else 302)
                self.send_header("Location", "/must-not-visit")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(replies[path]).encode())

    with running(HTTPServer(("127.0.0.1", 0), Upstream)) as port:
        url = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("FAKE_KEY", "fixture")
        monkeypatch.setenv("QBITTORRENT_USERNAME", "fixture")
        names = {"radarr": "radarr", "sonarr": "sonarr", "jellyfin": "jellyfin", "seerr": "seerr", "qbittorrent": "qbt"}
        api = Api({service: (url, f"/{slug}", "FAKE_KEY") for service, slug in names.items()})
        mem = tmp_path / "meminfo"
        mem.write_text("MemTotal: 2000 kB\nMemAvailable: 500 kB\n")
        data = status(api, tmp_path, tmp_path, mem)
        assert data["memory"] == {"total": 2_048_000, "available": 512_000}
        assert data["radarr"]["calendar"] == [{"title": "Upcoming film", "date": tomorrow}]
        assert data["jellyfin"][0]["state"] == "Transcoding"
        assert data["seerr"] == {"error": "HTTP 503"}
        assert data["qbittorrent"][0]["progress"] == 50
        assert api.call("qbittorrent", "/torrents/info") and visits.count("/qbt/auth/login") == 1
        with pytest.raises(ApiError, match="HTTP 302"):
            api.call("seerr", "/redirect")
        with pytest.raises(ApiError, match="read-only"):
            api.call("qbittorrent", "/torrents/delete", method="POST")
        assert "/must-not-visit" not in visits and "/qbt/torrents/delete" not in visits


class Manager:
    def __init__(self, root):
        self.file = root / "Fixture" / "video.mkv"
        self.file.parent.mkdir()
        self.file.write_bytes(b"test video")
        self.file_path = "/data/media/Fixture/video.mkv"
        self.target = {"id": 4, "title": "Fixture", "year": 2000, "monitored": False,
                       "path": "/data/media/Fixture", "tmdbId": 123, "tvdbId": 456}
        self.file_row = {"id": 9, "movieId": 4, "seriesId": 4, "path": self.file_path}
        self.episodes = [{"id": 3, "seasonNumber": 2, "episodeNumber": 1, "episodeFileId": 9, "monitored": False}]
        self.sessions = []
        self.hash = "ab" * 20
        self.writes = []
        self.delete_works = True

    def call(self, service, path, method="GET", **query):
        if method != "GET":
            self.writes.append((service, path, method))
            if self.delete_works:
                self.file.unlink()
                self.file_row = None
                for row in self.episodes:
                    row["episodeFileId"] = 0
            return None
        if path in {"/movie", "/series"}:
            return [self.target]
        if path in {"/movie/4", "/series/4"}:
            return self.target
        if path in {"/moviefile", "/episodefile"}:
            return [self.file_row] if self.file_row else []
        if path == "/episode":
            return self.episodes
        if path.startswith("/history/"):
            return [{"episodeId": 3, "downloadId": self.hash.upper()}, {"episodeId": 5, "downloadId": "dd" * 20}]
        if path == "/torrents/info":
            assert self.hash in query["hashes"]
            return [{"hash": self.hash, "name": "Fixture staging", "state": "uploading"}]
        if path == "/Sessions":
            return self.sessions
        raise AssertionError((service, path, query))


def test_preview_and_exact_movie_apply(tmp_path):
    api = Manager(tmp_path)
    args = SimpleNamespace(kind="movie", id=manager_id(api, "movie", 123))
    with pytest.raises(CleanupError, match="no unique"):
        manager_id(api, "movie", 999)
    preview = inspect(api, args, tmp_path)
    assert preview["files"][0]["allocated_bytes"] == api.file.stat().st_blocks * 512
    assert related_torrents(api, args, preview)["jobs"][0]["hash"] == api.hash
    assert not api.writes and api.file.is_file()
    with pytest.raises(CleanupError, match="cancelled"):
        apply(api, args, tmp_path, preview, lambda _: "wrong")
    result = apply(api, args, tmp_path, preview, lambda _: "DELETE radarr:moviefile:9")
    assert api.writes == [("radarr", "/moviefile/9", "DELETE")]
    assert result["removed"] == str(api.file) and not api.file.exists()
    assert inspect(api, args, tmp_path)["title"] == "Fixture"


def test_episode_apply_refuses_shared_or_playing_then_keeps_other_episode(tmp_path):
    api = Manager(tmp_path)
    other = {"id": 5, "seasonNumber": 2, "episodeNumber": 2, "episodeFileId": 9, "monitored": True}
    api.episodes.append(other)
    args = SimpleNamespace(kind="tv", id=4, season=2, episode=1)
    confirm = lambda _: "DELETE sonarr:episodefile:9"
    season = SimpleNamespace(kind="tv", id=4, season=2, episode=None)
    assert len(inspect(api, season, tmp_path)["episodes"]) == 2
    with pytest.raises(CleanupError, match="preview-only"):
        apply(api, season, tmp_path, inspect(api, season, tmp_path), confirm)
    with pytest.raises(CleanupError, match="shared"):
        apply(api, args, tmp_path, inspect(api, args, tmp_path), confirm)
    other["episodeFileId"] = 0
    api.sessions = [{"NowPlayingItem": {"Name": "Fixture"}}]
    with pytest.raises(CleanupError, match="stop Jellyfin"):
        apply(api, args, tmp_path, inspect(api, args, tmp_path), confirm)
    api.sessions = []
    preview = inspect(api, args, tmp_path)
    assert related_torrents(api, args, preview)["jobs"][0]["state"] == "uploading"
    assert not api.writes
    apply(api, args, tmp_path, preview, confirm)
    assert other["monitored"] is True and other in api.episodes
    assert api.writes == [("sonarr", "/episodefile/9", "DELETE")]


def test_refuses_scope_drift_links_and_unverified_deletion(tmp_path):
    api = Manager(tmp_path)
    args = SimpleNamespace(kind="movie", id=4)
    confirm = lambda _: "DELETE radarr:moviefile:9"
    preview = inspect(api, args, tmp_path)
    api.file.write_bytes(b"replacement")
    with pytest.raises(CleanupError, match="changed after preview"):
        apply(api, args, tmp_path, preview, confirm)
    api.target["monitored"] = True
    with pytest.raises(CleanupError, match="unmonitor"):
        apply(api, args, tmp_path, inspect(api, args, tmp_path), confirm)
    api.target["monitored"] = False
    alias = tmp_path / "hardlink"
    os.link(api.file, alias)
    with pytest.raises(CleanupError, match="hardlinks"):
        apply(api, args, tmp_path, inspect(api, args, tmp_path), confirm)
    alias.unlink()
    alias.symlink_to(api.file)
    with pytest.raises(CleanupError, match="link"):
        file_state(tmp_path, "/data/media/hardlink")
    with pytest.raises(CleanupError, match="outside"):
        file_state(tmp_path, "/data/torrents/video.mkv")
    assert not api.writes
    api.delete_works = False
    with pytest.raises(CleanupError, match="outcome unverified"):
        apply(api, args, tmp_path, inspect(api, args, tmp_path), confirm)
    assert api.writes == [("radarr", "/moviefile/9", "DELETE")] and api.file.exists()


def test_rejected_qbittorrent_login_is_not_repeated(monkeypatch):
    monkeypatch.setenv("FAKE_KEY", "fixture")
    monkeypatch.setenv("QBITTORRENT_USERNAME", "fixture")
    api = Api({"qbittorrent": ("http://unused.invalid", "/api/v2", "FAKE_KEY")})
    attempts = []

    def reject(*args):
        attempts.append(args[2])
        raise ApiError("HTTP 401")

    monkeypatch.setattr(api, "_send", reject)
    with pytest.raises(ApiError, match="HTTP 401"):
        api.call("qbittorrent", "/torrents/info")
    with pytest.raises(ApiError, match="login rejected"):
        api.call("qbittorrent", "/torrents/info")
    assert attempts == ["POST"]
