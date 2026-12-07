"""arr: request movies and shows from the media box (via arr-request on media).

  arr search <title>        movies matching <title>
  arr search-tv <title>     shows matching <title>
  arr add <tmdbId>          add a movie and start downloading it
  arr add-tv <tvdbId>       add a show (all seasons) and start downloading it
  arr status <tmdbId>       / arr status-tv <tvdbId>: in library? downloaded? progress
  arr queue                 everything downloading right now

It can't delete or change anything already in the library.
"""
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("ARR_REQUEST_URL", "http://192.168.1.189:9421")


def call(path, body=None):
    req = urllib.request.Request(BASE + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-Alcove-Action": "arr", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return {"error": f"HTTP {e.code}"}


def line(x):
    have = ""
    if x.get("in_library"):
        have = " [in library" + (", downloaded" if x.get("downloaded") else "") + \
            (f", {x['episodes']}" if x.get("episodes") else "") + "]"
    extra = f", {x['seasons']} seasons" if x.get("seasons") else ""
    return f"{x.get('title')} ({x.get('year')}{extra}) id={x.get('id')}{have}"


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    cmd, rest = argv[1], " ".join(argv[2:])
    tv = cmd.endswith("-tv")
    kind = "tv" if tv else "movie"
    base = cmd.removesuffix("-tv")
    if base == "search" and rest:
        res = call("/search?kind=%s&q=%s" % (kind, urllib.request.quote(rest)))
        if isinstance(res, dict):
            print(res.get("error")); return 1
        for x in res:
            print(line(x))
            if x.get("overview"):
                print("   ", x["overview"])
        if not res:
            print("no matches")
    elif base == "add" and rest.isdigit():
        res = call("/add", {"kind": kind, "id": int(rest)})
        print(res.get("error") or f"{res['result']}: {line(res)}")
        return 1 if "error" in res else 0
    elif base == "status" and rest.isdigit():
        res = call("/status?kind=%s&id=%s" % (kind, rest))
        if res.get("error") or not res.get("in_library"):
            print(res.get("error") or "not in the library"); return 0
        print(line(res))
        for q in res.get("queue", []):
            print(f"  downloading {q['title']}: {q['progress']}% ({q['status']}, {q.get('timeleft') or '?'} left)"
                  + (f" PROBLEM: {q['problem']}" if q.get("problem") else ""))
    elif cmd == "queue":
        res = call("/queue")
        if isinstance(res, dict):
            print(res.get("error")); return 1
        for q in res:
            print(f"{q['title']}: {q['progress']}% ({q['status']}, {q.get('timeleft') or '?'} left)"
                  + (f" PROBLEM: {q['problem']}" if q.get("problem") else ""))
        if not res:
            print("nothing downloading")
    else:
        print(__doc__.strip())
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
