"""Small, bounded clients for the existing media stack."""

import json
import os
from http.client import HTTPException
from http.cookiejar import CookieJar
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPRedirectHandler, HTTPCookieProcessor, ProxyHandler, Request, build_opener,
)

SERVICES = {
    "radarr": ("http://radarr:7878", "/api/v3", "RADARR_API_KEY"),
    "sonarr": ("http://sonarr:8989", "/api/v3", "SONARR_API_KEY"),
    "jellyfin": ("http://jellyfin:8096", "", "JELLYFIN_API_KEY"),
    "seerr": ("http://seerr:5055", "/api/v1", "SEERR_API_KEY"),
    "qbittorrent": ("http://qbittorrent:8080", "/api/v2", "QBITTORRENT_PASSWORD"),
}
MAX_RESPONSE = 2 * 1024 * 1024


class ApiError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Api:
    def __init__(self, services=SERVICES):
        self.services = services
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.qbt = build_opener(ProxyHandler({}), NoRedirect(), HTTPCookieProcessor(CookieJar()))
        self.qbt_ready = False
        self.qbt_login_error = None

    def _send(self, opener, url, method, headers, data=None):
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with opener.open(request, timeout=2) as response:
                status = response.status
                body = response.read(MAX_RESPONSE + 1)
        except (OSError, URLError, ValueError, HTTPException) as exc:
            raise ApiError(f"HTTP {exc.code}" if hasattr(exc, "code") else "connection failed") from None
        if len(body) > MAX_RESPONSE:
            raise ApiError("response exceeds limit")
        return status, body

    def call(self, service, path, method="GET", **query):
        base, prefix, key_name = self.services[service]
        key = os.getenv(key_name)
        if not key:
            raise ApiError(f"{key_name} not configured")
        url = base + prefix + path + ("?" + urlencode(query, doseq=True) if query else "")
        if service == "qbittorrent":
            if method != "GET":
                raise ApiError("qBittorrent data access is read-only")
            headers = {"Referer": base + "/"}
            if not self.qbt_ready:
                if self.qbt_login_error:
                    raise ApiError(self.qbt_login_error)
                user = os.getenv("QBITTORRENT_USERNAME")
                if not user:
                    raise ApiError("QBITTORRENT_USERNAME not configured")
                login = urlencode({"username": user, "password": key}).encode()
                try:
                    status, result = self._send(self.qbt, base + prefix + "/auth/login", "POST", headers, login)
                except ApiError as exc:
                    if str(exc) in {"HTTP 401", "HTTP 403"}:
                        self.qbt_login_error = "qBittorrent login rejected; check credentials and recreate media-ops"
                    raise
                if status != 204 and result.strip() != b"Ok.":
                    self.qbt_login_error = "qBittorrent login rejected; check credentials and recreate media-ops"
                    raise ApiError(self.qbt_login_error)
                self.qbt_ready = True
            try:
                _, body = self._send(self.qbt, url, method, headers)
            except ApiError as exc:
                if str(exc) in {"HTTP 401", "HTTP 403"}:
                    self.qbt_ready = False  # reauthenticate on the next poll
                raise
        else:
            headers = {"X-Api-Key": key}
            if service == "jellyfin":
                headers = {"Authorization": f'MediaBrowser Token="{key}"'}
            _, body = self._send(self.opener, url, method, headers)
        try:
            return json.loads(body) if body else None
        except (ValueError, RecursionError):
            raise ApiError("invalid JSON from upstream") from None
