"""deckctl: ask the Stream Deck (deckd-gate) for things.

  deckctl rebuild             ask for a rebuild; on Allow, follow it to the end
                              (exit 0 ok, 1 failed, 3 denied/timed out)
  deckctl rebuild-status      idle | running | ok | failed
  deckctl deploy HOST         ask to deploy a host; on Allow, follow it to the end
  deckctl nix HOST OP         OP = switch|test|boot|diff|reboot|rollback|gen<N>,
                              same Allow as the deck's NixOS page; follows it
                              (exit 0 ok, 4 switched but a unit failed,
                              1 failed, 3 denied/timed out)
  deckctl gens [HOST]         generations: now / booted / boot default, per host
  deckctl say TITLE [BIG TEXT] [DETAIL]   message on the deck, waits for OK
  deckctl point PAGE k=v...   jump to PAGE and flash the key whose action matches
  deckctl approve TITLE [DETAIL]
                              exit 0 allow, 1 deny, 3 timeout/terminal
  deckctl status STATE [LABEL]   show a Claude status key (working/waiting/idle/gone)
  deckctl hook                Claude Code hook: reads the hook JSON on stdin

Asking is open to the desktop user; answering takes a finger on the deck.
If the gate isn't running, every command fails open: the hook prints
nothing, so Claude Code falls back to its normal terminal prompt.
"""

import json
import os
import socket
import subprocess
import sys
import time

SOCK = os.environ.get("DECKD_REQUEST_SOCK", "/run/deckd/request.sock")


def call(req, timeout=None):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(4096)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf or b"{}")


def notify(title, body):
    """Desktop popup with the FULL request; the deck only shows a summary."""
    try:
        subprocess.Popen(
            ["notify-send", "--app-name=Stream Deck", "--icon=dialog-question",
             "--expire-time=60000", title, body[:2000]],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        pass


def headline(tool, inp):
    """The big text on the deck: the human-readable intent."""
    if inp.get("description"):
        return inp["description"]
    if tool in ("Edit", "Write", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        return f"{tool} {os.path.basename(path)}"
    if tool == "WebFetch":
        return "Fetch " + inp.get("url", "")
    return ""


def summarize(tool, inp):
    """The exact thing that will run or change (small text / notification)."""
    if tool == "Bash":
        return inp.get("command", "").strip()
    if tool in ("Edit", "Write", "Read", "NotebookEdit"):
        return inp.get("file_path") or inp.get("notebook_path") or ""
    if tool in ("WebFetch",):
        return inp.get("url", "")
    if tool == "WebSearch":
        return inp.get("query", "")
    return json.dumps(inp, sort_keys=True)[:600]


def hook():
    ev = json.load(sys.stdin)
    name = ev.get("hook_event_name")
    session = ev.get("session_id", "default")
    label = os.path.basename(ev.get("cwd") or "") or "claude"

    # Where this session lives, so a deck press can bring it to the front:
    # the Claude process (our parent) and, if any, its tmux pane.
    where = {"pid": os.getppid()}
    if os.environ.get("TMUX") and os.environ.get("TMUX_PANE"):
        where["tmux_socket"] = os.environ["TMUX"].split(",")[0]
        where["tmux_pane"] = os.environ["TMUX_PANE"]

    def status(state):
        try:
            call({"op": "status", "session": session, "state": state, "label": label,
                  "where": where}, 3)
        except OSError:
            pass

    if name == "PermissionRequest" and ev.get("tool_name") == "AskUserQuestion":
        # Multiple choice: show the questions on the deck and hand the picks
        # back as the tool's `answers`, which is what the terminal UI does.
        status("waiting")
        inp = ev.get("tool_input") or {}
        qs = inp.get("questions") or []
        notify(f"Claude ({label}) is asking {len(qs)} question(s)", "\n\n".join(
            q.get("question", "") + "\n" + "\n".join(
                f"  - {o.get('label')}: {o.get('description', '')}" for o in q.get("options", []))
            for q in qs))
        try:
            r = call({"op": "approve", "kind": "questions", "session": session,
                      "title": f"{label}: question", "questions": qs})
        except OSError:
            return
        if r.get("decision") != "answered":
            return  # Terminal / timeout: answer in the terminal as usual
        status("working")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "allow",
                         "updatedInput": dict(inp, answers=r.get("answers") or {})}}}))
    elif name == "PermissionRequest":
        status("waiting")
        tool = ev.get("tool_name", "?")
        inp = ev.get("tool_input") or {}
        detail = summarize(tool, inp)
        notify(f"Claude ({label}) wants: {tool}", detail)
        try:
            r = call({
                "op": "approve",
                "kind": "claude",
                "session": session,
                "title": f"{label}: {tool}",
                "summary": headline(tool, inp),
                "detail": detail,
            })
        except OSError:
            return  # no gate: normal prompt
        d = r.get("decision")
        # Not answered on the deck (Ask in terminal / timeout): the prompt now
        # lives only in the terminal, so say that on the key.
        status("working" if d in ("allow", "deny") else "terminal")
        if d == "allow":
            decision = {"behavior": "allow"}
        elif d == "deny":
            decision = {"behavior": "deny", "message": "Denied from the Stream Deck."}
        else:
            return  # terminal / timeout / gone: let the normal prompt handle it
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PermissionRequest", "decision": decision}}))
    elif name in ("UserPromptSubmit", "PostToolUse", "SessionStart"):
        status("working" if name != "SessionStart" else "idle")
    elif name == "Notification":
        # idle_prompt = "Claude finished a while ago, your turn to type": not a
        # pending approval, so it stays idle (Stop already said so). Only real
        # prompts make the key yellow.
        if ev.get("notification_type") in ("permission_prompt", "elicitation_dialog", "agent_needs_input"):
            status("waiting")
    elif name == "Stop":
        status("idle")
    elif name == "SessionEnd":
        status("gone")


def main(argv):
    if not argv:
        sys.exit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "hook":
        try:
            hook()
        except Exception:
            pass  # a broken hook must never block Claude Code
        return 0
    try:
        if cmd == "status":
            call({"op": "status", "state": args[0],
                  "label": args[1] if len(args) > 1 else None}, 3)
            return 0
        if cmd == "approve":
            r = call({"op": "approve", "kind": "generic", "title": args[0],
                      "detail": args[1] if len(args) > 1 else ""})
            print(r.get("decision"))
            return {"allow": 0, "deny": 1}.get(r.get("decision"), 3)
        if cmd == "say":
            # A message on the deck: big text, an OK key. Blocks until OK.
            r = call({"op": "say", "title": args[0], "summary": args[1] if len(args) > 1 else "",
                      "detail": args[2] if len(args) > 2 else ""})
            print(r.get("decision"))
            return 0 if r.get("decision") == "ok" else 3
        if cmd == "point":
            # Jump to PAGE and flash the key whose action matches k=v pairs,
            # e.g.  deckctl point runbooks type=runbook name=fix-placeholder-certs
            match = dict(a.split("=", 1) for a in args[1:])
            print(call({"op": "point", "page": args[0], "match": match}, 5))
            return 0
        if cmd in ("deploy", "nix"):
            host = args[0]
            op = "switch" if cmd == "deploy" else args[1]
            print(f"waiting for a press on the Stream Deck ({op} {host}) ...", file=sys.stderr, flush=True)
            call({"op": "nix", "host": host, "nixop": op}, 5)
            seen_running = False
            for _ in range(900):  # up to ~45 min, builds included
                time.sleep(3)
                try:
                    st = call({"op": "nix-status", "host": host}, 5).get(host, {}).get("state")
                except OSError:
                    continue  # the gate restarts when the desktop itself is switched
                if st == "running":
                    seen_running = True
                elif not seen_running and _ > 45:  # past the 2-min approval window
                    print(f"{op} not started (denied or timed out)", file=sys.stderr)
                    return 3
                elif seen_running and st in ("ok", "warn", "failed"):
                    print(st if st != "warn" else "warn: switched, but a unit failed to start")
                    return {"ok": 0, "warn": 4}.get(st, 1)
            print(f"no {op} happened (denied or timed out)", file=sys.stderr)
            return 3
        if cmd == "gens":
            r = call({"op": "nix-status", "host": args[0] if args else None, "refresh": True}, 60)
            for host, h in r.items():
                if not h.get("ok"):
                    print(f"{host}: unreachable ({h.get('err', '?')})")
                    continue
                print(f"{host}: now #{h.get('cur') or 'TEST'}  booted #{h.get('boot')}  default "
                      f"#{h.get('profile')}{'  REBOOT PENDING' if h.get('reboot') else ''}  "
                      f"[{h.get('state')} {h.get('op') or ''}]")
                for g in h.get("list", [])[:6 if not args else 50]:
                    print(f"   #{g['n']:<4} {time.strftime('%Y-%m-%d %H:%M', time.localtime(g['t']))}  {g['version']}")
            return 0
        if cmd == "rebuild-status":
            print(call({"op": "rebuild-status"}, 5).get("rebuild"))
            return 0
        if cmd == "rebuild":
            print("waiting for a press on the Stream Deck ...", file=sys.stderr, flush=True)
            r = call({"op": "rebuild", "source": "deckctl"})
            d = r.get("decision")
            if d not in ("started", "running"):
                print(f"rebuild not started: {d}", file=sys.stderr)
                return 3
            print("rebuild running (journalctl -u deckd-rebuild -f for output)", file=sys.stderr, flush=True)
            time.sleep(3)
            lost_since = None
            started = time.monotonic()
            while True:
                try:
                    st = call({"op": "rebuild-status"}, 5).get("rebuild")
                    lost_since = None
                except OSError:
                    # A switch that changes deckd restarts the gate mid-run.
                    lost_since = lost_since or time.monotonic()
                    if time.monotonic() - lost_since > 120:
                        raise
                    time.sleep(2)
                    continue
                # A freshly restarted gate says "idle" until it has polled the
                # unit, and a desktop rebuild restarts the gate: not final.
                if st == "idle" and time.monotonic() - started < 120:
                    time.sleep(3)
                    continue
                if st != "running":
                    print(st)
                    return 0 if st == "ok" else 1
                time.sleep(3)
    except (OSError, IndexError) as e:
        print(f"deckctl: {e}", file=sys.stderr)
        return 2
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
