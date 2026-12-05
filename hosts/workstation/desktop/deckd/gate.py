"""deckd-gate: the privileged half of deckd. It is the only process that can
open the Stream Deck.

It runs as the `deckd` system user. udev gives the deck's device nodes to
that user's group only, so nothing in the desktop session (the user, or
Claude Code running as that user) can open the deck or fake a key press.
That makes a physical press a real "a human was here" signal, like touching
a security key:

  * approvals: anyone may ask (deckctl approve / the Claude Code hook);
    only a finger on Allow answers yes.
  * rebuild: on an approved request the gate starts deckd-rebuild.service,
    which polkit lets the `deckd` user start and nobody else.

The gate draws every key and owns pages. Anything that has to run inside the
user's session (OBS, Discord, exec, audio) is forwarded to the session agent
(session.py), which connects to session.sock and reports app state back.

Sockets (in /run/deckd, peer uid checked against allowUids):
  session.sock  one session agent at a time; JSON lines both ways
  request.sock  one JSON request per connection, one JSON reply

Usage: gate.py <config.json>
"""

import asyncio
import json
import logging
import os
import signal
import socket
import struct
import sys
import textwrap
import time
import uuid

from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper

log = logging.getLogger("deckd-gate")

OBS_ACTIONS = {"obs-scene", "obs-record", "obs-stream", "obs-mute", "obs-request"}
DISCORD_ACTIONS = {"discord-mute", "discord-deafen"}
# Actions the session agent gets on BOTH edges (press and release).
HOLD_ACTIONS = {"key-hold", "dictate"}
GATE_ACTIONS = {"page", "rebuild", "claude-session", "claude-summary"}

CLAUDE_COLORS = {
    "working": ("#89b4fa", "#11111b"),
    "waiting": ("#f9e2af", "#11111b"),
    "idle": ("#313244", "#cdd6f4"),
}
# Bottom-right "what is Claude doing" key: worst state across sessions wins.
SUMMARY_LOOK = {
    "none": ("#181825", "#45475a", "Claude"),
    "waiting": ("#f9e2af", "#11111b", "Needs\nyou"),
    "working": ("#1e1e2e", "#89b4fa", "Working"),
    "done": ("#a6e3a1", "#11111b", "Done"),
}
REBUILD_LOOK = {
    "idle": ("Rebuild", None),
    "running": ("Rebuild\nrunning", ("#f9e2af", "#11111b")),
    "ok": ("Rebuild\nOK", ("#a6e3a1", "#11111b")),
    "failed": ("Rebuild\nFAILED", ("#f38ba8", "#11111b")),
}


def peer_uid(writer):
    sock = writer.get_extra_info("socket")
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Approval:
    def __init__(self, kind, title, detail, source=None, summary=""):
        self.id = str(uuid.uuid4())
        self.kind = kind  # "claude" | "rebuild" | "generic"
        self.title = title
        self.detail = detail
        self.summary = summary
        self.source = source
        self.created = time.time()
        self.fut = asyncio.get_running_loop().create_future()


class Gate:
    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.deck = None
        self.page = cfg["startPage"]
        self.pressed = set()
        self.held = {}  # key index -> hold action currently down
        self.font_path = cfg["font"]
        self.mono_path = cfg["monoFont"]
        self.allow_uids = set(cfg.get("allowUids", [0]))
        self.app = {}  # app state reported by the session agent
        self.agent = None  # StreamWriter of the connected session agent
        self.approvals = []
        self.claude = {}  # session_id -> {"state", "label", "t"}
        self.tick = 0
        self.rebuild = "idle"
        self.rebuild_ts = None  # last ExecMainStartTimestampMonotonic seen
        self.await_new_run = False  # started a run; ignore the old result
        self._cache = {}

    # ---------------- what a key looks like ----------------

    def look(self, spec):
        """-> (bg, fg, label, offline) for a page key."""
        style = self.cfg.get("style", {})
        act = spec.get("action") or {}
        t = act.get("type")
        bg = spec.get("color", style.get("color", "#1e1e2e"))
        fg = spec.get("textColor", style.get("textColor", "#cdd6f4"))
        label = spec.get("label", "")
        active_colors = (
            spec.get("activeColor", style.get("activeColor", "#a6e3a1")),
            spec.get("activeTextColor", style.get("activeTextColor", "#11111b")),
        )

        if t == "claude-session":
            sessions = sorted(self.claude.values(), key=lambda kv: kv["t"])
            slot = act.get("slot", 0)
            if slot >= len(sessions):
                return "#181825", "#45475a", "Claude\n-", False
            s = sessions[slot]
            bg, fg = CLAUDE_COLORS.get(s["state"], CLAUDE_COLORS["idle"])
            return bg, fg, f"{s['label'][:9]}\n{s['state']}", False
        if t == "claude-summary":
            state = self.claude_summary()
            bg, fg, label = SUMMARY_LOOK[state]
            return bg, fg, label, False
        if t == "rebuild":
            label, colors = REBUILD_LOOK[self.rebuild]
            if colors:
                bg, fg = colors
            return bg, fg, label, False

        offline = False
        if t not in GATE_ACTIONS:
            offline = not self.agent
            if t in OBS_ACTIONS:
                offline = offline or not self.app.get("obs")
            if t in DISCORD_ACTIONS:
                offline = offline or not self.app.get("discord")
        if offline:
            return "#181825", "#585b70", label, True
        if t == "dictate":
            st = self.app.get("dictation", "idle")
            if st == "recording":
                return "#f38ba8", "#11111b", "Listening", False
            if st == "transcribing":
                return "#f9e2af", "#11111b", "Writing", False
        if self.is_active(act):
            bg, fg = active_colors
            label = spec.get("activeLabel", label)
        return bg, fg, label, False

    def session_to_focus(self):
        """Who most needs you: waiting first, then the latest to finish,
        then the latest to start working."""
        rank = {"waiting": 0, "idle": 1, "working": 2}
        best = sorted(self.claude.values(),
                      key=lambda s: (rank.get(s["state"], 3), -s.get("changed", 0)))
        return best[0] if best else None

    async def focus_session(self, sess):
        if sess and sess.get("where"):
            log.info("focus Claude session %r (%s)", sess["label"], sess["state"])
            await self.send_agent({"action": {"type": "focus-terminal", "where": sess["where"]}})

    def claude_summary(self):
        states = {s["state"] for s in self.claude.values()}
        if not states:
            return "none"
        for st in ("waiting", "working"):
            if st in states:
                return st
        return "done"

    def bar_for(self, spec):
        """Progress bar under a claude-summary key: a sliding block while
        working (Claude gives no real percentage), full when done."""
        if (spec.get("action") or {}).get("type") != "claude-summary":
            return None
        st = self.claude_summary()
        if st == "working":
            return ("slide", self.tick % 12)
        if st == "done":
            return ("full", 0)
        return None

    def is_active(self, act):
        t = act.get("type")
        a = self.app
        if t == "obs-scene":
            return a.get("scene") == act["scene"]
        if t == "obs-record":
            return bool(a.get("record"))
        if t == "obs-stream":
            return bool(a.get("stream"))
        if t == "obs-mute":
            return bool(a.get("muted", {}).get(act["input"]))
        if t == "discord-mute":
            return bool(a.get("voice", {}).get("mute"))
        if t == "discord-deafen":
            return bool(a.get("voice", {}).get("deaf"))
        if t == "audio-sink":
            return a.get("sink") == act["sink"]
        if t == "page":
            return act["page"] == self.page
        return False

    # ---------------- drawing ----------------

    def key_size(self):
        return self.deck.key_image_format()["size"]

    def _fit_text(self, draw, text, path, box_w, box_h, start):
        lines = text.split("\n")
        size = start
        while size > 8:
            font = ImageFont.truetype(path, size)
            line_h = size + 2
            if (
                max(draw.textlength(line, font=font) for line in lines) <= box_w
                and line_h * len(lines) <= box_h
            ):
                break
            size -= 1
        return font, line_h, lines

    def key_image(self, bg, fg, label, pressed, icon=None, bar=None):
        ck = (bg, fg, label, pressed, icon, bar)
        if ck in self._cache:
            return self._cache[ck]
        w, h = self.key_size()
        img = Image.new("RGB", (w, h), bg)
        draw = ImageDraw.Draw(img)
        top = 0
        if icon:
            try:
                ic = Image.open(icon).convert("RGBA")
                box = int(h * (0.62 if label else 0.9))
                ic.thumbnail((box, box))
                img.paste(ic, ((w - ic.width) // 2, 4), ic)
                top = 4 + ic.height
            except OSError as e:
                log.warning("icon %s: %s", icon, e)
        if label:
            size = int(self.cfg.get("style", {}).get("fontSize", 16))
            font, line_h, lines = self._fit_text(
                draw, label, self.font_path, w - 6, h - top - 6, size
            )
            y = top + (h - top - 6 - line_h * len(lines)) // 2 + 3
            for line in lines:
                draw.text((w / 2, y), line, font=font, fill=fg, anchor="ma")
                y += line_h
        if bar:
            kind, phase = bar
            y0, y1 = h - 14, h - 6
            draw.rectangle((6, y0, w - 7, y1), fill="#313244")
            if kind == "full":
                draw.rectangle((6, y0, w - 7, y1), fill="#11111b")
            else:
                seg = (w - 12) // 3
                span = (w - 12) + seg
                x = 6 - seg + (phase * span) // 12
                draw.rectangle((max(6, x), y0, min(w - 7, x + seg), y1), fill=fg)
        if pressed:
            draw.rectangle((0, 0, w - 1, h - 1), outline=fg, width=4)
        native = PILHelper.to_native_key_format(self.deck, img)
        if len(self._cache) > 512:
            self._cache.clear()
        self._cache[ck] = native
        return native

    def overlay_images(self):
        """Approval screen: text across the top two rows, buttons below."""
        a = self.approvals[0]
        rows, cols = self.deck.key_layout()
        w, h = self.key_size()
        text_rows = rows - 1
        canvas = Image.new("RGB", (w * cols, h * text_rows), "#11111b")
        draw = ImageDraw.Draw(canvas)
        W, H = w * cols, h * text_rows
        # Title (tool / source), then the human summary BIG, then a scrap of
        # the raw command small. The full command is in the terminal prompt
        # and the desktop notification; the deck only has to say what it asks.
        title_font = ImageFont.truetype(self.font_path, 16)
        draw.text((8, 6), a.title[:48], font=title_font, fill="#f9e2af")
        big = a.summary or (a.detail.splitlines() or [""])[0]
        big_font, line_h, lines = None, 0, []
        for size in (26, 22, 19, 16):
            big_font = ImageFont.truetype(self.font_path, size)
            per_line = max(8, int((W - 16) // max(1, draw.textlength("n", font=big_font))))
            lines = textwrap.wrap(big, per_line) or [""]
            line_h = size + 4
            if len(lines) <= 2 and all(draw.textlength(l, font=big_font) <= W - 16 for l in lines):
                break
        lines = lines[:2]
        y = 30
        for line in lines:
            draw.text((8, y), line, font=big_font, fill="#cdd6f4")
            y += line_h
        if a.summary and a.detail:
            mono = ImageFont.truetype(self.mono_path, 13)
            raw = " ".join(a.detail.split())
            per = int((W - 16) // max(1, draw.textlength("M", font=mono)))
            scrap = textwrap.wrap(raw, per)[:2]
            if len(raw) > per * 2:
                scrap[-1] = scrap[-1][: per - 1] + "\u2026"
            y = max(y + 6, H - 2 * 16 - 6)
            for line in scrap:
                draw.text((8, y), line, font=mono, fill="#7f849c")
                y += 16
        images = {}
        for r in range(text_rows):
            for c in range(cols):
                tile = canvas.crop((c * w, r * h, (c + 1) * w, (r + 1) * h))
                images[r * cols + c] = PILHelper.to_native_key_format(self.deck, tile)
        base = text_rows * cols
        count = f"{1}/{len(self.approvals)}" if len(self.approvals) > 1 else ""
        buttons = {
            base: ("#a6e3a1", "#11111b", "Allow"),
            base + cols - 1: ("#f38ba8", "#11111b", "Deny"),
        }
        if a.kind == "claude":
            buttons[base + cols // 2] = ("#313244", "#cdd6f4", "Ask in\nterminal")
        if count:
            buttons[base + cols - 2] = ("#11111b", "#cdd6f4", count)
        for i in range(base, base + cols):
            bg, fg, label = buttons.get(i, ("#11111b", "#11111b", ""))
            images[i] = self.key_image(bg, fg, label, i in self.pressed)
        return images

    def redraw(self):
        if not self.deck:
            return
        try:
            if self.approvals:
                images = self.overlay_images()
                with self.deck:
                    for idx in range(self.deck.key_count()):
                        self.deck.set_key_image(idx, images.get(idx))
                return
            keys = self.cfg["pages"][self.page]
            with self.deck:
                for idx in range(self.deck.key_count()):
                    spec = keys[idx] if idx < len(keys) else None
                    if spec:
                        bg, fg, label, _ = self.look(spec)
                        img = self.key_image(bg, fg, label, idx in self.pressed,
                                             spec.get("icon"), self.bar_for(spec))
                        self.deck.set_key_image(idx, img)
                    else:
                        self.deck.set_key_image(idx, None)
        except Exception as e:  # transport errors mid-unplug
            log.warning("draw failed: %s", e)

    # ---------------- presses ----------------

    def on_key(self, _deck, idx, down):
        self.loop.call_soon_threadsafe(self._on_key, idx, down)

    def _on_key(self, idx, down):
        if down:
            self.pressed.add(idx)
        else:
            self.pressed.discard(idx)
        if self.approvals:
            if down:
                self.overlay_press(idx)
            self.redraw()
            return
        keys = self.cfg["pages"][self.page]
        spec = keys[idx] if idx < len(keys) else None
        self.redraw()
        if not spec:
            return
        act = spec.get("action") or {}
        if act.get("type") in HOLD_ACTIONS:
            if down:
                self.held[idx] = act
            elif idx in self.held:
                act = self.held.pop(idx)
            self.loop.create_task(self.send_agent({"action": act, "down": down}))
        elif down:
            self.loop.create_task(self.run_action(act))

    def release_held(self):
        """Never leave an injected key stuck down (unplug, page change ...)."""
        for act in self.held.values():
            self.loop.create_task(self.send_agent({"action": act, "down": False}))
        self.held.clear()

    def overlay_press(self, idx):
        rows, cols = self.deck.key_layout()
        base = (rows - 1) * cols
        a = self.approvals[0]
        decision = {
            base: "allow",
            base + cols - 1: "deny",
        }.get(idx)
        if idx == base + cols // 2 and a.kind == "claude":
            decision = "terminal"
        if decision:
            log.info("approval %r -> %s (physical press)", a.title, decision)
            self.resolve(a, decision)

    def resolve(self, a, decision):
        self.release_held()
        if a in self.approvals:
            self.approvals.remove(a)
        if not a.fut.done():
            a.fut.set_result(decision)
        self.pressed.clear()
        self.redraw()

    async def run_action(self, act):
        t = act.get("type")
        if t == "page":
            self.page = act["page"]
            self.redraw()
        elif t == "rebuild":
            self.loop.create_task(self.request_rebuild("deck key"))
        elif t == "claude-session":
            sessions = sorted(self.claude.values(), key=lambda kv: kv["t"])
            slot = act.get("slot", 0)
            if slot < len(sessions):
                await self.focus_session(sessions[slot])
        elif t == "claude-summary":
            sess = self.session_to_focus()
            if sess:
                await self.focus_session(sess)
            else:
                self.page = act.get("page", "claude")
                self.redraw()
        elif t:
            await self.send_agent({"action": act})

    # ---------------- rebuild ----------------

    async def request_rebuild(self, source):
        if self.rebuild == "running":
            return "running"
        a = Approval(
            "rebuild",
            f"Rebuild {self.cfg['hostName']}?  ({source})",
            self.cfg.get("rebuildDetail", ""),
            source,
            summary="Rebuild this machine",
        )
        decision = await self.ask(a, timeout=self.cfg.get("approvalTimeout", 300))
        if decision != "allow":
            return decision
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "start", "--no-block", self.cfg["rebuildUnit"],
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode:
            log.error("starting %s failed: %s", self.cfg["rebuildUnit"], err.decode().strip())
            return "error"
        self.await_new_run = True
        self.rebuild = "running"
        self.redraw()
        return "started"

    def last_result(self):
        """(invocation, result) from the file deckd-rebuild's ExecStopPost
        writes. systemd forgets a finished oneshot's Result as soon as it
        unloads the unit (a switch does that), so the file is the record."""
        try:
            with open(self.cfg["rebuildResultFile"]) as f:
                inv, result, *_ = f.read().split() + ["", ""]
            return inv, result
        except OSError:
            return None, None

    async def watch_rebuild(self):
        unit = self.cfg["rebuildUnit"]
        while True:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "show", "-p", "ActiveState", unit,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            active = out.decode().strip().partition("=")[2]
            inv, result = self.last_result()
            running = active in ("activating", "active", "reloading", "deactivating")
            if self.await_new_run:
                if not running and inv == self.rebuild_ts:
                    await asyncio.sleep(1)  # our run hasn't begun yet
                    continue
                self.await_new_run = False
            self.rebuild_ts = inv
            if running:
                state = "running"
            elif result is None:
                state = "idle"
            elif result == "success":
                state = "ok"
            else:
                state = "failed"
            if state != self.rebuild:
                log.info("rebuild %s -> %s", self.rebuild, state)
                self.rebuild = state
                self.redraw()
            await asyncio.sleep(2 if state == "running" else 4)

    async def animate(self):
        """Redraw only the summary keys, ~8 fps, while something is working."""
        while True:
            await asyncio.sleep(0.12)
            if not self.deck or self.approvals or self.claude_summary() != "working":
                continue
            self.tick += 1
            keys = self.cfg["pages"][self.page]
            try:
                with self.deck:
                    for idx, spec in enumerate(keys):
                        if spec and (spec.get("action") or {}).get("type") == "claude-summary":
                            bg, fg, label, _ = self.look(spec)
                            self.deck.set_key_image(idx, self.key_image(
                                bg, fg, label, idx in self.pressed, None, self.bar_for(spec)))
            except Exception as e:
                log.debug("animate: %s", e)

    # ---------------- approvals ----------------

    async def ask(self, a, timeout, client_gone=None):
        self.release_held()
        self.approvals.append(a)
        self.pressed.clear()
        self.redraw()
        waits = [a.fut]
        if client_gone:
            waits.append(client_gone)
        done, _ = await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if a.fut.done():
            return a.fut.result()
        self.resolve(a, "gone" if done else "timeout")
        log.info("approval %r -> %s", a.title, a.fut.result())
        return a.fut.result()

    # ---------------- sockets ----------------

    def _check_peer(self, writer):
        uid = peer_uid(writer)
        if uid not in self.allow_uids:
            log.warning("rejected connection from uid %d", uid)
            writer.close()
            return False
        return True

    async def send_agent(self, msg):
        if not self.agent:
            log.info("no session agent for %s", msg)
            return
        try:
            self.agent.write((json.dumps(msg) + "\n").encode())
            await self.agent.drain()
        except (ConnectionError, OSError) as e:
            log.warning("agent write failed: %s", e)

    async def on_session(self, reader, writer):
        if not self._check_peer(writer):
            return
        if self.agent:
            self.agent.close()
        self.agent = writer
        log.info("session agent connected")
        self.redraw()
        try:
            async for line in reader:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "state" in msg:
                    self.app = msg["state"]
                    self.redraw()
        finally:
            if self.agent is writer:
                self.agent = None
                self.app = {}
                log.info("session agent disconnected")
                self.redraw()

    async def on_request(self, reader, writer):
        if not self._check_peer(writer):
            return
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            req = json.loads(line)
            reply = await self.handle(req, reader)
        except (ValueError, asyncio.TimeoutError, KeyError) as e:
            reply = {"error": str(e)}
        try:
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
            writer.close()
        except (ConnectionError, OSError):
            pass

    async def handle(self, req, reader):
        op = req["op"]
        if op == "status":
            sid = req.get("session", "default")
            if req.get("state") == "gone":
                self.claude.pop(sid, None)
            else:
                prev = self.claude.get(sid, {})
                state = req.get("state", "idle")
                self.claude[sid] = {
                    "state": state,
                    "label": req.get("label") or prev.get("label") or "claude",
                    "t": prev.get("t", time.time()),
                    "changed": time.time() if state != prev.get("state") else prev.get("changed", time.time()),
                    "where": req.get("where") or prev.get("where"),
                }
            self.redraw()
            return {"ok": True}
        if op == "pending":
            return {"pending": [x.title for x in self.approvals], "page": self.page,
                    "claude": self.claude, "agent": bool(self.agent)}
        if op == "approve":
            gone = asyncio.ensure_future(reader.read(1))  # EOF = asker gave up
            a = Approval(req.get("kind", "generic"), req.get("title", "Approve?"),
                         req.get("detail", ""), req.get("session"), req.get("summary", ""))
            try:
                d = await self.ask(a, req.get("timeout", self.cfg.get("approvalTimeout", 300)), gone)
            finally:
                gone.cancel()
            return {"decision": d}
        if op == "rebuild":
            return {"decision": await self.request_rebuild(req.get("source", "request"))}
        if op == "rebuild-status":
            return {"rebuild": self.rebuild}
        raise KeyError(f"unknown op {op!r}")

    # ---------------- device lifecycle ----------------

    def attach(self):
        want = self.cfg.get("serial")
        for d in DeviceManager().enumerate():
            if not d.is_visual():
                continue
            try:
                d.open()
            except Exception as e:
                log.debug("open failed: %s", e)
                continue
            serial = d.get_serial_number()
            if want and serial != want:
                d.close()
                continue
            d.reset()
            d.set_brightness(int(self.cfg.get("brightness", 70)))
            d.set_key_callback(self.on_key)
            self.deck = d
            self._cache.clear()
            log.info("attached %s (serial %s, %d keys)", d.deck_type(), serial, d.key_count())
            self.redraw()
            return
        return

    async def watch_device(self):
        while True:
            if self.deck and not self.deck.connected():
                log.info("deck unplugged")
                self.release_held()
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
        for a in list(self.approvals):
            self.resolve(a, "gone")
        if self.deck:
            try:
                with self.deck:
                    self.deck.reset()
                    self.deck.close()
            except Exception:
                pass


async def serve(path, handler):
    if os.path.exists(path):
        os.unlink(path)
    server = await asyncio.start_unix_server(handler, path)
    os.chmod(path, 0o666)  # access is decided by the peer-uid check
    return server


async def main(cfg_path):
    with open(cfg_path) as f:
        cfg = json.load(f)
    loop = asyncio.get_running_loop()
    gate = Gate(cfg, loop)
    rundir = cfg.get("runDir", "/run/deckd")
    servers = [
        await serve(f"{rundir}/session.sock", gate.on_session),
        await serve(f"{rundir}/request.sock", gate.on_request),
    ]
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tasks = [
        asyncio.create_task(gate.watch_device()),
        asyncio.create_task(gate.watch_rebuild()),
        asyncio.create_task(gate.animate()),
    ]
    await stop.wait()
    for t in tasks:
        t.cancel()
    for s in servers:
        s.close()
    gate.shutdown()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("DECKD_LOG", "INFO"), format="%(levelname)s %(message)s")
    if len(sys.argv) != 2:
        sys.exit("usage: gate.py <config.json>")
    asyncio.run(main(sys.argv[1]))
