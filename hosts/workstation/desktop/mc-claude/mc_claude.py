"""Talk to Claude Code from Minecraft chat.

Runs on desktop as a systemd user service (see ../mc-claude.nix). It needs
nothing new on hacktop or mgmt: it reads chat and writes replies through the
launchpad's existing game-control API, which mgmt's nginx serves to the LAN.

  GET  $MGMT/api/games/status            -> which server is running
  GET  $MGMT/api/games/console/<alias>   -> new console lines since a cursor
  POST $MGMT/api/games/console/<alias>   -> one console command (tellraw)

In chat, from an allowed player:

  @claude <message>   (or !c <message>)  run one Claude Code turn
  @claude new                             forget the conversation
  @claude stop                            kill the running turn
  @claude status                          busy? which session?

Each turn is `claude -p ... --resume <session>` in ~/Code with /etc/nixos
added. Edits are auto-accepted; push/deploy/sudo are denied (best effort -
see mc-claude.nix). Replies go to the player only, via tellraw; the full text
of every reply is also kept under $STATE/replies/.
"""

import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request

MGMT = os.environ.get("MC_CLAUDE_MGMT", "https://mgmt.lan").rstrip("/")
# "chatname" or "chatname=username". Chat shows a player's display name,
# which a ranks/nickname mod can make differ from the account name that
# tellraw needs (hacktop: <briggs> in chat is the account br1gg_s).
PLAYERS = dict(e.split("=", 1) if "=" in e else (e, e)
               for e in os.environ.get("MC_CLAUDE_PLAYERS", "br1gg_s").split())
CLAUDE = os.environ.get("MC_CLAUDE_BIN", "claude")
WORKDIR = os.path.expanduser(os.environ.get("MC_CLAUDE_WORKDIR", "~/Code"))
ADD_DIRS = os.environ.get("MC_CLAUDE_ADD_DIRS", "/etc/nixos").split()
STATE = os.path.expanduser(os.environ.get("MC_CLAUDE_STATE", "~/.local/state/mc-claude"))
DRY = os.environ.get("MC_CLAUDE_DRY") == "1"
TURN_TIMEOUT = int(os.environ.get("MC_CLAUDE_TIMEOUT", "900"))

POLL = 2           # seconds between console polls
STATUS_EVERY = 30  # seconds between "which server is running" checks
TYPING_EVERY = 2   # actionbar "typing" refresh; it fades after ~3s on its own
WRAP = 150         # chars of text per chat line (tellraw JSON adds ~95)
MAX_LINES = 12     # reply lines sent to chat before truncating
MAX_COMMAND = 256  # game_control.py / Minecraft limit

ALLOWED_TOOLS = "Read Grep Glob Edit Write NotebookEdit WebFetch WebSearch Bash TodoWrite"
DISALLOWED_TOOLS = [
    "Bash(git push:*)", "Bash(colmena:*)", "Bash(nixos-rebuild:*)",
    "Bash(sudo:*)", "Bash(systemd-run:*)", "Bash(ssh:*)", "Bash(scp:*)",
]
RULES = """\
You are being talked to from inside Minecraft chat (FTB modpack server on the \
user's homelab box hacktop). Your final reply is shown in Minecraft chat:
- Keep it short: a few sentences, plain text. No markdown, no headings, no code \
blocks, no tables. Long output gets cut off after ~12 chat lines.
- You may read and edit repos under ~/Code and /etc/nixos, run builds and tests, \
and commit. NEVER push, deploy (colmena, nixos-rebuild switch), use sudo, ssh, \
or otherwise change the live system. If asked to, say you can't from in-game.
- ONE exception: movies and TV. The `arr` command (run `arr help`) searches, \
adds and tracks downloads on the media box's Radarr/Sonarr, and you may use it \
freely when asked to download/get/add a movie or show. Search first, pick the \
match the player meant (ask in chat if it's genuinely ambiguous, e.g. remakes), \
add it, then report what you added and whether it's already downloading \
(`arr status`). `arr queue` answers "how's my download going".
- /etc/nixos: NEVER switch branches, stash, or commit in that checkout - it \
holds uncommitted, deployed work. For changes there, use \
`git -C /etc/nixos worktree add ~/Code/.mc-claude-wt/<name> -b mc/<name>` and \
work and commit in the worktree. Other repos: commit on a new mc/<name> branch \
unless told otherwise.
- Always end by naming the files and branch you changed, if any.
- /etc/nixos/ai-docs/ is the fleet reference; read it before re-deriving infra facts.
"""

# Chat as NeoForge prints it:
# [09:58:38] [Server thread/INFO] [minecraft/MinecraftServer]: <briggs> t
CHAT_RE = re.compile(r"\[Server thread/INFO\].*?\]: (?:\[Not Secure\] )?<([A-Za-z0-9_]{3,16})> (.*)$")
TRIGGER_RE = re.compile(r"^(?:@claude\b|!c\b)\s*(.*)$", re.IGNORECASE)
MD_RE = [
    (re.compile(r"```[a-zA-Z0-9_-]*\n?"), ""),
    (re.compile(r"`([^`]*)`"), r"\1"),
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),
    (re.compile(r"__([^_]+)__"), r"\1"),
    (re.compile(r"^#{1,6}\s*", re.M), ""),
    (re.compile(r"\[([^\]]+)\]\(([^)]+)\)"), r"\1 (\2)"),
]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# --- formatting (pure, unit-tested) ---------------------------------------

def parse_chat(line):
    """(player, text) for a chat line, else None."""
    m = CHAT_RE.search(line)
    return (m.group(1), m.group(2)) if m else None


def parse_trigger(text):
    """The message after @claude / !c, or None if not addressed to us."""
    m = TRIGGER_RE.match(text.strip())
    return m.group(1).strip() if m else None


def strip_markdown(s):
    for rx, rep in MD_RE:
        s = rx.sub(rep, s)
    return s


def chat_lines(text, width=WRAP, max_lines=MAX_LINES, more=None):
    """Wrap a reply into chat-sized lines, truncating with a pointer."""
    out = []
    for para in strip_markdown(text).splitlines():
        para = para.rstrip()
        if not para.strip():
            continue
        out += textwrap.wrap(para, width, replace_whitespace=True,
                             drop_whitespace=True, break_long_words=True) or [""]
    if len(out) > max_lines:
        out = out[: max_lines - 1] + ["...(cut off%s)" % (" - full reply: " + more if more else "")]
    return out


def _fit(build, text):
    """build(text) shortened until the command fits MAX_COMMAND."""
    while True:
        cmd = build(text)
        if len(cmd) <= MAX_COMMAND or not text:
            return cmd
        text = text[: max(0, len(text) - max(8, len(cmd) - MAX_COMMAND)) - 1] + "~"


def _json(v):
    # ensure_ascii keeps the command plain ASCII and control-char free;
    # Minecraft's JSON parser decodes the \u escapes back.
    return json.dumps(v, ensure_ascii=True, separators=(",", ":"))


def tellraw(player, text, color="white", prefix=True):
    """A chat line dressed as player chat: `<Claude> text`.

    Continuation lines of one reply go without the prefix, so a long answer
    reads as one wrapped message rather than a stack of separate ones.
    """
    def build(t):
        parts = [{"text": "<"}, {"text": "Claude", "color": "light_purple"}, {"text": "> "}] if prefix else []
        parts.append({"text": t, "color": color} if color != "white" else {"text": t})
        return "tellraw %s %s" % (player, _json(parts))
    return _fit(build, text)


def actionbar(player, text):
    """Transient status above the hotbar; never lands in chat history."""
    return _fit(lambda t: "title %s actionbar %s" % (
        player, _json({"text": t, "color": "gray", "italic": True})), text)


def describe_tool(name, inp):
    """One short progress line for a tool_use block."""
    inp = inp or {}
    if name == "Bash":
        return "$ " + (inp.get("command") or "").splitlines()[0][:120] if inp.get("command") else "$ ..."
    if name in ("Edit", "Write", "NotebookEdit"):
        return "edit " + os.path.basename(inp.get("file_path") or inp.get("notebook_path") or "?")
    if name == "Read":
        return "read " + os.path.basename(inp.get("file_path") or "?")
    if name in ("Grep", "Glob"):
        return "search " + str(inp.get("pattern") or "")[:80]
    if name in ("WebSearch", "WebFetch"):
        return "web " + str(inp.get("query") or inp.get("url") or "")[:100]
    return name


# --- mgmt API ---------------------------------------------------------------

def http(method, path, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(MGMT + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Alcove-Action", "1")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


class Game:
    """The running Minecraft server, its console cursor, and chat output."""

    def __init__(self):
        self.alias = None
        self.inv = None
        self.cursor = None
        self.lock = threading.Lock()

    def active_alias(self):
        st = http("GET", "/api/games/status")
        for s in st.get("servers", []):
            if s.get("kind") == "minecraft" and s.get("state") == "active":
                return s["alias"]
        return None

    def poll(self):
        """New console lines since the last poll ([] on first sight of a run)."""
        if not self.alias:
            return []
        q = ""
        if self.inv and self.cursor:
            q = "?inv=%s&after=%s" % (urllib.request.quote(self.inv), urllib.request.quote(self.cursor))
        body = http("GET", "/api/games/console/" + self.alias + q)
        fresh = body.get("reset") or body.get("invocation") != self.inv
        self.inv = body.get("invocation")
        self.cursor = body.get("cursor") or self.cursor
        # A reset hands back the tail of the run: that is old chat, not new.
        return [] if fresh else [l["m"] for l in body.get("lines", [])]

    def say(self, player, text, color="white", prefix=True):
        self.send(tellraw(player, text, color, prefix))

    def typing(self, player, text):
        self.send(actionbar(player, text))

    def send(self, cmd):
        if DRY or not self.alias:
            log("[say%s] %s" % (" (no server)" if not self.alias else "", cmd))
            return
        try:
            with self.lock:
                http("POST", "/api/games/console/" + self.alias, {"command": cmd})
        except Exception as e:  # a lost chat line is not worth dying over
            log("say failed:", e)

    def say_reply(self, player, text, more=None):
        for i, l in enumerate(chat_lines(text, more=more)):
            self.say(player, l, prefix=i == 0)


# --- Claude Code turns --------------------------------------------------------

class Claude:
    def __init__(self, game):
        self.game = game
        self.proc = None
        self.player = None
        self.started = 0
        self.session_file = os.path.join(STATE, "session")
        os.makedirs(os.path.join(STATE, "replies"), exist_ok=True)

    @property
    def session(self):
        try:
            return open(self.session_file).read().strip() or None
        except OSError:
            return None

    @session.setter
    def session(self, sid):
        if sid:
            with open(self.session_file, "w") as f:
                f.write(sid)
        else:
            try:
                os.unlink(self.session_file)
            except OSError:
                pass

    def busy(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.busy():
            os.killpg(self.proc.pid, signal.SIGTERM)
            return True
        return False

    def start(self, player, prompt):
        args = [CLAUDE, "-p", prompt, "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits",
                "--allowedTools", ALLOWED_TOOLS,
                "--disallowedTools", *DISALLOWED_TOOLS,
                "--append-system-prompt", RULES]
        for d in ADD_DIRS:
            args += ["--add-dir", d]
        if self.session:
            args += ["--resume", self.session]
        log("turn from %s: %s" % (player, prompt))
        self.player = player
        self.started = time.time()
        self.proc = subprocess.Popen(args, cwd=WORKDIR, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, start_new_session=True)
        threading.Thread(target=self._watch, args=(self.proc, player), daemon=True).start()

    def _watch(self, proc, player):
        timer = threading.Timer(TURN_TIMEOUT, lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGTERM))
        timer.start()
        result, texts = None, []
        doing = [""]

        def tick():
            # "Claude is typing..." until the turn ends, with what it's doing.
            while proc.poll() is None:
                self.game.typing(player, "Claude is typing..." + (" (%s)" % doing[0] if doing[0] else ""))
                time.sleep(TYPING_EVERY)
        threading.Thread(target=tick, daemon=True).start()
        try:
            for raw in proc.stdout:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if ev.get("session_id"):
                    self.session = ev["session_id"]
                if ev.get("type") == "assistant":
                    for b in ev.get("message", {}).get("content", []):
                        if b.get("type") == "text" and b.get("text", "").strip():
                            texts.append(b["text"])
                        if b.get("type") == "tool_use":
                            doing[0] = describe_tool(b.get("name"), b.get("input"))[:60]
                if ev.get("type") == "result":
                    result = ev
            proc.wait()
        finally:
            timer.cancel()
        err = proc.stderr.read().strip()
        took = int(time.time() - self.started)

        if result and not result.get("is_error"):
            text = result.get("result") or (texts[-1] if texts else "(no reply)")
        elif proc.returncode in (-signal.SIGTERM, 143):
            text = "Stopped after %ds." % took
        else:
            text = "Error: " + ((result or {}).get("result") or err or "exit %s" % proc.returncode)[:400]
            if "No conversation found" in text:
                self.session = None
                text += " (session reset - try again)"

        path = os.path.join(STATE, "replies", time.strftime("%Y%m%d-%H%M%S") + ".md")
        with open(path, "w") as f:
            f.write(text + "\n")
        cost = (result or {}).get("total_cost_usd")
        log("turn done in %ds rc=%s%s -> %s" % (took, proc.returncode,
                                                 " cost=$%.3f" % cost if cost else "", path))
        if err and proc.returncode:
            log("claude stderr:", err[-2000:])
        self.game.say_reply(player, text, more=path.replace(os.path.expanduser("~"), "~"))


# --- main loop ----------------------------------------------------------------

def handle(game, claude, player, msg):
    cmd = msg.lower()
    if cmd in ("new", "reset"):
        claude.stop()
        claude.session = None
        game.say(player, "Fresh conversation.")
    elif cmd == "stop":
        game.say(player, "Stopping." if claude.stop() else "Nothing running.")
    elif cmd in ("status", ""):
        game.say(player, "%s, session %s. Say '@claude <msg>', 'new', 'stop'." % (
            "Working (%ds)" % (time.time() - claude.started) if claude.busy() else "Idle",
            (claude.session or "none")[:8]))
    elif claude.busy():
        game.say(player, "Still working on the last one - '@claude stop' to cancel.")
    else:
        claude.start(player, msg)


def main():
    game = Game()
    claude = Claude(game)
    log("mc-claude up: mgmt=%s players=%s workdir=%s dry=%s" % (MGMT, sorted(PLAYERS), WORKDIR, DRY))
    last_status = 0.0
    while True:
        try:
            if time.time() - last_status >= STATUS_EVERY:
                last_status = time.time()
                alias = game.active_alias()
                if alias != game.alias:
                    log("following server:", alias)
                    game.alias, game.inv, game.cursor = alias, None, None
            for line in game.poll():
                chat = parse_chat(line)
                if not chat or chat[0] not in PLAYERS:
                    continue
                msg = parse_trigger(chat[1])
                if msg is not None:
                    handle(game, claude, PLAYERS[chat[0]], msg)
        except (urllib.error.URLError, OSError, ValueError) as e:
            log("poll error:", e)
            time.sleep(10)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
