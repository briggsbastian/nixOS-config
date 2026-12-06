"""mc-watch: who is connecting to the Minecraft servers, from where, and is it OK.

Reads the logs Elastic already has (hacktop's minecraft-server-* units, cloud1's
kernel mc-conn / dw-conn lines), turns them into events, and shouts about them.

Why the join is needed: players come in through cloud1 (Linode), which DNATs
and MASQUERADES into the WireGuard tunnel, so hacktop's log only ever shows
10.100.0.1 for internet players. cloud1's nft `log prefix "mc-conn "` line has
the real address. Masquerade keeps the source port when it can, so
login "[/10.100.0.1:PORT]" on hacktop == mc-conn "SPT=PORT" on cloud1, within a
minute. A connection with no login after that is a probe: a server-list ping,
or a scanner.

Events (index homelab-minecraft, GeoIP + ASN from Elastic's own geoip):
  join / leave / auth_fail / op / probe / scan
Outputs:
  - ntfy topic `minecraft`: every join/leave, auth failures, scans (player
    face as the icon, a click opens the Kibana dashboard);
  - Alertmanager: first-time player online, op granted, auth failures piling up,
    a known player from a new country, scans -> deck Health + homelab-alerts;
  - :9202/status for the Stream Deck's Minecraft page.
On start it replays recent logs QUIETLY to rebuild who's online.
"""
import hashlib
import ipaddress
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from base64 import b64encode
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CFG = json.load(open(os.environ["MC_WATCH_CONFIG"]))
ES = "http://127.0.0.1:9200"
AUTH = "Basic " + b64encode(f"elastic:{os.environ['ELASTIC_PASSWORD']}".encode()).decode()
CTX = ssl.create_default_context(cafile=os.environ["ROOT_CA"])
STATE_FILE = os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/mc-watch"), "state.json")
INDEX = "homelab-minecraft"
KNOWN = {n.lower(): u for n, u in CFG["knownPlayers"].items()}  # name -> uuid
TUNNEL_IP = CFG.get("tunnelIp", "10.100.0.1")
MATCH_WINDOW = 90       # s: login <-> mc-conn by source port
PROBE_AFTER = 120       # s: a connection with no login after this is a probe
QUIET_REPLAY = 6 * 3600  # s of history replayed on start, no notifications

LOGIN_RE = re.compile(r"\]: (\w{1,16})\[/([0-9a-fA-F.:]+):(\d+)\] logged in with entity id")
UUID_RE = re.compile(r"UUID of player (\w{1,16}) is ([0-9a-f-]{36})")
# Disconnect lines vary by version and by how far the login got:
#   "br1gg_s lost connection: Timed out"
#   "br1gg_s (uuid) lost connection: Disconnected"
#   "com.mojang.authlib.GameProfile@..[id=<null>,name=foo,..] (/1.2.3.4:5) lost connection: Failed to verify username!"
#   "Disconnecting foo (/1.2.3.4:5): You are not white-listed on this server!"
# so they're picked apart piecewise rather than with one regex.
NAME_RE = re.compile(r"name=(\w{1,16})|\]: (?:Disconnecting )?(\w{1,16})(?=[ \[(:]|$)")
ADDR_RE = re.compile(r"/([0-9.]+):(\d+)")
OP_RE = re.compile(r"(?:\[(\w{1,16}): )?Made (\w{1,16}) a server operator")
DEOP_RE = re.compile(r"Made (\w{1,16}) no longer a server operator")
CMD_RE = re.compile(r"\]: (\w{1,16}) issued server command: (/\S+.*)")
STOP_RE = re.compile(r"Stopping (?:the )?server")
CONN_RE = re.compile(r"(mc|dw)-conn .*?SRC=([0-9.]+) .*?SPT=(\d+) DPT=(\d+)")
AUTH_FAIL_WORDS = ("verify username", "invalid session", "not white-listed", "banned",
                   "authentication servers", "multiplayer.disconnect.unverified", "illegal characters")
WATCHED_COMMANDS = ("/op", "/deop", "/gamemode", "/give", "/ban", "/pardon", "/whitelist",
                    "/kill", "/tp", "/fill", "/setblock", "/execute", "/stop", "/difficulty")

lock = threading.Lock()
state = {"ips": {}, "countries": {}, "players": {}}  # persisted: ip -> {players, first, last}; player -> [iso]; player -> {name, first, last}
online = {}            # name(lower) -> {name, uuid, since, ip, via, geo, known}
recent = deque(maxlen=40)
uuids = {}             # name(lower) -> uuid (from "UUID of player")
pending_conns = {}     # (port) -> conn  (cloud1 mc-conn waiting for a login)
pending_logins = []    # logins from the tunnel waiting for their mc-conn
conn_log = deque(maxlen=2000)  # (t, ip) for scan detection
auth_fails = deque(maxlen=200)
active_alerts = {}     # key -> (labels, annotations, ends)
seen_docs = {}         # source doc _id -> t (dedupe across overlapping queries)
geo_cache = {}
STATUS = {"ok": False, "error": "starting"}
quiet = True


def now():
    return time.time()


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


def es(method, path, body=None, ndjson=None):
    data = ndjson.encode() if ndjson is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"{ES}{path}", data=data, method=method, headers={
        "Authorization": AUTH,
        "Content-Type": "application/x-ndjson" if ndjson is not None else "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def setup_index():
    try:
        es("GET", f"/{INDEX}")
        es("PUT", f"/{INDEX}/_mapping", MAPPING)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        es("PUT", f"/{INDEX}", {"settings": {"number_of_replicas": 0}, "mappings": MAPPING})


MAPPING = {"properties": {
    "@timestamp": {"type": "date"},
    "message": {"type": "text"},
    "event": {"properties": {"kind": {"type": "keyword"}, "severity": {"type": "keyword"}}},
    "minecraft": {"properties": {
        "player": {"type": "keyword"}, "uuid": {"type": "keyword"}, "known": {"type": "boolean"}, "tier": {"type": "keyword"},
        "server": {"type": "keyword"}, "game": {"type": "keyword"}, "reason": {"type": "keyword"},
        "session_s": {"type": "long"}, "command": {"type": "keyword"}}},
    "source": {"properties": {
        "ip": {"type": "ip"}, "port": {"type": "long"}, "via": {"type": "keyword"},
        "geo": {"properties": {
            "country_name": {"type": "keyword"}, "country_iso_code": {"type": "keyword"},
            "city_name": {"type": "keyword"}, "region_name": {"type": "keyword"},
            "location": {"type": "geo_point"}}},
        "as": {"properties": {"asn": {"type": "long"}, "organization_name": {"type": "keyword"}}}}},
}}


def is_public(ip):
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def geo(ip):
    """Country / city / ASN from Elasticsearch's bundled GeoLite2 databases."""
    if not ip or not is_public(ip):
        return {}
    if ip in geo_cache:
        return geo_cache[ip]
    try:
        r = es("POST", "/_ingest/pipeline/_simulate", {
            "pipeline": {"processors": [
                {"geoip": {"field": "ip", "target_field": "geo", "ignore_missing": True}},
                {"geoip": {"field": "ip", "target_field": "as", "database_file": "GeoLite2-ASN.mmdb",
                           "ignore_missing": True}}]},
            "docs": [{"_source": {"ip": ip}}]})
        src = r["docs"][0]["doc"]["_source"]
        g = {"geo": src.get("geo", {}), "as": {k: v for k, v in (src.get("as") or {}).items()
                                               if k in ("asn", "organization_name")}}
    except (OSError, ValueError, KeyError) as e:
        print("geoip", ip, e, flush=True)
        g = {}
    geo_cache[ip] = g
    return g


def where(ev):
    """'Seattle, United States (Comcast)' / 'LAN' / 'internet (unmatched)'."""
    s = ev.get("source") or {}
    if s.get("via") == "lan":
        return "LAN"
    g, a = s.get("geo") or {}, s.get("as") or {}
    place = ", ".join(x for x in (g.get("city_name"), g.get("country_name")) if x)
    org = a.get("organization_name")
    if not place and not s.get("ip"):
        return "internet (address unknown)"
    out = place or s.get("ip", "")
    if org:
        out += f" ({org})"
    return out


def head(player, uuid=None):
    return f"https://mc-heads.net/avatar/{uuid or player}/64"


def flag(iso2):
    if not iso2 or len(iso2) != 2:
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in iso2.upper())


def hms(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"


# ---------------- outputs ----------------

def ntfy(title, message, priority=3, tags=(), icon=None):
    if quiet:
        return
    body = {"topic": CFG["ntfyTopic"], "title": title, "message": message, "priority": priority,
            "tags": list(tags), "click": CFG["dashboardUrl"]}
    if icon:
        body["icon"] = icon
    try:
        req = urllib.request.Request(CFG["ntfyUrl"], data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10, context=CTX).read()
    except OSError as e:
        print("ntfy:", e, flush=True)


def alert(key, name, severity, summary, description, minutes=30, **labels):
    """Raise (or extend) an Alertmanager alert; it resolves itself after `minutes`
    unless raised again. Shows on the deck's Health page and in homelab-alerts."""
    if quiet:
        return
    lab = {"alertname": name, "severity": severity, "host": "hacktop", "source": "mc-watch", **labels}
    active_alerts[key] = (lab, {"summary": summary, "description": description}, now() + minutes * 60)
    push_alerts()


def push_alerts():
    t = now()
    body = []
    for key, (lab, ann, ends) in list(active_alerts.items()):
        body.append({"labels": lab, "annotations": ann, "endsAt": iso(max(ends, t + 1)),
                     "generatorURL": CFG["dashboardUrl"]})
        if ends < t - 600:
            del active_alerts[key]
    if not body:
        return
    try:
        req = urllib.request.Request(CFG["alertmanagerUrl"], data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10, context=CTX).read()
    except OSError as e:
        print("alertmanager:", e, flush=True)


def record(ev, src_ids):
    """Index an event (deterministic id: a replay overwrites, never duplicates)."""
    ev.setdefault("@timestamp", iso(ev.pop("_t")))
    ev_id = hashlib.sha1(("|".join(sorted(src_ids)) + ev["event"]["kind"]).encode()).hexdigest()[:20]
    ev["id"] = ev_id
    try:
        es("PUT", f"/{INDEX}/_doc/{ev_id}", ev)
    except (OSError, ValueError) as e:
        print("index:", e, flush=True)
    with lock:
        recent.appendleft({k: ev[k] for k in ("id", "@timestamp", "message", "event", "minecraft", "source")
                           if k in ev})


# ---------------- events ----------------

def server_of(doc):
    unit = (doc.get("attributes") or {}).get("unit", "")
    return unit.removeprefix("minecraft-server-").removesuffix(".service")


def on_login(t, server, name, ip, port, src_id):
    if ip == TUNNEL_IP:
        pending_logins.append({"t": t, "server": server, "name": name, "port": int(port), "src": [src_id]})
    else:
        finish_login(t, server, name, {"ip": ip, "port": int(port),
                                       "via": "lan" if not is_public(ip) else "internet"}, [src_id])


def finish_login(t, server, name, source, src_ids):
    key = name.lower()
    known = key in KNOWN
    uuid = uuids.get(key) or KNOWN.get(key)
    # The server is semi-public: strangers are expected. A player's first
    # ever login is news ("new"); after that they're a "regular". Only the
    # friends list in minecraft.nix is "known".
    p = state.setdefault("players", {}).setdefault(key, {"name": name, "first": t})
    p["first"] = min(p["first"], t)
    p["last"] = t
    tier = "known" if known else ("new" if p["first"] >= t - 1 else "regular")
    g = geo(source.get("ip")) if source.get("via") == "internet" else {}
    source = {**source, **g}
    ev = {"_t": t, "event": {"kind": "join", "severity": "warning" if tier == "new" else "info"},
          "minecraft": {"player": name, "uuid": uuid, "known": known, "tier": tier, "server": server,
                        "game": "minecraft"},
          "source": source}
    place = where(ev)
    ev["message"] = f"{name} joined {server} from {place}"
    record(ev, src_ids)
    with lock:
        online[key] = {"name": name, "uuid": uuid, "since": t, "known": known, "tier": tier, "server": server,
                       "via": source.get("via"), "where": place,
                       "country": (source.get("geo") or {}).get("country_iso_code")}
    ip = source.get("ip")
    if ip and source.get("via") == "internet":
        e = state["ips"].setdefault(ip, {"players": [], "first": t})
        e["last"] = t
        if name not in e["players"]:
            e["players"].append(name)
    iso2 = (source.get("geo") or {}).get("country_iso_code")
    seen = state["countries"].setdefault(key, [])
    new_country = bool(iso2) and iso2 not in seen
    if iso2 and new_country:
        seen.append(iso2)
    save_state()
    f = flag(iso2)
    if tier == "new":
        ntfy(f"\U0001F195 NEW PLAYER {name} joined {server} {f}",
             f"First time anyone called {name} has played here.\nFrom: {place} {f}\nIP: {ip or '?'}\n"
             "Kick / ban / lock down from the Stream Deck's MC watch page.",
             4, ["new", "sparkles"], head(name, uuid))
        alert(f"new:{key}", "MinecraftNewPlayer", "warning",
              f"New player {name} joined {server}",
              f"{name} ({uuid or 'no uuid'}) joined for the first time from {place}, IP {ip or '?'}.",
              minutes=24 * 60, player=name)
    elif new_country and len(seen) > 1:
        ntfy(f"\U0001F30D {name} joined from a NEW country {f}", f"{name} on {server} from {place}.\n"
             f"Seen before: {', '.join(seen[:-1])}. If that wasn't you, someone has the account.",
             4, ["warning", "earth_americas"], head(name, uuid))
        alert(f"country:{key}:{iso2}", "MinecraftNewLocation", "warning",
              f"{name} joined from a new country ({iso2})", f"{name} on {server} from {place}.",
              minutes=120, player=name)
    else:
        ntfy(f"\U0001F7E2 {name} joined {server}", f"from {place} {f}".strip(), 3, ["green_circle"],
             head(name, uuid))


def on_leave(t, server, name, reason, src_id):
    key = name.lower()
    with lock:
        o = online.pop(key, None)
    if reason and any(w in reason.lower() for w in AUTH_FAIL_WORDS) and not o:
        return on_auth_fail(t, server, name, None, None, reason, src_id)
    if not o:
        return  # lost connection before ever logging in (e.g. a version mismatch)
    dur = t - o["since"]
    ev = {"_t": t, "event": {"kind": "leave", "severity": "info"},
          "minecraft": {"player": o["name"], "uuid": o["uuid"], "known": o["known"], "tier": o.get("tier"),
                        "server": server,
                        "reason": reason, "session_s": int(dur), "game": "minecraft"},
          "message": f"{o['name']} left {server} after {hms(dur)} ({reason})"}
    record(ev, [src_id])
    ntfy(f"\U0001F534 {o['name']} left {server}", f"after {hms(dur)}: {reason}", 2, ["wave"],
         head(o["name"], o["uuid"]))
    if o.get("tier") == "new":
        alert(f"new:{key}", "MinecraftNewPlayer", "warning", f"New player {o['name']} left",
              "They are offline now.", minutes=0, player=o["name"])


def on_auth_fail(t, server, name, ip, port, reason, src_id):
    pub = bool(ip) and is_public(ip)
    ev = {"_t": t, "event": {"kind": "auth_fail", "severity": "warning"},
          "minecraft": {"player": name, "server": server, "reason": reason, "game": "minecraft",
                        "known": (name or "").lower() in KNOWN},
          "source": {"ip": ip, "port": int(port) if port else None,
                     "via": "internet" if pub else ("lan" if ip and ip != TUNNEL_IP else None),
                     **(geo(ip) if pub else {})},
          "message": f"login refused for {name or '?'} on {server}: {reason}"}
    record(ev, [src_id])
    auth_fails.append(t)
    n = sum(1 for x in auth_fails if x > t - 600)
    ntfy(f"⛔ Login refused: {name or '?'}", f"{server}: {reason}\nFrom: {where(ev)}", 4, ["no_entry"],
         head(name or "MHF_Question"))
    if n >= 3:
        alert("authfail", "MinecraftAuthFailures", "warning", f"{n} refused Minecraft logins in 10 min",
              f"Latest: {name} - {reason}. Someone is trying names/sessions against the server.", minutes=30)


def on_op(t, server, by, target, src_id):
    ev = {"_t": t, "event": {"kind": "op", "severity": "critical"},
          "minecraft": {"player": target, "server": server, "game": "minecraft", "known": target.lower() in KNOWN,
                        "command": f"op {target}" + (f" (by {by})" if by else "")},
          "message": f"{target} was made a server operator on {server}" + (f" by {by}" if by else "")}
    record(ev, [src_id])
    ntfy(f"\U0001F451 {target} is now OP on {server}", ev["message"] + ". If that wasn't you, act now.",
         5 if target.lower() not in KNOWN else 4, ["crown", "warning"], head(target))
    alert(f"op:{target.lower()}", "MinecraftOpGranted", "critical" if target.lower() not in KNOWN else "warning",
          ev["message"], "Server operators can run any command, including /op for others.", minutes=6 * 60,
          player=target)


def on_command(t, server, name, command, src_id):
    if not command.split()[0].lower() in WATCHED_COMMANDS:
        return
    ev = {"_t": t, "event": {"kind": "command", "severity": "info" if name.lower() in KNOWN else "warning"},
          "minecraft": {"player": name, "server": server, "command": command[:200], "game": "minecraft",
                        "known": name.lower() in KNOWN},
          "message": f"{name} ran {command[:120]} on {server}"}
    record(ev, [src_id])
    if name.lower() not in KNOWN:
        ntfy(f"⌨ {name} ran {command.split()[0]}", ev["message"], 4, ["keyboard", "warning"], head(name))


def on_conn(t, game, ip, port, dport, src_id):
    conn_log.append((t, ip))
    c = {"t": t, "game": game, "ip": ip, "port": int(port), "src": src_id}
    if game == "mc":
        pending_conns[int(port)] = c
    else:
        probe(c, "dragonwilds")


def probe(c, game="minecraft"):
    ip = c["ip"]
    g = geo(ip)
    known_ip = ip in state["ips"]
    ev = {"_t": c["t"], "event": {"kind": "probe", "severity": "info"},
          "minecraft": {"game": game, "known": known_ip},
          "source": {"ip": ip, "port": c["port"], "via": "internet", **g},
          "message": ""}
    ev["message"] = (f"{game} connection with no login from {where(ev)}"
                     + (f" (an address {', '.join(state['ips'][ip]['players'])} has used)" if known_ip else ""))
    record(ev, [c["src"]])


def match_pending(t_now):
    """Pair tunnel logins with cloud1 connections; age out the leftovers."""
    for lg in list(pending_logins):
        c = pending_conns.pop(lg["port"], None)
        if c and abs(c["t"] - lg["t"]) <= MATCH_WINDOW:
            pending_logins.remove(lg)
            finish_login(lg["t"], lg["server"], lg["name"],
                         {"ip": c["ip"], "port": c["port"], "via": "internet"}, lg["src"] + [c["src"]])
        elif c:
            pending_conns[lg["port"]] = c  # same port, different time: not ours
        if lg in pending_logins and t_now - lg["t"] > MATCH_WINDOW:
            pending_logins.remove(lg)
            finish_login(lg["t"], lg["server"], lg["name"], {"via": "internet"}, lg["src"])
    for port, c in list(pending_conns.items()):
        if t_now - c["t"] > PROBE_AFTER:
            del pending_conns[port]
            probe(c)


def check_scan(t_now):
    window = [ip for (t, ip) in conn_log if t > t_now - 600]
    ips = set(window)
    unknown = [ip for ip in ips if ip not in state["ips"]]
    busiest = max((window.count(ip) for ip in ips), default=0)
    if len(unknown) >= 4 or busiest >= 25:
        desc = (f"{len(window)} connections from {len(ips)} addresses in 10 min "
                f"({len(unknown)} never seen with a player); busiest address made {busiest}.")
        if "scan" not in active_alerts:
            ev = {"_t": t_now, "event": {"kind": "scan", "severity": "warning"},
                  "minecraft": {"game": "minecraft"}, "message": "Scan: " + desc}
            record(ev, [f"scan-{int(t_now // 600)}"])
            ntfy("\U0001F440 Someone is scanning the Minecraft port", desc, 4, ["eyes", "satellite"])
        alert("scan", "MinecraftScan", "warning", "The public Minecraft port is being scanned", desc, minutes=30)


# ---------------- reading the logs ----------------

def handle(doc, src_id, t):
    body = (doc.get("body") or {}).get("text") or ""
    host = (doc.get("attributes") or {}).get("host")
    if host == "cloud1":
        m = CONN_RE.search(body)
        if m:
            on_conn(t, m.group(1), m.group(2), m.group(3), m.group(4), src_id)
        return
    server = server_of(doc)
    if m := UUID_RE.search(body):
        uuids[m.group(1).lower()] = m.group(2)
    elif m := LOGIN_RE.search(body):
        on_login(t, server, m.group(1), m.group(2), m.group(3), src_id)
    elif m := OP_RE.search(body):
        on_op(t, server, m.group(1), m.group(2), src_id)
    elif m := CMD_RE.search(body):
        on_command(t, server, m.group(1), m.group(2), src_id)
    elif "lost connection:" in body or "]: Disconnecting " in body:
        reason = (body.split("lost connection:", 1)[1] if "lost connection:" in body
                  else body.rsplit("): ", 1)[-1]).strip()
        nm = NAME_RE.search(body)
        name = (nm.group(1) or nm.group(2)) if nm else "?"
        am = ADDR_RE.search(body)
        ip, port = am.groups() if am else (None, None)
        if any(w in reason.lower() for w in AUTH_FAIL_WORDS) and name.lower() not in online:
            if ip == TUNNEL_IP and port and int(port) in pending_conns:
                ip = pending_conns.pop(int(port))["ip"]  # the real address; and it's not a probe
            on_auth_fail(t, server, name, ip, port, reason, src_id)
        else:
            on_leave(t, server, name, reason, src_id)
    elif STOP_RE.search(body):
        with lock:
            for k in [k for k, o in online.items() if o["server"] == server]:
                online.pop(k)


QUERY_FILTER = {"bool": {"should": [
    {"bool": {"filter": [{"term": {"attributes.host": "hacktop"}},
                         {"prefix": {"attributes.unit": "minecraft-server-"}}]}},
    {"bool": {"filter": [{"term": {"attributes.host": "cloud1"}}],
              "should": [{"match_phrase": {"body.text": "mc-conn"}},
                         {"match_phrase": {"body.text": "dw-conn"}}], "minimum_should_match": 1}},
], "minimum_should_match": 1}}


def poll(since):
    """All matching docs since `since` (epoch s), oldest first."""
    out, after = [], None
    while True:
        # numeric_type: sort values in epoch ms whether @timestamp is date or date_nanos
        q = {"size": 500, "sort": [{"@timestamp": {"order": "asc", "numeric_type": "date"}}, {"_doc": "asc"}],
             "_source": ["@timestamp", "body.text", "attributes.host", "attributes.unit"],
             "query": {"bool": {"filter": [QUERY_FILTER, {"range": {"@timestamp": {"gte": iso(since)}}}]}}}
        if after:
            q["search_after"] = after
        hits = es("POST", "/logs-*/_search", q)["hits"]["hits"]
        out += hits
        if len(hits) < 500:
            return out
        after = hits[-1]["sort"]


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def threat():
    t = now()
    reasons, level = [], "green"
    new_on = [o["name"] for o in online.values() if o.get("tier") == "new"]
    if new_on:
        level = "amber"
        reasons.append(f"new player online: {', '.join(new_on)}")
    for key, (lab, ann, ends) in active_alerts.items():
        if ends > t and lab["alertname"] != "MinecraftNewPlayer":
            if lab["severity"] == "critical":
                level = "red"
            elif level == "green":
                level = "amber"
            reasons.append(ann["summary"])
    return level, reasons


COUNTS = {"t": 0, "v": {}}


def counts_24h():
    if now() - COUNTS["t"] > 60:
        try:
            r = es("POST", f"/{INDEX}/_search", {"size": 0, "query": {"range": {"@timestamp": {"gte": "now-24h"}}},
                                                 "aggs": {"k": {"terms": {"field": "event.kind", "size": 20}},
                                                          "ips": {"cardinality": {"field": "source.ip"}}}})
            COUNTS["v"] = {b["key"]: b["doc_count"] for b in r["aggregations"]["k"]["buckets"]}
            COUNTS["v"]["unique_ips"] = r["aggregations"]["ips"]["value"]
            COUNTS["t"] = now()
        except (OSError, ValueError, KeyError) as e:
            print("counts:", e, flush=True)
    return COUNTS["v"]


def update_status():
    t = now()
    level, reasons = threat()
    c24 = counts_24h()
    with lock:
        STATUS.clear()
        STATUS.update({
            "ok": True, "checked": t, "threat": level, "reasons": reasons,
            "online": sorted(({**o, "for_s": int(t - o["since"])} for o in online.values()),
                             key=lambda o: o["since"]),
            "recent": list(recent)[:20],
            "counts_24h": c24,
            "conns_10m": sum(1 for (ct, _) in conn_log if ct > t - 600),
            "known": sorted(CFG["knownPlayers"]),
        })


def main():
    global quiet
    try:
        state.update(json.load(open(STATE_FILE)))
    except (OSError, ValueError):
        pass
    while True:
        try:
            setup_index()
            break
        except OSError as e:
            STATUS.update(ok=False, error=f"elasticsearch: {e}")
            time.sleep(10)
    threading.Thread(target=serve, daemon=True).start()
    cursor = now() - QUIET_REPLAY
    live_from = now()
    last_push = 0
    while True:
        try:
            docs = poll(cursor - 60)  # overlap: logs arrive out of order
            t = now()
            for h in docs:
                if h["_id"] in seen_docs:
                    continue
                seen_docs[h["_id"]] = t
                handle(h["_source"], h["_id"], h["sort"][0] / 1000)  # sort[0] = epoch ms
            if docs:
                cursor = max(cursor, docs[-1]["sort"][0] / 1000)
            cursor = max(cursor, t - 300)  # never fall more than 5 min behind
            for k in [k for k, v in seen_docs.items() if v < t - 900]:
                del seen_docs[k]
            match_pending(cursor if quiet else t)
            if quiet and cursor >= live_from - 120:
                quiet = False
                print(f"replayed history; {len(online)} online, going live", flush=True)
            if not quiet:
                check_scan(t)
                if t - last_push > 60:  # keep active alerts from timing out in Alertmanager
                    push_alerts()
                    last_push = t
            update_status()
        except (OSError, ValueError, KeyError) as e:
            print("poll:", repr(e), flush=True)
            STATUS.update(ok=False, error=str(e)[:300], checked=now())
        time.sleep(CFG.get("interval", 5))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] != "/status":
            self.send_error(404)
            return
        with lock:
            body = json.dumps(STATUS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def serve():
    ThreadingHTTPServer(("0.0.0.0", CFG.get("port", 9202)), Handler).serve_forever()


if __name__ == "__main__":
    main()
