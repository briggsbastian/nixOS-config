"""deckd-session: the desktop-session half of deckd (a systemd user service).

The deck itself belongs to deckd-gate (gate.py), a separate system user, so
this process can't open it. Instead it connects to the gate's session.sock:

  gate -> agent  {"action": {...}}   a key was pressed; do it here
  agent -> gate  {"state": {...}}    app state, so the gate can light keys

It keeps the connections that need the user's session:
  - OBS, over obs-websocket v5 (password read from OBS's own config)
  - Discord, over its local RPC socket ($XDG_RUNTIME_DIR/discord-ipc-N)
and runs exec / audio / dictation / screenshot actions as the user.

Usage: session.py <config.json>
"""

import asyncio
import base64
import re
import tempfile
import hashlib
import json
import logging
import os
import signal
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import websockets

try:
    from evdev import UInput, ecodes
except ImportError:  # key-hold actions just won't work
    UInput = ecodes = None

log = logging.getLogger("deckd-session")

# obs-websocket v5 opcodes and event subscription bits.
OP_HELLO, OP_IDENTIFY, OP_IDENTIFIED = 0, 1, 2
OP_EVENT, OP_REQUEST, OP_RESPONSE = 5, 6, 7
SUB_GENERAL, SUB_SCENES, SUB_INPUTS, SUB_OUTPUTS = 1, 4, 8, 64

DISCORD_ACTIONS = {"discord-mute", "discord-deafen"}


class Discord:
    """Discord's local RPC (the IPC socket the desktop client listens on).

    Voice control needs an OAuth token with rpc.voice.write. That only works
    for an app the user owns, so the user makes one in the developer portal
    and drops {client_id, client_secret} into credentialsFile. The first
    connect pops an "Authorize" dialog inside Discord; the token (and its
    refresh token) are then cached in tokenFile, and later connects are silent.
    """

    OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 3, 4
    SCOPES = ["rpc", "rpc.voice.read", "rpc.voice.write"]
    REDIRECT = "http://localhost"  # must be registered on the app; never visited
    TOKEN_URL = "https://discord.com/api/oauth2/token"

    def __init__(self, cfg, on_event, on_state):
        self.cfg = cfg
        self.on_event = on_event
        self.on_state = on_state
        self.writer = None
        self.ready = False
        self.pending = {}
        self.auth_denied = False
        self.kick = asyncio.Event()  # a key press retries a denied auth

    def _path(self, key, default):
        return os.path.expanduser(self.cfg.get(key, default))

    def creds(self):
        with open(self._path("credentialsFile", "~/.config/deckd/discord.json")) as f:
            c = json.load(f)
        return str(c["client_id"]), c["client_secret"]

    def load_token(self):
        try:
            with open(self._path("tokenFile", "~/.local/state/deckd/discord-token.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def save_token(self, tok):
        tok["expires_at"] = time.time() + tok.get("expires_in", 0)
        path = self._path("tokenFile", "~/.local/state/deckd/discord-token.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(tok, f)
        return tok

    def token_request(self, form):
        """Blocking OAuth token call; run it in a thread."""
        cid, secret = self.creds()
        form = dict(form, client_id=cid, client_secret=secret)
        req = urllib.request.Request(
            self.TOKEN_URL,
            data=urllib.parse.urlencode(form).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "deckd (local Stream Deck daemon, 1.0)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return self.save_token(json.load(r))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"token endpoint {e.code}: {e.read()[:300]!r}") from e

    @property
    def connected(self):
        return self.ready

    async def _send(self, op, payload):
        data = json.dumps(payload).encode()
        self.writer.write(struct.pack("<II", op, len(data)) + data)
        await self.writer.drain()

    async def _recv(self, reader):
        op, length = struct.unpack("<II", await reader.readexactly(8))
        return op, json.loads(await reader.readexactly(length))

    async def command(self, cmd, args=None, evt=None, timeout=10):
        if not self.writer:
            raise ConnectionError("Discord not connected")
        nonce = str(uuid.uuid4())
        fut = asyncio.get_running_loop().create_future()
        self.pending[nonce] = fut
        msg = {"cmd": cmd, "args": args or {}, "nonce": nonce}
        if evt:
            msg["evt"] = evt
        await self._send(self.OP_FRAME, msg)
        try:
            resp = await asyncio.wait_for(fut, timeout)
        finally:
            self.pending.pop(nonce, None)
        if resp.get("evt") == "ERROR":
            d = resp.get("data", {})
            raise RuntimeError(f"Discord {cmd}: {d.get('code')} {d.get('message')}")
        return resp.get("data") or {}

    def sockets(self):
        base = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        for n in range(10):
            for sub in ("", "app/com.discordapp.Discord/", "snap.discord/"):
                p = f"{base}/{sub}discord-ipc-{n}"
                if os.path.exists(p):
                    yield p

    async def run(self):
        warned = False
        while True:
            try:
                self.creds()
            except (OSError, ValueError, KeyError) as e:
                if not warned:
                    log.warning("Discord idle until credentials exist (%s)", e)
                    warned = True
                await asyncio.sleep(10)
                continue
            warned = False
            for path in self.sockets():
                try:
                    reader, self.writer = await asyncio.open_unix_connection(path)
                    await self._session(reader)
                except (OSError, asyncio.IncompleteReadError, ConnectionError) as e:
                    log.debug("Discord %s: %s", path, e)
                except (RuntimeError, asyncio.TimeoutError) as e:
                    log.warning("Discord: %s", e)
                finally:
                    if self.ready:
                        log.info("Discord disconnected")
                    self._teardown()
                break  # only talk to the first live socket
            if self.auth_denied:
                # Don't re-pop the Authorize dialog on a timer; wait for a key.
                await self.kick.wait()
                self.kick.clear()
                self.auth_denied = False
            else:
                await asyncio.sleep(5)

    def _teardown(self):
        was = self.ready
        self.ready = False
        if self.writer:
            self.writer.close()
            self.writer = None
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("Discord disconnected"))
        self.pending.clear()
        if was:
            self.on_state(False)

    async def _session(self, reader):
        cid, _ = self.creds()
        await self._send(self.OP_HANDSHAKE, {"v": 1, "client_id": cid})
        op, msg = await self._recv(reader)
        if op == self.OP_CLOSE or msg.get("evt") != "READY":
            raise RuntimeError(f"handshake refused: {msg}")
        pump = asyncio.create_task(self._pump(reader))
        try:
            await self._authenticate()
            v = await self.command("GET_VOICE_SETTINGS")
            await self.command("SUBSCRIBE", evt="VOICE_SETTINGS_UPDATE")
            self.ready = True
            log.info("Discord connected")
            self.on_state(True)
            self.on_event("VOICE_SETTINGS_UPDATE", v)
            await pump
        finally:
            pump.cancel()

    async def _authenticate(self):
        tok = self.load_token()
        if tok and tok.get("expires_at", 0) < time.time() + 3600:
            try:
                tok = await asyncio.to_thread(
                    self.token_request,
                    {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]},
                )
                log.info("Discord token refreshed")
            except (RuntimeError, OSError, KeyError) as e:
                log.warning("Discord refresh failed, re-authorizing: %s", e)
                tok = None
        if tok:
            try:
                await self.command("AUTHENTICATE", {"access_token": tok["access_token"]})
                return
            except RuntimeError as e:
                log.warning("cached Discord token rejected: %s", e)
        log.info("asking Discord to authorize deckd (check the Discord window)")
        cid, _ = self.creds()
        try:
            r = await self.command(
                "AUTHORIZE", {"client_id": cid, "scopes": self.SCOPES}, timeout=120
            )
        except (RuntimeError, asyncio.TimeoutError):
            self.auth_denied = True
            raise
        tok = await asyncio.to_thread(
            self.token_request,
            {"grant_type": "authorization_code", "code": r["code"], "redirect_uri": self.REDIRECT},
        )
        await self.command("AUTHENTICATE", {"access_token": tok["access_token"]})

    async def _pump(self, reader):
        while True:
            op, msg = await self._recv(reader)
            if op == self.OP_PING:
                await self._send(self.OP_PONG, msg)
            elif op == self.OP_CLOSE:
                raise ConnectionError(f"Discord closed: {msg}")
            elif msg.get("nonce") in self.pending:
                fut = self.pending[msg["nonce"]]
                if not fut.done():
                    fut.set_result(msg)
            elif msg.get("cmd") == "DISPATCH":
                self.on_event(msg.get("evt"), msg.get("data") or {})


class Obs:
    """Minimal obs-websocket v5 client: auth, requests, and an event hook."""

    def __init__(self, cfg, on_event, on_state):
        self.url = f"ws://{cfg.get('host', '127.0.0.1')}:{cfg.get('port', 4455)}"
        self.cfg = cfg
        self.on_event = on_event
        self.on_state = on_state  # called with True/False on connect/disconnect
        self.ws = None
        self.pending = {}

    def password(self):
        """Explicit file wins; otherwise read the one OBS itself saved."""
        pw_file = self.cfg.get("passwordFile")
        if pw_file:
            with open(os.path.expanduser(pw_file)) as f:
                return f.read().strip()
        obs_cfg = os.path.expanduser(
            "~/.config/obs-studio/plugin_config/obs-websocket/config.json"
        )
        try:
            with open(obs_cfg) as f:
                return json.load(f).get("server_password", "")
        except (OSError, ValueError):
            return ""

    @staticmethod
    def auth_string(password, salt, challenge):
        secret = base64.b64encode(
            hashlib.sha256((password + salt).encode()).digest()
        ).decode()
        return base64.b64encode(
            hashlib.sha256((secret + challenge).encode()).digest()
        ).decode()

    @property
    def connected(self):
        return self.ws is not None

    async def request(self, rtype, data=None):
        if not self.ws:
            raise ConnectionError("OBS not connected")
        rid = str(uuid.uuid4())
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        msg = {"requestType": rtype, "requestId": rid}
        if data:
            msg["requestData"] = data
        await self.ws.send(json.dumps({"op": OP_REQUEST, "d": msg}))
        try:
            resp = await asyncio.wait_for(fut, 5)
        finally:
            self.pending.pop(rid, None)
        status = resp.get("requestStatus", {})
        if not status.get("result"):
            raise RuntimeError(
                f"{rtype} failed: {status.get('code')} {status.get('comment', '')}"
            )
        return resp.get("responseData") or {}

    async def run(self):
        delay = 1
        while True:
            try:
                async with websockets.connect(self.url, max_size=None) as ws:
                    await self._session(ws)
                    delay = 1
            except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as e:
                log.debug("OBS connect failed: %s", e)
            except PermissionError as e:
                log.error("%s", e)
                delay = 30  # wrong password: don't hammer OBS
            if self.ws:
                self.ws = None
                self.on_state(False)
                log.info("OBS disconnected")
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("OBS disconnected"))
            self.pending.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    async def _session(self, ws):
        hello = json.loads(await ws.recv())
        if hello.get("op") != OP_HELLO:
            raise websockets.WebSocketException("expected Hello")
        ident = {
            "rpcVersion": 1,
            "eventSubscriptions": SUB_GENERAL | SUB_SCENES | SUB_INPUTS | SUB_OUTPUTS,
        }
        auth = hello["d"].get("authentication")
        if auth:
            ident["authentication"] = self.auth_string(
                self.password(), auth["salt"], auth["challenge"]
            )
        await ws.send(json.dumps({"op": OP_IDENTIFY, "d": ident}))
        try:
            msg = json.loads(await ws.recv())
        except websockets.ConnectionClosed as e:
            if e.rcvd and e.rcvd.code == 4009:
                raise PermissionError("OBS rejected the websocket password") from e
            raise
        if msg.get("op") != OP_IDENTIFIED:
            raise websockets.WebSocketException("expected Identified")
        self.ws = ws
        log.info("OBS connected (%s)", hello["d"].get("obsWebSocketVersion"))
        self.on_state(True)
        async for raw in ws:
            msg = json.loads(raw)
            if msg["op"] == OP_RESPONSE:
                fut = self.pending.get(msg["d"].get("requestId"))
                if fut and not fut.done():
                    fut.set_result(msg["d"])
            elif msg["op"] == OP_EVENT:
                self.on_event(msg["d"]["eventType"], msg["d"].get("eventData") or {})


class Agent:
    """Runs session-side actions and reports app state to the gate."""

    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.sock = cfg.get("runDir", "/run/deckd") + "/session.sock"
        self.writer = None
        self.obs = Obs(cfg.get("obs", {}), self.on_obs_event, self.on_obs_state)
        self.discord = Discord(cfg.get("discord", {}), self.on_discord_event, self.on_discord_state)
        self.state = {
            "obs": False, "discord": False,
            "scene": None, "record": False, "stream": False, "muted": {},
            "voice": {"mute": False, "deaf": False},
            "sink": None,
            "dictation": "idle",  # idle | recording | transcribing
            "screenshot": "idle",  # idle | capturing
        }
        self.rec = None  # (process, wav path, start time) while recording
        self.health_kick = asyncio.Event()
        self.games_kick = asyncio.Event()
        self.players = {}  # console-derived player count of the live server

    def actions(self):
        for page in self.cfg["pages"].values():
            for spec in page:
                if spec and spec.get("action"):
                    yield spec["action"]

    # ---------- reporting ----------

    def push(self):
        if not self.writer:
            return
        try:
            self.writer.write((json.dumps({"state": self.state}) + "\n").encode())
        except (ConnectionError, OSError):
            pass

    async def run_gate_link(self):
        while True:
            try:
                reader, self.writer = await asyncio.open_unix_connection(self.sock)
                log.info("connected to gate")
                self.push()
                async for line in reader:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if "action" in msg:
                        act = msg["action"]
                        if act.get("type") == "key-hold":
                            self.key_hold(act, msg.get("down", False))
                        elif act.get("type") == "dictate":
                            self.dictate(msg.get("down", False))
                        else:
                            self.loop.create_task(self.run_action(act))
            except (OSError, ConnectionError) as e:
                log.debug("gate link: %s", e)
            if self.writer:
                log.info("gate link lost")
                self.writer = None
            self.release_all_keys()
            if self.rec:
                self.dictate(False)
            await asyncio.sleep(3)

    # ---------- injected keys (uinput) ----------

    def uinput(self):
        """One virtual keyboard, created on first use, that can send every
        key any key-hold action in the config names."""
        if getattr(self, "_ui", None) is None:
            if UInput is None:
                raise RuntimeError("python evdev not available")
            names = {k for a in self.actions() if a.get("type") == "key-hold" for k in a["keys"]}
            names |= set(self.cfg.get("dictation", {}).get("pasteKeys", []))
            self._ui = UInput({ecodes.EV_KEY: [ecodes.ecodes[n] for n in names]}, name="deckd keys")
            self._down = []
        return self._ui

    def key_hold(self, act, down):
        try:
            ui = self.uinput()
            codes = [ecodes.ecodes[n] for n in act["keys"]]
            if down:
                for c in codes:  # modifiers first, as listed
                    ui.write(ecodes.EV_KEY, c, 1)
                    self._down.append(c)
                ui.syn()
                log.info("key-hold down %s", act["keys"])
            else:
                for c in reversed(codes):
                    if c in self._down:
                        ui.write(ecodes.EV_KEY, c, 0)
                        self._down.remove(c)
                ui.syn()
                log.info("key-hold up %s", act["keys"])
        except (OSError, KeyError, RuntimeError) as e:
            log.warning("key-hold failed: %s", e)

    def release_all_keys(self):
        ui = getattr(self, "_ui", None)
        if ui and self._down:
            for c in reversed(self._down):
                ui.write(ecodes.EV_KEY, c, 0)
            ui.syn()
            self._down.clear()

    # ---------- homelab health (Alertmanager + a real NFS check) ----------

    def am_get(self, path):
        url = self.cfg["health"]["alertmanager"].rstrip("/") + path
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.load(r)

    def am_post(self, path, body):
        url = self.cfg["health"]["alertmanager"].rstrip("/") + path
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    async def nfs_ok(self, path):
        """stat -f with a timeout: a hung NFS server makes this block, which
        a TCP probe on 2049 never notices."""
        try:
            p = await asyncio.create_subprocess_exec(
                "timeout", "5", "stat", "-f", path,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            return await p.wait() == 0
        except OSError:
            return False

    async def watch_health(self):
        h = self.cfg.get("health")
        if not h:
            return
        while True:
            health = {"ok": False, "alerts": [], "checked": time.time()}
            try:
                raw = await asyncio.to_thread(
                    self.am_get, "/api/v2/alerts?active=true&silenced=false&inhibited=false")
                health["ok"] = True
                health["alerts"] = [{
                    "labels": a.get("labels", {}),
                    "summary": a.get("annotations", {}).get("summary", ""),
                    "description": a.get("annotations", {}).get("description", ""),
                    "startsAt": a.get("startsAt", ""),
                } for a in raw]
            except (OSError, ValueError) as e:
                log.debug("alertmanager: %s", e)
            for path in h.get("nfsChecks", []):
                if not await self.nfs_ok(path):
                    health["alerts"].append({
                        "labels": {"alertname": "DeckNfsCheck", "instance": "nas",
                                   "severity": "critical", "path": path},
                        "summary": f"{path} on the desktop did not answer within 5s (NFS hang?)",
                        "description": "", "startsAt": "",
                    })
            old = self.state.get("health") or {}
            self.state["health"] = health
            if (old.get("ok"), old.get("alerts")) != (health["ok"], health["alerts"]):
                log.info("health: %s, %d alert(s)", "ok" if health["ok"] else "unreachable",
                         len(health["alerts"]))
                self.push()
            try:  # poll again early after an ack
                await asyncio.wait_for(self.health_kick.wait(), h.get("interval", 30))
            except asyncio.TimeoutError:
                pass
            self.health_kick.clear()

    async def watch_elastic(self):
        e = self.cfg.get("elastic")
        if not e:
            return
        while True:
            try:
                def get():
                    with urllib.request.urlopen(e["statusUrl"], timeout=8) as r:
                        return json.load(r)
                st = await asyncio.to_thread(get)
            except (OSError, ValueError) as err:
                st = {"ok": False, "error": f"unreachable: {err}"}
            if self.state.get("elastic") != st:
                old_ok = (self.state.get("elastic") or {}).get("ok")
                self.state["elastic"] = st
                if old_ok != st.get("ok"):
                    log.info("elastic: %s", "ok" if st.get("ok") else st.get("error"))
                self.push()
            await asyncio.sleep(e.get("interval", 30))

    # ---------- Minecraft watch ----------

    MC_COMMAND_RE = re.compile(r"(kick|ban) \w{1,16}( [\w ,.!-]{0,60})?|whitelist (on|off|reload|add \w{1,16})")

    def mc_face(self, uuid_):
        """Player face for desktop notifications (cached under ~/.cache)."""
        if not uuid_ or not re.fullmatch(r"[0-9a-f-]{32,36}", uuid_):
            return None
        d = os.path.expanduser("~/.cache/deckd/heads")
        path = os.path.join(d, uuid_ + ".png")
        if not os.path.exists(path):
            try:
                os.makedirs(d, exist_ok=True)
                req = urllib.request.Request(f"https://mc-heads.net/avatar/{uuid_}/128.png",
                                             headers={"User-Agent": "deckd"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    data = r.read(300_000)
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
            except OSError as e:
                log.info("player face %s: %s", uuid_, e)
                return None
        return path

    def mc_desktop_notify(self, e):
        kind = e["event"]["kind"]
        mc = e.get("minecraft") or {}
        critical = e["event"]["severity"] == "critical"
        title = {"join": "joined", "leave": "left", "auth_fail": "login refused", "op": "OP granted",
                 "scan": "port scan", "command": "ran a command"}.get(kind, kind)
        icon = self.mc_face(mc.get("uuid")) or "minecraft"
        argv = ["notify-send", "--app-name=Minecraft watch", f"--icon={icon}",
                f"--urgency={'critical' if critical else 'normal'}",
                f"{'ALERT: ' if critical else ''}{mc.get('player') or 'Minecraft'} {title}",
                e.get("message", "")[:500]]
        subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def mc_react(self, e):
        """A new mc-watch event: a desktop popup for joins/leaves/refusals,
        and for anything critical, the whole deck."""
        kind, sev = e["event"]["kind"], e["event"]["severity"]
        if kind == "probe":
            return  # the dashboard and the 'knocks' count cover these
        await asyncio.to_thread(self.mc_desktop_notify, e)
        new_player = kind == "join" and (e.get("minecraft") or {}).get("tier") == "new"
        if sev == "critical" or kind in ("auth_fail", "scan") or new_player:
            src = e.get("source") or {}
            g = src.get("geo") or {}
            where = ", ".join(x for x in (g.get("city_name"), g.get("country_name")) if x) or src.get("ip") or "?"
            big = {"join": "NEW PLAYER", "op": "OP GRANTED", "auth_fail": "LOGIN REFUSED",
                   "scan": "PORT SCAN"}.get(kind, kind.upper())
            mc = self.cfg.get("minecraft", {})
            # point first (switches to the MC watch page), then the message on top
            for argv in (["deckctl", "point", mc.get("page", "minecraft"), "type=mc-threat"],
                         ["deckctl", "say", "Minecraft", big,
                          f"{e.get('message', '')}. From {where}. "
                          + ("First time they've played here. Press OK; their key is the flashing one if "
                             "you want to kick + ban." if new_player else
                             "Press OK, then a player key to kick + ban, or LOCK DOWN to turn the "
                             "whitelist on.")]):
                subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if sev == "critical" and mc.get("alarmSound"):
                subprocess.Popen(["pw-play", mc["alarmSound"]], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def watch_minecraft(self):
        mc = self.cfg.get("minecraft")
        if not mc:
            return
        seen = None  # event ids already shown; None = first poll (don't replay old ones)
        while True:
            try:
                def get():
                    with urllib.request.urlopen(mc["statusUrl"], timeout=8) as r:
                        return json.load(r)
                st = await asyncio.to_thread(get)
            except (OSError, ValueError) as err:
                st = {"ok": False, "error": f"unreachable: {err}"}
            if st.get("ok"):
                ids = [e["id"] for e in st.get("recent", [])]
                if seen is not None:
                    for e in reversed(st.get("recent", [])):
                        if e["id"] not in seen:
                            try:
                                await self.mc_react(e)
                            except Exception as ex:  # noqa: BLE001 - never kill the watcher
                                log.warning("mc react: %s", ex)
                seen = set(ids) | (seen or set())
                if len(seen) > 500:
                    seen = set(ids)
            old = self.state.get("minecraft") or {}
            if {k: v for k, v in old.items() if k != "checked"} != {k: v for k, v in st.items() if k != "checked"}:
                if old.get("threat") != st.get("threat"):
                    log.info("minecraft threat: %s %s", st.get("threat"), st.get("reasons") or st.get("error", ""))
                self.state["minecraft"] = st
                self.push()
            await asyncio.sleep(mc.get("interval", 4))

    async def mc_console(self, act):
        """Console commands from an approved MC watch key (kick/ban/lockdown).
        Only the shapes the gate builds are accepted."""
        alias = act.get("alias", "")
        if not re.fullmatch(r"[a-z0-9]+", alias):
            raise RuntimeError(f"bad alias {alias!r}")
        for cmd in act.get("commands", []):
            if not self.MC_COMMAND_RE.fullmatch(cmd):
                raise RuntimeError(f"refusing console command {cmd!r}")
        for cmd in act["commands"]:
            url = self.cfg["games"]["api"].rstrip("/") + f"/console/{alias}"
            req = urllib.request.Request(url, method="POST", data=json.dumps({"command": cmd}).encode(),
                                         headers={"Content-Type": "application/json", "X-Alcove-Action": "1"})
            def send():
                try:
                    with urllib.request.urlopen(req, timeout=15) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    return e.code
            code = await asyncio.to_thread(send)
            log.info("mc console %s: %r -> HTTP %s", alias, cmd, code)
            if code != 202:
                raise RuntimeError(f"console {cmd!r}: HTTP {code}")

    async def silence(self, act):
        hours = act.get("hours", 24)
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
        n = 0
        for labels in act["alerts"]:
            if labels.get("alertname", "").startswith("Deck"):
                continue  # local checks aren't in Alertmanager
            body = {
                "matchers": [{"name": k, "value": v, "isRegex": False, "isEqual": True}
                             for k, v in labels.items()],
                "startsAt": iso(now), "endsAt": iso(now + hours * 3600),
                "createdBy": "deck", "comment": act.get("comment", "acknowledged on the Stream Deck"),
            }
            try:
                await asyncio.to_thread(self.am_post, "/api/v2/silences", body)
                n += 1
            except (OSError, ValueError) as e:
                log.warning("silence %s failed: %s", labels.get("alertname"), e)
        log.info("silenced %d alert(s) for %sh", n, hours)
        self.health_kick.set()

    # ---------- hacktop game servers (mgmt.lan's game-control API) ----------
    #
    # GET  {api}/status           which servers exist, which is up (read-only)
    # GET  {api}/console/<alias>  the active server's console (read-only);
    #                             only used to count players
    # POST {api}/up|down/<alias>  <alias>-up / <alias>-down on hacktop. Sent
    #                             only for a "game-post" action, which the gate
    #                             sends after a physical Allow on the deck.
    # The API has no player list and no "back up now"; players are counted
    # from join/leave lines in the console.

    JOIN_RE = re.compile(r"\[Server thread/INFO\].*?\]: (?:\[[^\]]*\] )?([A-Za-z0-9_]{1,16}) joined the game$")
    LEFT_RE = re.compile(r"\[Server thread/INFO\].*?\]: (?:\[[^\]]*\] )?([A-Za-z0-9_]{1,16}) left the game$")
    # Points in a run where the player count is known to be zero: the server
    # finished starting, or it paused itself for being empty.
    EMPTY_RE = re.compile(r"\[Server thread/INFO\].*?\]: (?:Done \([0-9.]+s\)! For help|Server empty for \d+ seconds)")

    def games_http(self, method, path, timeout=15):
        url = self.cfg["games"]["api"].rstrip("/") + path
        req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
        if method == "POST":
            req.add_header("X-Alcove-Action", "1")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            try:
                body = json.load(e)
            except ValueError:
                body = {}
            return e.code, body

    def track_players(self, body):
        """Fold one console page into self.players: {"alias", "inv", "cursor",
        "names", "known"}. A reset page is the tail of the run (up to 1000
        lines): the count is known only if that tail reaches back to a point
        where it was zero, or the run is shorter than the tail."""
        p = self.players
        lines = [l.get("m", "") for l in body.get("lines", [])]
        if body.get("reset") or body.get("invocation") != p.get("inv"):
            p.update(inv=body.get("invocation"), names=set(),
                     known=len(lines) < 1000 and not body.get("truncated"))
        for m in lines:
            if self.EMPTY_RE.search(m):
                p["names"], p["known"] = set(), True
            elif j := self.JOIN_RE.search(m):
                p["names"].add(j.group(1))
            elif j := self.LEFT_RE.search(m):
                p["names"].discard(j.group(1))
        p["cursor"] = body.get("cursor") or p.get("cursor")

    async def poll_players(self, alias):
        if self.players.get("alias") != alias:
            self.players = {"alias": alias, "names": set(), "known": False}
        p = self.players
        q = ""
        if p.get("inv") and p.get("cursor"):
            q = "?" + urllib.parse.urlencode({"inv": p["inv"], "after": p["cursor"]})
        code, body = await asyncio.to_thread(self.games_http, "GET", f"/console/{alias}{q}")
        if code != 200:
            raise OSError(f"console {alias}: HTTP {code}")
        self.track_players(body)

    async def watch_games(self):
        g = self.cfg.get("games")
        if not g:
            return
        self.players = {}
        while True:
            games = {"ok": False, "checked": time.time()}
            try:
                code, st = await asyncio.to_thread(self.games_http, "GET", "/status")
                if code != 200:
                    raise OSError(f"status: HTTP {code}")
                games.update(ok=True, busy=st.get("busy", False), backup=st.get("backup"),
                             running_action=st.get("running_action"),
                             servers=st.get("servers", []))
                live = [s for s in games["servers"]
                        if s.get("kind") == "minecraft" and s.get("state") == "active"]
                if live:
                    try:
                        await self.poll_players(live[0]["alias"])
                        p = self.players
                        games["players"] = {"alias": p["alias"], "known": p["known"],
                                            "names": sorted(p["names"])}
                    except (OSError, ValueError) as e:
                        log.debug("game console: %s", e)
                else:
                    self.players = {}
            except (OSError, ValueError) as e:
                games["error"] = str(e)
                log.debug("game-control: %s", e)
            old = self.state.get("games") or {}
            self.state["games"] = games
            if {k: v for k, v in old.items() if k != "checked"} != \
                    {k: v for k, v in games.items() if k != "checked"}:
                up = [s["alias"] for s in games.get("servers", [])
                      if s.get("state") not in ("inactive", "unknown")]
                log.info("games: %s, up %s, players %s", "ok" if games["ok"] else "unreachable",
                         up or "-", games.get("players"))
                self.push()
            # Faster while something is changing, so the keys follow along.
            busy = games.get("busy") or any(
                s.get("state") in ("activating", "deactivating") or
                (s.get("state") == "active" and not s.get("ready"))
                for s in games.get("servers", []))
            try:
                await asyncio.wait_for(self.games_kick.wait(), 3 if busy else g.get("interval", 10))
            except asyncio.TimeoutError:
                pass
            self.games_kick.clear()

    async def game_post(self, act):
        """Run <alias>-up / <alias>-down on hacktop. Only ever sent by the gate
        after an Allow; re-checks that the state the human approved still holds,
        so a stale approval can't do something different from what it said."""
        action, alias = act["action"], act["alias"]
        if action not in ("up", "down") or not re.fullmatch(r"[a-z0-9]+", alias) or \
                (alias == "backup" and action != "up"):
            raise RuntimeError(f"bad game action {act!r}")
        code, st = await asyncio.to_thread(self.games_http, "GET", "/status")
        if code != 200:
            raise RuntimeError(f"game status: HTTP {code}")
        up = sorted(s["alias"] for s in st.get("servers", [])
                    if s.get("state") in ("active", "activating"))
        if st.get("busy"):
            raise RuntimeError(f"game-control busy ({st.get('running_action')}); not sending {alias}-{action}")
        if up != sorted(act.get("expectUp", up)):
            raise RuntimeError(f"servers up changed since the approval ({act.get('expectUp')} -> {up}); "
                               f"not sending {alias}-{action}")
        code, body = await asyncio.to_thread(self.games_http, "POST", f"/{action}/{alias}")
        log.info("game %s-%s -> HTTP %s %s", alias, action, code, body)
        self.games_kick.set()
        if code != 202:
            raise RuntimeError(f"{alias}-{action}: HTTP {code} {body.get('error', '')}")

    # ---------- bring a Claude session to the front ----------

    @staticmethod
    def ancestors(pid):
        out = []
        while pid and pid > 1 and len(out) < 30:
            out.append(pid)
            try:
                with open(f"/proc/{pid}/status") as f:
                    pid = int(next(l for l in f if l.startswith("PPid:")).split()[1])
            except (OSError, StopIteration, ValueError):
                break
        return out

    async def focus_terminal(self, where):
        candidates = []
        sock, pane = where.get("tmux_socket"), where.get("tmux_pane")
        if sock and pane:
            tmux = ["tmux", "-S", sock]
            await self.run_out(*tmux, "select-window", "-t", pane)
            await self.run_out(*tmux, "select-pane", "-t", pane)
            _, sess = await self.run_out(*tmux, "display-message", "-p", "-t", pane, "#{session_name}")
            sess = sess.decode().strip()
            _, clients = await self.run_out(*tmux, "list-clients", "-t", sess, "-F", "#{client_pid}")
            for c in clients.decode().split():
                candidates += self.ancestors(int(c))
            if not clients.strip():
                # Nobody is looking at it: open a terminal on it.
                term = self.cfg.get("terminal", ["alacritty", "-e"])
                subprocess.Popen(term + ["tmux", "-S", sock, "attach", "-t", sess],
                                 start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log.info("focus: no client on tmux %s, opened a terminal", sess)
                return
        else:
            candidates = self.ancestors(where.get("pid", 0))
        await self.kwin_activate(candidates)

    def tmux_socket(self, where):
        return where.get("tmux_socket") or os.path.join(
            os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
            f"tmux-{os.getuid()}", "default")

    async def claude_new(self, act):
        """A fresh (or resumed) Claude Code session in tmux, in front of you.
        Every session gets the deck for free: the hooks and keybindings are
        global (~/.claude), so voice, status and approvals just work."""
        c = self.cfg.get("claude", {})
        cwd = os.path.expanduser(act.get("cwd") or c.get("cwd", "~"))
        cmd = [c.get("bin", "claude")] + (["--continue"] if act.get("resume") else [])
        if act.get("prompt"):
            cmd.append(act["prompt"])
        where = act.get("where") or {}
        sock = self.tmux_socket(where)
        tmux = ["tmux", "-S", sock]
        sess = ""
        if where.get("tmux_pane"):
            _, out = await self.run_out(*tmux, "display-message", "-p", "-t", where["tmux_pane"],
                                        "#{session_name}")
            sess = out.decode().strip()
        if not sess:
            rc, out = await self.run_out(*tmux, "list-sessions", "-F", "#{session_name}")
            sess = out.decode().split()[0] if rc == 0 and out.strip() else ""
        if not sess:
            term = self.cfg.get("terminal", ["alacritty", "-e"])
            subprocess.Popen(term + ["tmux", "-S", sock, "new-session", "-A", "-s", "claude",
                                     "-c", cwd, "--"] + cmd,
                             start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log.info("claude-new: no tmux server, opened a terminal with a new one")
            return
        rc, out = await self.run_out(*tmux, "new-window", "-P", "-F", "#{pane_id}",
                                     "-t", f"{sess}:", "-c", cwd, "--", *cmd)
        pane = out.decode().strip()
        if rc or not pane:
            log.warning("claude-new: tmux new-window failed (rc %s)", rc)
            return
        log.info("claude-new: %s in tmux %s pane %s", " ".join(cmd), sess, pane)
        await self.focus_terminal({"tmux_socket": sock, "tmux_pane": pane})

    async def kwin_activate(self, pids):
        """Raise the first window whose pid is in `pids`, via a one-shot KWin
        script (Wayland gives no other way to focus another app's window)."""
        if not pids:
            return
        js = (
            "const pids = %s;\n"
            "const wins = workspace.windowList();\n"
            "for (const p of pids) {\n"
            "  const w = wins.find(w => w.pid === p && w.normalWindow);\n"
            "  if (w) { w.minimized = false; workspace.currentDesktop = w.desktops[0] || workspace.currentDesktop;\n"
            "           workspace.activeWindow = w; break; }\n"
            "}\n"
        ) % json.dumps(pids)
        path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "deckd-focus.js")
        with open(path, "w") as f:
            f.write(js)
        q = ["qdbus", "org.kde.KWin", "/Scripting"]
        await self.run_out(*q, "org.kde.kwin.Scripting.unloadScript", "deckd-focus")
        rc, out = await self.run_out(*q, "org.kde.kwin.Scripting.loadScript", path, "deckd-focus")
        sid = out.decode().strip()
        if rc or not sid.lstrip("-").isdigit() or int(sid) < 0:
            log.warning("focus: KWin refused the script (%s)", sid)
            return
        await self.run_out("qdbus", "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.run")
        log.info("focus: asked KWin to raise one of %s", pids[:6])

    # ---------- dictation (local Whisper) ----------

    def set_dictation(self, st):
        self.state["dictation"] = st
        self.push()

    def dictate(self, down):
        if down:
            if self.rec:
                return
            fd, wav = tempfile.mkstemp(prefix="deckd-dictate-", suffix=".wav")
            os.close(fd)
            proc = subprocess.Popen(
                ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16", wav],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.rec = (proc, wav, time.monotonic())
            self.set_dictation("recording")
            log.info("dictation: recording")
        elif self.rec:
            proc, wav, t0 = self.rec
            self.rec = None
            proc.send_signal(signal.SIGINT)  # pw-record finalizes the WAV header
            self.loop.create_task(self.finish_dictation(proc, wav, time.monotonic() - t0))

    async def finish_dictation(self, proc, wav, held):
        d = self.cfg["dictation"]
        try:
            await asyncio.to_thread(proc.wait, 3)
            if held < 0.4:
                log.info("dictation: %.2fs is too short, ignored", held)
                return
            self.set_dictation("transcribing")
            t0 = time.monotonic()
            p = await asyncio.create_subprocess_exec(
                d["whisperCli"], "-m", d["model"], "-f", wav, "-l", d.get("language", "en"),
                "-nt", "-np",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await p.communicate()
            text = " ".join(out.decode(errors="replace").split())
            text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text).strip()  # [BLANK_AUDIO], (music)
            log.info("dictation: %.1fs audio -> %d chars in %.2fs",
                     held, len(text), time.monotonic() - t0)
            if text:
                await self.paste(text + " ")
        except (OSError, subprocess.TimeoutExpired, KeyError) as e:
            log.warning("dictation failed: %s", e)
        finally:
            try:
                os.unlink(wav)
            except OSError:
                pass
            self.set_dictation("idle")

    async def run_out(self, *argv, data=None):
        p = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await p.communicate(data)
        return p.returncode, out

    async def paste(self, text):
        """Clipboard + paste keystroke, then put the old clipboard back.
        Instant for any length and any character, unlike typing via uinput."""
        rc, old = await self.run_out("wl-paste", "--no-newline", "--type", "text/plain")
        await self.run_out("wl-copy", "--type", "text/plain", data=text.encode())
        await asyncio.sleep(0.05)
        keys = self.cfg["dictation"].get("pasteKeys", ["KEY_LEFTCTRL", "KEY_LEFTSHIFT", "KEY_V"])
        self.key_hold({"keys": keys}, True)
        await asyncio.sleep(0.03)
        self.key_hold({"keys": keys}, False)
        await asyncio.sleep(0.5)  # let the app read it before restoring
        if rc == 0:
            await self.run_out("wl-copy", "--type", "text/plain", data=old)

    # ---------- screenshot -> Claude ----------

    SPECTACLE_MODES = {"region": "--region", "fullscreen": "--fullscreen", "monitor": "--current"}

    async def screenshot(self, act):
        """Spectacle grabs a region (or screen), the PNG goes on the clipboard,
        and the target Claude session's tmux pane gets ctrl+v, which is Claude
        Code's own image paste (it reads the clipboard with wl-paste)."""
        if self.state["screenshot"] != "idle":
            return  # already waiting for a drag
        flag = self.SPECTACLE_MODES.get(act.get("mode", "region"))
        if not flag:
            raise RuntimeError(f"unknown screenshot mode {act.get('mode')!r}")
        fd, png = tempfile.mkstemp(prefix="deckd-shot-", suffix=".png",
                                   dir=os.environ.get("XDG_RUNTIME_DIR"))
        os.close(fd)
        os.unlink(png)  # spectacle writes it only if a shot was actually taken
        self.state["screenshot"] = "capturing"
        self.push()

        async def clip_has_png():
            _, types = await self.run_out("wl-paste", "--list-types")
            return b"image/png" in types.split()

        image = None
        try:
            had_png = await clip_has_png()
            p = await asyncio.create_subprocess_exec(
                "spectacle", "--background", "--nonotify", flag,
                "--output", png,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(p.wait(), 120)  # nobody dragged: give up
            except asyncio.TimeoutError:
                p.kill()
                await p.wait()
            if os.path.exists(png) and os.path.getsize(png):
                with open(png, "rb") as f:
                    image = f.read()
            elif not had_png and await clip_has_png():
                # Accepted with the overlay's Copy (or ctrl+c) instead of
                # Enter: spectacle skips --output and copies it instead.
                _, image = await self.run_out("wl-paste", "--type", "image/png")
            if not image:
                log.info("screenshot: cancelled")
                return
        finally:
            try:
                os.unlink(png)
            except OSError:
                pass
            self.state["screenshot"] = "idle"
            self.push()

        rc, old = await self.run_out("wl-paste", "--no-newline", "--type", "text/plain")
        await self.run_out("wl-copy", "--type", "image/png", data=image)
        where = act.get("where") or {}
        sock, pane = where.get("tmux_socket"), where.get("tmux_pane")
        if not (sock and pane):
            log.info("screenshot: %d bytes on the clipboard (no Claude tmux pane to paste into)",
                     len(image))
            return
        await self.focus_terminal(where)
        tmux = ["tmux", "-S", sock]

        async def images():
            _, out = await self.run_out(*tmux, "capture-pane", "-p", "-t", pane)
            return out.count(b"[Image #")

        before = await images()
        await self.run_out(*tmux, "send-keys", "-t", pane, "C-v")
        # Claude Code reads the clipboard on its own time (~0.4s for a 3 MB
        # PNG); only put the old clipboard back once its [Image #N] shows up.
        for _ in range(50):
            await asyncio.sleep(0.1)
            if await images() > before:
                log.info("screenshot: %d bytes pasted into Claude (%s)", len(image), pane)
                if rc == 0:
                    await self.run_out("wl-copy", "--type", "text/plain", data=old)
                return
        log.warning("screenshot: no [Image #] appeared in %s; left the image on the clipboard",
                    pane)

    # ---------- OBS ----------

    def on_obs_state(self, up):
        self.state["obs"] = up
        if up:
            self.loop.create_task(self.sync_obs())
        else:
            self.state.update(scene=None, record=False, stream=False, muted={})
        self.push()

    async def sync_obs(self):
        try:
            scene = await self.obs.request("GetCurrentProgramScene")
            self.state["scene"] = scene.get("sceneName") or scene.get("currentProgramSceneName")
            self.state["record"] = (await self.obs.request("GetRecordStatus"))["outputActive"]
            self.state["stream"] = (await self.obs.request("GetStreamStatus"))["outputActive"]
            for act in self.actions():
                if act.get("type") == "obs-mute":
                    try:
                        r = await self.obs.request("GetInputMute", {"inputName": act["input"]})
                        self.state["muted"][act["input"]] = r["inputMuted"]
                    except RuntimeError as e:
                        log.warning("%s", e)
        except (ConnectionError, RuntimeError, asyncio.TimeoutError) as e:
            log.warning("OBS sync failed: %s", e)
        self.push()

    def on_obs_event(self, etype, data):
        if etype == "CurrentProgramSceneChanged":
            self.state["scene"] = data.get("sceneName")
        elif etype == "RecordStateChanged":
            self.state["record"] = data.get("outputActive", False)
        elif etype == "StreamStateChanged":
            self.state["stream"] = data.get("outputActive", False)
        elif etype == "InputMuteStateChanged":
            self.state["muted"][data["inputName"]] = data["inputMuted"]
        else:
            return
        log.info("OBS %s %s", etype, data)
        self.push()

    # ---------- Discord ----------

    def on_discord_state(self, up):
        self.state["discord"] = up
        if not up:
            self.state["voice"] = {"mute": False, "deaf": False}
        self.push()

    def on_discord_event(self, evt, data):
        if evt != "VOICE_SETTINGS_UPDATE":
            return
        new = {"mute": bool(data.get("mute")), "deaf": bool(data.get("deaf"))}
        if new != self.state["voice"]:
            log.info("Discord voice %s", new)
            self.state["voice"] = new
            self.push()

    # ---------- audio (PipeWire) ----------

    async def pw_nodes(self):
        proc = await asyncio.create_subprocess_exec(
            "pw-dump", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await proc.communicate()
        return json.loads(out or b"[]")

    async def watch_sink(self):
        """Track the default output so audio-sink keys can light up."""
        wanted = any(a.get("type") == "audio-sink" for a in self.actions())
        while wanted:
            try:
                sink = None
                for obj in await self.pw_nodes():
                    if obj.get("type") == "PipeWire:Interface:Metadata" and (
                        obj.get("props", {}).get("metadata.name") == "default"
                    ):
                        for m in obj.get("metadata", []):
                            if m.get("key") == "default.audio.sink":
                                v = m.get("value")
                                sink = v.get("name") if isinstance(v, dict) else None
                if sink != self.state["sink"]:
                    self.state["sink"] = sink
                    self.push()
            except (OSError, ValueError) as e:
                log.debug("pw-dump: %s", e)
            await asyncio.sleep(3)

    async def set_sink(self, name):
        for obj in await self.pw_nodes():
            props = (obj.get("info") or {}).get("props") or {}
            if props.get("node.name") == name:
                await (await asyncio.create_subprocess_exec("wpctl", "set-default", str(obj["id"]))).wait()
                self.state["sink"] = name
                self.push()
                return
        raise RuntimeError(f"no PipeWire node named {name!r}")

    # ---------- actions ----------

    async def run_action(self, act):
        t = act.get("type")
        log.info("key -> %s", act)
        try:
            if t == "obs-scene":
                await self.obs.request("SetCurrentProgramScene", {"sceneName": act["scene"]})
            elif t == "obs-record":
                await self.obs.request("ToggleRecord")
            elif t == "obs-stream":
                await self.obs.request("ToggleStream")
            elif t == "obs-mute":
                await self.obs.request("ToggleInputMute", {"inputName": act["input"]})
            elif t == "obs-request":
                await self.obs.request(act["request"], act.get("data"))
            elif t in DISCORD_ACTIONS:
                if not self.discord.connected:
                    self.discord.kick.set()  # retry a dismissed Authorize
                    raise ConnectionError("Discord not connected")
                field = "mute" if t == "discord-mute" else "deaf"
                await self.discord.command("SET_VOICE_SETTINGS", {field: not self.state["voice"][field]})
            elif t == "claude-new":
                await self.claude_new(act)
            elif t == "silence":
                await self.silence(act)
            elif t == "game-post":
                await self.game_post(act)
            elif t == "games-refresh":
                self.games_kick.set()
            elif t == "mc-console":
                await self.mc_console(act)
            elif t == "notify":
                subprocess.Popen(["notify-send", "--app-name=Stream Deck", act.get("title", ""),
                                  act.get("body", "")[:2000]], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            elif t == "tmux-keys":
                w = act.get("where") or {}
                await self.run_out("tmux", "-S", self.tmux_socket(w), "send-keys",
                                   "-t", w["tmux_pane"], *act["keys"])
            elif t == "focus-terminal":
                await self.focus_terminal(act.get("where") or {})
            elif t == "screenshot":
                await self.screenshot(act)
            elif t == "audio-sink":
                await self.set_sink(act["sink"])
            elif t == "exec":
                subprocess.Popen(
                    act["argv"], start_new_session=True, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            else:
                log.warning("unknown action type %r", t)
        except (ConnectionError, RuntimeError, asyncio.TimeoutError, OSError) as e:
            log.warning("action %s failed: %s", t, e)


async def main(path):
    with open(path) as f:
        cfg = json.load(f)
    loop = asyncio.get_running_loop()
    agent = Agent(cfg, loop)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tasks = [
        asyncio.create_task(agent.run_gate_link()),
        asyncio.create_task(agent.obs.run()),
        asyncio.create_task(agent.discord.run()),
        asyncio.create_task(agent.watch_sink()),
        asyncio.create_task(agent.watch_health()),
        asyncio.create_task(agent.watch_elastic()),
        asyncio.create_task(agent.watch_minecraft()),
        asyncio.create_task(agent.watch_games()),
    ]
    await stop.wait()
    agent.release_all_keys()
    for t in tasks:
        t.cancel()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("DECKD_LOG", "INFO"), format="%(levelname)s %(message)s")
    if len(sys.argv) != 2:
        sys.exit("usage: session.py <config.json>")
    asyncio.run(main(sys.argv[1]))
