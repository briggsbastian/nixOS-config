# hosts/lan/hacktop/dragonwilds.nix
#
# RuneScape: Dragonwilds dedicated server (Steam app 4019830), the third game
# server on this box and the first that is NOT a Nix build input.
#
# Read minecraft-active.nix first. hacktop runs exactly one game server at a
# time and that rule is enforced by systemd `Conflicts=`, not by convention;
# this file joins that exclusion set rather than inventing a second one.
#
# WHY THE GAME FILES ARE RUNTIME STATE AND NOT A DERIVATION
#
# The two Minecraft packs are `pkgs.fetchurl` of a CurseForge zip pinned by
# hash, so their mods are a read-only store path and a rollback is a
# generation switch. None of that is available here:
#
#   * Steam depots have no stable URL and no published hash. The only supported
#     way to get the files is steamcmd talking to Valve's CDN, which returns
#     whatever the current build is - 5.5 GB of it as of 2026-09-19.
#   * A Dragonwilds client refuses to join a server on a different build, and
#     Steam updates the client automatically. A server pinned to last week's
#     build is a server nobody can join, and the failure looks like a network
#     problem from the client side.
#
# So `app_update` runs on every start and the install directory is mutable
# state under /srv, exactly like a world. The cost is named honestly: this box
# can pull a game update it did not ask for, at the moment a player starts the
# server. That is the trade Steam dedicated servers make; the alternative is a
# server that silently stops accepting the only client anyone has.
#
# THREE THINGS THE BINARY MADE US DO (all found by running it, 2026-09-19)
#
#   1. It REFUSES to run as root - "Refusing to run with the root privileges."
#      then a SIGABRT core dump. Not a recommendation in a wiki, a hard check
#      in the shipping binary. Hence the dedicated `dragonwilds` system user.
#   2. It is an ordinary Unreal Engine 5 shipping binary against the Steam
#      runtime, not a Nix build, so it needs an FHS tree - `steam-run`.
#   3. The shipped RSDragonwildsServer.sh launcher is NOT used. It does a
#      `chmod +x` on the binary before exec'ing it, which fails for anyone who
#      does not own the file, and its `readlink -f` dance only exists to find
#      a directory we already know. The binary is invoked directly with the
#      same arguments the launcher would have passed.
{
  config,
  pkgs,
  lib,
  ...
}:

let
  cfg = config.alcove.dragonwilds;

  appId = "4019830";

  # Game files AND world saves. /srv rather than /var/lib to sit alongside
  # /srv/minecraft - both are "big mutable game state the NAS backs up", and
  # minecraft.nix's ProtectSystem=full already depends on /srv staying
  # writable for exactly this reason.
  stateDir = "/srv/dragonwilds";
  installDir = "${stateDir}/server";

  # Unreal's project-relative tree, created by the server on first start.
  savedDir = "${installDir}/RSDragonwilds/Saved";
  configFile = "${savedDir}/Config/LinuxServer/DedicatedServer.ini";

  # Deliberately NOT under stateDir: this is the one bit of state that must
  # survive `steamcmd +app_update validate`, and keeping the operator's choice
  # out of a directory Valve's tooling owns is cheap insurance. It also puts
  # it next to /var/lib/minecraft, so "what is this box set to run" is one
  # directory listing.
  runtimeStateDir = "/var/lib/dragonwilds";
  autostartFile = "${runtimeStateDir}/autostart";

  # Shared with minecraft-active.nix, minecraft-backup.nix and
  # minecraft-restart.nix. A game swap must not land in the middle of the
  # nightly Minecraft tar.
  lockFile = "/run/minecraft-maintenance.lock";

  unit = "dragonwilds.service";

  # The exact shipping binary, plus the project name the launcher passes as
  # argv[1]. Unreal needs that to resolve its own content paths.
  serverBinary = "${installDir}/RSDragonwilds/Binaries/Linux/RSDragonwildsServer-Linux-Shipping";

  # --- The config file ------------------------------------------------------
  #
  # DedicatedServer.ini is SEEDED BY THE SERVER, not written by Nix, and that
  # is deliberate. Its generated form is:
  #
  #   [/Script/Dominion.DedicatedServerSettings]
  #   OwnerId=
  #   ServerGuid=66B242B4E7D94B8CB243C1F430978310
  #   ServerName=Server-80093
  #   WorldPassword=
  #   DefaultWorldName=World-31992
  #   PlatformPolicy=Crossplay
  #   bAllowSendingCrashDumps=True
  #
  # ServerGuid is generated once, on the first start, and is this server's
  # identity to Epic Online Services. Writing the whole file from the store on
  # every start would mint a new GUID every deploy, which is not a config
  # change - it is a different server. So this patches only the keys we own
  # and never touches the rest.
  #
  # `OwnerId` is the operator's in-game player ID. Empty is not a working
  # default: the server logs "An OwnerId is required for normal Server
  # operation" and comes up unusable. It is plain config rather than a sops
  # secret for the same reason atm10aero.nix carries the operator's Mojang
  # UUID in the clear - it identifies an account, it does not authenticate to
  # one.
  setKey = pkgs.writeShellScript "dragonwilds-set-ini-key" ''
    set -euo pipefail
    file=$1
    key=$2
    value=$3

    # Set-if-present, append-if-absent. `|` as the sed delimiter because a
    # server name may contain a slash; the values here are shell-quoted by the
    # caller and land in the file verbatim.
    if ${pkgs.gnugrep}/bin/grep -q "^$key=" "$file"; then
      ${pkgs.gnused}/bin/sed -i "s|^$key=.*|$key=$value|" "$file"
    else
      printf '%s=%s\n' "$key" "$value" >> "$file"
    fi
  '';

  configure = pkgs.writeShellApplication {
    name = "dragonwilds-configure";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.gnused
    ];
    text = ''
      # First start of a fresh install: the server has not written the file
      # yet, so there is nothing to patch. Seed the section header and the
      # keys we own; the server fills in ServerGuid and the rest on its way
      # up, and every subsequent start takes the patch path instead.
      if [ ! -f ${configFile} ]; then
        install -d -m 0755 "$(dirname ${configFile})"
        {
          echo ';METADATA=(Diff=true, UseCommands=true)'
          echo '[/Script/Dominion.DedicatedServerSettings]'
        } > ${configFile}
      fi

      ${setKey} ${configFile} OwnerId ${lib.escapeShellArg cfg.ownerId}
      ${setKey} ${configFile} ServerName ${lib.escapeShellArg cfg.serverName}
      ${setKey} ${configFile} DefaultWorldName ${lib.escapeShellArg cfg.worldName}
      ${setKey} ${configFile} PlatformPolicy ${lib.escapeShellArg cfg.platformPolicy}

      # The world password is the ONLY access control this server has. There
      # is no whitelist and no username ban list, and cloud1's masquerade makes
      # every remote player one address, so an IP ban means nothing here - the
      # same arithmetic as minecraft.nix, but without the username lever that
      # file relies on. Six player slots and a public UDP port is a server that
      # gets squatted; this is what stops that.
      #
      # Read from the sops file at START time, never interpolated into the
      # store: a store path is world-readable and this would then be a password
      # in /nix/store on every machine that has ever evaluated hacktop.
      ${
        if cfg.worldPasswordFile == null then
          ''
            ${setKey} ${configFile} WorldPassword ""
          ''
        else
          ''
            ${setKey} ${configFile} WorldPassword "$(tr -d '\n' < ${cfg.worldPasswordFile})"
          ''
      }
    '';
  };

  # --- The up/down pair -----------------------------------------------------
  #
  # Same shape and the same guarantees as minecraft-active.nix's generated
  # `atmons-up` / `aero-up`: take the maintenance lock, record the choice
  # BEFORE starting anything so a power cut comes up on what the operator
  # asked for, and let `Conflicts=` rather than this script stop whatever was
  # running.
  dwUp = pkgs.writeShellApplication {
    name = "dw-up";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.systemd
      pkgs.util-linux # flock
    ];
    text = ''
      exec 9>${lockFile}
      flock 9

      install -d -m 0755 ${runtimeStateDir}
      tmp=$(mktemp ${runtimeStateDir}/.autostart.XXXXXX)
      printf '%s\n' yes > "$tmp"
      chmod 0644 "$tmp"
      mv -f "$tmp" ${autostartFile}

      # Park Minecraft for the next boot. systemd's Conflicts= stops a running
      # pack right now, but it says nothing about what minecraft-active.service
      # does at the next boot - and two boot units both reading "yes" is a race
      # the OOM killer arbitrates. See alcove.minecraft.standDownFiles for the
      # mirror image of this.
      mcState=${config.alcove.minecraft.stateDir}
      if [ -d "$mcState" ]; then
        tmp=$(mktemp "$mcState/.autostart.XXXXXX")
        printf '%s\n' no > "$tmp"
        chmod 0644 "$tmp"
        mv -f "$tmp" "$mcState/autostart"
      fi

      systemctl reset-failed ${unit} 2>/dev/null || true

      echo "starting dragonwilds..."
      systemctl start ${unit}

      # The start returns as soon as steamcmd is running, which is minutes
      # before anyone can join: an update check, then a 5.5 GB verify on a cold
      # install, then Unreal loading content. Report the unit state honestly
      # rather than implying the server is up.
      systemctl is-active --quiet ${unit} \
        && echo "dragonwilds is starting - watch it with: journalctl -fu dragonwilds"
    '';
  };

  dwDown = pkgs.writeShellApplication {
    name = "dw-down";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.systemd
      pkgs.util-linux
    ];
    text = ''
      exec 9>${lockFile}
      flock 9

      install -d -m 0755 ${runtimeStateDir}
      tmp=$(mktemp ${runtimeStateDir}/.autostart.XXXXXX)
      printf '%s\n' no > "$tmp"
      chmod 0644 "$tmp"
      mv -f "$tmp" ${autostartFile}

      echo "stopping dragonwilds..."
      systemctl stop ${unit}
      echo "dragonwilds stopped, and will stay down across a reboot"
    '';
  };
in
{
  options.alcove.dragonwilds = {
    enable = lib.mkEnableOption "the RuneScape: Dragonwilds dedicated server";

    ownerId = lib.mkOption {
      type = lib.types.str;
      example = "1a2b3c4d5e6f";
      description = ''
        The operator's in-game player ID, from the Dragonwilds Settings menu.
        Mandatory: with this empty the server starts, logs "An OwnerId is
        required for normal Server operation", and is unusable. Not a secret -
        it names an account, it does not authenticate to one.
      '';
    };

    serverName = lib.mkOption {
      type = lib.types.str;
      default = "Dragonwilds";
      description = "Server display name. Replaces the random Server-NNNNN the game generates.";
    };

    worldName = lib.mkOption {
      type = lib.types.str;
      default = "Gielinor";
      description = ''
        Name of the world created on first start. Only consulted when there is
        no world yet - renaming this later does not rename an existing save,
        it asks for a second one.
      '';
    };

    platformPolicy = lib.mkOption {
      type = lib.types.enum [
        "Crossplay"
        "SteamOnly"
      ];
      default = "Crossplay";
      description = "Which client platforms may join. The game's own default is Crossplay.";
    };

    worldPasswordFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      example = "/run/secrets/dragonwilds_world_password";
      description = ''
        Path to a file holding the world password, read at service start. Null
        leaves the server open to anyone who can reach the port, which on this
        host means anyone on the internet - see the note in the configure
        script for why that is a worse posture here than it is for Minecraft.
      '';
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 7777;
      description = ''
        UDP game port. The public path is cloud1's DNAT (hosts/cloud/cloud1/proxy.nix);
        LAN players reach this host directly.
      '';
    };

    memoryMax = lib.mkOption {
      type = lib.types.str;
      default = "12G";
      description = ''
        Hard cgroup ceiling for the server. Jagex document 2 GB + 1 GB per
        player, so 8 GB at the six-player cap; this sits well above that on
        purpose. It is not a tuning knob, it is the stop that keeps a runaway
        game server from taking sshd and the CI runner down with it on a box
        with no swap.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    # Its own unprivileged account, because the binary refuses to run as root.
    # `home` is the install dir: steamcmd and Unreal both write into $HOME
    # (Steam's own cache, crash dumps), and pointing that at the state dir
    # keeps all of it in one place the backup and the disk-usage alert can see.
    users.groups.dragonwilds = { };
    users.users.dragonwilds = {
      isSystemUser = true;
      group = "dragonwilds";
      home = stateDir;
      # No colon: NixOS validates this against the GECOS field, which is
      # colon-delimited in /etc/passwd.
      description = "RuneScape Dragonwilds dedicated server";
    };

    systemd.tmpfiles.rules = [
      "d ${stateDir} 0750 dragonwilds dragonwilds - -"
      "d ${installDir} 0750 dragonwilds dragonwilds - -"
      "d ${runtimeStateDir} 0755 root root - -"
      # `f` writes its argument only when it CREATES the file, so this seeds a
      # new box with the server parked and never overwrites a live choice on
      # redeploy - the same mechanism, and the same reason, as
      # minecraft-active.nix. `no` rather than `yes`: a first deploy must not
      # start a 5.5 GB download and a game server nobody asked for.
      "f ${autostartFile} 0644 root root - no"
    ];

    environment.systemPackages = [
      dwUp
      dwDown
    ];

    # Minecraft must stop when this starts, and vice versa. Declared on both
    # sides even though systemd implies the reverse, matching the style of
    # minecraft-active.nix - the guarantee should be readable from either file.
    alcove.minecraft.exclusiveUnits = [ unit ];
    alcove.minecraft.standDownFiles = [ autostartFile ];

    networking.firewall.allowedUDPPorts = [ cfg.port ];

    systemd.services.dragonwilds = {
      description = "RuneScape: Dragonwilds dedicated server";

      # No wantedBy: like both Minecraft servers, this is never started by the
      # boot target. dragonwilds-active.service below decides.
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      conflicts = map (n: "minecraft-server-${n}.service") (
        lib.unique (lib.attrValues config.alcove.minecraft.servers)
      );

      # findutils is not optional and not obvious: nixpkgs' steamcmd wrapper
      # seeds $HOME/.local/share/Steam with `find . -type f -exec install`,
      # adding only coreutils to PATH itself. Without this the unit dies with
      # "find: command not found" on the FIRST start of a fresh install and
      # nowhere else, which is the worst possible place to hide it.
      path = [
        pkgs.coreutils
        pkgs.findutils
        pkgs.gnugrep
        pkgs.gnused
        pkgs.gnutar
      ];

      serviceConfig = {
        Type = "simple";
        User = "dragonwilds";
        Group = "dragonwilds";
        WorkingDirectory = installDir;

        # steamcmd's own wrapper shells out to find/tar/etc, and Unreal shells
        # out for crash handling. An empty PATH is a 127 several minutes into
        # a start, which is the worst place to find one.
        Environment = [ "HOME=${stateDir}" ];

        # Update, then configure, then run. `validate` on every start rather
        # than only on install: it is a cheap manifest check once the files are
        # there, and it is the thing that repairs a depot torn by the power cut
        # that took out the Cobblemon pokedex.
        ExecStartPre = [
          "${pkgs.steamcmd}/bin/steamcmd +force_install_dir ${installDir} +login anonymous +app_update ${appId} validate +quit"
          "${lib.getExe configure}"
        ];

        ExecStart = "${pkgs.steam-run}/bin/steam-run ${serverBinary} RSDragonwilds -log -Port=${toString cfg.port}";

        # Unreal handles SIGINT as a clean shutdown and flushes its save;
        # SIGTERM is the less well-trodden path in UE's Linux launcher.
        KillSignal = "SIGINT";
        # A cold start is a 5.5 GB download plus a content load. Stop is the
        # save flush, which is fast, but give it room rather than SIGKILLing a
        # world mid-write.
        TimeoutStartSec = "30min";
        TimeoutStopSec = "5min";

        Restart = "on-failure";
        RestartSec = "30s";

        # See the memoryMax option. Not a tuning value - a blast radius.
        MemoryMax = cfg.memoryMax;

        # Matching the hardening minecraft.nix and atm10aero.nix apply, and for
        # the same reason: this is a large closed-source binary with network
        # exposure sharing a box with the CI runner token and the WireGuard
        # key. ProtectSystem is "full" not "strict" because /srv must stay
        # writable; MemoryDenyWriteExecute stays off because steam-run's
        # bubblewrap and Unreal's JIT both need it.
        NoNewPrivileges = true;
        ProtectSystem = "full";
        ProtectHome = true;
        PrivateTmp = true;
        ReadWritePaths = [ stateDir ];

        # Unreal's log is verbose at startup and journald's default burst limit
        # drops lines - the same call minecraft.nix makes, and for the same
        # reason: the dropped lines are the ones describing a failed start.
        LogRateLimitIntervalSec = 0;
      };
    };

    # What makes a runtime flip survive a reboot. Mirrors
    # minecraft-active.service; the two are kept apart rather than merged
    # because each reads only its own autostart file, and `dw-up` /
    # `<alias>-up` are what guarantee no more than one of them says "yes".
    systemd.services.dragonwilds-active = {
      description = "Start the Dragonwilds server if it is the selected game";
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
        autostart=no
        if [ -r ${autostartFile} ]; then
          autostart=$(tr -d '[:space:]' < ${autostartFile})
        fi

        if [ "$autostart" != yes ]; then
          echo "autostart is '$autostart' - leaving dragonwilds stopped"
          exit 0
        fi

        echo "starting dragonwilds"
        systemctl start ${unit}
      '';
    };
  };
}
