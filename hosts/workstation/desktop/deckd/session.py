"""deckd-session: the desktop-session half of deckd (a systemd user service).

The deck itself belongs to deckd-gate (gate.py), a separate system user, so
this process can't open it. Instead it connects to the gate's session.sock:

  gate -> agent  {"action": {...}}   a key was pressed; do it here
  agent -> gate  {"state": {...}}    app state, so the gate can light keys

It keeps the connections that need the user's session:
  - OBS, over obs-websocket v5 (password read from OBS's own config)
  - Discord, over its local RPC socket ($XDG_RUNTIME_DIR/discord-ipc-N)
and runs exec / audio actions as the user.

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
        }
        self.rec = None  # (process, wav path, start time) while recording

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
            elif t == "focus-terminal":
                await self.focus_terminal(act.get("where") or {})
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
