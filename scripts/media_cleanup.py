"""Preview exact library files and related torrent jobs. Never remove torrents."""

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from urllib.request import Request

from media_api import Api, ApiError

LIBRARY = Path("/data/media")
QB_HASH = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")


class CleanupError(RuntimeError):
    pass


def file_state(root, value):
    api_path = Path(value)
    if ".." in api_path.parts:
        raise CleanupError("path traversal in manager file path")
    try:
        relative = api_path.relative_to(LIBRARY)
    except ValueError:
        raise CleanupError("manager file path is outside /data/media") from None
    path = root / relative
    if not relative.parts or path.resolve() != path:
        raise CleanupError("manager file path is a link or is not a library file")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    if not stat.S_ISREG(info.st_mode):
        raise CleanupError("manager path is not a regular file")
    return path, info


def inspect(api, args, root):
    movie = args.kind == "movie"
    service, entity, resource = ("radarr", "movie", "moviefile") if movie else ("sonarr", "series", "episodefile")
    item = api.call(service, f"/{entity}/{args.id}")
    if item["id"] != args.id:
        raise CleanupError("manager returned a different ID")
    rows = api.call(service, f"/{resource}", **{f"{entity}Id": args.id})
    episodes = []
    owners = {}
    if not movie:
        all_episodes = api.call(service, "/episode", seriesId=args.id)
        for row in all_episodes:
            if row.get("episodeFileId"):
                owners.setdefault(row["episodeFileId"], []).append(row["id"])
        episodes = [row for row in all_episodes if row["seasonNumber"] == args.season
                    and (args.episode is None or row["episodeNumber"] == args.episode)]
        if not episodes or (args.episode is not None and len(episodes) != 1):
            raise CleanupError("no unique episode or nonempty season matches that scope")
        selected = {row["episodeFileId"] for row in episodes if row.get("episodeFileId")}
        rows = [row for row in rows if row["id"] in selected]
        if {row["id"] for row in rows} != selected:
            raise CleanupError("episode-to-file mapping is incomplete")
    files = []
    for row in rows:
        if row[f"{entity}Id"] != args.id or not Path(row["path"]).is_relative_to(item["path"]):
            raise CleanupError("manager file does not belong to the requested title")
        path, info = file_state(root, row["path"])
        fingerprint = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                       info.st_nlink) if info else None
        files.append({"id": row["id"], "path": str(path), "identity": fingerprint,
                      "allocated_bytes": info.st_blocks * 512 if info else None,
                      "episode_ids": sorted(owners.get(row["id"], []))})
    return {"service": service, "resource": resource, "id": item["id"], "title": item["title"],
            "external_id": item.get("tmdbId" if movie else "tvdbId"),
            "year": item.get("year"), "monitored": item["monitored"],
            "episodes": [{"id": row["id"], "season": row["seasonNumber"], "episode": row["episodeNumber"],
                          "monitored": row["monitored"]} for row in episodes],
            "files": sorted(files, key=lambda row: row["id"])}


def related_torrents(api, args, plan):
    if args.kind == "movie":
        history = api.call("radarr", "/history/movie", movieId=args.id)
    else:
        history = api.call("sonarr", "/history/series", seriesId=args.id, seasonNumber=args.season)
        episode_ids = {row["id"] for row in plan["episodes"]}
        history = [row for row in history if row.get("episodeId") in episode_ids]
    hashes = sorted({row["downloadId"].lower() for row in history
                     if isinstance(row.get("downloadId"), str) and QB_HASH.fullmatch(row["downloadId"])})
    if not hashes:
        return {"note": "No usable torrent hashes in manager history; unmatched jobs may still exist.", "jobs": []}
    jobs = []
    for start in range(0, min(len(hashes), 100), 25):
        part = hashes[start:start + 25]
        for row in api.call("qbittorrent", "/torrents/info", hashes="|".join(part)):
            if row["hash"].lower() in part:
                jobs.append({key: row.get(key) for key in ("hash", "name", "state", "content_path", "size")})
    return {"note": "History matches only (up to 100 hashes), not verified copies; kept even on apply.", "jobs": jobs}


def manager_id(api, kind, external_id):
    service, path, field = ("radarr", "/movie", "tmdbId") if kind == "movie" else ("sonarr", "/series", "tvdbId")
    rows = api.call(service, path, **{field: external_id})
    if len(rows) != 1 or rows[0].get(field) != external_id or type(rows[0].get("id")) is not int or rows[0]["id"] < 1:
        raise CleanupError("no unique managed title matches that external ID")
    return rows[0]["id"]


def eligible(args, plan):
    if args.kind == "tv" and args.episode is None:
        raise CleanupError("season cleanup is preview-only; apply to a single episode")
    if len(plan["files"]) != 1 or not plan["files"][0]["identity"]:
        raise CleanupError("apply requires exactly one existing file")
    file = plan["files"][0]
    if file["identity"][-1] != 1:
        raise CleanupError("file has multiple hardlinks")
    if args.kind == "tv":
        if file["episode_ids"] != [plan["episodes"][0]["id"]]:
            raise CleanupError("file is shared with another episode")
        monitored = plan["episodes"][0]["monitored"]
    else:
        monitored = plan["monitored"]
    if monitored is not False:
        raise CleanupError("unmonitor the exact item in Radarr/Sonarr before applying")
    return file


def apply(api, args, root, plan, confirm):
    file = eligible(args, plan)
    acknowledgement = f"DELETE {plan['service']}:{plan['resource']}:{file['id']}"
    if confirm(f"Type {acknowledgement} to remove the library file: ") != acknowledgement:
        raise CleanupError("cancelled; no request sent")
    sessions = api.call("jellyfin", "/Sessions")
    if not isinstance(sessions, list) or any(row.get("NowPlayingItem") for row in sessions):
        raise CleanupError("stop Jellyfin playback before applying")
    current = inspect(api, args, root)
    if current != plan:
        raise CleanupError("the manager or file changed after preview; run again")
    service = plan["service"]
    path = Path(file["path"])
    if root.stat().st_dev != file["identity"][0]:
        raise CleanupError("file is on a nested filesystem, not the library filesystem")
    mount = os.statvfs(root)
    before = mount.f_bavail * mount.f_frsize
    try:
        api.call(service, f"/{plan['resource']}/{file['id']}", method="DELETE")
        after = inspect(api, args, root)
        try:
            path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise CleanupError("file is still present")
        if any(row["id"] == file["id"] for row in after["files"]):
            raise CleanupError("file or manager mapping is still present")
    except (ApiError, CleanupError, OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise CleanupError(f"delete outcome unverified ({exc}); inspect both apps before any retry") from None
    try:
        mount = os.statvfs(root)
        delta = mount.f_bavail * mount.f_frsize - before
    except OSError:
        delta = None
    return {"removed": str(path), "library_available_delta_bytes": delta,
            "note": "Torrent jobs and requests were left alone. Recycling and concurrent writes can affect free space."}


def publish(api, plan):
    token = os.getenv("MEDIA_OPS_HOOK_TOKEN")
    if not token:
        return
    body = json.dumps({"event": "verified", "title": plan["title"]}).encode()
    request = Request("http://127.0.0.1:8780/hooks/cleanup", data=body,
                      headers={"X-Media-Ops-Token": token, "Content-Type": "application/json"})
    try:
        with api.opener.open(request, timeout=2):
            pass
    except OSError:
        print("File removal verified, but the dashboard event was not delivered.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_subparsers(dest="kind", required=True)
    for kind in ("movie", "tv"):
        target = targets.add_parser(kind)
        target.add_argument("id", type=int, help="manager ID, or exact external ID with --external-id")
        target.add_argument("--external-id", action="store_true", help="interpret ID as TMDb (movie) or TVDb (TV)")
        target.add_argument("--apply", action="store_true", help="remove one pre-unmonitored library file")
        if kind == "tv":
            target.add_argument("--season", type=int, required=True)
            target.add_argument("--episode", type=int)
    args = parser.parse_args()
    if args.id < 1 or (args.kind == "tv" and (args.season < 0 or (args.episode is not None and args.episode < 1))):
        parser.error("invalid ID, season or episode")
    try:
        if args.apply and (not sys.stdin.isatty() or os.geteuid() == 0):
            raise CleanupError("apply requires an interactive, non-root session with a read-only library mount")
        root = LIBRARY.resolve(strict=True)
        if args.apply and not os.statvfs(root).f_flag & os.ST_RDONLY:
            raise CleanupError("apply requires a read-only library mount")
        api = Api()
        external_id = args.id if args.external_id else None
        if external_id is not None:
            args.id = manager_id(api, args.kind, external_id)
        plan = inspect(api, args, root)
        if external_id is not None and plan["external_id"] != external_id:
            raise CleanupError("manager identity changed after lookup")
        try:
            torrents = related_torrents(api, args, plan)
        except (ApiError, KeyError, ValueError, TypeError, AttributeError) as exc:
            torrents = {"error": str(exc), "note": "Torrent matches unknown; no torrent operation will be attempted."}
        print(json.dumps({**plan, "mode": "apply" if args.apply else "preview", "related_torrents": torrents},
                         indent=2), flush=True)
        if args.apply:
            print(json.dumps(apply(api, args, root, plan, input), indent=2), flush=True)
            publish(api, plan)
    except (CleanupError, ApiError, OSError, ValueError, KeyError, TypeError, AttributeError, EOFError) as exc:
        print(f"Cleanup: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
