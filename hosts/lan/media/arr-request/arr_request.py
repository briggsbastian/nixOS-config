"""arr-request: a narrow "request a movie / show" API in front of Radarr and Sonarr.

Runs on media (see ../arr-request.nix). Radarr/Sonarr API keys are full admin
(delete the library, change download clients...), so they stay on this box;
callers (the desktop's `arr` command, used by the mc-claude bridge) get only:

  GET  /search?kind=movie|tv&q=<title>   top matches, and whether we have them
  POST /add    {"kind": ..., "id": <tmdbId|tvdbId>}
               adds it with the house profile + root folder and starts a search
  GET  /status?kind=...&id=...           in library? downloaded? progress
  GET  /queue                            what's downloading right now

Nothing here can remove or change existing items. Adds are capped per day.
Every add is logged to the journal (so it lands in Elastic).
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CREDS = os.environ["CREDENTIALS_DIRECTORY"]
PORT = int(os.environ.get("ARR_REQUEST_PORT", "9421"))
MAX_ADDS_PER_DAY = int(os.environ.get("ARR_REQUEST_MAX_ADDS", "25"))

APPS = {
    "movie": {"url": "http://127.0.0.1:7878", "key": "radarr_api_key",
              "profile": os.environ.get("ARR_REQUEST_RADARR_PROFILE", "HD Bluray + WEB"),
              "lookup": "/api/v3/movie/lookup", "items": "/api/v3/movie", "idf": "tmdbId"},
    "tv": {"url": "http://127.0.0.1:8989", "key": "sonarr_api_key",
           "profile": os.environ.get("ARR_REQUEST_SONARR_PROFILE", "WEB-1080p"),
           "lookup": "/api/v3/series/lookup", "items": "/api/v3/series", "idf": "tvdbId"},
}
for a in APPS.values():
    with open(os.path.join(CREDS, a["key"])) as f:
        a["apikey"] = f.read().strip()

adds = []  # timestamps of adds in the last day


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def api(kind, path, body=None, method=None):
    a = APPS[kind]
    req = urllib.request.Request(a["url"] + path, method=method or ("POST" if body is not None else "GET"),
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-Api-Key": a["apikey"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def short(kind, x):
    """The fields a caller needs, from a lookup result or a library item."""
    out = {"kind": kind, "id": x.get(APPS[kind]["idf"]), "title": x.get("title"), "year": x.get("year"),
           "in_library": bool(x.get("id")), "overview": (x.get("overview") or "")[:200]}
    if kind == "movie":
        out["downloaded"] = bool(x.get("hasFile"))
        out["released"] = x.get("status") == "released"
    else:
        st = x.get("statistics") or {}
        out["seasons"] = len([s for s in x.get("seasons", []) if s.get("seasonNumber")])
        if out["in_library"]:
            out["episodes"] = f"{st.get('episodeFileCount', 0)}/{st.get('episodeCount', 0)} downloaded"
        out["ended"] = x.get("ended")
    return out


def search(kind, q):
    res = api(kind, APPS[kind]["lookup"] + "?term=" + urllib.parse.quote(q))
    return [short(kind, x) for x in res[:6]]


def find(kind, ident):
    """A library item by tmdb/tvdb id, or None."""
    idf = APPS[kind]["idf"]
    for x in api(kind, APPS[kind]["items"]):
        if x.get(idf) == ident:
            return x
    return None


def profile_id(kind):
    want = APPS[kind]["profile"]
    for p in api(kind, "/api/v3/qualityprofile"):
        if p["name"] == want:
            return p["id"]
    raise RuntimeError(f"quality profile {want!r} not found")


def add(kind, ident):
    have = find(kind, ident)
    if have:
        return {"result": "already in library", **short(kind, have)}
    t = time.time()
    adds[:] = [a for a in adds if a > t - 86400]
    if len(adds) >= MAX_ADDS_PER_DAY:
        return {"error": f"daily limit of {MAX_ADDS_PER_DAY} adds reached"}
    root = api(kind, "/api/v3/rootfolder")[0]["path"]
    if kind == "movie":
        item = api(kind, f"/api/v3/movie/lookup/tmdb?tmdbId={ident}")
        item.update(qualityProfileId=profile_id(kind), rootFolderPath=root, monitored=True,
                    minimumAvailability="released", addOptions={"searchForMovie": True})
    else:
        res = api(kind, f"/api/v3/series/lookup?term=tvdb:{ident}")
        if not res:
            return {"error": f"no show with tvdb id {ident}"}
        item = res[0]
        item.update(qualityProfileId=profile_id(kind), rootFolderPath=root, monitored=True,
                    seasonFolder=True, addOptions={"monitor": "all", "searchForMissingEpisodes": True})
    new = api(kind, APPS[kind]["items"], item)
    adds.append(t)
    log(f"ADD {kind} {new.get('title')} ({new.get('year')}) id={ident}")
    return {"result": "added, searching now", **short(kind, new)}


def queue():
    out = []
    for kind in APPS:
        for q in api(kind, "/api/v3/queue?pageSize=50&includeMovie=true&includeSeries=true&includeEpisode=true")["records"]:
            size, left = q.get("size") or 0, q.get("sizeleft") or 0
            title = (q.get("movie") or q.get("series") or {}).get("title") or q.get("title")
            ep = q.get("episode")
            if ep:
                title += f" S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
            out.append({"kind": kind, "title": title, "status": q.get("status"),
                        "progress": round(100 * (1 - left / size)) if size else 0,
                        "timeleft": q.get("timeleft"),
                        "problem": "; ".join(m for s in q.get("statusMessages", []) for m in s.get("messages", []))[:200]
                        or None})
    return out


def status(kind, ident):
    x = find(kind, ident)
    if not x:
        return {"in_library": False}
    out = short(kind, x)
    out["queue"] = [q for q in queue() if q["kind"] == kind and q["title"].startswith(x["title"])]
    return out


class H(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def guarded(self, fn):
        # A custom header a browser can't send cross-site without a preflight.
        if self.headers.get("X-Alcove-Action") is None:
            return self.reply(403, {"error": "missing X-Alcove-Action"})
        try:
            self.reply(200, fn())
        except (KeyError, ValueError) as e:
            self.reply(400, {"error": f"bad request: {e}"})
        except Exception as e:  # noqa: BLE001 - report upstream errors to the caller
            log("error:", repr(e))
            self.reply(502, {"error": str(e)})

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}

        def kind():
            k = qs.get("kind", "movie")
            if k not in APPS:
                raise ValueError("kind must be movie or tv")
            return k
        routes = {
            "/search": lambda: search(kind(), qs["q"]),
            "/status": lambda: status(kind(), int(qs["id"])),
            "/queue": queue,
        }
        if u.path not in routes:
            return self.reply(404, {"error": "not found"})
        self.guarded(routes[u.path])

    def do_POST(self):
        if self.path != "/add":
            return self.reply(404, {"error": "not found"})

        def go():
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
            k = body.get("kind", "movie")
            if k not in APPS:
                raise ValueError("kind must be movie or tv")
            return add(k, int(body["id"]))
        self.guarded(go)

    def log_message(self, fmt, *a):
        log(self.address_string(), fmt % a)


if __name__ == "__main__":
    log(f"arr-request on :{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
