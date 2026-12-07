"""Start/stop hacktop's game servers over HTTP, for the mgmt.lan launchpad.

See game-control.nix for the security model. In short: this process has no
privileges of its own. It can read unit state, and polkit lets it `start` a
fixed set of root oneshot units (one `<alias>-up` and one `<alias>-down` per
server). Everything it accepts is checked against the server list it was
started with, so a request can only ever pick one of those units.

  GET  /status          -> JSON state of every server
  POST /up/<alias>      -> run <alias>-up   (202, or 409 while another runs)
  POST /down/<alias>    -> run <alias>-down
  GET  /console/<alias> -> console output of the server's current (or last)
                           run, from the journal; ?inv=&after= to page on
  POST /console/<alias> -> send one command line, via mc-console (Minecraft
                           only; Dragonwilds has no console input)
"""

import json
import os
import re
import socket
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG = json.load(open(os.environ["GAME_CONTROL_CONFIG"]))
SERVERS = {s["alias"]: s for s in CONFIG["servers"]}
ACTIONS = ("up", "down")

# A cross-site page can send a plain form POST to mgmt.lan without the
# browser asking first. It cannot add a custom header without a CORS
# preflight, and nginx only lets POST through, so the preflight fails.
REQUIRED_HEADER = "X-Alcove-Action"


# One page of console. A pack's startup is a few thousand lines, so the first
# load shows the tail of the run and later polls only fetch what is new.
CONSOLE_LINES = 1000
# Minecraft's own limit for a console/chat command.
MAX_COMMAND = 256
CURSOR_RE = re.compile(r"^[A-Za-z0-9=;]{1,512}$")
INVOCATION_RE = re.compile(r"^[0-9a-f]{32}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def action_unit(action, alias):
    return "game-control-%s-%s.service" % (action, alias)


ALL_ACTION_UNITS = [action_unit(a, s) for s in SERVERS for a in ACTIONS]


def unit_states(units):
    """ActiveState of each unit, in one systemctl call."""
    out = subprocess.run(
        ["systemctl", "show", "--property=Id,ActiveState", "--"] + list(units),
        capture_output=True, text=True, timeout=10, check=True,
    ).stdout
    states, current = {}, {}
    for line in out.splitlines() + [""]:
        if not line:
            if "Id" in current:
                states[current["Id"]] = current.get("ActiveState", "unknown")
            current = {}
            continue
        key, _, value = line.partition("=")
        current[key] = value
    return states


def read_word(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def status():
    units = [s["unit"] for s in SERVERS.values()] + ALL_ACTION_UNITS
    states = unit_states(units)
    busy = [u for u in ALL_ACTION_UNITS if states.get(u) in ("activating", "active", "deactivating")]

    selected_mc = read_word(CONFIG["minecraftActiveFile"])
    mc_autostart = read_word(CONFIG["minecraftAutostartFile"]) == "yes"

    servers = []
    for s in CONFIG["servers"]:
        state = states.get(s["unit"], "unknown")
        if s["kind"] == "minecraft":
            selected = selected_mc == s["name"]
            autostart = selected and mc_autostart
        else:
            selected = True
            autostart = read_word(s["autostartFile"]) == "yes"
        # "ready" means players can join. Minecraft only listens on its port
        # once it has finished loading, which for these packs is minutes after
        # the unit goes active. Every Minecraft server shares one port and at
        # most one runs, so an open port belongs to whichever one is active.
        if state != "active":
            ready = False
        elif s.get("tcpPort"):
            ready = port_open(s["tcpPort"])
        else:
            ready = True
        servers.append({
            "alias": s["alias"],
            "label": s["label"],
            "kind": s["kind"],
            "connect": s["connect"],
            "state": state,
            "ready": ready,
            "selected": selected,
            "autostart": autostart,
        })

    return {
        "busy": bool(busy),
        "running_action": busy[0][len("game-control-"):-len(".service")] if busy else None,
        "servers": servers,
    }


def invocation_id(unit):
    """The unit's current run, or its last one if it is stopped.

    A "session" in the console is one systemd invocation: everything the
    server printed since it was last started, ExecStartPre (steamcmd for
    Dragonwilds) included. Reloading the page shows the same session.
    """
    inv = subprocess.run(
        ["systemctl", "show", "--property=InvocationID", "--value", "--", unit],
        capture_output=True, text=True, timeout=10,
    ).stdout.strip()
    if INVOCATION_RE.match(inv):
        return inv
    # Nothing in memory (never started since boot): fall back to the newest
    # run the journal has for it.
    out = subprocess.run(
        ["journalctl", "--no-pager", "-o", "json", "-n", "1",
         "--output-fields=_SYSTEMD_INVOCATION_ID", "_SYSTEMD_UNIT=" + unit],
        capture_output=True, text=True, timeout=10,
    ).stdout.strip()
    if out:
        inv = json.loads(out.splitlines()[-1]).get("_SYSTEMD_INVOCATION_ID", "")
        if INVOCATION_RE.match(inv):
            return inv
    return None


def message_text(m):
    # journald hands back non-UTF-8 messages as a list of byte values.
    if isinstance(m, list):
        m = bytes(m).decode("utf-8", "replace")
    elif m is None:
        m = ""
    return ANSI_RE.sub("", m)


def console(s, inv_seen, after):
    unit = s["unit"]
    inv = invocation_id(unit)
    reset = inv != inv_seen or not after
    body = {
        "alias": s["alias"],
        "invocation": inv,
        "reset": reset,
        "cursor": None if reset else after,
        "lines": [],
        "truncated": False,
        "input": s["kind"] == "minecraft",
    }
    if inv is None:
        return body

    # Only the server process's own output: _SYSTEMD_UNIT excludes systemd's
    # "Started ..." lines about the unit, and the invocation pins one run.
    args = ["journalctl", "--no-pager", "-o", "json",
            "--output-fields=MESSAGE,PRIORITY",
            "_SYSTEMD_UNIT=" + unit, "_SYSTEMD_INVOCATION_ID=" + inv]
    if reset:
        args += ["-n", str(CONSOLE_LINES)]
    else:
        args += ["--after-cursor=" + after]
    out = subprocess.run(args, capture_output=True, text=True, timeout=15).stdout

    entries = [json.loads(l) for l in out.splitlines() if l.strip()]
    if len(entries) > CONSOLE_LINES:
        entries = entries[-CONSOLE_LINES:]
        body["truncated"] = True
    for e in entries:
        body["lines"].append({
            "t": int(e.get("__REALTIME_TIMESTAMP", "0")) // 1000,
            "p": int(e.get("PRIORITY", "6")),
            "m": message_text(e.get("MESSAGE")),
        })
    if entries:
        body["cursor"] = entries[-1]["__CURSOR"]
    return body


def send_command(s, command):
    """Write one line to a Minecraft console. Returns (http code, body)."""
    if s["kind"] != "minecraft":
        return 400, {"error": "%s has no console input" % s["label"]}
    if not isinstance(command, str):
        return 400, {"error": "command must be a string"}
    command = command.strip()
    if command.startswith("/"):
        command = command[1:]
    # Control characters are refused outright, not stripped: a newline would
    # turn one command into two, which is not what the person typed.
    if not command or len(command) > MAX_COMMAND or any(ord(c) < 32 or ord(c) == 127 for c in command):
        return 400, {"error": "one line, 1-%d printable characters" % MAX_COMMAND}
    # mc-console is the only supported writer to the console FIFO (see
    # mc-console.nix). The command goes in argv, never through a shell.
    r = subprocess.run(
        [CONFIG["mcConsole"], "-s", s["name"], "send", command],
        capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0:
        return 409, {"error": r.stderr.strip() or "console unavailable"}
    return 202, {"sent": command}


PATH_RE = re.compile(r"^/(up|down)/([a-z0-9]+)$")
CONSOLE_RE = re.compile(r"^/console/([a-z0-9]+)$")


class Handler(BaseHTTPRequestHandler):
    server_version = "game-control"

    def send_json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def client(self):
        return self.headers.get("X-Real-IP", self.client_address[0])

    def do_GET(self):
        url = urlsplit(self.path)
        try:
            if url.path == "/status":
                return self.send_json(200, status())
            m = CONSOLE_RE.match(url.path)
            if not m or m.group(1) not in SERVERS:
                return self.send_json(404, {"error": "not found"})
            q = parse_qs(url.query)
            inv = (q.get("inv") or [""])[0]
            after = (q.get("after") or [""])[0]
            if not INVOCATION_RE.match(inv) or not CURSOR_RE.match(after):
                inv, after = None, None
            self.send_json(200, console(SERVERS[m.group(1)], inv, after))
        except Exception as e:  # report, don't crash the server thread
            self.send_json(500, {"error": str(e)})

    def do_POST(self):
        if self.headers.get(REQUIRED_HEADER) != "1":
            return self.send_json(403, {"error": "missing %s header" % REQUIRED_HEADER})

        c = CONSOLE_RE.match(self.path)
        if c:
            if c.group(1) not in SERVERS:
                return self.send_json(404, {"error": "unknown server"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 < length <= 4096:
                return self.send_json(400, {"error": "bad body"})
            try:
                command = json.loads(self.rfile.read(length)).get("command")
            except (ValueError, AttributeError):
                return self.send_json(400, {"error": "body must be JSON {\"command\": ...}"})
            s = SERVERS[c.group(1)]
            code, body = send_command(s, command)
            if code == 202:
                # Console commands run as server admin, so every one is on
                # record (journal -> Loki) with who sent it.
                sys.stderr.write("%s console %s: %s\n" % (self.client(), s["alias"], body["sent"]))
            return self.send_json(code, body)

        m = PATH_RE.match(self.path)
        if not m or m.group(2) not in SERVERS:
            return self.send_json(404, {"error": "unknown server"})
        action, alias = m.groups()

        # One action at a time. Two -up commands racing is exactly the
        # two-servers-at-once case the Conflicts= setup exists to prevent; the
        # -up scripts also serialise on a lock, but refusing here gives the
        # page an honest answer instead of a silently queued click.
        st = status()
        if st["busy"]:
            return self.send_json(409, {"error": "busy: %s" % st["running_action"]})

        unit = action_unit(action, alias)
        r = subprocess.run(
            ["systemctl", "start", "--no-block", "--no-ask-password", unit],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return self.send_json(500, {"error": r.stderr.strip() or "systemctl failed"})
        sys.stderr.write("%s requested %s %s\n" % (self.client(), action, alias))
        self.send_json(202, {"started": "%s-%s" % (alias, action)})

    def log_message(self, fmt, *args):
        # Status and console polls every few seconds would flood the journal;
        # actions and console commands are logged explicitly in do_POST.
        pass


def main():
    ThreadingHTTPServer(("0.0.0.0", CONFIG["port"]), Handler).serve_forever()


if __name__ == "__main__":
    main()
