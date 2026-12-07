# hosts/lan/hacktop/game-control.nix
#
# Start/stop buttons and a live console for hacktop's game servers, used by
# the "Games" tab on https://mgmt.lan (hosts/lan/mgmt/modules/landing-page.nix). This
# side is a tiny HTTP service; mgmt's nginx proxies the page to it.
#
# WHAT A BUTTON DOES
#
# Exactly what typing the command does: `<alias>-up` or `<alias>-down` from
# minecraft-active.nix / dragonwilds.nix. So the one-at-a-time rule, the
# reboot behaviour and the backup lock are all unchanged - this adds a way to
# run those commands, not a second way to manage the servers.
#
# SECURITY MODEL
#
# The buttons have no login by the user's choice: anyone on the LAN who can
# open mgmt.lan can use them. What stops this from being "root over HTTP":
#
#   - The daemon runs as the unprivileged `game-control` user. Each command is
#     a root oneshot unit (game-control-up-<alias>, game-control-down-<alias>),
#     and a polkit rule lets that user `start` those units and nothing else -
#     no stop, no restart, no other unit, no arguments.
#   - The daemon only accepts aliases from the list Nix generated, so a
#     request can only pick one of those units.
#   - The port is open to mgmt (192.168.1.222) only. mgmt's nginx in turn only
#     serves the API to 192.168.1.0/24, GET for status and POST for actions.
#   - The console is the server's journal output for its current run (read
#     via the systemd-journal group) plus `mc-console send` for input (via
#     the minecraft group, which owns the 0660 console FIFOs). Console
#     commands run as server admin - /op, /stop, /kill - and that is also
#     open to the whole LAN by the user's choice (2026-11-09). Every command
#     sent is logged with the sender's IP, so it lands in Loki.
#   - The minecraft group would also grant read access to the worlds, so
#     /srv/minecraft is made invisible to the daemon outright.
#   - POSTs need an X-Alcove-Action header, which a cross-site page cannot add
#     without a CORS preflight that nginx refuses. This stops a random web
#     page in someone's browser from pressing the buttons.
{
  config,
  pkgs,
  lib,
  ...
}:

let
  cfg = config.alcove.minecraft;
  port = 8765;
  mgmtAddress = "192.168.1.222";

  # Display names for the page. A server missing here still works and shows
  # its alias.
  labels = {
    atmons = "All the Mons";
    aero = "ATM10 Aeronautics";
    nomi = "Nomifactory CEu";
    skies = "FTB Skies 2: Aero";
    skies2 = "FTB Skies 2";
    evo2 = "FTB Evolution 2";
    dw = "RuneScape: Dragonwilds";
  };

  minecraftServers = lib.mapAttrsToList (alias: name: {
    inherit alias name;
    label = labels.${alias} or alias;
    kind = "minecraft";
    unit = "minecraft-server-${name}.service";
    tcpPort = 25565;
    connect = "192.168.1.26:25565";
  }) cfg.servers;

  dragonwilds = {
    alias = "dw";
    name = "dragonwilds";
    label = labels.dw;
    kind = "dragonwilds";
    unit = "dragonwilds.service";
    tcpPort = null; # UDP 7777; "active" is the best readiness signal there is
    connect = "192.168.1.26:7777";
    autostartFile = "/var/lib/dragonwilds/autostart";
  };

  servers = minecraftServers ++ [ dragonwilds ];

  configFile = pkgs.writeText "game-control.json" (
    builtins.toJSON {
      inherit port servers;
      mcConsole = lib.getExe config.alcove.mcConsole.package;
      minecraftActiveFile = "${cfg.stateDir}/active";
      minecraftAutostartFile = "${cfg.stateDir}/autostart";
    }
  );

  actionUnit = action: alias: "game-control-${action}-${alias}";
  allowedUnits = lib.concatMap (s: [
    "${actionUnit "up" s.alias}.service"
    "${actionUnit "down" s.alias}.service"
  ]) servers;

  mkAction = action: s: {
    name = actionUnit action s.alias;
    value = {
      description = "game-control: ${s.alias}-${action}";
      # The same command an operator types. It is on PATH via
      # environment.systemPackages in minecraft-active.nix / dragonwilds.nix.
      path = [ "/run/current-system/sw" ];
      script = "exec ${s.alias}-${action}";
      serviceConfig = {
        Type = "oneshot";
        # -up waits on the backup lock, and dw-up runs a steamcmd update
        # before the server starts. Long, but bounded.
        TimeoutStartSec = "20min";
      };
    };
  };
in
{
  config = lib.mkIf (cfg.servers != { }) {
    users.users.game-control = {
      isSystemUser = true;
      group = "game-control";
    };
    users.groups.game-control = { };

    systemd.services = lib.listToAttrs (
      lib.concatMap (s: [
        (mkAction "up" s)
        (mkAction "down" s)
      ]) servers
    )
    // {
      game-control = {
        description = "HTTP start/stop for game servers (mgmt.lan launchpad)";
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        path = [ pkgs.systemd ];
        environment.GAME_CONTROL_CONFIG = configFile;
        serviceConfig = {
          ExecStart = "${pkgs.python3}/bin/python3 -I ${./game-control/game_control.py}";
          User = "game-control";
          Group = "game-control";
          Restart = "on-failure";
          # Journal: console output. minecraft: write the console FIFOs.
          SupplementaryGroups = [
            "systemd-journal"
            config.services.minecraft-servers.group
          ];
          # The FIFOs live under /run, which ProtectSystem=strict mounts
          # read-only. That is fine: a read-only mount only refuses writes
          # to regular files, not opening a FIFO for writing.
          InaccessiblePaths = [
            "-${config.services.minecraft-servers.dataDir}"
            "-/srv/dragonwilds"
          ];

          # Needs: the system D-Bus (systemctl/polkit), TCP for itself and
          # the local port probe, read access to two state files and the
          # journal, and the console FIFOs.
          NoNewPrivileges = true;
          ProtectSystem = "strict";
          ProtectHome = true;
          PrivateTmp = true;
          PrivateDevices = true;
          ProtectKernelTunables = true;
          ProtectKernelModules = true;
          ProtectControlGroups = true;
          ProtectClock = true;
          ProtectHostname = true;
          RestrictAddressFamilies = [
            "AF_UNIX"
            "AF_INET"
            "AF_INET6"
          ];
          RestrictNamespaces = true;
          LockPersonality = true;
          MemoryDenyWriteExecute = true;
          SystemCallArchitectures = "native";
          CapabilityBoundingSet = "";
        };
      };
    };

    security.polkit.extraConfig = ''
      // game-control may start its own action units and nothing else.
      polkit.addRule(function (action, subject) {
        if (action.id == "org.freedesktop.systemd1.manage-units" &&
            subject.user == "game-control") {
          var allowed = ${builtins.toJSON allowedUnits};
          if (action.lookup("verb") == "start" &&
              allowed.indexOf(action.lookup("unit")) >= 0) {
            return polkit.Result.YES;
          }
          return polkit.Result.NO;
        }
      });
    '';

    networking.firewall.extraInputRules = ''
      ip saddr ${mgmtAddress} tcp dport ${toString port} accept
    '';
  };
}
