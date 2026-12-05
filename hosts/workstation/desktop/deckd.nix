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
#   { type = "claude-summary"; page = "claude"; }     all sessions at a glance: Working
#                                                     (sliding bar) / Done / Needs you;
#                                                     pressing it jumps to `page`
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
{ config, pkgs, ... }:

let
  flake = "/etc/nixos";
  flakeHost = "nixos-kde";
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
  claudeSlot = slot: {
    action = {
      type = "claude-session";
      inherit slot;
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
    startPage = "obs";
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
    pages = {
      obs = [
        # row 1: scenes
        (scene "desktop" "Desktop")
        (scene "webcam scene" "Webcam")
        (scene "capcard scene" "Capture\nCard")
        null
        {
          label = "Claude";
          color = "#313244";
          action = {
            type = "page";
            page = "claude";
          };
        }
        # row 2: Discord (its real mute/deafen buttons, via local RPC)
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
        {
          # Bottom-right on every page: is Claude working / done / waiting on you?
          action = {
            type = "claude-summary";
            page = "claude";
          };
        }
      ];
      claude = [
        # row 1: one key per live Claude Code session, oldest first
        (claudeSlot 0)
        (claudeSlot 1)
        (claudeSlot 2)
        (claudeSlot 3)
        {
          label = "OBS";
          color = "#313244";
          action = {
            type = "page";
            page = "obs";
          };
        }
        # row 2: free (audio-sink keys would fit here), push-to-talk on the right
        null
        null
        null
        send
        talk
        # row 3
        {
          label = "Rebuild";
          action.type = "rebuild";
        }
        null
        null
        null
        {
          # Bottom-right on every page: is Claude working / done / waiting on you?
          action = {
            type = "claude-summary";
            page = "obs";
          };
        }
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
  deckctl = pkgs.writeShellScriptBin "deckctl" ''
    PATH=${pkgs.libnotify}/bin:$PATH exec ${pkgs.python3}/bin/python3 -I ${./deckd/deckctl.py} "$@"
  '';
in
{
  environment.systemPackages = [ deckctl ];

  users.users.deckd = {
    isSystemUser = true;
    group = "deckd";
    description = "Stream Deck gate";
  };
  users.groups.deckd = { };

  systemd.services.deckd-gate = {
    description = "Stream Deck gate (owns the deck, approvals, rebuild trigger)";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udevd.service" ];
    path = [ config.systemd.package ];
    serviceConfig = {
      ExecStart = "${python}/bin/python3 -I ${./deckd/gate.py} ${configFile}";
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
      ];
      LockPersonality = true;
      MemoryDenyWriteExecute = false; # PIL/ctypes
    };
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

  # Only the gate's user may start the rebuild, and only start it.
  security.polkit.extraConfig = ''
    polkit.addRule(function(action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          action.lookup("unit") == "deckd-rebuild.service" &&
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
    # pw-record + wl-clipboard for dictation.
    path = [
      pkgs.wl-clipboard
      pkgs.pipewire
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
