# hosts/workstation/desktop/deckd.nix
#
# deckd: our own declarative Stream Deck daemon (./deckd/deckd.py), replacing
# StreamController. The deck layout below IS the configuration: change it,
# rebuild, and the user service restarts with the new layout.
#
# DEVICE: Stream Deck MK.2 (0fd9:0080), 15 keys, 5 columns x 3 rows. Keys are
# numbered row-major from the top-left:
#    0  1  2  3  4
#    5  6  7  8  9
#   10 11 12 13 14
# A page is a list of up to 15 entries; `null` leaves a key blank.
#
# ACTIONS
#   { type = "obs-scene";  scene = "desktop"; }       switch program scene
#   { type = "obs-record"; }  { type = "obs-stream"; } toggle output
#   { type = "obs-mute"; input = "Mic/Aux"; }         toggle an input's mute
#   { type = "obs-request"; request = "..."; data = { ... }; }  any obs-websocket v5 request
#   { type = "exec"; argv = [ "prog" "arg" ]; }       run a program, detached
#   { type = "discord-mute"; }  { type = "discord-deafen"; }  Discord's own buttons
#   { type = "page"; page = "name"; }                 go to another page
# OBS keys light up (activeColor) from OBS's own events, so they stay right
# when you change scenes inside OBS too; they grey out while OBS is closed.
#
# OBS SIDE: Tools > WebSocket Server Settings > Enable, with authentication.
# deckd reads the password straight from OBS's own
# ~/.config/obs-studio/plugin_config/obs-websocket/config.json, so it is never
# in this repo. obs-websocket listens on every interface and this desktop's
# firewall is off, so 4455 is reachable from the LAN: keep authentication ON.
#
# udev: the uaccess rules for vendor 0fd9 live in udev.nix.
# Logs: journalctl --user -u deckd.  Toggle: systemctl --user stop deckd.
{ pkgs, ... }:

let
  scene = name: label: {
    inherit label;
    action = {
      type = "obs-scene";
      scene = name;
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
    obs = {
      host = "127.0.0.1";
      port = 4455;
    };
    # {"client_id": ..., "client_secret": ...} of an app made at
    # discord.com/developers with OAuth2 redirect http://localhost. Kept out
    # of the repo; tokens cached in ~/.local/state/deckd/discord-token.json.
    discord.credentialsFile = "~/.config/deckd/discord.json";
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
        null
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
        null
        null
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
        null
      ];
    };
  };

  python = pkgs.python3.withPackages (ps: [
    ps.streamdeck
    ps.websockets
    ps.pillow
  ]);
  configFile = pkgs.writeText "deckd.json" (builtins.toJSON settings);
in
{
  systemd.user.services.deckd = {
    description = "Stream Deck daemon (declarative, OBS-aware)";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    unitConfig.ConditionUser = "briggs";
    # exec actions run with the user's normal tools.
    path = [
      "/etc/profiles/per-user/briggs"
      "/run/current-system/sw"
    ];
    restartTriggers = [ configFile ];
    serviceConfig = {
      ExecStart = "${python}/bin/python3 -I ${./deckd/deckd.py} ${configFile}";
      Restart = "always";
      RestartSec = 5;
    };
  };
}
