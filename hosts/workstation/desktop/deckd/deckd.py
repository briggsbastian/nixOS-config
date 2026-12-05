"""deckd: a small declarative Stream Deck daemon.

The whole deck (pages, keys, labels, actions) comes from one JSON file that
Nix generates (see ../deckd.nix). There is no GUI and no state of its own: a
rebuild + service restart is how you change it.

Three long-lived connections, each retried forever on its own:
  - the deck, over USB HID (python-elgato-streamdeck / hidapi)
  - OBS, over obs-websocket v5
  - Discord, over its local RPC socket ($XDG_RUNTIME_DIR/discord-ipc-N)

OBS and Discord events (scene changed, recording started, muted ...) drive
which keys are drawn "active", so the deck reflects the apps even when you
change things inside the apps themselves.

Usage: deckd.py <config.json>
"""

import asyncio
import base64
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
from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper

log = logging.getLogger("deckd")

# obs-websocket v5 opcodes and event subscription bits.
OP_HELLO, OP_IDENTIFY, OP_IDENTIFIED = 0, 1, 2
OP_EVENT, OP_REQUEST, OP_RESPONSE = 5, 6, 7
SUB_GENERAL, SUB_SCENES, SUB_INPUTS, SUB_OUTPUTS = 1, 4, 8, 64

OBS_ACTIONS = {"obs-scene", "obs-record", "obs-stream", "obs-mute", "obs-request"}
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


class Deck:
    """Owns the physical deck: (re)attach, draw pages, dispatch presses."""

    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.deck = None
        self.page = cfg["startPage"]
        self.pressed = set()
        self.obs = Obs(cfg.get("obs", {}), self.on_obs_event, self.on_obs_state)
        self.discord = Discord(
            cfg.get("discord", {}), self.on_discord_event, self.on_discord_state
        )
        # What OBS currently says; drives "active" key styling.
        self.state = {"scene": None, "record": False, "stream": False, "muted": {}}
        self.voice = {"mute": False, "deaf": False}  # Discord's own buttons
        self.font_path = cfg["font"]
        self._image_cache = {}

    # ---------- OBS side ----------

    def on_obs_state(self, up):
        if up:
            self.loop.create_task(self.sync_obs())
        else:
            self.state.update(scene=None, record=False, stream=False, muted={})
        self.redraw()

    async def sync_obs(self):
        """Pull initial state right after connecting."""
        try:
            scene = await self.obs.request("GetCurrentProgramScene")
            self.state["scene"] = scene.get("sceneName") or scene.get(
                "currentProgramSceneName"
            )
            self.state["record"] = (await self.obs.request("GetRecordStatus"))[
                "outputActive"
            ]
            self.state["stream"] = (await self.obs.request("GetStreamStatus"))[
                "outputActive"
            ]
            for spec in self.all_keys():
                act = spec.get("action", {})
                if act.get("type") == "obs-mute":
                    name = act["input"]
                    try:
                        r = await self.obs.request("GetInputMute", {"inputName": name})
                        self.state["muted"][name] = r["inputMuted"]
                    except RuntimeError as e:
                        log.warning("%s", e)
        except (ConnectionError, RuntimeError, asyncio.TimeoutError) as e:
            log.warning("OBS sync failed: %s", e)
        self.redraw()

    def on_obs_event(self, etype, data):
        if etype == "CurrentProgramSceneChanged":
            self.state["scene"] = data.get("sceneName")
        elif etype == "RecordStateChanged":
            self.state["record"] = data.get("outputActive", False)
        elif etype == "StreamStateChanged":
            self.state["stream"] = data.get("outputActive", False)
        elif etype == "InputMuteStateChanged":
            self.state["muted"][data["inputName"]] = data["inputMuted"]
        elif etype == "ExitStarted":
            log.info("OBS is shutting down")
        else:
            return
        log.info("OBS %s %s", etype, data)
        self.redraw()

    # ---------- Discord side ----------

    def on_discord_state(self, up):
        if not up:
            self.voice = {"mute": False, "deaf": False}
        self.redraw()

    def on_discord_event(self, evt, data):
        if evt != "VOICE_SETTINGS_UPDATE":
            return
        new = {"mute": bool(data.get("mute")), "deaf": bool(data.get("deaf"))}
        if new != self.voice:
            log.info("Discord voice %s", new)
            self.voice = new
            self.redraw()

    # ---------- config helpers ----------

    def all_keys(self):
        for page in self.cfg["pages"].values():
            for spec in page:
                if spec:
                    yield spec

    def key_spec(self, idx):
        keys = self.cfg["pages"][self.page]
        return keys[idx] if idx < len(keys) else None

    def is_active(self, spec):
        act = spec.get("action") or {}
        t = act.get("type")
        if t == "obs-scene":
            return self.state["scene"] == act["scene"]
        if t == "obs-record":
            return self.state["record"]
        if t == "obs-stream":
            return self.state["stream"]
        if t == "obs-mute":
            return self.state["muted"].get(act["input"], False)
        if t == "discord-mute":
            return self.voice["mute"]
        if t == "discord-deafen":
            return self.voice["deaf"]
        if t == "page":
            return act["page"] == self.page
        return False

    # ---------- drawing ----------

    def render(self, spec, pressed):
        style = dict(self.cfg.get("style", {}))
        active = self.is_active(spec)
        t = (spec.get("action") or {}).get("type")
        offline = (t in OBS_ACTIONS and not self.obs.connected) or (
            t in DISCORD_ACTIONS and not self.discord.connected
        )
        bg = spec.get("color", style.get("color", "#1e1e2e"))
        fg = spec.get("textColor", style.get("textColor", "#cdd6f4"))
        if active:
            bg = spec.get("activeColor", style.get("activeColor", "#a6e3a1"))
            fg = spec.get("activeTextColor", style.get("activeTextColor", "#11111b"))
        if offline:
            bg, fg = "#181825", "#585b70"
        label = spec.get("label", "")
        if active and "activeLabel" in spec:
            label = spec["activeLabel"]

        key = (bg, fg, label, spec.get("icon"), pressed)
        if key in self._image_cache:
            return self._image_cache[key]

        img = PILHelper.create_key_image(self.deck, background=bg)
        w, h = img.size
        draw = ImageDraw.Draw(img)
        icon = spec.get("icon")
        text_top = 0
        if icon:
            try:
                ic = Image.open(icon).convert("RGBA")
                box = int(h * (0.62 if label else 0.9))
                ic.thumbnail((box, box))
                img.paste(ic, ((w - ic.width) // 2, 4), ic)
                text_top = 4 + ic.height
            except OSError as e:
                log.warning("icon %s: %s", icon, e)
        if label:
            self._draw_label(draw, label, fg, w, h, text_top)
        if pressed:
            draw.rectangle((0, 0, w - 1, h - 1), outline=fg, width=4)
        native = PILHelper.to_native_key_format(self.deck, img)
        self._image_cache[key] = native
        return native

    def _draw_label(self, draw, label, fg, w, h, top):
        lines = label.split("\n")
        avail_h = h - top - 6
        size = int(self.cfg.get("style", {}).get("fontSize", 16))
        while size > 8:
            font = ImageFont.truetype(self.font_path, size)
            widths = [draw.textlength(line, font=font) for line in lines]
            line_h = size + 2
            if max(widths) <= w - 6 and line_h * len(lines) <= avail_h:
                break
            size -= 1
        total = line_h * len(lines)
        y = top + (avail_h - total) // 2 + 3
        for line in lines:
            draw.text((w / 2, y), line, font=font, fill=fg, anchor="ma")
            y += line_h

    def redraw(self):
        if not self.deck:
            return
        try:
            with self.deck:
                for idx in range(self.deck.key_count()):
                    spec = self.key_spec(idx)
                    if spec:
                        self.deck.set_key_image(
                            idx, self.render(spec, idx in self.pressed)
                        )
                    else:
                        self.deck.set_key_image(idx, None)
        except Exception as e:  # transport errors mid-unplug
            log.warning("draw failed: %s", e)

    # ---------- presses ----------

    def on_key(self, _deck, idx, down):
        # Called on the library's reader thread: hop to the event loop.
        self.loop.call_soon_threadsafe(self._on_key, idx, down)

    def _on_key(self, idx, down):
        if down:
            self.pressed.add(idx)
        else:
            self.pressed.discard(idx)
        spec = self.key_spec(idx)
        if not spec:
            return
        self.redraw_key(idx)
        if down:
            self.loop.create_task(self.run_action(spec.get("action") or {}))

    def redraw_key(self, idx):
        spec = self.key_spec(idx)
        if not (self.deck and spec):
            return
        try:
            with self.deck:
                self.deck.set_key_image(idx, self.render(spec, idx in self.pressed))
        except Exception as e:
            log.warning("draw failed: %s", e)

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
                await self.discord.command(
                    "SET_VOICE_SETTINGS", {field: not self.voice[field]}
                )
            elif t == "exec":
                subprocess.Popen(
                    act["argv"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            elif t == "page":
                self.page = act["page"]
                self.pressed.clear()
                self.redraw()
            elif t:
                log.warning("unknown action type %r", t)
        except (ConnectionError, RuntimeError, asyncio.TimeoutError, OSError) as e:
            log.warning("action %s failed: %s", t, e)

    # ---------- device lifecycle ----------

    def attach(self):
        serial_want = self.cfg.get("serial")
        for d in DeviceManager().enumerate():
            if not d.is_visual():
                continue
            try:
                d.open()
            except Exception as e:
                log.debug("open failed: %s", e)
                continue
            serial = d.get_serial_number()
            if serial_want and serial != serial_want:
                d.close()
                continue
            d.reset()
            d.set_brightness(int(self.cfg.get("brightness", 70)))
            d.set_key_callback(self.on_key)
            self.deck = d
            self._image_cache.clear()
            log.info("attached %s (serial %s, %d keys)", d.deck_type(), serial, d.key_count())
            self.redraw()
            return True
        return False

    async def watch_device(self):
        while True:
            if self.deck and not self.deck.connected():
                log.info("deck unplugged")
                try:
                    self.deck.close()
                except Exception:
                    pass
                self.deck = None
                self.pressed.clear()
            if not self.deck:
                try:
                    self.attach()
                except Exception as e:
                    log.warning("attach failed: %s", e)
                    self.deck = None
            await asyncio.sleep(2)

    def shutdown(self):
        if self.deck:
            try:
                with self.deck:
                    self.deck.reset()
                    self.deck.close()
            except Exception:
                pass


async def main(path):
    with open(path) as f:
        cfg = json.load(f)
    loop = asyncio.get_running_loop()
    deck = Deck(cfg, loop)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tasks = [
        asyncio.create_task(deck.watch_device()),
        asyncio.create_task(deck.obs.run()),
        asyncio.create_task(deck.discord.run()),
    ]
    await stop.wait()
    for t in tasks:
        t.cancel()
    deck.shutdown()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("DECKD_LOG", "INFO"),
        format="%(levelname)s %(message)s",
    )
    if len(sys.argv) != 2:
        sys.exit("usage: deckd.py <config.json>")
    asyncio.run(main(sys.argv[1]))
