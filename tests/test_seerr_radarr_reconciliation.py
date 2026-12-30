import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "init-services.sh"


@pytest.mark.parametrize("case", ["duplicate", "different_host", "readback_failed"])
def test_reconcile_seerr_radarr(tmp_path, case):
    script = tmp_path / "scripts" / SCRIPT_PATH.name
    script.parent.mkdir()
    script.write_bytes(SCRIPT_PATH.read_bytes())
    settings = {
        "hostname": "radarr", "port": 7878, "is4k": False,
        "activeDirectory": "/data/media/movies", "syncEnabled": True,
    }
    entries = [
        {**settings, "id": 0, "isDefault": False},
        {**settings, "id": 1, "isDefault": True},
    ]
    if case == "different_host":
        entries[0]["hostname"] = "other-radarr"
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def dispatch(self):
            path = self.path.removeprefix("/api/v1/")
            calls.append((self.command, path))
            if path != "status":
                expected = ("XSRF-TOKEN=test-csrf" if path == "auth/jellyfin" else "sid=test-session")
                if expected not in self.headers.get("Cookie", ""):
                    return self.send_error(401)
            if self.command != "GET" and self.headers.get("X-XSRF-TOKEN") != "test-csrf":
                return self.send_error(403)
            if path == "auth/jellyfin":
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if body != {"username": "test-user", "password": "test-password"}:
                    return self.send_error(401)
            elif self.command == "DELETE" and path == "settings/radarr/0":
                if case != "readback_failed":
                    entries.pop(0)
            self.send_response(200)
            if path == "status":
                self.send_header("Set-Cookie", "XSRF-TOKEN=test-csrf; Path=/")
            if path == "auth/jellyfin":
                self.send_header("Set-Cookie", "sid=test-session; Path=/")
            self.end_headers()
            self.wfile.write(json.dumps(entries if path in {"settings/radarr", "service/radarr"} else {}).encode())

        do_GET = do_POST = do_DELETE = dispatch

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def run():
        return subprocess.run(
            ["bash", "-c", 'source "$1"; reconcile_seerr_radarr "$2" 1 0', "bash", str(script),
             f"http://127.0.0.1:{server.server_port}"],
            env={**os.environ, "JELLYFIN_USERNAME": "test-user", "JELLYFIN_PASSWORD": "test-password"},
            text=True, capture_output=True, timeout=10,
        )

    try:
        result = run()
        if case == "duplicate":
            assert result.returncode == 0, result.stderr
            assert [entry["id"] for entry in entries] == [1]
            again = run()
            assert again.returncode == 0, again.stderr
            assert calls.count(("DELETE", "settings/radarr/0")) == 1
            assert calls.count(("POST", "settings/jobs/radarr-scan/run")) == 1
        else:
            assert result.returncode != 0
            assert ("POST", "settings/jobs/radarr-scan/run") not in calls
            assert (("DELETE", "settings/radarr/0") in calls) == (case == "readback_failed")
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
