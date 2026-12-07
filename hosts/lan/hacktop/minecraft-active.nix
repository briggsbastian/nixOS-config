# hosts/lan/hacktop/minecraft-active.nix
#
# hacktop hosts two modpack servers - ATMons and ATM10 Aeronautics - and runs
# exactly one of them at a time. This module is the switch.
#
# Why one at a time is a hard rule and not a preference: each server wants a
# fixed 12 GB heap (-Xms == -Xmx, pre-touched), the CI runner on this box peaks
# near 9 GB, the machine has 31 GiB, and hardware-configuration.nix sets
# `swapDevices = []`. Two servers up at once is not "slow", it is the OOM killer
# picking a victim among a game server, a CI job and sshd. They also both want
# 25565. So the exclusion is enforced by systemd `Conflicts=` below, not by
# whoever is typing remembering which one they started.
#
# WHY THE CHOICE IS RUNTIME STATE AND NOT A NIX VALUE
#
# The whole point is to flip packs in seconds without a deploy. If the active
# server were an option in this repo, every flip would be an edit + a colmena
# run, and - worse - the next unrelated deploy would silently revert a flip
# someone made by hand. So the live answer lives in /var/lib/minecraft:
#
#   active     which server is the current one. ALWAYS a real server name,
#              never empty and never "none" - backup, restart and mc-console
#              all key off it, and a sentinel here would mean teaching each of
#              them a special case.
#   autostart  yes|no - whether `active` should be started at boot. This is
#              what `<alias>-down` sets to "no", so a deliberate shutdown is
#              not quietly undone by the next reboot.
#
# Splitting those two is deliberate. Folding "stopped" into `active` as a
# sentinel would mean a night with the server down is also a night with no
# world backup, because the backup would have nothing to point at. With the
# split, a stopped server still has a world, and that world still gets backed
# up.
#
# systemd-tmpfiles seeds both files with an `f` line, which writes its argument
# ONLY when creating the file. So a fresh box gets a sane default and an
# existing box's choice survives every future activation.
{
  config,
  pkgs,
  lib,
  ...
}:

let
  cfg = config.alcove.minecraft;

  stateDir = "/var/lib/minecraft";
  activeFile = "${stateDir}/active";
  autostartFile = "${stateDir}/autostart";

  # Shared with minecraft-backup.nix and minecraft-restart.nix. A swap must not
  # land in the middle of the nightly tar - that is how you get a torn archive
  # on the one night you needed it.
  lockFile = "/run/minecraft-maintenance.lock";

  serverNames = lib.unique (lib.attrValues cfg.servers);
  unitOf = name: "minecraft-server-${name}";

  # Resolving the active server is done in exactly one place. Everything else -
  # the up/down commands here, mc-console, the backup, the nightly restart -
  # shells out to this, so there is one definition of "which server" on the box.
  mcActive = pkgs.writeShellApplication {
    name = "mc-active";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      # Falls back to the declared default rather than failing: a missing or
      # hand-mangled state file should degrade to "the server this host was
      # built to run", not break the backup.
      value=""
      if [ -r ${activeFile} ]; then
        value=$(tr -d '[:space:]' < ${activeFile})
      fi

      # Validate against the managed set. A hand-edited or truncated state file
      # must not be echoed back to callers - the backup would tar a directory
      # that does not exist, and mc-console would resolve a unit that is not
      # there. Anything unrecognised degrades to the declared default.
      #
      # Written as a substring match on a variable rather than a `for` loop or a
      # literal `case` subject: shellcheck rejects both of those, and it rejects
      # them depending on HOW MANY servers are configured (SC2043 for a one-item
      # loop, SC2194 for a constant case word), so this has to be a shape that
      # is valid for any size of set. The sentinel spaces are what stop one
      # server name matching inside another.
      known=" ${lib.concatStringsSep " " serverNames} "
      case "$known" in
        *" $value "*) ;;
        *) value=${cfg.default} ;;
      esac

      printf '%s\n' "$value"
    '';
  };

  # One implementation, instantiated per alias. `lib.getExe mcActive` is baked
  # in by store path rather than looked up on PATH, so these keep working if
  # they are ever called from a unit with a trimmed environment.
  mkUp =
    alias: name:
    pkgs.writeShellApplication {
      name = "${alias}-up";
      runtimeInputs = [
        pkgs.coreutils
        pkgs.systemd
        pkgs.util-linux # flock
      ];
      text = ''
        # Blocks rather than skips. An overrunning backup delays a swap; it
        # never races it.
        exec 9>${lockFile}
        flock 9

        # Record the choice BEFORE starting anything. If the box loses power
        # between here and the start below, the next boot comes up on the
        # server the operator asked for rather than the previous one.
        install -d -m 0755 ${stateDir}
        tmp=$(mktemp ${stateDir}/.active.XXXXXX)
        printf '%s\n' ${name} > "$tmp"
        chmod 0644 "$tmp"
        mv -f "$tmp" ${activeFile}

        tmp=$(mktemp ${stateDir}/.autostart.XXXXXX)
        printf '%s\n' yes > "$tmp"
        chmod 0644 "$tmp"
        mv -f "$tmp" ${autostartFile}

        # Park every other game server on the box for the next boot. See the
        # standDownFiles option for why Conflicts= alone is not enough. The
        # temp file is created in the TARGET's directory, not ours, so the
        # rename stays atomic even when that is a different filesystem.
        #
        # Piped into `while read` rather than written as `for peer in <list>`
        # for the same reason the `known` match below is a case on a variable:
        # with exactly one entry shellcheck rejects the for-loop as SC2043, so
        # a literal list would build or fail depending on HOW MANY other game
        # servers this host happens to have. This shape is valid for any size.
        ${lib.optionalString (cfg.standDownFiles != [ ]) ''
          printf '%s\n' ${lib.escapeShellArgs cfg.standDownFiles} | while read -r peer; do
            peerDir=$(dirname "$peer")
            install -d -m 0755 "$peerDir"
            peerTmp=$(mktemp "$peerDir/.autostart.XXXXXX")
            printf '%s\n' no > "$peerTmp"
            chmod 0644 "$peerTmp"
            mv -f "$peerTmp" "$peer"
          done
        ''}

        # A pack that crash-looped parks its unit in `failed`, and a plain
        # start then refuses. Clearing first makes this one recovery attempt.
        systemctl reset-failed ${unitOf name}.service ${unitOf name}.socket 2>/dev/null || true

        # The OTHER server is not stopped here on purpose - `Conflicts=` does
        # it, so the guarantee holds even when someone bypasses this script and
        # runs systemctl by hand. Its socket follows via `PartOf=`.
        echo "starting ${name}..."
        systemctl start ${unitOf name}.socket
        systemctl start ${unitOf name}.service

        # `systemctl start` returns once the process is up, which for a 400-mod
        # NeoForge pack is several minutes before it accepts players. Report the
        # unit state honestly and point at the log rather than implying it is
        # ready to join.
        systemctl is-active --quiet ${unitOf name}.service \
          && echo "${name} is starting - watch it with: journalctl -fu ${unitOf name}"
      '';
    };

  mkDown =
    alias: name:
    pkgs.writeShellApplication {
      name = "${alias}-down";
      runtimeInputs = [
        pkgs.coreutils
        pkgs.systemd
        pkgs.util-linux
      ];
      text = ''
        exec 9>${lockFile}
        flock 9

        # `active` is deliberately NOT cleared - see the header. The world is
        # still this server's world, and the backup should keep taking it.
        # Only the boot behaviour changes.
        if [ "$(${lib.getExe mcActive})" = ${name} ]; then
          install -d -m 0755 ${stateDir}
          tmp=$(mktemp ${stateDir}/.autostart.XXXXXX)
          printf '%s\n' no > "$tmp"
          chmod 0644 "$tmp"
          mv -f "$tmp" ${autostartFile}
        fi

        echo "stopping ${name}..."
        # The socket is PartOf the service and stops with it, but stop it
        # explicitly anyway: the socket Requires= the service, so a socket left
        # running is a path back to a server nobody asked to be up.
        systemctl stop ${unitOf name}.service
        systemctl stop ${unitOf name}.socket 2>/dev/null || true
        echo "${name} stopped, and will stay down across a reboot"
      '';
    };

  upDownPackages = lib.flatten (
    lib.mapAttrsToList (alias: name: [
      (mkUp alias name)
      (mkDown alias name)
    ]) cfg.servers
  );
in
{
  options.alcove.minecraft = {
    servers = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        atmons = "atmons";
        aero = "atm10aero";
      };
      description = ''
        Managed Minecraft servers, as a map from the short alias you type to the
        nix-minecraft server name. Each entry generates `<alias>-up` and
        `<alias>-down` commands and joins the mutual-exclusion set, so adding a
        third pack later is one line here plus its own server module.
      '';
    };

    default = lib.mkOption {
      type = lib.types.str;
      description = ''
        Server name a freshly installed host boots. Only ever consulted when
        the runtime state file is absent or unreadable - it is a seed, not the
        live answer. Use `<alias>-up` to change which server is current.
      '';
    };

    activePackage = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      default = mcActive;
      description = ''
        `mc-active`, which prints the currently selected server name. Exposed as
        an option so the backup and restart units can bake in the exact store
        path instead of trusting whatever /run/current-system/sw/bin holds when
        they fire.
      '';
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      readOnly = true;
      default = stateDir;
      description = "Directory holding the `active` and `autostart` state files.";
    };

    exclusiveUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "dragonwilds.service" ];
      description = ''
        Units outside the nix-minecraft set that must not run alongside a
        Minecraft server, added to every server's `Conflicts=`.

        The RAM arithmetic in the header is about this box, not about
        Minecraft: a third game server is the same 8-12 GB against the same
        31 GiB and the same absent swap. This is how one gets into the
        exclusion set without this module having to know what it is.
      '';
    };

    standDownFiles = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "/var/lib/dragonwilds/autostart" ];
      description = ''
        Other game servers' `autostart` files, which `<alias>-up` writes "no"
        into.

        `Conflicts=` above stops a rival server that is running RIGHT NOW, and
        that is all it does. It says nothing about the next boot, where each
        game's own boot unit reads its own autostart file - and two files
        saying "yes" is two servers racing for the same RAM, with the OOM
        killer picking the winner. Writing "no" here is what makes a flip
        deterministic across a reboot as well as immediately.
      '';
    };
  };

  config = lib.mkIf (cfg.servers != { }) {
    assertions = [
      {
        assertion = lib.elem cfg.default serverNames;
        message =
          "alcove.minecraft.default is ${cfg.default}, which is not one of the managed "
          + "servers (${lib.concatStringsSep ", " serverNames}). A default that names no "
          + "real server would leave mc-active pointing at a unit that does not exist.";
      }
    ];

    environment.systemPackages = [ mcActive ] ++ upDownPackages;

    # 25565/tcp, opened once for whichever server is running rather than by
    # each of them. Both set `openFirewall = false`: nix-minecraft asserts that
    # no two servers carrying that flag share a port, because upstream has no
    # concept of servers that are mutually exclusive by construction.
    #
    # LAN reaches this directly; remote players arrive over the WireGuard
    # tunnel from cloud1 (wg-proxy.nix), which DNATs its public 24799 to
    # 10.100.0.2:25565 here. Keeping both packs on 25565 is what lets a swap
    # need no change on cloud1 and no new port in anyone's client.
    networking.firewall.allowedTCPPorts = [ 25565 ];

    # `f` writes its argument only when it creates the file, so this seeds a new
    # box and never overwrites a live choice on redeploy.
    systemd.tmpfiles.rules = [
      "d ${stateDir} 0755 root root - -"
      "f ${activeFile} 0644 root root - ${cfg.default}"
      "f ${autostartFile} 0644 root root - yes"
    ];

    # The mutual exclusion. Each server's service conflicts with every other
    # one, so `systemctl start` of either - from the -up commands, from a hand
    # typed systemctl, or from a socket that got pulled in - stops the other
    # instead of landing a second 12 GB heap on a swapless box.
    #
    # A Conflicts-driven stop is an ordinary clean stop, so nix-minecraft's
    # `Restart=always` does not fight it. Each server's .socket is PartOf its
    # own .service and so follows it down without needing its own pairing.
    systemd.services =
      lib.listToAttrs (
        map (name: {
          name = unitOf name;
          # NixOS validates these against the unit-name pattern, so the `.service`
          # suffix is required - a bare unit name is rejected at eval.
          value.conflicts =
            map (n: "${unitOf n}.service") (lib.filter (n: n != name) serverNames) ++ cfg.exclusiveUnits;
        }) serverNames
      )
      // {
        # What makes a runtime flip survive a reboot. Both servers have
        # autoStart = false, so nothing has a `WantedBy=multi-user.target` of its
        # own; this unit reads the state files and starts the one that should
        # be up.
        minecraft-active = {
          description = "Start the selected Minecraft server";
          wantedBy = [ "multi-user.target" ];
          after = [ "network-online.target" ];
          wants = [ "network-online.target" ];
          path = [
            pkgs.coreutils
            pkgs.systemd
          ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
          };
          script = ''
            autostart=yes
            if [ -r ${autostartFile} ]; then
              autostart=$(tr -d '[:space:]' < ${autostartFile})
            fi

            if [ "$autostart" != yes ]; then
              echo "autostart is '$autostart' - leaving all Minecraft servers stopped"
              exit 0
            fi

            server=$(${lib.getExe mcActive})
            echo "starting minecraft-server-$server"
            systemctl start "minecraft-server-$server.socket"
            systemctl start "minecraft-server-$server.service"
          '';
        };
      };
  };
}
