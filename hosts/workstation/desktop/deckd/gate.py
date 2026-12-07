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
import calendar
import json
import logging
import math
import os
import re
import signal
import socket
import struct
import sys
import textwrap
import time
import urllib.parse
import urllib.request
import uuid

from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper

log = logging.getLogger("deckd-gate")

OBS_ACTIONS = {"obs-scene", "obs-record", "obs-stream", "obs-mute", "obs-request"}
DISCORD_ACTIONS = {"discord-mute", "discord-deafen"}
# Actions the session agent gets on BOTH edges (press and release).
HOLD_ACTIONS = {"key-hold", "dictate"}
HEALTH_ACTIONS = {"alert-key", "alert-inbox", "alert-ack", "runbook", "elastic-health"}
# NixOS per host: Deploy page keys, and the "nixos" page for the picked host.
NIX_ACTIONS = {"deploy", "nix-host", "nix-info", "nix-op", "nix-rollback", "nix-gen", "nix-older"}
GAME_ACTIONS = {"game-server", "game-live", "game-backup"}
# Minecraft watch: mc-watch on the Elastic VM (who's on, from where, probes).
MC_ACTIONS = {"mc-threat", "mc-player", "mc-event", "mc-lockdown"}
HEADS_DIR = os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/deckd"), "heads")
GATE_ACTIONS = ({"page", "page-menu", "page-back", "rebuild", "claude-session", "claude-summary",
                 "claude-new", "claude-stop"} | HEALTH_ACTIONS | NIX_ACTIONS | GAME_ACTIONS | MC_ACTIONS)

# ---- Colour language (Catppuccin Mocha): the same meaning on every page ----
#   GREEN    OK / healthy / done / up
#   MAUVE    something is happening right now: pulses, with a sliding bar
#            (builds, deploys, runbooks, backups, servers starting/stopping);
#            FLASHING mauve = a machine is going down / rebooting
#   BLUE     Claude is working
#   YELLOW   needs you: an approval, Claude waiting (pulses), a warning
#   PEACH    heads-up, not urgent: reboot pending, an old/test generation
#   RED      failed / critical (flashes when critical); red TEXT = a
#            destructive action at rest (Reboot)
#   TEAL     text: navigation, a key that only changes page
#   SKY      text: look-only, changes nothing (Diff, Info)
#   grey     idle action; dim = offline / nothing there
CRUST, MANTLE, BASE, SURFACE0, SURFACE1, OVERLAY0 = "#11111b", "#181825", "#1e1e2e", "#313244", "#45475a", "#6c7086"
TEXT, DIMTEXT = "#cdd6f4", "#585b70"
GREEN, MAUVE, BLUE, YELLOW, PEACH, RED = "#a6e3a1", "#cba6f7", "#89b4fa", "#f9e2af", "#fab387", "#f38ba8"
TEAL, SKY, LAVENDER, MAROON, ROSEWATER = "#94e2d5", "#89dceb", "#b4befe", "#eba0ac", "#f5e0dc"


def blend(c, toward, f):
    """c moved a fraction f of the way to `toward` (both #rrggbb)."""
    a = [int(c[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(toward[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * f):02x}" for x, y in zip(a, b))


CLAUDE_COLORS = {
    "working": ("#89b4fa", "#11111b"),
    "waiting": ("#f9e2af", "#11111b"),
    "terminal": ("#f9e2af", "#11111b"),  # a prompt only the terminal can answer now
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
    "running": ("Rebuild\nrunning", (MAUVE, CRUST)),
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
        # kind == "questions": Claude Code's AskUserQuestion, answered on the deck
        self.questions = []
        self.qi = 0  # which question is showing
        self.picks = set()  # multiSelect: option indexes toggled on
        self.answers = {}


class Gate:
    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.deck = None
        self.page = cfg["startPage"]
        self.prev_page = self.page  # where "Back" on the menu returns to
        self.pressed = set()
        self.held = {}  # key index -> hold action currently down
        self.runbook_results = {}  # (host, name) -> {"state": running|ok|failed, ...}
        self.deploys = {}  # host -> idle|running|ok|failed
        self.blink = None  # {"page", "match", "until"}: Claude pointing at a key
        self.deploy_started = {}
        self.deploy_op = {}  # host -> last op (switch, test, boot, diff, reboot, gen<N>)
        self.gens = {}  # host -> generations, current/booted, reachable (fetch_gens)
        self.nix_host = cfg.get("nixos", {}).get("localHost", "desktop")  # the nixos page's host
        self.gen_offset = 0  # "Older" paging on the nixos page
        self.rebooting = {}  # host -> {"since", "booted"}: rebooted from the deck, not back yet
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
        self.game_asking = False  # a game start/stop approval is on the deck
        self._cache = {}
        self._head_fetching = set()
        self.mc_asking = False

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
            state = {"terminal": "answer in\nterminal", "waiting": "needs you"}.get(s["state"], s["state"])
            return bg, fg, f"{s['label'][:9]}\n{state}", False
        if t == "claude-summary":
            state = self.claude_summary()
            bg, fg, label = SUMMARY_LOOK[state]
            return bg, fg, label, False
        if t == "page-menu":
            title = self.cfg.get("pageTitles", {}).get(self.page, self.page)
            return bg, TEAL, f"{title}\n\u2630", False
        if t in ("page", "page-back") and "textColor" not in spec:
            fg = TEAL
        if t == "exec" and (act.get("argv") or [""])[0] == "xdg-open" and "textColor" not in spec:
            fg = SKY  # opens a dashboard: look-only
        if t in HEALTH_ACTIONS:
            return self.health_look(spec, act)
        if t in NIX_ACTIONS:
            return self.nix_look(spec, act)
        if t in GAME_ACTIONS:
            return self.game_look(spec, act)
        if t in MC_ACTIONS:
            return self.mc_look(spec, act)[:4]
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
                return MAUVE, CRUST, "Writing", False
        if t == "claude-screenshot" and self.app.get("screenshot") == "capturing":
            region = act.get("mode", "region") == "region"
            return "#f9e2af", "#11111b", "Drag a\nregion" if region else "Snap", False
        if self.is_active(act):
            bg, fg = active_colors
            label = spec.get("activeLabel", label)
        return bg, fg, label, False

    # ---------------- homelab health ----------------

    @staticmethod
    def _labels_match(labels, pattern):
        return all(re.fullmatch(rx, labels.get(k, "")) for k, rx in pattern.items())

    def alerts_for(self, act):
        alerts = (self.app.get("health") or {}).get("alerts", [])
        out = []
        for a in alerts:
            lb = a["labels"]
            if not self._labels_match(lb, act.get("match", {})):
                continue
            if any(self._labels_match(lb, ex) for ex in act.get("exclude", [])):
                continue
            out.append(a)
        return out

    def newest_alert(self):
        alerts = (self.app.get("health") or {}).get("alerts", [])
        return max(alerts, key=lambda a: a.get("startsAt") or "9999") if alerts else None

    @staticmethod
    def _short(name):
        # "NasBackupStoreLow" -> "NasBackup\nStoreLow"-ish, to fit a key
        words = re.findall(r"[A-Z][a-z0-9]*|[a-z0-9]+", name) or [name]
        half = (len(words) + 1) // 2
        return "".join(words[:half]) + ("\n" + "".join(words[half:]) if words[half:] else "")

    # ---------------- runbooks ----------------

    def runbooks(self):
        return self.cfg.get("runbooks", {}).get("entries", [])

    def runbooks_for(self, alerts):
        out = []
        for rb in self.runbooks():
            for pat in rb.get("answers", []):
                if any(self._labels_match(a["labels"], pat) for a in alerts):
                    out.append(rb)
                    break
        return out

    def runbook_look(self, spec, act):
        key = (act["host"], act["name"])
        rb = next((r for r in self.runbooks() if (r["host"], r["name"]) == key), None)
        label = spec.get("label") or (rb or {}).get("label") or act["name"]
        if not rb:
            return "#181825", "#585b70", f"{label}\n?", True
        if not self.cfg.get("runbooks", {}).get("enabled"):
            return "#181825", "#585b70", label, True
        res = self.runbook_results.get(key)
        if res and res["state"] == "running":
            return MAUVE, CRUST, label + "\n...", False
        if res and res["state"] == "failed":
            return "#f38ba8", "#11111b", label + "\nFAILED", False
        if res and res["state"] == "ok":
            return "#1e1e2e", "#a6e3a1", label + "\nOK", False
        if self.runbooks_for((self.app.get("health") or {}).get("alerts", [])) and rb in \
                self.runbooks_for((self.app.get("health") or {}).get("alerts", [])):
            return "#f9e2af", "#11111b", label, False  # an alert it answers is firing
        return "#313244", "#cdd6f4", label, False

    async def offer_runbook(self, rb, alerts=None, scope=""):
        """Approval for one runbook. Allow = run it; the middle key hands the
        alerts to a Claude session instead."""
        key = (rb["host"], rb["name"])
        if (self.runbook_results.get(key) or {}).get("state") == "running":
            return
        ap = Approval("runbook", f"Run {rb['name']} on {rb['host']}?", rb.get("description", ""),
                      "deck key", summary=rb.get("label", rb["name"]).replace("\n", " "))
        d = await self.ask(ap, timeout=120)
        if d == "allow":
            await self.run_runbook(rb)
        elif d == "terminal" and alerts:
            await self.ask_claude_about(alerts, scope)

    async def run_runbook(self, rb):
        rcfg = self.cfg["runbooks"]
        key = (rb["host"], rb["name"])
        self.runbook_results[key] = {"state": "running", "t": time.time()}
        self.redraw()
        log.info("runbook %s on %s: started (approved on the deck)", rb["name"], rb["host"])
        argv = ["ssh", "-i", rcfg["keyFile"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={rcfg['knownHosts']}",
                f"runbook@{rb['ip']}", rb["name"]]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), rb.get("timeout", 300))
            rc = proc.returncode
        except (OSError, asyncio.TimeoutError) as e:
            out, rc = str(e).encode(), -1
        text = out.decode(errors="replace").strip()
        state = "ok" if rc == 0 else "failed"
        self.runbook_results[key] = {"state": state, "t": time.time(), "rc": rc}
        log.info("runbook %s on %s: %s (rc %s)\n%s", rb["name"], rb["host"], state, rc, text[-2000:])
        await self.send_agent({"action": {
            "type": "notify",
            "title": f"Runbook {rb['name']} on {rb['host']}: {state.upper()}",
            "body": text[-1500:] or "(no output)"}})
        self.redraw()

    # ---------------- NixOS: deploy, test, boot, diff, generations ----------------
    #
    # Deploy page = one key per host (its current generation and state); press
    # one -> the "nixos" page for that host: Deploy / Test / Boot / Diff /
    # Rollback / Reboot and its newest generations as keys (press = switch to
    # it). Every op that changes a host goes through an Allow, then starts
    # deckd-deploy@<host>-<op> (servers, as deckd over the deploy key) or
    # deckd-local@<op> (this desktop, as root). See deckd.nix.

    NIX_OPS = ("switch", "test", "boot", "diff", "reboot")
    GENS_SCRIPT = r'''cd /nix/var/nix/profiles || exit 1
echo "profile $(readlink system)"
echo "current $(readlink -f /run/current-system)"
echo "booted $(readlink -f /run/booted-system)"
echo "kcur $(readlink -f /run/current-system/kernel)"
echo "kboot $(readlink -f /run/booted-system/kernel)"
echo "uptime $(cut -d. -f1 /proc/uptime)"
for l in system-*-link; do echo "gen $l $(stat -c %Y $l) $(readlink -f $l) $(cat $l/nixos-version 2>/dev/null)"; done'''

    def ncfg(self):
        return self.cfg.get("nixos", {})

    @staticmethod
    def _since(t):
        s = max(0, time.time() - t)
        if s < 3600:
            return f"{int(s // 60)}m"
        if s < 48 * 3600:
            return f"{int(s // 3600)}h"
        return f"{int(s // 86400)}d"

    async def fetch_gens(self, host):
        n = self.ncfg()
        if host == n.get("localHost", "desktop"):
            argv = ["/bin/sh", "-c", self.GENS_SCRIPT]
        else:
            argv = ["ssh", "-i", n["keyFile"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                    "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={n['knownHosts']}",
                    f"deploy@{n['ips'][host]}", self.GENS_SCRIPT]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), 20)
            if proc.returncode:
                raise OSError(err.decode(errors="replace").strip()[-200:] or f"exit {proc.returncode}")
        except (OSError, asyncio.TimeoutError) as e:
            old = self.gens.get(host) or {}
            self.gens[host] = dict(old, ok=False, err=str(e) or "timeout", t=time.time())
            log.info("generations of %s: %s", host, e)
            return
        info = {"ok": True, "t": time.time(), "list": []}
        paths = {}
        for line in out.decode(errors="replace").splitlines():
            k, _, v = line.partition(" ")
            if k == "gen":
                parts = v.split()
                m = re.fullmatch(r"system-(\d+)-link", parts[0]) if parts else None
                if not m or len(parts) < 3:
                    continue
                g = {"n": int(m.group(1)), "t": int(parts[1]), "path": parts[2],
                     "version": parts[3] if len(parts) > 3 else ""}
                info["list"].append(g)
                paths[g["path"]] = g["n"]
            elif k == "profile":
                m = re.fullmatch(r"system-(\d+)-link", v.strip())
                info["profile"] = int(m.group(1)) if m else None
            else:
                info[k] = v.strip()
        info["list"].sort(key=lambda g: -g["n"])
        info["cur"] = paths.get(info.get("current"))  # None = a `test` activation
        info["boot"] = paths.get(info.get("booted"))
        info["reboot"] = bool(info.get("kcur")) and info.get("kcur") != info.get("kboot")
        self.gens[host] = info
        self.redraw()

    def gen(self, host, n):
        return next((g for g in (self.gens.get(host) or {}).get("list", []) if g["n"] == n), None)

    def rollback_target(self, host):
        """(gen, why): the generation Rollback would switch to."""
        info = self.gens.get(host) or {}
        if not info.get("list"):
            return None, None
        if info.get("cur") is None:
            g = self.gen(host, info.get("profile"))
            return g, "undo the test activation"
        older = [g for g in info["list"] if g["n"] < info["cur"]]
        return (older[0], "the generation before this one") if older else (None, None)

    def host_state(self, host):
        """-> (bg, fg, second line) summarising a host for the Deploy page / info key."""
        st = self.deploys.get(host, "idle")
        op = self.deploy_op.get(host, "")
        info = self.gens.get(host) or {}
        if host in self.rebooting:
            return MAUVE, CRUST, "rebooting"
        if st == "running":
            return MAUVE, CRUST, f"{op}..."
        if st == "failed":
            return "#f38ba8", "#11111b", f"{op} FAILED"
        if st == "warn":
            # switched fine, but a unit failed to start: heads-up, not failure
            return PEACH, CRUST, "unit failed"
        if not info.get("ok"):
            return "#181825", "#585b70", "?" if not info else "unreach"
        if info.get("cur") is None:
            return "#fab387", "#11111b", "TEST"
        latest = info["list"][0]["n"] if info["list"] else None
        cur = f"#{info['cur']}"
        if info["cur"] != latest:
            return "#fab387", "#11111b", f"{cur} (old)"
        if info.get("reboot"):
            return "#1e1e2e", "#fab387", f"{cur} reboot"
        return "#1e1e2e", "#a6e3a1", f"{cur} {self._since(self.gen(host, info['cur'])['t'])}"

    def nix_look(self, spec, act):
        t = act["type"]
        host = act.get("host") or self.nix_host
        busy = self.deploys.get(host) == "running" or host in self.rebooting
        info = self.gens.get(host) or {}
        dim = ("#181825", "#45475a")
        if t in ("nix-host", "deploy"):
            bg, fg, line = self.host_state(host)
            return bg, fg, f"{spec.get('label', host)}\n{line}", False
        if t == "nix-info":
            bg, fg, line = self.host_state(host)
            ver = ""
            g = self.gen(host, info.get("cur"))
            if g and g["version"]:
                ver = "\n" + ".".join(g["version"].split(".")[:2])
            return bg, fg, f"{host}\n{line}{ver}", False
        if t == "nix-op":
            op = act["op"]
            label = spec.get("label", op.capitalize())
            if host in self.rebooting:
                return ((MAUVE, CRUST, "Reboot-\ning") if op == "reboot" else (dim[0], dim[1], label)) + (False,)
            if busy:
                if self.deploy_op.get(host) == op:
                    return MAUVE, CRUST, f"{label}\n...", False
                return dim[0], dim[1], label, False
            if op == "reboot" and info.get("reboot"):
                return "#fab387", "#11111b", f"{label}\nneeded", False
            if op == "reboot":
                return SURFACE0, RED, label, False
            if op == "diff":
                return SURFACE0, SKY, label, False
            return SURFACE0, TEXT, label, False
        if t == "nix-rollback":
            g, _ = self.rollback_target(host)
            if busy or not g:
                return dim[0], dim[1], "Roll\nback", False
            return "#313244", "#fab387", f"Roll\nback\n→ #{g['n']}", False
        if t == "nix-gen":
            lst = info.get("list", [])
            i = self.gen_offset + act.get("slot", 0)
            if i >= len(lst):
                return dim[0], dim[1], "", False
            g = lst[i]
            tags = []
            if g["n"] == info.get("cur"):
                tags.append("now")
            if g["n"] == info.get("boot") and g["n"] != info.get("cur"):
                tags.append("booted")
            if g["n"] == info.get("profile") and g["n"] != info.get("cur"):
                tags.append("default")
            text = f"#{g['n']}\n{self._since(g['t'])} ago" + (f"\n{' '.join(tags)}" if tags else "")
            if g["n"] == info.get("cur"):
                return "#a6e3a1", "#11111b", text, False
            return ("#181825" if busy else "#313244"), "#cdd6f4", text, False
        if t == "nix-older":
            n = len(info.get("list", []))
            pages = max(1, -(-n // 4))
            return "#313244", "#cdd6f4", f"Older\n{self.gen_offset // 4 + 1}/{pages}", False
        return dim[0], dim[1], "?", False

    def nix_unit(self, host, op):
        if host == self.ncfg().get("localHost", "desktop"):
            return f"deckd-local@{op}.service"
        return f"deckd-deploy@{host}-{op}.service"

    def nix_approval(self, host, op):
        """(title, detail, summary) for the Allow screen, or None if no Allow is needed."""
        info = self.gens.get(host) or {}
        cur = f"#{info['cur']}" if info.get("cur") else "a test build"
        local = host == self.ncfg().get("localHost", "desktop")
        unit = self.nix_unit(host, op).removesuffix(".service")
        out = f" Output: journalctl -u {unit}"
        game = " Minecraft world backup first." if host == "hacktop" else ""
        built = f"Builds /etc/nixos as it is now (uncommitted changes included) for {host}"
        if op == "diff":
            return None
        if op == "switch":
            return (f"Deploy {host}?", f"{built}, dry-activates, then switches and makes it the boot "
                    f"default. Now on {cur}.{game}{out}", f"Switch {host} to the current config")
        if op == "test":
            return (f"Test on {host}?", f"{built} and activates it WITHOUT touching the boot default: "
                    f"a reboot (or Rollback) goes back to {cur}.{game}{out}",
                    f"Try the current config on {host}, reboot undoes it")
        if op == "boot":
            return (f"Boot config on {host}?", f"{built} and makes it the boot default. Nothing changes "
                    f"until {host} reboots.{out}", f"Use the current config on {host}'s next boot")
        if op == "reboot":
            why = {"mgmt": " The house's DNS and CA are down until it's back.",
                   "hacktop": " Kicks everyone off the game server."}.get(host, "")
            if local:
                why = " That's THIS desktop: the deck, every Claude session, everything."
            return (f"Reboot {host}?", f"Reboots {host} now.{why}{game}",
                    f"Reboot {host}" + (" (kernel changed)" if info.get("reboot") else ""))
        if op.startswith("gen"):
            g = self.gen(host, int(op[3:]))
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(g["t"])) if g else "?"
            return (f"{host}: switch to #{op[3:]}?",
                    f"Switches {host} from {cur} to generation #{op[3:]} (built {when}, "
                    f"{g['version'] if g else '?'}) and makes it the boot default.{game}{out}",
                    f"{host}: {cur} → #{op[3:]}")
        return None

    async def run_nix(self, host, op):
        n = self.ncfg()
        if host not in n.get("hosts", []) or self.deploys.get(host) == "running" or host in self.rebooting:
            return
        if op == "rollback":
            g, _ = self.rollback_target(host)
            if not g:
                return
            op = f"gen{g['n']}"
        if not (op in self.NIX_OPS or re.fullmatch(r"gen\d+", op)):
            log.warning("unknown nix op %r", op)
            return
        if op.startswith("gen") and not self.gen(host, int(op[3:])):
            return
        ap = self.nix_approval(host, op)
        if ap:
            title, detail, summary = ap
            if await self.ask(Approval("generic", title, detail, "deck key", summary=summary),
                              timeout=120) != "allow":
                return
        unit = self.nix_unit(host, op)
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "start", "--no-block", unit,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        self.deploy_op[host] = op
        if proc.returncode:
            log.error("%s: %s", unit, err.decode().strip())
            self.deploys[host] = "failed"
        else:
            log.info("%s started (approved on the deck)", unit)
            self.deploys[host] = "running"
            self.deploy_started[host] = time.monotonic()
        self.redraw()

    async def run_nix_action(self, act):
        t = act["type"]
        host = act.get("host") or self.nix_host
        if t == "deploy":
            await self.run_nix(host, "switch")
        elif t == "nix-host":
            self.nix_host, self.gen_offset = host, 0
            self.goto(act.get("page", "nixos"))
            await self.fetch_gens(host)
        elif t == "nix-info":
            await self.fetch_gens(host)
            info = self.gens.get(host) or {}
            if not info.get("ok"):
                body = f"Can't reach {host}: {info.get('err', '?')}"
            else:
                lines = [f"now #{info.get('cur') or 'test build'}, booted #{info.get('boot') or '?'}, "
                         f"boot default #{info.get('profile')}"
                         + (" - reboot pending (kernel changed)" if info.get("reboot") else "")]
                for g in info["list"][:12]:
                    lines.append(f"#{g['n']}  {time.strftime('%Y-%m-%d %H:%M', time.localtime(g['t']))}  "
                                 f"{g['version']}")
                body = "\n".join(lines)
            await self.send_agent({"action": {"type": "notify", "title": f"{host}: NixOS generations",
                                              "body": body}})
        elif t == "nix-op":
            await self.run_nix(host, act["op"])
        elif t == "nix-rollback":
            await self.run_nix(host, "rollback")
        elif t == "nix-gen":
            lst = (self.gens.get(host) or {}).get("list", [])
            i = self.gen_offset + act.get("slot", 0)
            if i < len(lst) and lst[i]["n"] != (self.gens.get(host) or {}).get("cur"):
                await self.run_nix(host, f"gen{lst[i]['n']}")
        elif t == "nix-older":
            n = len((self.gens.get(host) or {}).get("list", []))
            self.gen_offset = self.gen_offset + 4 if self.gen_offset + 4 < n else 0
            self.redraw()

    async def wait_back(self, host):
        """After a deck reboot: flash until the host answers with an uptime
        younger than the reboot, then say so."""
        since = self.rebooting[host]["since"]
        try:
            while time.time() - since < 900:
                await asyncio.sleep(5)
                await self.fetch_gens(host)
                info = self.gens.get(host) or {}
                up = int(info.get("uptime") or 10 ** 9) if info.get("ok") else None
                if up is not None and up < time.time() - since:
                    took = int(time.time() - since - up)
                    await self.send_agent({"action": {"type": "notify", "title": f"{host} is back",
                                                      "body": f"Down for about {took} s, booted #{info.get('boot')}."}})
                    return
            await self.send_agent({"action": {"type": "notify", "title": f"{host}: no answer after a reboot",
                                              "body": "15 minutes and it still isn't answering SSH."}})
            self.deploys[host] = "failed"
        finally:
            self.rebooting.pop(host, None)
            self.redraw()

    async def nix_finished(self, host, st):
        op = self.deploy_op.get(host, "")
        if op == "reboot" and st == "ok" and host != self.ncfg().get("localHost", "desktop"):
            self.rebooting[host] = {"since": time.time() - 3}
            self.redraw()
            self.loop.create_task(self.wait_back(host))
            return
        await self.fetch_gens(host)
        unit = self.nix_unit(host, op or "switch").removesuffix(".service")
        if op == "diff" and st == "ok":
            try:
                with open(f"{self.ncfg()['resultDir']}/{host}.diff") as f:
                    body = f.read().strip()
            except OSError:
                body = "(no diff file)"
            await self.send_agent({"action": {"type": "notify", "title": f"{host}: what a deploy would change",
                                              "body": body[-1800:] or "nothing"}})
        elif st == "failed":
            await self.send_agent({"action": {"type": "notify", "title": f"{host}: {op} FAILED",
                                              "body": f"journalctl -u {unit}"}})
        elif st == "warn":
            try:
                with open(f"{self.ncfg()['resultDir']}/{host}.units") as f:
                    units = f.read().strip() or "a unit"
            except OSError:
                units = "a unit"
            await self.send_agent({"action": {"type": "notify",
                                              "title": f"{host}: {op} done, but {units} failed",
                                              "body": f"The new system is active. Check {units} on {host}; "
                                                      f"the deploy log is journalctl -u {unit}"}})

    async def watch_nix(self):
        n = self.ncfg()
        hosts = n.get("hosts", [])
        local = n.get("localHost", "desktop")
        last_fetch = 0.0
        while hosts:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "list-units", "--all", "--plain", "--no-legend", "--no-pager",
                "deckd-deploy@*", "deckd-local@*",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await proc.communicate()
            running = {}
            for line in out.decode().splitlines():
                parts = line.split()
                if len(parts) < 3 or parts[2] not in ("activating", "active", "deactivating"):
                    continue
                m = re.fullmatch(r"deckd-(deploy|local)@(.+)\.service", parts[0])
                if not m:
                    continue
                inst = m.group(2)
                if m.group(1) == "local":
                    running[local] = inst
                else:
                    h, _, op = inst.partition("-")
                    running[h] = op or "switch"
            changed = False
            for host in hosts:
                if host in running:
                    st = "running"
                    self.deploy_op[host] = running[host]
                elif self.deploys.get(host) == "running" and \
                        time.monotonic() - self.deploy_started.get(host, 0) < 5:
                    st = "running"  # started a moment ago, not visible yet
                else:
                    try:
                        with open(f"{n['resultDir']}/{host}.result") as f:
                            res = f.read().split()
                        st = {"success": "ok", "warn": "warn"}.get(res[1] if len(res) > 1 else "", "failed")
                        if len(res) > 3:
                            self.deploy_op.setdefault(host, res[3])
                    except OSError:
                        st = "idle"
                if self.deploys.get(host) != st:
                    was = self.deploys.get(host)
                    self.deploys[host] = st
                    changed = True
                    if was == "running":
                        log.info("%s %s -> %s", host, self.deploy_op.get(host), st)
                        self.loop.create_task(self.nix_finished(host, st))
            if time.monotonic() - last_fetch > n.get("interval", 120):
                last_fetch = time.monotonic()
                for host in hosts:
                    self.loop.create_task(self.fetch_gens(host))
            if changed:
                self.redraw()
            await asyncio.sleep(3)

    def elastic_state(self):
        """-> (level, short text, problems) from the bridge's /status."""
        e = self.app.get("elastic")
        if not self.agent or not e:
            return "unknown", "?", ["deckd-session has no Elastic status yet"]
        if not e.get("ok"):
            return "red", "DOWN", [e.get("error", "status not ok")]
        cfg = self.cfg.get("elastic", {})
        probs = []
        level = {"green": "green", "yellow": "amber", "red": "red"}.get(e.get("cluster"), "amber")
        if e.get("cluster") != "green":
            probs.append(f"cluster health is {e.get('cluster')}")
        hosts = e.get("hosts", {})
        for h in cfg.get("expectHosts", []):
            age = (hosts.get(h) or {}).get("age_s")
            if age is None:
                probs.append(f"{h}: no logs in 24h")
                level = "red"
            elif age > cfg.get("redAfter", 3600):
                probs.append(f"{h}: newest log {age // 60} min old")
                level = "red"
            elif age > cfg.get("staleAfter", 900):
                probs.append(f"{h}: newest log {age // 60} min old")
                level = "amber" if level == "green" else level
        short = "OK" if level == "green" else (f"{len(probs)} issue" + ("s" if len(probs) > 1 else ""))
        return level, short, probs

    def health_look(self, spec, act):
        t = act["type"]
        if t == "elastic-health":
            level, short, _ = self.elastic_state()
            label = spec.get("label", "Elastic")
            colors = {"green": ("#1e1e2e", "#a6e3a1"), "amber": ("#f9e2af", "#11111b"),
                      "red": ("#f38ba8", "#11111b"), "unknown": ("#181825", "#585b70")}[level]
            return colors[0], colors[1], f"{label}\n{short}", level == "unknown"
        if t == "runbook":
            return self.runbook_look(spec, act)
        health = self.app.get("health") or {}
        label = spec.get("label", "")
        if not self.agent or not health.get("ok"):
            return "#181825", "#585b70", f"{label}\n?" if label else "mgmt?", True
        if t == "alert-ack":
            n = len([a for a in health["alerts"] if not a["labels"].get("alertname", "").startswith("Deck")])
            if not n:
                return "#181825", "#45475a", "Ack\n-", False
            return "#313244", "#cdd6f4", f"Ack {n}\n{act.get('hours', 24)}h", False
        alerts = [self.newest_alert()] if t == "alert-inbox" else self.alerts_for(act)
        alerts = [a for a in alerts if a]
        if not alerts:
            return "#1e1e2e", "#a6e3a1", (label or "Inbox") + "\nOK", False
        sev = {a["labels"].get("severity", "warning") for a in alerts}
        bg = "#f38ba8" if "critical" in sev else "#f9e2af"
        if t == "alert-inbox":
            a = alerts[0]
            return bg, "#11111b", self._short(a["labels"].get("alertname", "?")), False
        return bg, "#11111b", f"{label}\n{len(alerts)}", False

    def alert_prompt(self, alerts, scope):
        lines = [f"The Stream Deck health page shows {len(alerts)} firing alert(s) for {scope}:"]
        for a in alerts:
            lb = a["labels"]
            extra = ", ".join(f"{k}={v}" for k, v in lb.items() if k not in ("alertname", "severity"))
            lines.append(f"- {lb.get('alertname')} [{lb.get('severity', '?')}] {extra} since "
                         f"{a.get('startsAt') or '?'}: {a.get('summary')} {a.get('description')}".rstrip())
        lines.append(
            "Diagnose read-only first: read /etc/nixos/ai-docs and MAINTENANCE.md, look at the host, "
            "say whether each alert is a real problem or noise, the cause, and the fix you propose. "
            "Don't deploy, restart, silence or change anything until I say so.")
        return "\n".join(lines)

    async def ask_claude_about(self, alerts, scope):
        sess = self.session_to_focus()
        await self.send_agent({"action": {
            "type": "claude-new", "prompt": self.alert_prompt(alerts, scope),
            "where": (sess or {}).get("where") or {}}})

    async def run_health_action(self, act):
        t = act["type"]
        if t == "alert-key":
            if act.get("page"):
                self.goto(act["page"])
                return
            alerts = self.alerts_for(act)
            if alerts:
                fixes = self.runbooks_for(alerts) if self.cfg.get("runbooks", {}).get("enabled") else []
                if fixes:
                    await self.offer_runbook(fixes[0], alerts, act.get("scope", "this key"))
                else:
                    await self.ask_claude_about(alerts, act.get("scope", "this key"))
        elif t == "elastic-health":
            level, _, probs = self.elastic_state()
            if level == "green":
                await self.send_agent({"action": {"type": "exec", "argv": ["xdg-open", act.get("url", "https://kibana.mgmt.lan")]}})
            else:
                e = self.app.get("elastic") or {}
                prompt = ("The Stream Deck's Elastic key is " + level + ": " + "; ".join(probs) +
                          f". Raw status from http://192.168.1.230:9201/status: {json.dumps(e)[:1500]}. "
                          "Elastic VM: hosts/lan/elastic (ES + Kibana in podman, OTel collector on :4318 fed "
                          "by every host's Alloy via siem-lite shadowOtlpEndpoint). Diagnose read-only first "
                          "(journalctl -u alloy on the stale host, opentelemetry-collector and podman-* on "
                          "elastic), then propose a fix. Don't deploy or change anything until I say so.")
                sess = self.session_to_focus()
                await self.send_agent({"action": {"type": "claude-new", "prompt": prompt,
                                                  "where": (sess or {}).get("where") or {}}})
        elif t == "runbook":
            rb = next((r for r in self.runbooks() if (r["host"], r["name"]) == (act["host"], act["name"])), None)
            if rb and self.cfg.get("runbooks", {}).get("enabled"):
                await self.offer_runbook(rb)
        elif t == "alert-inbox":
            a = self.newest_alert()
            if a:
                await self.ask_claude_about([a], "the newest alert")
        elif t == "alert-ack":
            alerts = [a for a in (self.app.get("health") or {}).get("alerts", [])
                      if not a["labels"].get("alertname", "").startswith("Deck")]
            if not alerts:
                return
            hours = act.get("hours", 24)
            detail = "\n".join(f"{a['labels'].get('alertname')} @ {a['labels'].get('instance', '?')}"
                               for a in alerts)
            ap = Approval("generic", f"Acknowledge {len(alerts)} alert(s) for {hours}h?", detail,
                          "deck key", summary=f"Silence {len(alerts)} alert(s) for {hours}h")
            if await self.ask(ap, timeout=60) == "allow":
                await self.send_agent({"action": {"type": "silence", "hours": hours,
                                                  "alerts": [a["labels"] for a in alerts]}})

    # ---------------- hacktop game servers ----------------
    #
    # State comes from deckd-session's watch_games (mgmt.lan game-control API).
    # Start / stop / switch need an Allow on the deck; the agent then sends the
    # POST, after checking the servers that are up are still the ones the
    # approval named.

    @staticmethod
    def _game_up(s):
        return s.get("state") in ("active", "activating")

    # ---------------- Minecraft watch ----------------

    def _mc(self):
        m = self.app.get("minecraft") or {}
        return m if (self.agent and m.get("ok")) else None

    def mc_alarm_visible(self):
        """A red alert or a new player: keep the MC keys on this page flashing."""
        m = self._mc()
        if not m or not (m.get("threat") == "red"
                         or any(o.get("tier") == "new" for o in m.get("online") or [])):
            return False
        return any(((k or {}).get("action") or {}).get("type") in ("mc-threat", "mc-player")
                   for k in self.cfg["pages"].get(self.page, []))

    def mc_head(self, uuid_):
        """A cached player face (fetched from mc-heads.net in the background)."""
        if not uuid_ or not re.fullmatch(r"[0-9a-f-]{32,36}", uuid_):
            return None
        path = os.path.join(HEADS_DIR, uuid_ + ".png")
        if os.path.exists(path):
            return path
        if uuid_ not in self._head_fetching:  # one try per gate run
            self._head_fetching.add(uuid_)
            self.loop.run_in_executor(None, self._fetch_head, uuid_, path)
        return None

    def _fetch_head(self, uuid_, path):
        try:
            os.makedirs(HEADS_DIR, exist_ok=True)
            req = urllib.request.Request(f"https://mc-heads.net/avatar/{uuid_}/72.png",
                                         headers={"User-Agent": "deckd"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read(300_000)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            Image.open(tmp).verify()
            os.replace(tmp, path)
            self.loop.call_soon_threadsafe(self.redraw)
        except Exception as e:  # noqa: BLE001 - a missing face is cosmetic
            log.warning("player head %s: %s", uuid_, e)

    MC_MEANING = {
        "probe": "Pinged the server without logging in: someone's Multiplayer list checking it.",
        "join": "Logged in and is playing.",
        "leave": "Left the server.",
        "auth_fail": "Login refused (fake account, banned, or whitelist). Repeats = trying to get in.",
        "scan": "Many connections fast from one address: a port scanner or server crawler.",
        "op": "Someone was made a server operator (full admin).",
        "command": "A command run on the server.",
    }

    async def mc_event_card(self, e, m):
        """A press on an MC event key: an info card on the deck (what it means,
        where from, whose address, how often), then OK / Kibana / Ask Claude."""
        kind = e.get("event", {}).get("kind", "?")
        mc, src = e.get("minecraft") or {}, e.get("source") or {}
        geo, net = src.get("geo") or {}, src.get("as") or {}
        ip = src.get("ip")
        try:
            ts = calendar.timegm(time.strptime(e["@timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
            when = f"{time.strftime('%a %H:%M', time.localtime(ts))} ({self._ago(time.time() - ts)} ago)"
        except (ValueError, KeyError):
            when = e.get("@timestamp", "?")
        word = self.MC_EVENT_LOOK.get(kind, (None, None, kind))[2]
        color = self.MC_EVENT_LOOK.get(kind, (None, YELLOW, None))[1]
        if color in (CRUST, None):
            color = self.MC_EVENT_LOOK.get(kind, (YELLOW,))[0]
        who = re.search(r"an address (.+?) has used", e.get("message", ""))
        who = who.group(1) if who else None
        if not who and ip:  # the event's flag is as of the knock; a later join counts too
            names = {(x.get("minecraft") or {}).get("player") for x in (m.get("recent") or [])
                     if (x.get("source") or {}).get("ip") == ip and x.get("event", {}).get("kind") == "join"}
            who = ", ".join(sorted(n for n in names if n)) or None
        lines = []  # (text, colour)
        if kind == "probe":
            if src.get("via") == "lan":
                lines.append(("From your own network (LAN).", GREEN))
            elif who:
                lines.append((f"{who}'s address: likely their own server list.", GREEN))
            else:
                lines.append(("No one has played from this address.", PEACH))
        elif e.get("message"):
            lines.append((e["message"], TEXT))
        lines.append((self.MC_MEANING.get(kind, ""), DIMTEXT if kind != "probe" else TEXT))
        place = ", ".join(x for x in (geo.get("city_name"), (geo.get("region_iso_code") or "").split("-")[-1] or None,
                                      geo.get("country_iso_code")) if x)
        org = re.sub(r",? (LLC|Inc\.?|Ltd\.?|GmbH|Communications)$", "", net.get("organization_name") or "")
        org = re.sub(r",? (LLC|Inc\.?|Ltd\.?|GmbH|Communications)$", "", org)
        if src.get("via") == "lan":
            place = "LAN"
        if place:
            lines.append((f"From {place}" + (f" \u00b7 {org}" if org else ""), SKY))
        if ip:
            same = [x for x in (m.get("recent") or []) if (x.get("source") or {}).get("ip") == ip]
            kinds = {}
            for x in same:
                k = x.get("event", {}).get("kind", "?")
                kinds[k] = kinds.get(k, 0) + 1
            seen = ", ".join(f"{n} {k}" for k, n in kinds.items())
            lines.append((f"{ip}" + (f" \u00b7 seen: {seen}" if seen else ""), DIMTEXT))
        if mc.get("server"):
            lines.append((f"Server: {mc['server']}", DIMTEXT))
        a = Approval("info", f"{word.upper()} \u00b7 {when}", e.get("message", ""), "deck key")
        a.lines = [(t, c) for t, c in lines if t]
        a.color = color or YELLOW
        d = await self.ask(a, 120)
        if d == "kibana":
            url = self.cfg.get("minecraft", {}).get("dashboard", "")
            if ip and url:
                q = urllib.parse.quote(f"source.ip:\"{ip}\"")
                url += f"?_g=(time:(from:now-7d,to:now))&_a=(query:(language:kuery,query:'{q}'))"
            if url:
                await self.send_agent({"action": {"type": "exec", "argv": ["xdg-open", url]}})
        elif d == "claude":
            sess = self.session_to_focus()
            await self.send_agent({"action": {
                "type": "claude-new", "where": (sess or {}).get("where") or {},
                "prompt": ("On the Stream Deck MC watch page I pressed this mc-watch event:\n"
                           + json.dumps(e, indent=1)[:3000]
                           + "\nExplain it in plain words: who or what this probably is, whether it's "
                             "anything to worry about, and what (if anything) I should do. Read-only: "
                             "look things up (Elastic, the server logs on hacktop/elastic), but don't "
                             "ban, kick, deploy or change anything until I say so.")}})

    def _mc_slot(self, act, key):
        m = self._mc() or {}
        items = m.get(key) or []
        slot = act.get("slot", 0)
        return items[slot] if slot < len(items) else None

    def dynamic_icon(self, spec):
        act = (spec or {}).get("action") or {}
        t = act.get("type")
        if t == "mc-player":
            o = self._mc_slot(act, "online")
            return self.mc_head((o or {}).get("uuid"))
        if t == "mc-event":
            e = self._mc_slot(act, "recent")
            if e and e["event"]["kind"] in ("join", "leave"):
                return self.mc_head((e.get("minecraft") or {}).get("uuid"))
        return None

    @staticmethod
    def _ago(s):
        s = max(0, int(s))
        return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else \
            f"{s // 60}m" if s >= 60 else f"{s}s"

    MC_EVENT_LOOK = {  # kind -> (bg, fg, first line)
        "join": ("#1e1e2e", "#a6e3a1", "in"),
        "leave": ("#1e1e2e", "#7f849c", "out"),
        "probe": ("#1e1e2e", "#f9e2af", "knock"),
        "auth_fail": ("#f38ba8", "#11111b", "REFUSED"),
        "scan": (MAROON, CRUST, "SCAN"),
        "op": ("#f38ba8", "#11111b", "OP"),
        "command": ("#313244", "#fab387", "cmd"),
    }

    def mc_look(self, spec, act):
        """-> (bg, fg, label, offline, icon)"""
        t = act["type"]
        if t == "mc-lockdown":
            return "#45475a", "#f38ba8", "LOCK\nDOWN", False, None
        m = self._mc()
        flash = int(time.monotonic() * 2) % 2 == 0
        if not m:
            return ("#181825", "#585b70", "MC watch\n?" if t == "mc-threat" else "", t == "mc-threat", None)
        online = m.get("online") or []
        if t == "mc-threat":
            level, reasons = m.get("threat"), m.get("reasons") or []
            c = m.get("counts_24h") or {}
            if level == "red":
                bg, fg = ("#f38ba8", "#11111b") if flash else ("#11111b", "#f38ba8")
                return bg, fg, "MC\nALERT", False, None
            if level == "amber":
                new = [o["name"] for o in online if o.get("tier") == "new"]
                if new:
                    bg, fg = ("#f9e2af", "#11111b") if flash else ("#11111b", "#f9e2af")
                    return bg, fg, f"NEW\n{new[0][:10]}", False, None
                return "#f9e2af", "#11111b", f"MC watch\n{len(reasons)} alert{'s' if len(reasons) != 1 else ''}", False, None
            sub = f"{len(online)} on" if online else "quiet"
            knocks = c.get("probe", 0)
            return "#1e1e2e", "#a6e3a1", f"MC watch\n{sub}" + (f"\n{knocks} knocks" if knocks else ""), False, None
        if t == "mc-player":
            o = self._mc_slot(act, "online")
            if not o:
                return "#11111b", "#313244", "", False, None
            name, ago = o["name"][:10], self._ago(o.get("for_s", 0))
            if o.get("tier") == "new":
                bg, fg = ("#f9e2af", "#11111b") if flash else ("#11111b", "#f9e2af")
                return bg, fg, f"{name}\nNEW\n{ago}", False, None
            if not o.get("known"):  # a regular: has played here before
                return BASE, LAVENDER, f"{name}\n{ago}", False, None
            return "#1e1e2e", "#a6e3a1", f"{name}\n{ago}", False, None
        # mc-event
        e = self._mc_slot(act, "recent")
        if not e:
            return "#11111b", "#313244", "", False, None
        kind = e["event"]["kind"]
        bg, fg, first = self.MC_EVENT_LOOK.get(kind, ("#313244", "#cdd6f4", kind))
        mc, src = e.get("minecraft") or {}, e.get("source") or {}
        who = mc.get("player") or (src.get("geo") or {}).get("country_iso_code") or src.get("ip", "?")
        if kind == "join" and mc.get("tier") == "new":
            bg, fg = "#f9e2af", "#11111b"
        elif kind == "auth_fail" and not mc.get("known"):
            bg, fg = "#f38ba8", "#11111b"
        try:
            when = time.time() - calendar.timegm(time.strptime(e["@timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, KeyError):
            when = 0
        return bg, fg, f"{first}\n{str(who)[:10]}\n{self._ago(when)}", False, None

    def mc_alias(self):
        g = self._games() or {}
        p = g.get("players") or {}
        if p.get("alias"):
            return p["alias"]
        live = [s for s in g.get("servers", []) if s.get("kind") == "minecraft" and s.get("state") == "active"]
        return live[0]["alias"] if live else None

    async def run_mc_action(self, act):
        t = act["type"]
        m = self._mc()
        if t == "mc-threat":
            if act.get("goto") and act["goto"] in self.cfg["pages"]:
                self.goto(act["goto"])
            else:
                await self.send_agent({"action": {"type": "exec", "argv": [
                    "xdg-open", self.cfg.get("minecraft", {}).get("dashboard", "https://kibana.mgmt.lan")]}})
            return
        if t == "mc-event":
            e = self._mc_slot(act, "recent")
            if e:
                await self.mc_event_card(e, m or {})
            return
        if self.mc_asking or not m:
            return
        alias = self.mc_alias()
        if not alias:
            log.info("mc action: no Minecraft server is up")
            return
        known = m.get("known") or []
        if t == "mc-player":
            o = self._mc_slot(act, "online")
            if not o or not re.fullmatch(r"\w{1,16}", o["name"]):
                return
            name = o["name"]
            if o.get("known"):
                title, detail = f"Kick {name}?", f"{name} is a known player. Kick them from {alias} (they can rejoin)."
                cmds = [f"kick {name} Kicked from the Stream Deck"]
            else:
                title = f"Kick + ban {name}?"
                seen = "first time here" if o.get("tier") == "new" else "has played here before"
                detail = (f"{name} isn't on your friends list ({seen}, joined from {o.get('where', '?')}). "
                          f"Kick them from {alias} and ban the account so they can't come back.")
                cmds = [f"ban {name} Banned by the server owner", f"kick {name} Banned by the server owner"]
        else:  # mc-lockdown
            outsiders = [o["name"] for o in m.get("online", []) if not o.get("known")
                         and re.fullmatch(r"\w{1,16}", o["name"])]
            title = "LOCK DOWN Minecraft?"
            detail = (f"Whitelist ON for {alias}: only {', '.join(known)} can join"
                      + (f"; kicks {', '.join(outsiders)}" if outsiders else "")
                      + ". Lasts until the server restarts (make it permanent in the pack's .nix).")
            cmds = ["whitelist on"] + [f"whitelist add {k}" for k in known] + \
                [f"kick {n} Server locked down" for n in outsiders] + ["whitelist reload"]
        ap = Approval("generic", title, detail, "deck key", summary=title)
        self.mc_asking = True
        try:
            decision = await self.ask(ap, timeout=60)
        finally:
            self.mc_asking = False
        log.info("mc %s -> %s", title, decision)
        if decision == "allow":
            await self.send_agent({"action": {"type": "mc-console", "alias": alias, "commands": cmds}})

    def _games(self):
        g = self.app.get("games") or {}
        return g if (self.agent and g.get("ok")) else None

    def _game_label(self, alias):
        """A server's short deck label: from its game-server key, else its alias."""
        for page in self.cfg["pages"].values():
            for spec in page:
                act = (spec or {}).get("action") or {}
                if act.get("type") == "game-server" and act.get("alias") == alias and spec.get("label"):
                    return spec["label"].replace("\n", " ")
        return alias

    def _players(self, g, s, short=False):
        """Player count of a running Minecraft server (console-derived)."""
        p = g.get("players") or {}
        if s.get("kind") != "minecraft" or p.get("alias") != s["alias"]:
            return None
        n = len(p.get("names", []))
        if short:
            return f"{n} on" if p.get("known") else "? on"
        if not p.get("known"):
            return "players unknown"
        if not n:
            return "nobody online"
        return f"{n} player{'s' if n != 1 else ''} online"

    @staticmethod
    def _player_names(g, s):
        p = g.get("players") or {}
        return ", ".join(p.get("names", [])) if p.get("alias") == s["alias"] else ""

    def _game_state_text(self, g, s):
        ra = g.get("running_action") or ""
        if ra == f"{s['alias']}-up":
            return MAUVE, CRUST, "starting"
        if ra == f"{s['alias']}-down":
            return MAUVE, CRUST, "stopping"
        st = s.get("state")
        if st == "failed":
            return "#f38ba8", "#11111b", "FAILED"
        if st == "active" and s.get("ready"):
            return "#a6e3a1", "#11111b", self._players(g, s, short=True) or "up"
        if st in ("active", "activating"):
            return MAUVE, CRUST, "loading"
        if st == "deactivating":
            return MAUVE, CRUST, "stopping"
        return "#181825", "#6c7086", "off"

    def game_look(self, spec, act):
        g = self._games()
        t = act["type"]
        if t == "game-server":
            label = spec.get("label") or act.get("alias", "?")
            if not g:
                return "#181825", "#585b70", f"{label}\n?", True
            s = next((x for x in g.get("servers", []) if x["alias"] == act.get("alias")), None)
            if not s:
                return "#181825", "#585b70", f"{label}\n-", False
            bg, fg, text = self._game_state_text(g, s)
            return bg, fg, f"{label}\n{text}", False
        if t == "game-backup":
            b = (g or {}).get("backup")
            if not g or not b:
                return "#181825", "#585b70", "Back up\nnow\n?", True
            when = (b.get("finished") or "").split(" ")
            last = when[2][:5] if len(when) >= 3 else ""
            if b.get("state") in ("activating", "active", "deactivating"):
                return MAUVE, CRUST, "Backing\nup...", False
            if b.get("state") == "failed" or b.get("result") not in ("", "success"):
                return "#f38ba8", "#11111b", "Backup\nFAILED\n" + last, False
            return "#313244", "#cdd6f4", "Back up\nnow" + (f"\nlast {last}" if last else ""), False
        # game-live: the one server that's up, or what's wrong
        if not g:
            return "#181825", "#585b70", "Games\n?", True
        servers = g.get("servers", [])
        failed = [s for s in servers if s.get("state") == "failed"]
        if failed:
            return "#f38ba8", "#11111b", f"FAILED\n{self._game_label(failed[0]['alias'])}", False
        if g.get("busy"):
            return MAUVE, CRUST, f"Busy\n{g.get('running_action') or ''}", False
        up = [s for s in servers if self._game_up(s) or s.get("state") == "deactivating"]
        if not up:
            return "#181825", "#6c7086", "Nothing\nup", False
        # Outlined in the state colour rather than filled, so it doesn't read
        # as a second copy of that server's own key.
        s = up[0]
        bg, _, text = self._game_state_text(g, s)
        return "#1e1e2e", bg, f"Live\n{self._game_label(s['alias'])}\n{text}", False

    def game_prompt(self, g):
        lines = ["The Stream Deck Games page shows a problem with hacktop's game servers "
                 "(mgmt.lan game-control API, hosts/lan/hacktop/game-control.nix)."]
        if not g:
            err = (self.app.get("games") or {}).get("error") or "deckd-session not connected"
            lines.append(f"The API at https://mgmt.lan/api/games/status is unreachable from the desktop: {err}")
        else:
            for s in g.get("servers", []):
                lines.append(f"- {s['alias']} ({s.get('label')}): state={s.get('state')} "
                             f"ready={s.get('ready')} selected={s.get('selected')} autostart={s.get('autostart')}")
            if g.get("busy"):
                lines.append(f"game-control is busy running {g.get('running_action')}.")
        lines.append(
            "Diagnose read-only first: read /etc/nixos/ai-docs and MAINTENANCE.md, look at hacktop "
            "(journal of the failed unit, game-control-*.service), and tell me the cause and the fix "
            "you propose. Do NOT start, stop, restart, switch or back up any game server and do not "
            "send console commands: people may be playing. Don't deploy or change anything until I say so.")
        return "\n".join(lines)

    async def run_game_action(self, act):
        g = self._games()
        if act["type"] == "game-live":
            bad = not g or any(s.get("state") == "failed" for s in g.get("servers", []))
            if bad and self.agent:
                sess = self.session_to_focus()
                await self.send_agent({"action": {
                    "type": "claude-new", "prompt": self.game_prompt(g),
                    "where": (sess or {}).get("where") or {}}})
            else:
                await self.send_agent({"action": {"type": "games-refresh"}})
            return
        if not g:
            await self.send_agent({"action": {"type": "games-refresh"}})
            return
        if g.get("busy") or self.game_asking:
            log.info("game key ignored: %s", "busy" if g.get("busy") else "approval already open")
            return
        if act["type"] == "game-backup":
            b = g.get("backup") or {}
            if not b or b.get("state") in ("activating", "active", "deactivating"):
                return
            servers = g.get("servers", [])
            up = [x for x in servers if self._game_up(x)]
            live = up[0]["alias"] if up else "the selected pack"
            ap = Approval("generic", f"Back up {live} now?",
                          "Runs hacktop's minecraft-backup.service now: the same save-off, "
                          "snapshot to the NAS, save-on as the 4 am backup. Players stay connected.",
                          "deck key", summary=f"Snapshot the {live} world to the NAS now")
            self.game_asking = True
            try:
                decision = await self.ask(ap, timeout=60)
            finally:
                self.game_asking = False
            log.info("game backup -> %s", decision)
            if decision == "allow":
                await self.send_agent({"action": {
                    "type": "game-post", "action": "up", "alias": "backup",
                    "expectUp": [x["alias"] for x in up]}})
            return
        servers = g.get("servers", [])
        s = next((x for x in servers if x["alias"] == act.get("alias")), None)
        if not s or s.get("state") == "deactivating":
            return
        alias, name = s["alias"], s.get("label", s["alias"])
        up = [x for x in servers if self._game_up(x)]
        detail = "hacktop game-control, same as typing the command on hacktop"
        if self._game_up(s):
            action = "down"
            title = f"Stop {alias} ({self._players(g, s) or 'up'})?"
            names = self._player_names(g, s)
            summary = f"Stop {name}" + (f", kicking {names}" if names else ". It stays down across reboots.")
            detail = f"{alias}-down: {detail}. It stays down across reboots."
        else:
            action = "up"
            others = [x for x in up if x["alias"] != alias]
            if others:
                o = others[0]
                on = re.sub(r" players?", "", self._players(g, o) or "up")  # fits the title row
                title = f"Switch {o['alias']} -> {alias} ({on})?"
                names = self._player_names(g, o)
                summary = f"Stop {o['alias']}" + (f" ({names})" if names else "") + f", start {name}"
            else:
                title = f"Start {alias}?"
                summary = f"Start {name}" + (" (it FAILED last time)" if s.get("state") == "failed" else "")
            detail = (f"{alias}-up: {detail}. Stops whatever else is running; "
                      "takes minutes before players can join.")
        ap = Approval("generic", title, detail, "deck key", summary=summary)
        self.game_asking = True
        try:
            decision = await self.ask(ap, timeout=60)
        finally:
            self.game_asking = False
        log.info("game %s-%s -> %s", alias, action, decision)
        if decision == "allow":
            await self.send_agent({"action": {
                "type": "game-post", "action": action, "alias": alias,
                "expectUp": [x["alias"] for x in up]}})

    def session_to_focus(self):
        """Who most needs you: waiting first, then the latest to finish,
        then the latest to start working."""
        rank = {"waiting": 0, "terminal": 0, "idle": 1, "working": 2}
        best = sorted(self.claude.values(),
                      key=lambda s: (rank.get(s["state"], 3), -s.get("changed", 0)))
        return best[0] if best else None

    async def focus_session(self, sess):
        if sess and sess.get("where"):
            log.info("focus Claude session %r (%s)", sess["label"], sess["state"])
            await self.send_agent({"action": {"type": "focus-terminal", "where": sess["where"]}})

    def claude_summary(self):
        states = {"waiting" if s["state"] == "terminal" else s["state"] for s in self.claude.values()}
        if not states:
            return "none"
        for st in ("waiting", "working"):
            if st in states:
                return st
        return "done"

    def motion_for(self, spec, bg):
        """-> (motion, slide): motion None | "pulse" | "flash"; slide = a
        sliding progress bar. Mostly from the colour language: mauve keys
        are busy, so they pulse with a bar."""
        act = spec.get("action") or {}
        t = act.get("type")
        if t in NIX_ACTIONS:
            host = act.get("host") or self.nix_host
            if host in self.rebooting and t in ("nix-host", "nix-info", "nix-op", "deploy"):
                if t != "nix-op" or act.get("op") == "reboot":
                    return "flash", False
        if t == "claude-summary" and self.claude_summary() == "waiting":
            return "pulse", False
        if t in ("alert-key", "alert-inbox") and bg == RED:
            return "flash", False
        if bg == MAUVE:
            return "pulse", True
        return None, False

    def render_key(self, idx, spec):
        bg, fg, label, _ = self.look(spec)
        motion, slide = self.motion_for(spec, bg)
        now = time.monotonic()
        if self.blink_on(spec):  # Claude pointing at this key: swap colours
            bg, fg = ROSEWATER, CRUST
        elif motion == "flash" and int(now * 2) % 2:
            bg, fg = CRUST, bg
        elif motion == "pulse":
            phase = int(now * 5) % 10  # ~2 s breathing, 10 steps (cache-friendly)
            bg = blend(bg, CRUST, 0.35 * (1 - math.cos(2 * math.pi * phase / 10)) / 2)
        bar = self.bar_for(spec) or (("slide", self.tick % 12) if slide else None)
        return self.key_image(bg, fg, label, idx in self.pressed,
                              spec.get("icon") or self.dynamic_icon(spec), bar)

    def animated(self, spec):
        if self.blink_matches(spec):
            return True
        t = (spec.get("action") or {}).get("type")
        if t == "claude-summary" and self.claude_summary() == "working":
            return True
        if t in MC_ACTIONS and self.mc_alarm_visible():
            return True
        bg = self.look(spec)[0]
        return self.motion_for(spec, bg) != (None, False)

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
            here = self.prev_page if self.page == "menu" else self.page
            return act["page"] == here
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

    def question_images(self, a):
        """One multiple-choice question: text on rows 1-2, options on row 3
        (up to 4), "Terminal" bottom-right. multiSelect gets a Done key at
        the end of row 2."""
        rows, cols = self.deck.key_layout()
        w, h = self.key_size()
        q = a.questions[a.qi]
        text_rows = rows - 1
        canvas = Image.new("RGB", (w * cols, h * text_rows), "#11111b")
        draw = ImageDraw.Draw(canvas)
        head = f"{q.get('header', 'Question')}  {a.qi + 1}/{len(a.questions)}"
        draw.text((8, 6), head[:48], font=ImageFont.truetype(self.font_path, 15), fill="#f9e2af")
        # Wrap by measured pixel width, and keep lines off the gap between key
        # rows: 2 lines under the header on row 1, 3 more on row 2.
        font = ImageFont.truetype(self.font_path, 16)
        lines, cur = [], ""
        for word in q.get("question", "").split():
            nxt = f"{cur} {word}".strip()
            if draw.textlength(nxt, font=font) <= w * cols - 16:
                cur = nxt
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
        slots = [27, 48] + [h + 6 + 21 * i for i in range(3)]
        if len(lines) > len(slots):
            lines = lines[: len(slots)]
            lines[-1] = lines[-1][:-2] + "\u2026"
        for y, line in zip(slots, lines):
            draw.text((8, y), line, font=font, fill="#cdd6f4")
        images = {}
        for r in range(text_rows):
            for c in range(cols):
                tile = canvas.crop((c * w, r * h, (c + 1) * w, (r + 1) * h))
                images[r * cols + c] = PILHelper.to_native_key_format(self.deck, tile)
        base = text_rows * cols
        opts = q.get("options", [])[: cols - 1]
        for i in range(cols - 1):
            idx = base + i
            if i < len(opts):
                raw = opts[i].get("label", "?").replace("(Recommended)", "\u2605").strip()
                label = "\n".join(textwrap.wrap(raw, 10, break_long_words=False)[:4])
                on = i in a.picks
                bg, fg = ("#a6e3a1", "#11111b") if on else ("#313244", "#cdd6f4")
                images[idx] = self.key_image(bg, fg, label, idx in self.pressed)
            else:
                images[idx] = self.key_image("#11111b", "#11111b", "", False)
        images[base + cols - 1] = self.key_image("#45475a", "#cdd6f4", "Terminal", (base + cols - 1) in self.pressed)
        if q.get("multiSelect"):
            images[base - 1] = self.key_image("#a6e3a1" if a.picks else "#313244", "#11111b" if a.picks else "#585b70",
                                              "Done", (base - 1) in self.pressed)
        return images

    def question_press(self, a, idx):
        rows, cols = self.deck.key_layout()
        base = (rows - 1) * cols
        q = a.questions[a.qi]
        opts = q.get("options", [])[: cols - 1]
        if idx == base + cols - 1:
            log.info("questions -> terminal (physical press)")
            self.resolve(a, "terminal")
            return
        chosen = None
        if base <= idx < base + len(opts):
            i = idx - base
            if q.get("multiSelect"):
                a.picks ^= {i}
                return
            chosen = [i]
        elif idx == base - 1 and q.get("multiSelect") and a.picks:
            chosen = sorted(a.picks)
        if chosen is None:
            return
        a.answers[q["question"]] = ", ".join(opts[i]["label"] for i in chosen)
        a.picks = set()
        a.qi += 1
        if a.qi >= len(a.questions):
            log.info("questions answered on the deck: %s", a.answers)
            self.resolve(a, "answered")

    def overlay_images(self):
        """Approval screen: text across the top two rows, buttons below."""
        a = self.approvals[0]
        if a.kind == "questions":
            return self.question_images(a)
        if a.kind == "info":
            return self.info_images(a)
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
        if a.kind == "runbook":
            buttons[base + cols // 2] = ("#313244", "#cdd6f4", "Ask\nClaude")
        if a.kind == "message":  # Claude talking: just an OK
            buttons = {base + cols // 2: ("#a6e3a1", "#11111b", "OK")}
        if count:
            buttons[base + cols - 2] = ("#11111b", "#cdd6f4", count)
        for i in range(base, base + cols):
            bg, fg, label = buttons.get(i, ("#11111b", "#11111b", ""))
            images[i] = self.key_image(bg, fg, label, i in self.pressed)
        return images

    def info_images(self, a):
        """An info card: coloured title, then wrapped lines (each its own
        colour) across the top two rows; Kibana / OK / Ask Claude below."""
        rows, cols = self.deck.key_layout()
        w, h = self.key_size()
        text_rows = rows - 1
        W, H = w * cols, h * text_rows
        canvas = Image.new("RGB", (W, H), CRUST)
        draw = ImageDraw.Draw(canvas)
        draw.text((8, 5), a.title[:44], font=ImageFont.truetype(self.font_path, 15), fill=getattr(a, "color", YELLOW))
        y = 26
        for size in (14, 13, 12, 11):
            font = ImageFont.truetype(self.font_path, size)
            wrapped = []
            for text, color in getattr(a, "lines", []):
                cur = ""
                for word in text.split():
                    nxt = f"{cur} {word}".strip()
                    if draw.textlength(nxt, font=font) <= W - 16:
                        cur = nxt
                    else:
                        wrapped.append((cur, color))
                        cur = word
                wrapped.append((cur, color))
            if 26 + len(wrapped) * (size + 3) + 12 <= H - 2 or size == 11:
                break
        for text, color in wrapped:
            if y < h and y + size > h - 4:  # would straddle the gap between key rows
                y = h + 5
            if y + size > H - 2:
                break
            draw.text((8, y), text, font=font, fill=color)
            y += size + 3
        images = {}
        for r in range(text_rows):
            for c in range(cols):
                tile = canvas.crop((c * w, r * h, (c + 1) * w, (r + 1) * h))
                images[r * cols + c] = PILHelper.to_native_key_format(self.deck, tile)
        base = text_rows * cols
        buttons = {base: (SURFACE0, SKY, "Kibana"), base + cols // 2: (GREEN, CRUST, "OK"),
                   base + cols - 1: (SURFACE0, BLUE, "Ask\nClaude")}
        for i in range(base, base + cols):
            bg, fg, label = buttons.get(i, (CRUST, CRUST, ""))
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
                        self.deck.set_key_image(idx, self.render_key(idx, spec))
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
        if down and spec and self.blink_matches(spec):
            self.blink = None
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
        if a.kind == "questions":
            self.question_press(a, idx)
            return
        if a.kind == "message":
            if idx == base + cols // 2:
                self.resolve(a, "ok")
            return
        if a.kind == "info":
            d = {base: "kibana", base + cols // 2: "ok", base + cols - 1: "claude"}.get(idx)
            if d:
                self.resolve(a, d)
            return
        decision = {
            base: "allow",
            base + cols - 1: "deny",
        }.get(idx)
        if idx == base + cols // 2 and a.kind in ("claude", "runbook"):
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

    def goto(self, page):
        if page not in self.cfg["pages"]:
            log.warning("no page %r", page)
            return
        if page == "menu" and self.page != "menu":
            self.prev_page = self.page
        self.release_held()
        self.page = page
        self.pressed.clear()
        self.redraw()

    async def run_action(self, act):
        t = act.get("type")
        if t == "page":
            self.goto(act["page"])
        elif t == "page-menu":
            self.goto("menu")
        elif t == "page-back":
            self.goto(self.prev_page)
        elif t == "rebuild":
            self.loop.create_task(self.request_rebuild("deck key"))
        elif t == "claude-session":
            sessions = sorted(self.claude.values(), key=lambda kv: kv["t"])
            slot = act.get("slot", 0)
            if slot < len(sessions):
                await self.focus_session(sessions[slot])
        elif t in HEALTH_ACTIONS:
            await self.run_health_action(act)
        elif t in NIX_ACTIONS:
            await self.run_nix_action(act)
        elif t in GAME_ACTIONS:
            await self.run_game_action(act)
        elif t in MC_ACTIONS:
            await self.run_mc_action(act)
        elif t == "claude-new":
            # Open the new session next to the existing ones (same tmux
            # session) if there are any; the agent works out the rest.
            sess = self.session_to_focus()
            await self.send_agent({"action": dict(act, where=(sess or {}).get("where") or {})})
        elif t == "claude-stop":
            working = sorted((s for s in self.claude.values() if s["state"] == "working"),
                             key=lambda s: -s.get("changed", 0))
            if working and working[0].get("where"):
                log.info("stop Claude session %r", working[0]["label"])
                await self.send_agent({"action": {"type": "tmux-keys", "keys": ["Escape"],
                                                  "where": working[0]["where"]}})
        elif t == "claude-summary":
            sess = self.session_to_focus()
            if sess:
                await self.focus_session(sess)
            else:
                self.goto(act.get("page", "claude"))
        elif t == "claude-screenshot":
            # The agent captures, then pastes into whoever most needs you.
            sess = self.session_to_focus()
            await self.send_agent({"action": {
                "type": "screenshot",
                "mode": act.get("mode", "region"),
                "where": sess.get("where") if sess else None,
            }})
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

    def blink_matches(self, spec):
        b = self.blink
        if not b or self.page != b["page"]:
            return False
        act = spec.get("action") or {}
        return all(act.get(k) == v for k, v in b["match"].items())

    def blink_on(self, spec):
        return self.blink_matches(spec) and int(time.monotonic() * 2) % 2 == 0

    async def animate(self):
        """~8 fps: redraw only the keys that move (busy/pulsing/flashing,
        Claude working, a key Claude is pointing at, the MC alarm)."""
        while True:
            await asyncio.sleep(0.12)
            self.tick += 1
            if self.blink and time.monotonic() > self.blink["until"]:
                self.blink = None
                self.redraw()
            if not self.deck or self.approvals:
                continue
            keys = self.cfg["pages"][self.page]
            try:
                with self.deck:
                    for idx, spec in enumerate(keys):
                        if spec and self.animated(spec):
                            self.deck.set_key_image(idx, self.render_key(idx, spec))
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
            a.questions = req.get("questions") or []
            if a.kind == "questions" and not a.questions:
                return {"decision": "terminal"}
            try:
                d = await self.ask(a, req.get("timeout", self.cfg.get("approvalTimeout", 300)), gone)
            finally:
                gone.cancel()
            return {"decision": d, "answers": a.answers}
        if op == "rebuild":
            return {"decision": await self.request_rebuild(req.get("source", "request"))}
        if op == "say":
            gone = asyncio.ensure_future(reader.read(1))
            a = Approval("message", req.get("title", "Claude"), req.get("detail", ""),
                         "claude", summary=req.get("summary", ""))
            try:
                d = await self.ask(a, req.get("timeout", 600), gone)
            finally:
                gone.cancel()
            return {"decision": d}
        if op == "point":
            page = req["page"]
            if page not in self.cfg["pages"]:
                raise KeyError(f"no page {page}")
            self.blink = {"page": page, "match": req.get("match", {}),
                          "until": time.monotonic() + req.get("seconds", 180)}
            self.goto(page)
            return {"pointing": page}
        if op == "deploy":
            # Same as Deploy on the host's page: shows the approval; only an
            # Allow starts the unit.
            self.loop.create_task(self.run_nix(req["host"], "switch"))
            return {"requested": req["host"]}
        if op == "nix":
            # {"host", "op": switch|test|boot|diff|reboot|rollback|gen<N>}, same Allow as the deck
            self.loop.create_task(self.run_nix(req["host"], req["nixop"]))
            return {"requested": req["host"], "nixop": req["nixop"]}
        if op == "nix-status":
            hosts = [req["host"]] if req.get("host") else self.ncfg().get("hosts", [])
            if req.get("refresh"):
                await asyncio.gather(*(self.fetch_gens(h) for h in hosts))
            return {h: {"state": self.deploys.get(h, "idle"), "op": self.deploy_op.get(h),
                        **{k: v for k, v in (self.gens.get(h) or {}).items()
                           if k in ("ok", "err", "cur", "boot", "profile", "reboot", "list")}}
                    for h in hosts}
        if op == "deploy-status":
            return {"deploys": self.deploys}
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
        asyncio.create_task(gate.watch_nix()),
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
