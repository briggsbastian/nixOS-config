# hosts/workstation/desktop/deckd.nix
#
# deckd: our own declarative Stream Deck daemon, replacing StreamController.
# The layout below IS the configuration: change it, rebuild, and the
# services restart with the new layout.
#
# TWO HALVES, ON PURPOSE
#
#   deckd-gate     system service, user `deckd`   (deckd/gate.py)
#   deckd-session  user service, user briggs      (deckd/session.py)
#
# Only the gate can open the deck: udev.nix gives its device nodes to the
# `deckd` group, not to the logged-in seat. So nothing running as briggs -
# including Claude Code - can open the deck or fake a key press, which makes
# a physical press a real "a human approved this" signal (think security
# key touch). The gate draws every key and owns the pages; it forwards
# session-side actions (OBS, Discord, exec, audio) to deckd-session, which
# holds the OBS/Discord connections and reports their state back.
#
# APPROVALS AND REBUILDS (deckctl, on PATH)
#   deckctl rebuild          ask; Allow on the deck starts deckd-rebuild
#                            (nixos-rebuild switch .#nixos-kde, as root) and
#                            deckctl follows it to the end
#   deckctl approve T [D]    generic yes/no on the deck
#   deckctl hook             Claude Code hook (~/.claude/settings.json):
#                            permission prompts appear on the deck with
#                            Allow / Ask in terminal / Deny, and the Claude
#                            page shows each session's working/waiting/idle
# polkit lets ONLY the `deckd` user start deckd-rebuild.service, so the rebuild
# can't be started from the desktop session without a press. What it builds
# is whatever is in /etc/nixos at that moment, dirty tree included.
#
# DEVICE: Stream Deck MK.2 (0fd9:0080), 15 keys, 5 columns x 3 rows. Keys are
# numbered row-major from the top-left:
#    0  1  2  3  4
#    5  6  7  8  9
#   10 11 12 13 14
# A page is a list of up to 15 entries; `null` leaves a key blank. While an
# approval is pending it takes over the whole deck (text on rows 1-2,
# Allow / Ask in terminal / Deny on row 3), then the page comes back.
#
# ACTIONS
#   { type = "obs-scene";  scene = "desktop"; }       switch program scene
#   { type = "obs-record"; }  { type = "obs-stream"; } toggle output
#   { type = "obs-mute"; input = "Mic/Aux"; }         toggle an input's mute
#   { type = "obs-request"; request = "..."; data = { ... }; }  any obs-websocket v5 request
#   { type = "discord-mute"; }  { type = "discord-deafen"; }  Discord's own buttons
#   { type = "audio-sink"; sink = "<node.name>"; }    default output (wpctl);
#                                                     lights while it's the default
#   { type = "exec"; argv = [ "prog" "arg" ]; }       run a program as briggs
#   { type = "dictate"; }                             hold: record; release: local
#                                                     Whisper (GPU) -> paste into
#                                                     the focused window
#   { type = "key-hold"; keys = [ "KEY_LEFTALT" "KEY_K" ]; }
#                                                     hold these keys (uinput) for
#                                                     as long as the deck key is held
#   { type = "page"; page = "name"; }                 go to another page
#   { type = "rebuild"; }                             ask to rebuild (then Allow)
#   { type = "claude-session"; slot = 0; }            Nth Claude Code session's status
#   { type = "claude-new"; resume = false; }          new Claude Code session in a tmux
#                                                     window (resume = claude --continue)
#   { type = "claude-stop"; }                         Esc to the working session's pane
#   { type = "alert-key"; match = { label = "regex"; }; exclude = [ { ... } ]; scope = "..."; }
#                                                     firing Alertmanager alerts whose
#                                                     labels all fullmatch; press = new
#                                                     Claude session asked to diagnose
#                                                     them (or `page = "x"` to navigate)
#   { type = "elastic-health"; }                     Elastic cluster + per-host log
#                                                     freshness; press = Kibana or a
#                                                     Claude diagnosis
#   { type = "alert-inbox"; }  { type = "alert-ack"; hours = 24; }
#                                                     newest alert / silence everything
#                                                     firing, after an Allow on the deck
#   { type = "claude-summary"; page = "claude"; }     all sessions at a glance: Working
#                                                     (sliding bar) / Done / Needs you;
#                                                     pressing it jumps to `page`
#   { type = "claude-screenshot"; }                   drag a region (Spectacle); the PNG
#                                                     lands as [Image #N] in the Claude
#                                                     session that most needs you (the one
#                                                     claude-summary would jump to), ready
#                                                     to type/dictate a question. Optional
#                                                     mode = "fullscreen" | "monitor" (the
#                                                     one under the cursor). No Claude
#                                                     session: it's left on the clipboard.
#   { type = "game-server"; alias = "evo2"; }         one of hacktop's game servers (alias
#                                                     from mgmt.lan's game-control API):
#                                                     green up (+ players online), amber
#                                                     loading/busy, red failed, dim off.
#                                                     Press = stop it if up, else start it
#                                                     (which stops whatever else runs: a
#                                                     switch), after an Allow on the deck
#   { type = "game-live"; }                           whichever server is up + players; red
#                                                     if one failed or the API is down, and
#                                                     then press = new Claude session asked
#                                                     to diagnose it (read-only)
# OBS/Discord keys light up (activeColor) from the apps' own events, so they
# stay right when you change things inside the apps; they grey out while the
# app (or deckd-session) is down.
#
# OBS SIDE: Tools > WebSocket Server Settings > Enable, with authentication.
# deckd-session reads the password straight from OBS's own
# ~/.config/obs-studio/plugin_config/obs-websocket/config.json, so it is never
# in this repo. obs-websocket listens on every interface and this desktop's
# firewall is off, so 4455 is reachable from the LAN: keep authentication ON.
#
# Logs: journalctl -u deckd-gate / -u deckd-rebuild, journalctl --user -u deckd-session.
{ config, lib, pkgs, ... }:

let
  # Runbooks: catalog in /etc/nixos/runbooks.nix, hosts' IPs from fleet-hosts.nix.
  runbookCatalog = import ../../../runbooks.nix;
  fleetHosts = import ../../../fleet-hosts.nix;
  runbookEntries = lib.concatLists (
    lib.mapAttrsToList (
      host: rbs:
      lib.mapAttrsToList (
        name: rb:
        {
          inherit host name;
          inherit (rb) label description answers;
          ip = fleetHosts.${host}.ip;
        }
      ) rbs
    ) runbookCatalog.hosts
  );
  runbookKey = rb: {
    inherit (rb) label;
    action = {
      type = "runbook";
      inherit (rb) host name;
    };
  };
  # Runbooks page: every runbook in catalog order, around nav (4) and status (14).
  runbookSlots = [ 0 1 2 3 5 6 7 8 9 10 11 12 13 ];
  runbookPage = lib.genList (
    i:
    if i == 4 then
      nav
    else if i == 14 then
      status
    else
      let
        pos = lib.lists.findFirstIndex (x: x == i) null runbookSlots;
      in
      if pos != null && pos < builtins.length runbookEntries then
        runbookKey (builtins.elemAt runbookEntries pos)
      else
        null
  ) 15;
  flake = "/etc/nixos";
  # (Held nixpkgs for hacktop/media now lives in flake.nix: nixpkgs-held.)
  deployHosts = [
    "mgmt"
    "media"
    "hacktop"
    "elastic"
    "cloud1" # trusts the deck's deploy key once deployed with it (2026-12-06)
  ];
  flakeHost = "nixos-kde";
  nixOp = op: label: {
    inherit label;
    action = {
      type = "nix-op";
      inherit op;
    };
  };
  nixGen = slot: {
    action = {
      type = "nix-gen";
      inherit slot;
    };
  };
  mcPlayer = slot: {
    action = {
      type = "mc-player";
      inherit slot;
    };
  };
  mcEvent = slot: {
    action = {
      type = "mc-event";
      inherit slot;
    };
  };
  scene = name: label: {
    inherit label;
    action = {
      type = "obs-scene";
      scene = name;
    };
  };
  # Hold to dictate: record while held, transcribe locally with Whisper on the
  # GPU, paste into whatever window has focus. (Claude Code's own /voice still
  # works on Space; it's just slower, because it goes through the cloud.)
  talk = {
    label = "Hold to\ndictate";
    color = "#45475a";
    action.type = "dictate";
  };
  # One press back to a working Claude after a session dies: new tmux window
  # in ${flake}, focused. Hooks/keybindings are global, so the new session has
  # the deck (voice, status, approvals) with no extra setup. Resume = --continue.
  newClaude = {
    label = "New\nClaude";
    color = "#313244";
    action.type = "claude-new";
  };
  resumeClaude = {
    label = "Resume\nlast";
    color = "#313244";
    action = {
      type = "claude-new";
      resume = true;
    };
  };
  # Health page keys: colour = worst firing alert that matches (red critical,
  # amber warning, green-on-dark OK, grey = mgmt unreachable). Pressing a lit
  # key opens a Claude session already asked to diagnose those alerts.
  drift = {
    alertname = "HostConfigDrift|HostRebootPending";
  };
  host = name: {
    label = name;
    action = {
      type = "alert-key";
      match.instance = "${name}.*";
      exclude = [ drift ];
      scope = "host ${name}";
    };
  };
  area = label: match: {
    inherit label;
    action = {
      type = "alert-key";
      inherit match;
      scope = "${label}";
    };
  };
  nav = {
    color = "#313244";
    action.type = "page-menu";
  };
  status = {
    # Bottom-right on every page: is Claude working / done / waiting on you?
    # Press = bring that session to the front (or the Claude page if none).
    action = {
      type = "claude-summary";
      page = "claude";
    };
  };
  goto = page: label: {
    inherit label;
    action = {
      type = "page";
      inherit page;
    };
  };
  stopClaude = {
    label = "Stop\nClaude";
    color = "#313244";
    action.type = "claude-stop";
  };
  # Tap Enter in the focused window: dictate, then send.
  send = {
    label = "Send\n⏎";
    color = "#45475a";
    action = {
      type = "key-hold";
      keys = [ "KEY_ENTER" ];
    };
  };
  whisper = pkgs.whisper-cpp.override { vulkanSupport = true; };
  whisperModel = pkgs.fetchurl {
    url = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin";
    sha256 = "1qm7zxamlvac564c3270wqqqks5wc7532q3fqi01zbfmkiq22hir";
  };
  # Drag a region; it's pasted into the Claude session that most needs you.
  shot = {
    label = "Screen\nshot";
    color = "#45475a";
    action.type = "claude-screenshot";
  };
  claudeSlot = slot: {
    action = {
      type = "claude-session";
      inherit slot;
    };
  };
  # One of hacktop's game servers; press = start/stop/switch after an Allow.
  game = alias: label: {
    inherit label;
    action = {
      type = "game-server";
      inherit alias;
    };
  };
  mute = input: label: {
    inherit label;
    activeLabel = "${label}\nMUTED";
    activeColor = "#f38ba8";
    action = {
      type = "obs-mute";
      inherit input;
    };
  };

  settings = {
    brightness = 70;
    startPage = "claude";
    font = "${pkgs.dejavu_fonts}/share/fonts/truetype/DejaVuSans-Bold.ttf";
    monoFont = "${pkgs.dejavu_fonts}/share/fonts/truetype/DejaVuSansMono.ttf";
    hostName = flakeHost;
    rebuildUnit = "deckd-rebuild.service";
    rebuildResultFile = "/var/lib/deckd-rebuild/result";
    rebuildDetail = "nixos-rebuild switch --flake ${flake}#${flakeHost}\n\nBuilds whatever is in ${flake} right now, uncommitted changes included.";
    approvalTimeout = 300;
    runDir = "/run/deckd";
    allowUids = [
      0
      config.users.users.briggs.uid
    ];
    obs = {
      host = "127.0.0.1";
      port = 4455;
    };
    # {"client_id": ..., "client_secret": ...} of an app made at
    # discord.com/developers with OAuth2 redirect http://localhost. Kept out
    # of the repo; tokens cached in ~/.local/state/deckd/discord-token.json.
    discord.credentialsFile = "~/.config/deckd/discord.json";
    # Deploy page + per-host "nixos" page (deploy/test/boot/diff/rollback/
    # reboot, generations). The gate reads generations over the deploy key.
    nixos = {
      hosts = [ "desktop" ] ++ deployHosts;
      localHost = "desktop";
      ips = lib.genAttrs deployHosts (h: fleetHosts.${h}.ip);
      keyFile = "/var/lib/deckd/deploy_ed25519";
      knownHosts = "/var/lib/deckd/known_hosts";
      resultDir = "/var/lib/deckd-deploy";
      interval = 120;
    };
    # The Elastic VM's am-bridge serves a read-only summary (cluster health,
    # newest log per host). A host whose newest log is old = a broken shipper.
    elastic = {
      statusUrl = "http://192.168.1.230:9201/status";
      interval = 30;
      expectHosts = [
        "mgmt"
        "media"
        "hacktop"
        "elastic"
        "cloud1" # via mgmt's tunnel relay (since 2026-12-06)
      ];
      staleAfter = 900; # amber after 15 min without a log line
      redAfter = 3600; # red after an hour
    };
    runbooks = {
      enabled = runbookCatalog.deckdKey != null;
      keyFile = "/var/lib/deckd/runbook_ed25519";
      knownHosts = "/var/lib/deckd/known_hosts";
      entries = runbookEntries;
    };
    health = {
      alertmanager = "https://alerts.mgmt.lan";
      interval = 30;
      # A real "does NFS answer" check from this desktop (stat -f, 5s timeout).
      nfsChecks = [ "/mnt/nas" ];
    };
    # hacktop's game-control, through mgmt's nginx (LAN-only). Status and
    # console are GETs; start/stop are POSTs, sent only after an Allow.
    # Players are counted from join/leave lines in the console. There is no
    # "back up now" in the API (minecraft-backup is a nightly timer).
    games = {
      api = "https://mgmt.lan/api/games";
      interval = 10;
    };
    # mc-watch on the Elastic VM (hosts/lan/elastic/minecraft.nix): who's on,
    # from where, who knocks. Anything critical (unknown player, OP granted)
    # or suspicious (refused logins, a port scan) takes over the deck and
    # pops up on the desktop; critical also sounds the alarm.
    minecraft = {
      statusUrl = "http://192.168.1.230:9202/status";
      interval = 4;
      page = "minecraft";
      dashboard = "https://kibana.mgmt.lan/app/dashboards#/view/minecraft";
      alarmSound = "${pkgs.sound-theme-freedesktop}/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga";
    };
    claude = {
      bin = "/etc/profiles/per-user/briggs/bin/claude";
      cwd = flake;
    };
    dictation = {
      whisperCli = "${whisper}/bin/whisper-cli";
      model = "${whisperModel}";
      language = "en";
      # kitty / browsers / Discord all paste plain text on ctrl+shift+v.
      pasteKeys = [
        "KEY_LEFTCTRL"
        "KEY_LEFTSHIFT"
        "KEY_V"
      ];
    };
    style = {
      color = "#1e1e2e";
      textColor = "#cdd6f4";
      activeColor = "#a6e3a1";
      activeTextColor = "#11111b";
      fontSize = 16;
    };
    # Navigation: top-right (key 4) on every page is "Pages" -> the menu page;
    # bottom-right (key 14) on every page is Claude's status. Everything else
    # is free per page. Add a page here and a key for it on `menu`.
    pageTitles = {
      obs = "OBS";
      claude = "Claude";
      health = "Health";
      misc = "Misc";
      runbooks = "Runbooks";
      deploy = "Deploy";
      nixos = "NixOS";
      games = "Games";
      minecraft = "MC watch";
      menu = "Pages";
    };
    pages = {
      menu = [
        (goto "obs" "OBS\nDiscord")
        (goto "claude" "Claude")
        {
          # Coloured by the worst firing alert, like the Health page itself.
          label = "Health";
          action = {
            type = "alert-key";
            page = "health";
          };
        }
        (goto "misc" "Misc")
        {
          label = "Back";
          color = "#313244";
          action.type = "page-back";
        }
        (goto "games" "Games")
        (goto "runbooks" "Runbooks")
        (goto "deploy" "Deploy")
        {
          # Minecraft security: green / amber / flashing amber NEW player / flashing red ALERT
          action = {
            type = "mc-threat";
            goto = "minecraft";
          };
        }
        null
        null
        null
        null
        null
        status
      ];
      # Minecraft watch: row 1 threat + who's online (faces), row 2 the five
      # newest events (press one for the details), row 3 response.
      minecraft = [
        { action.type = "mc-threat"; } # press: Kibana Minecraft dashboard
        (mcPlayer 0)
        (mcPlayer 1)
        (mcPlayer 2)
        nav
        (mcEvent 0)
        (mcEvent 1)
        (mcEvent 2)
        (mcEvent 3)
        (mcEvent 4)
        (goto "games" "Games")
        (mcPlayer 3)
        {
          # whitelist on + kick everyone unknown (behind an Allow)
          action.type = "mc-lockdown";
        }
        (mcEvent 5)
        status
      ];
      obs = [
        # row 1: scenes
        (scene "desktop" "Desktop")
        (scene "webcam scene" "Webcam")
        (scene "capcard scene" "Capture\nCard")
        null
        nav
        # row 2: Discord (its real mute/deafen buttons, via local RPC), and
        # dictate-and-send, which also works for typing into Discord
        {
          label = "Discord\nMic";
          activeLabel = "Discord\nMUTED";
          activeColor = "#f38ba8";
          action.type = "discord-mute";
        }
        {
          label = "Discord\nDeafen";
          activeLabel = "Discord\nDEAF";
          activeColor = "#f38ba8";
          action.type = "discord-deafen";
        }
        null
        send
        talk
        # row 3: outputs + audio
        {
          label = "Record";
          activeLabel = "REC";
          activeColor = "#f38ba8";
          action.type = "obs-record";
        }
        {
          label = "Stream";
          activeLabel = "LIVE";
          activeColor = "#f38ba8";
          action.type = "obs-stream";
        }
        (mute "Mic/Aux" "Mic")
        (mute "Desktop Audio" "Desktop\nAudio")
        status
      ];
      claude = [
        # row 1: one key per live Claude Code session, oldest first
        (claudeSlot 0)
        (claudeSlot 1)
        (claudeSlot 2)
        (claudeSlot 3)
        nav
        # row 2: session lifecycle, screenshot, then dictate-and-send
        newClaude
        resumeClaude
        shot
        send
        talk
        # row 3
        {
          label = "Rebuild";
          action.type = "rebuild";
        }
        stopClaude
        null
        null
        status
      ];
      health = [
        # row 1: per host (drift/reboot-pending live on their own key)
        (host "mgmt")
        (host "media")
        (host "hacktop")
        (area "NAS" { instance = "nas|.*nas.*"; })
        nav
        # row 2: per area
        (area "Backups" { alertname = ".*Backup.*"; })
        (area "Storage" { alertname = ".*(Disk|Store|Filling).*"; })
        (area "Game" { alertname = "Minecraft.*"; })
        (area "Security" { alertname = "SSHBruteForce|SudoFailure|Suricata.*"; })
        (area "Drift" drift)
        # row 3
        {
          label = "Inbox";
          action.type = "alert-inbox";
        }
        {
          action = {
            type = "alert-ack";
            hours = 24;
          };
        }
        {
          # Elastic health: green = cluster green + every host shipping;
          # press = Kibana when green, a Claude diagnosis session when not.
          label = "Elastic";
          action.type = "elastic-health";
        }
        (goto "runbooks" "Fix it")
        status
      ];
      games = [
        # row 1: what's up now, then the packs most often switched between
        { action.type = "game-live"; }
        (game "evo2" "Evo 2")
        (game "skies2" "Skies 2")
        (game "atmons" "ATMons")
        nav
        # row 2: the rest
        (game "skies" "Skies 2\nAero")
        (game "aero" "ATM10\nAero")
        (game "nomi" "Nomi")
        (game "dw" "Dragon-\nwilds")
        null
        # row 3
        {
          label = "Open\nlaunch-\npad";
          color = "#313244";
          action = {
            type = "exec";
            argv = [
              "xdg-open"
              "https://mgmt.lan/#games"
            ];
          };
        }
        {
          # hacktop's nightly world backup, now (behind an Allow)
          action.type = "game-backup";
        }
        {
          # Minecraft security at a glance; press for the MC watch page
          action = {
            type = "mc-threat";
            goto = "minecraft";
          };
        }
        null
        status
      ];
      # One key per runbook (/etc/nixos/runbooks.nix); amber = an alert it
      # answers is firing. Press -> Allow -> it runs over SSH as deckd.
      runbooks = runbookPage;
      # One key per host (this desktop + the servers): its current generation,
      # green = latest, orange = on an old/test generation, "reboot" = kernel
      # changed. Press -> that host's NixOS page.
      deploy = lib.genList (
        i:
        if i == 4 then
          nav
        else if i == 14 then
          status
        else
          let
            hosts = [ "desktop" ] ++ deployHosts;
            slots = [ 0 1 2 3 5 6 7 8 9 10 11 12 13 ];
            pos = lib.lists.findFirstIndex (x: x == i) null slots;
          in
          if pos != null && pos < builtins.length hosts then
            {
              action = {
                type = "nix-host";
                host = builtins.elemAt hosts pos;
              };
            }
          else
            null
      ) 15;
      # The host picked on the Deploy page. Every op but Diff asks for an
      # Allow first. Row 2 = Rollback + the four newest generations (green =
      # running now; press another = switch to it); "Older" pages back.
      nixos = [
        { action.type = "nix-info"; } # press: refresh + every generation in a popup
        (nixOp "switch" "Deploy")
        (nixOp "test" "Test")
        (nixOp "boot" "Boot")
        nav
        { action.type = "nix-rollback"; }
        (nixGen 0)
        (nixGen 1)
        (nixGen 2)
        (nixGen 3)
        (nixOp "diff" "Diff")
        { action.type = "nix-older"; }
        (nixOp "reboot" "Reboot")
        (goto "deploy" "Hosts")
        status
      ];
      # Ideas go here as they come up.
      misc = [
        {
          # Elastic health: green = cluster green + every host shipping;
          # press = Kibana when green, a Claude diagnosis session when not.
          label = "Elastic";
          action.type = "elastic-health";
        }
        {
          label = "Fleet";
          color = "#313244";
          action = {
            type = "exec";
            argv = [
              "xdg-open"
              "https://kibana.mgmt.lan/app/dashboards#/view/fleet-overview"
            ];
          };
        }
        {
          label = "Security";
          color = "#313244";
          action = {
            type = "exec";
            argv = [
              "xdg-open"
              "https://kibana.mgmt.lan/app/dashboards#/view/security"
            ];
          };
        }
        null
        nav
        null
        null
        null
        null
        null
        null
        null
        null
        null
        status
      ];
    };
  };

  python = pkgs.python3.withPackages (ps: [
    ps.streamdeck
    ps.websockets
    ps.pillow
    ps.evdev # key-hold: injects keys through /dev/uinput
  ]);
  configFile = pkgs.writeText "deckd.json" (builtins.toJSON settings);
  # One NixOS op on one host, for deckd-deploy@ / deckd-local@ (instance
  # "<host>-<op>"). Servers: as deckd, ssh deploy@ + its scoped sudo (nix-env,
  # switch-to-configuration, systemd-run). The desktop: as root, locally.
  nixop = pkgs.writeShellScript "deckd-nixop" ''
    set -euo pipefail
    inst="$1"
    host="''${inst%%-*}"
    op="''${inst#"$host"}"
    op="''${op#-}"
    op="''${op:-switch}"
    [[ "$op" =~ ^(switch|test|boot|diff|reboot|gen[0-9]+)$ ]] || { echo "bad op $op"; exit 2; }
    state=/var/lib/deckd-deploy
    P=/nix/var/nix/profiles/system
    sw=/run/current-system/sw/bin
    printf '[safe]\n\tdirectory = ${flake}\n' > "$HOME/.gitconfig"
    if [ "$host" = desktop ]; then
      [ "$(id -u)" = 0 ] || { echo "desktop ops run as root, via deckd-local@"; exit 2; }
      attr=${flakeHost}
      run() { bash -c "$1"; }
      su=""
    else
      ${lib.concatStrings (lib.mapAttrsToList (h: ip: ''
        [ "$host" = ${h} ] && ip=${ip}
      '') (lib.mapAttrs (_: v: v.ip) fleetHosts))}
      : "''${ip:?unknown host $host}"
      attr=$host
      run() { ssh $NIX_SSHOPTS "deploy@$ip" "$1"; }
      su="sudo "
    fi
    build() {
      echo "== building $host"
      out=$(nix build --no-link --print-out-paths "${flake}#nixosConfigurations.$attr.config.system.build.toplevel")
      echo "== $out"
      [ "$host" = desktop ] || nix copy --to "ssh://deploy@$ip" "$out"
    }
    # switch-to-configuration exits 4 when the new system IS active but some
    # unit failed to (re)start: a heads-up, not a failed deploy. Keep the unit
    # names so the deck can say which (the gate can't read this journal).
    activate() {
      rm -f "$state/$host.units"
      set +e
      run "$1" 2>&1 | tee "$state/$host.act"
      rc=$?
      set -e
      sed -n 's/.*the following units failed: //p' "$state/$host.act" > "$state/$host.units" || true
      rm -f "$state/$host.act"
      return $rc
    }
    backup() {
      if [ "$host" = hacktop ]; then
        echo "== hacktop: world backup first"
        run "sudo $sw/systemd-run --wait --quiet systemctl start minecraft-backup.service"
      fi
    }
    case "$op" in
      switch)
        build
        echo "== dry-activate"
        run "$su$out/bin/switch-to-configuration dry-activate" 2>&1 | grep -E "would (stop|restart|start)" || true
        backup
        echo "== switch"
        activate "$su$sw/nix-env -p $P --set $out && $su$out/bin/switch-to-configuration switch"
        ;;
      test)
        build
        backup
        echo "== test (the boot default is unchanged; a reboot undoes this)"
        activate "$su$out/bin/switch-to-configuration test"
        ;;
      boot)
        build
        echo "== boot (takes effect on the next reboot)"
        run "$su$sw/nix-env -p $P --set $out && $su$out/bin/switch-to-configuration boot"
        ;;
      diff)
        build
        {
          echo "$host: running $(run "readlink /run/current-system") vs the current /etc/nixos"
          run "$sw/nix --extra-experimental-features nix-command store diff-closures /run/current-system $out" 2>&1 || true
          echo
          run "$su$out/bin/switch-to-configuration dry-activate" 2>&1 || true
        } | tee "$state/$host.diff.tmp"
        mv "$state/$host.diff.tmp" "$state/$host.diff"
        ;;
      gen*)
        n=''${op#gen}
        run "test -e $P-$n-link" || { echo "no generation $n on $host"; exit 1; }
        backup
        echo "== switch to generation $n"
        activate "$su$sw/nix-env -p $P --switch-generation $n && $su\$(readlink -f $P-$n-link)/bin/switch-to-configuration switch"
        ;;
      reboot)
        backup
        echo "== reboot in 3 s"
        run "$su$sw/systemd-run --on-active=3 systemctl reboot"
        ;;
    esac
    run "systemctl --failed --no-legend" || true
    echo "== done"
  '';
  nixopResult = pkgs.writeShellScript "deckd-nixop-result" ''
    inst="$1"
    host="''${inst%%-*}"
    op="''${inst#"$host"}"
    op="''${op#-}"
    f="/var/lib/deckd-deploy/$host.result"
    res=$SERVICE_RESULT
    # exit 4 from switch-to-configuration: switched, but a unit failed
    [ "$res" = exit-code ] && [ "$EXIT_STATUS" = 4 ] && res=warn
    echo "$INVOCATION_ID $res $EXIT_STATUS ''${op:-switch}" > "$f.tmp"
    mv "$f.tmp" "$f"
  '';

  deckctl = pkgs.writeShellScriptBin "deckctl" ''
    PATH=${pkgs.libnotify}/bin:$PATH exec ${pkgs.python3}/bin/python3 -I ${./deckd/deckctl.py} "$@"
  '';
in
{
  environment.systemPackages = [
    deckctl
    # Claude Code's ctrl+v image paste (which claude-screenshot drives) reads
    # the clipboard with wl-paste (or xclip) from its own PATH; without this,
    # nothing outside deckd-session's unit PATH has either.
    pkgs.wl-clipboard
  ];

  users.users.deckd = {
    isSystemUser = true;
    group = "deckd";
    description = "Stream Deck gate";
  };
  users.groups.deckd = { };

  systemd.services.deckd-gate = {
    description = "Stream Deck gate (owns the deck, approvals, rebuild trigger)";
    wantedBy = [ "multi-user.target" ];
    after = [
      "systemd-udevd.service"
      "deckd-runbook-key.service"
    ];
    path = [
      config.systemd.package
      pkgs.openssh # runbooks: ssh runbook@<host> <name>
    ];
    wants = [ "deckd-runbook-key.service" ];
    serviceConfig = {
      ExecStart = "${python}/bin/python3 -I ${./deckd/gate.py} ${configFile}";
      # /var/lib/deckd: the runbook key (0600, deckd only) + known_hosts.
      StateDirectory = "deckd";
      StateDirectoryMode = "0755";
      User = "deckd";
      Group = "deckd";
      RuntimeDirectory = "deckd";
      RuntimeDirectoryMode = "0755";
      Restart = "always";
      RestartSec = 3;
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectControlGroups = true;
      RestrictAddressFamilies = [
        "AF_UNIX"
        "AF_NETLINK"
        "AF_INET" # runbooks over SSH
        "AF_INET6"
      ];
      LockPersonality = true;
      MemoryDenyWriteExecute = false; # PIL/ctypes
    };
  };

  # The runbook SSH key, made once by and for the deckd user. The private half
  # never leaves /var/lib/deckd (0600, deckd); paste the .pub (world-readable)
  # into runbooks.nix `deckdKey` and deploy the servers to trust it.
  systemd.services.deckd-runbook-key = {
    description = "Generate the Stream Deck runbook + deploy SSH keys (once)";
    serviceConfig = {
      Type = "oneshot";
      User = "deckd";
      Group = "deckd";
      StateDirectory = "deckd";
      StateDirectoryMode = "0755";
    };
    script = ''
      for n in runbook deploy; do
        k=/var/lib/deckd/''${n}_ed25519
        [ -f "$k" ] || ${pkgs.openssh}/bin/ssh-keygen -q -t ed25519 -N "" -C deckd-$n@desktop -f "$k"
        chmod 600 "$k"
        chmod 644 "$k.pub"
      done
    '';
  };

  # The rebuild itself, as root. Mirrors system.autoUpgrade's nixos-upgrade unit.
  systemd.services.deckd-rebuild = {
    description = "nixos-rebuild switch for ${flakeHost} (approved on the Stream Deck)";
    restartIfChanged = false;
    unitConfig.X-StopOnRemoval = false;
    serviceConfig = {
      Type = "oneshot";
      StateDirectory = "deckd-rebuild";
      CacheDirectory = "deckd-rebuild";
      # The gate reads this to show OK/FAILED; systemd forgets a finished
      # oneshot's result once the unit is unloaded, which a switch does.
      ExecStopPost = "${pkgs.writeShellScript "deckd-rebuild-result" ''
        echo "$INVOCATION_ID $SERVICE_RESULT $EXIT_STATUS" > /var/lib/deckd-rebuild/result.tmp
        mv /var/lib/deckd-rebuild/result.tmp /var/lib/deckd-rebuild/result
      ''}";
    };
    preStart = ''
      printf '[safe]\n\tdirectory = ${flake}\n' > "$HOME/.gitconfig"
    '';
    environment =
      config.nix.envVars
      // {
        inherit (config.environment.sessionVariables) NIX_PATH;
        # Own HOME so its .gitconfig can mark ${flake} safe: the flake is
        # owned by briggs, and as root Nix's libgit2 otherwise refuses it
        # ("repository path '/etc/nixos' is not owned by current user").
        HOME = "/var/lib/deckd-rebuild";
        XDG_CACHE_HOME = "/var/cache/deckd-rebuild";
      }
      // config.networking.proxy.envVars;
    path = with pkgs; [
      coreutils
      gnutar
      xz.bin
      gzip
      gitMinimal
      config.nix.package.out
      config.programs.ssh.package
    ];
    script = "${config.system.build.nixos-rebuild}/bin/nixos-rebuild switch --flake ${flake}#${flakeHost}";
  };

  # NixOS ops from the deck. deckd-deploy@<host>-<op> (servers: as deckd, over
  # its deploy key, which the `deploy` user trusts, see modules/deploy-user.nix)
  # and deckd-local@<op> (this desktop: as root). op = switch | test | boot |
  # diff | reboot | gen<N> (switch to generation N). Same trust as
  # deckd-rebuild: polkit lets only the gate start them, and the gate only
  # does so after an Allow on the deck (Diff, which changes nothing, needs none).
  systemd.services."deckd-deploy@" = {
    description = "NixOS %i from the Stream Deck";
    restartIfChanged = false;
    unitConfig.X-StopOnRemoval = false;
    serviceConfig = {
      Type = "oneshot";
      User = "deckd";
      Group = "deckd";
      StateDirectory = "deckd-deploy";
      CacheDirectory = "deckd-deploy";
      ExecStopPost = "${nixopResult} %i";
    };
    environment = {
      HOME = "/var/lib/deckd-deploy";
      XDG_CACHE_HOME = "/var/cache/deckd-deploy";
      NIX_SSHOPTS = "-i /var/lib/deckd/deploy_ed25519 -o BatchMode=yes -o UserKnownHostsFile=/var/lib/deckd/known_hosts -o StrictHostKeyChecking=accept-new";
    };
    path = with pkgs; [
      coreutils
      gitMinimal
      openssh
      config.nix.package.out
    ];
    scriptArgs = "%i";
    script = "exec ${nixop} \"$1\"";
  };
  systemd.services."deckd-local@" = {
    description = "NixOS %i on this desktop, from the Stream Deck";
    restartIfChanged = false;
    unitConfig.X-StopOnRemoval = false;
    serviceConfig = {
      Type = "oneshot";
      # deckd-deploy@'s StateDirectory, shared: the gate reads results there.
      ExecStopPost = "${nixopResult} desktop-%i";
    };
    # Like deckd-rebuild: own HOME so .gitconfig can mark the flake safe.
    environment =
      config.nix.envVars
      // {
        inherit (config.environment.sessionVariables) NIX_PATH;
        HOME = "/var/lib/deckd-rebuild";
        XDG_CACHE_HOME = "/var/cache/deckd-rebuild";
      }
      // config.networking.proxy.envVars;
    path = with pkgs; [
      coreutils
      gnutar
      xz.bin
      gzip
      gitMinimal
      config.nix.package.out
      config.programs.ssh.package
    ];
    scriptArgs = "%i";
    script = ''
      mkdir -p /var/lib/deckd-rebuild /var/cache/deckd-rebuild
      exec ${nixop} "desktop-$1"
    '';
  };

  # deckd-local@ (root) writes its results next to deckd-deploy@'s.
  systemd.tmpfiles.rules = [ "d /var/lib/deckd-deploy 0755 deckd deckd -" ];

  # Only the gate's user may start the rebuild, and only start it.
  security.polkit.extraConfig = ''
    polkit.addRule(function(action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          (action.lookup("unit") == "deckd-rebuild.service" ||
           /^deckd-deploy@[a-z0-9]+-(switch|test|boot|diff|reboot|gen[0-9]+)\.service$/.test(action.lookup("unit")) ||
           /^deckd-local@(switch|test|boot|diff|reboot|gen[0-9]+)\.service$/.test(action.lookup("unit"))) &&
          action.lookup("verb") == "start" &&
          subject.user == "deckd") {
        return polkit.Result.YES;
      }
    });
  '';

  systemd.user.services.deckd-session = {
    description = "Stream Deck session agent (OBS, Discord, exec, audio)";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    unitConfig.ConditionUser = "briggs";
    # exec actions run with the user's normal tools; pw-dump/wpctl for audio,
    # pw-record + wl-clipboard for dictation; spectacle (Plasma, via
    # /run/current-system/sw), wl-clipboard and tmux for claude-screenshot.
    path = [
      pkgs.wl-clipboard
      pkgs.pipewire
      pkgs.libnotify # runbook results
      "/etc/profiles/per-user/briggs"
      "/run/current-system/sw"
    ];
    serviceConfig = {
      ExecStart = "${python}/bin/python3 -I ${./deckd/session.py} ${configFile}";
      Restart = "always";
      RestartSec = 5;
    };
  };
}
