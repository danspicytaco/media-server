"""Private status and advisory webhooks; never writes to a media service."""

import base64
import json
import os
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from media_api import Api, ApiError

HOOK_LIMIT = 32 * 1024
ARR_EVENTS = {
    "Grab": "Grabbed", "Download": "Imported", "ImportComplete": "Import complete",
    "MovieAdded": "Monitoring entry added", "SeriesAdd": "Monitoring entry added",
    "MovieDelete": "Movie removed from Radarr", "SeriesDelete": "Series removed from Sonarr",
    "MovieFileDelete": "Library file removal reported", "EpisodeFileDelete": "Library file removal reported",
    "Health": "Health issue", "HealthRestored": "Health restored", "Test": "Test notification",
}
SEERR_EVENTS = {
    "MEDIA_PENDING": "Request pending", "MEDIA_APPROVED": "Request approved",
    "MEDIA_AUTO_APPROVED": "Request auto-approved", "MEDIA_DECLINED": "Request declined",
    "MEDIA_AUTO_REQUESTED": "Automatically requested",
    "MEDIA_AVAILABLE": "Marked available by Seerr", "MEDIA_FAILED": "Request failed",
    "TEST_NOTIFICATION": "Test notification",
}


def text(value):
    return " ".join(value.split())[:180] if isinstance(value, str) else ""


def usage(path):
    stats = os.statvfs(path)
    return {"available": stats.f_bavail * stats.f_frsize, "total": stats.f_blocks * stats.f_frsize}


def host_memory(path):
    fields = {key: int(value.split()[0]) * 1024 for key, value in
              (line.split(":", 1) for line in path.read_text().splitlines())
              if key in {"MemTotal", "MemAvailable"}}
    return {"total": fields["MemTotal"], "available": fields["MemAvailable"]}


def status(api, media=Path("/data/media"), torrents=Path("/data/torrents"), mem=Path("/host-meminfo")):
    today = datetime.now(timezone.utc).date()
    end = today + timedelta(days=14)

    def arr(service):
        movie = service == "radarr"
        fields = {"includeMovie": "true"} if movie else {"includeSeries": "true", "includeEpisode": "true"}
        queue = api.call(service, "/queue", page=1, pageSize=8, **fields)
        calendar = api.call(service, "/calendar", start=today, end=end,
                            unmonitored="false", **({} if movie else {"includeSeries": "true"}))
        releases = []
        for row in calendar:
            if movie:
                fields = ("digitalRelease", "physicalRelease", "inCinemas")
                dates = sorted(text(row.get(key)) for key in fields
                               if str(today) <= text(row.get(key))[:10] <= str(end))
                title = text(row.get("title"))
            else:
                dates = [text(row.get("airDateUtc"))]
                title = text(f"{(row.get('series') or {}).get('title', '')}: {row.get('title', '')}")
            if dates and dates[0]:
                releases.append({"title": title, "date": dates[0]})
        return {
            "total": queue["totalRecords"],
            "queue": [{"title": text((row.get("movie" if movie else "series") or {}).get("title")
                                     or row.get("title")),
                       "state": text(row.get("trackedDownloadState") or row.get("status"))} for row in queue["records"][:8]],
            "calendar": sorted(releases, key=lambda item: item["date"])[:12],
        }

    def library():
        return [{"title": text(row["NowPlayingItem"].get("Name")),
                 "state": "Paused" if (row.get("PlayState") or {}).get("IsPaused") else
                          ("Transcoding" if row.get("TranscodingInfo") else "Playing")}
                for row in api.call("jellyfin", "/Sessions", activeWithinSeconds=900)
                if row.get("NowPlayingItem")][:8]

    def requests():
        data = api.call("seerr", "/request", take=8, skip=0, filter="all")
        labels = {1: "Pending", 2: "Approved", 3: "Declined", 4: "Failed", 5: "Completed"}
        return [{"title": f"Request #{row['id']}", "state": labels.get(row.get("status"), "Unknown")}
                for row in data["results"][:8]]

    def downloads():
        return [{"title": text(row.get("name")), "state": text(row.get("state")),
                 "progress": round(float(row["progress"]) * 100)}
                for row in api.call("qbittorrent", "/torrents/info", limit=8, sort="added_on", reverse="true")[:8]]

    result = {}
    for name, fetch in {"radarr": lambda: arr("radarr"), "sonarr": lambda: arr("sonarr"),
                        "seerr": requests, "jellyfin": library, "qbittorrent": downloads,
                        "memory": lambda: host_memory(mem), "library": lambda: usage(media),
                        "staging": lambda: usage(torrents)}.items():
        try:
            result[name] = fetch()
        except ApiError as exc:
            result[name] = {"error": str(exc)}
        except (OSError, KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            result[name] = {"error": "measurement or upstream data unavailable"}
    return result


def normalise(source, payload):
    if source in {"radarr", "sonarr"}:
        event = ARR_EVENTS.get(text(payload.get("eventType")))
        item = payload.get("movie" if source == "radarr" else "series") or {}
        name = item.get("title") if isinstance(item, dict) else ""
        if payload.get("isUpgrade") is True and payload.get("eventType") == "Download":
            event = "Upgrade imported"
    elif source == "seerr":
        event = SEERR_EVENTS.get(text(payload.get("notification_type")))
        name = payload.get("subject")
    else:
        event = "Library file removal verified" if payload.get("event") == "verified" else None
        name = payload.get("title")
    if event is None:
        return None
    return {"source": source, "event": event, "title": text(name),
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def make_server(address, api, password, token, domain, read_status=status):
    if not password or not token or password == token or not re.fullmatch(r"[A-Za-z0-9.-]+", domain):
        raise ValueError("set distinct private credentials and a bare SERVER_DOMAIN")
    auth = b"Basic " + base64.b64encode(f"media:{password}".encode())
    token = token.encode()
    events = deque(maxlen=50)
    page = Path(__file__).with_name("media_dashboard.html").read_bytes()
    cached = None
    checked = float("-inf")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *args):
            pass  # do not log inbound headers, payloads or paths

        def send(self, code, body=b"", kind="application/json", challenge=False):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if challenge:
                self.send_header("WWW-Authenticate", 'Basic realm="Media operations", charset="UTF-8"')
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            nonlocal cached, checked
            port = self.server.server_port
            if self.headers.get("Host") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
                return self.send(403)
            if not compare_digest(self.headers.get("Authorization", "").encode(), auth):
                return self.send(401, challenge=True)
            if self.path == "/":
                return self.send(200, page, "text/html; charset=utf-8")
            if self.path != "/api/status":
                return self.send(404)
            if time.monotonic() - checked > 10:
                cached = read_status(api)
                checked = time.monotonic()
            body = {"status": cached, "events": list(reversed(events)),
                    "watch": f"https://jellyfin.{domain}", "request": f"https://{domain}"}
            return self.send(200, json.dumps(body, allow_nan=False).encode())

        def do_POST(self):
            source = self.path.removeprefix("/hooks/")
            if self.path != f"/hooks/{source}" or source not in {"radarr", "sonarr", "seerr", "cleanup"}:
                return self.send(404)
            if source == "cleanup" and self.client_address[0] != "127.0.0.1":
                return self.send(403)
            if not compare_digest(self.headers.get("X-Media-Ops-Token", "").encode(), token):
                return self.send(403)
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0]):
                return self.send(400)
            size = int(lengths[0])
            if size > HOOK_LIMIT:
                return self.send(413)
            try:
                body = self.rfile.read(size)
                payload = json.loads(body) if len(body) == size else None
                if not isinstance(payload, dict):
                    return self.send(400)
            except (ValueError, RecursionError, OSError):
                return self.send(400)
            event = normalise(source, payload)
            if event:
                events.append(event)
            return self.send(204)

    return HTTPServer(address, Handler)


if __name__ == "__main__":
    with make_server(("0.0.0.0", 8780), Api(), os.environ["MEDIA_OPS_PASSWORD"],
                     os.environ["MEDIA_OPS_HOOK_TOKEN"], os.environ["SERVER_DOMAIN"]) as server:
        server.serve_forever()
