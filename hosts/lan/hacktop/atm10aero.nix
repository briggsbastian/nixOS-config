# hosts/lan/hacktop/atm10aero.nix
#
# All the Mods 10 Aeronautics (Minecraft 1.21.1, NeoForge 21.1.250), the second
# of the two modpack servers on this box. ATMons is in minecraft.nix; which of
# the two is actually running is decided at runtime by minecraft-active.nix.
# Read that file first - it explains why only one may be up at a time and where
# the `aero-up` / `aero-down` commands come from.
#
# This is deliberately a plainer server than ATMons. It carries the operator
# entry and nothing else: no FTB Ranks policy, no /color command, no custom
# icon, no custom MOTD. Those are ATMons-specific and stay there.
#
# The ServerFiles zip is ~929 MB. To avoid re-downloading it when the store
# path gets GC'd, pre-seed from a local copy with:
#   nix-store --add-fixed sha256 ATM10AERO-0.6.0-server.zip
{
  config,
  pkgs,
  lib,
  ...
}:

let
  serverFiles = pkgs.fetchurl {
    # "All the Mods 10 Aeronautics" project 1644918, server pack file 8908841.
    #
    # The CDN path splits the file id as 4 digits / the rest: 8908841 becomes
    # 8908/841. Note MAINTENANCE.md's rule about stripping leading zeros from
    # the second group - it does not bite here (841 has none), but the next
    # pack bump may land on an id where it does, and a wrong path is a 403.
    url = "https://mediafilez.forgecdn.net/files/8908/841/ATM10AERO-0.6.0-server.zip";
    hash = "sha256-8LwB3csjQxo9P74VpKummMkCWn0OFNw30jNTpB5AEiw=";
  };

  # Unpack once at build time; the zip has no top-level directory. Its top level
  # is config/ datapacks/ defaultconfigs/ kubejs/ mods/ plus startserver.{sh,bat}
  # and SERVER_CONTENTS.txt. The start scripts and the NeoForge installer they
  # would fetch are dropped - nix-minecraft's offline launcher replaces both.
  serverPack = pkgs.stdenvNoCC.mkDerivation {
    pname = "atm10aero-server-pack";
    version = "0.6.0";
    src = serverFiles;
    nativeBuildInputs = [ pkgs.unzip ];
    sourceRoot = ".";
    installPhase = ''
      mkdir -p $out
      cp -r config datapacks defaultconfigs kubejs mods $out/

      # Crash Assistant is a client-side crash-report GUI whose required mixin
      # plugin dies at bootstrap headless (MixinInitialisationError for
      # crash_assistant.mixins.json) and crash-loops the server. This pack ships
      # it just as ATMons does - same jar, same removal, same reason. Check for
      # it again on every pack bump; the version in the filename moves.
      rm $out/mods/CrashAssistant-neoforge-*.jar
    '';
  };

  # JVM GC/safepoint log target. Deliberately NOT under /srv/minecraft/atm10aero:
  # minecraft-backup.nix tars the active server's directory nightly and keeps
  # encrypted copies on the NAS, so a log living there would ride along in every
  # one of them.
  gcLogDir = "/var/log/minecraft-atm10aero";
in
{
  # The nix-minecraft module import and its overlay are NOT repeated here -
  # minecraft.nix already brings both in, and re-declaring the overlay would
  # apply it twice. This file only adds a second entry under
  # services.minecraft-servers.servers.

  services.minecraft-servers.servers.atm10aero = {
    enable = true;

    # Never started by systemd's boot target. minecraft-active.nix decides which
    # server comes up, and `Conflicts=` there makes two-at-once impossible. A
    # `true` here would mean both servers racing for 25565 and 24 GB of heap on
    # a box with no swap.
    autoStart = false;

    # The loader build the pack pins in its own startserver.sh
    # (NEOFORGE_VERSION=21.1.250), confirmed by SERVER_CONTENTS.txt.
    #
    # The `override` pins the JVM and is load-bearing - do not drop it as
    # tidying. nix-minecraft inherits the vanilla server's `java`, which is
    # `java_versions.getLatest 21`: the newest JDK satisfying >=21, i.e. Java 25
    # today and climbing. NeoForge 21.1.x targets Java 21, and a 433-mod 1.21.1
    # pack is exactly the workload that breaks on a newer class file version -
    # Mixin refuses class files it does not know, and JDK 24+ restricts the
    # sun.misc.Unsafe access mods of this vintage still use. Same pin, same
    # reasoning, as minecraft.nix.
    package = pkgs.neoforgeServers.neoforge-1_21_1-21_1_250.override {
      jre_headless = pkgs.jdk21_headless;
    };
    # Same port as ATMons, and only one of them is ever up. Opened centrally by
    # minecraft-active.nix - see the matching note in minecraft.nix.
    openFirewall = false;

    # Console to the journal (and on to Loki via the Alloy agent) rather than a
    # tmux pane systemd never sees. Read it with
    # `journalctl -fu minecraft-server-atm10aero`, write to it with `mc-console
    # send`. See mc-console.nix for why a bare `>` redirect at the FIFO is
    # unsafe and why every writer goes through that helper.
    managementSystem = {
      tmux.enable = false;
      systemd-socket.enable = true;
    };

    # ops.json as a store symlink, which makes in-game /op and /deop
    # non-durable - the module recreates it at every ExecStartPre. Ops live
    # here. Bans are NOT affected: nix-minecraft only manages
    # banned-players.json when `bannedPlayers` is set, and it is not, so
    # in-game /ban writes that file directly and survives restarts.
    #
    # It has to be a USERNAME ban either way: cloud1's masquerade makes every
    # remote player 10.100.0.1 to us, so /ban-ip does nothing useful.
    operators.br1gg_s = {
      uuid = "525337e6-f77e-413a-8e56-c7d81899a5f5"; # resolved via the Mojang API
      level = 4;
    };

    # Same 12 GB fixed heap and pack-shipped (Aikar-style) G1 tuning as ATMons.
    # Xms == Xmx deliberately: these flags assume a FIXED heap
    # (InitiatingHeapOccupancyPercent=15 means little against a growing one),
    # and AlwaysPreTouch means all 12 GB is faulted in during startup, so boot
    # is slower and RSS starts high instead of climbing to it.
    #
    # RAM budget is the same arithmetic as minecraft.nix and only holds because
    # the two servers are mutually exclusive:
    #   12 GB heap + ~3.6 GB non-heap = ~15.6 GB
    #   + ~9 GB CI peak               = ~24.6 GB of 31 GiB
    # Do not raise this without re-measuring the CI side first.
    jvmOpts = [
      "-Xms12G"
      "-Xmx12G"
      "-XX:+UseG1GC"
      "-XX:+ParallelRefProcEnabled"
      "-XX:MaxGCPauseMillis=200"
      "-XX:+UnlockExperimentalVMOptions"
      "-XX:+DisableExplicitGC"
      "-XX:+AlwaysPreTouch"
      "-XX:G1NewSizePercent=30"
      "-XX:G1MaxNewSizePercent=40"
      "-XX:G1HeapRegionSize=8M"
      "-XX:G1ReservePercent=20"
      "-XX:G1HeapWastePercent=5"
      "-XX:G1MixedGCCountTarget=4"
      "-XX:InitiatingHeapOccupancyPercent=15"
      "-XX:G1MixedGCLiveThresholdPercent=90"
      "-XX:G1RSetUpdatingPauseTimePercent=5"
      "-XX:SurvivorRatio=32"
      "-XX:+PerfDisableSharedMem"
      "-XX:MaxTenuringThreshold=1"

      # Separates a collector pause from one tick doing six seconds of honest
      # work - `safepoint` times every stop-the-world pause including the ones
      # GC did not cause, and gc+cpu splits a pause into user/sys/real.
      #
      # No `gc*` wildcard on purpose: nix-minecraft interpolates jvmOpts
      # UNQUOTED into a bash start script whose cwd is the server directory, so
      # a `*` here is live to pathname expansion.
      #
      # HAZARD: if this path is not writable the JVM does not warn and carry on,
      # it fails to initialise - and with Restart=always that is a crash loop
      # into StartLimitBurst. The tmpfiles rule below is what makes the
      # directory's existence guaranteed rather than incidental.
      "-Xlog:gc,gc+cpu,gc+heap,safepoint:file=${gcLogDir}/gc.log:time,uptime,level,tags:filecount=5,filesize=32M"
    ];

    # The pack's own recommendations from its startserver.sh (allow-flight,
    # max-tick-time, simulation-distance 4, view-distance 7, and its MOTD),
    # plus the same two safety pins ATMons carries.
    serverProperties = {
      motd = "All the Mods 10 Aeronautics";
      difficulty = "normal";
      # Open to anyone: no whitelist, by choice. The server is publicly
      # reachable via the cloud1 proxy, whose masquerade makes every remote
      # player 10.100.0.1 to us, so IP bans are meaningless - username bans are
      # the only lever. Compensating controls: Mojang auth pinned below, per-IP
      # rate limit on cloud1, daily world backups, hardened unit.
      white-list = false;
      # Vanilla defaults to true, but only implicitly (the key is absent from
      # the pack's file). Pin it so no pack update or module change can silently
      # turn Mojang auth off - on an open public server that would let anyone
      # join as any username.
      online-mode = true;
      allow-flight = true;
      max-tick-time = 180000;
      simulation-distance = 4;
      view-distance = 7;
    };

    # Mods are fine read-only; NeoForge rewrites files in config/ at startup
    # (and KubeJS can too), so those go in as writable copies - refreshed from
    # the store on every start, edits discarded.
    symlinks = {
      mods = "${serverPack}/mods";
    };
    files = {
      config = "${serverPack}/config";
      # NeoForge seeds world/serverconfig/ from defaultconfigs/ at world
      # creation, so it belongs at the server root like config/.
      defaultconfigs = "${serverPack}/defaultconfigs";
      kubejs = "${serverPack}/kubejs";

      # The pack ships datapacks/sawmill.zip at the server root, which is not
      # where Minecraft looks - world datapacks load from world/datapacks/. The
      # pack's own start script never moves it either, so left alone the sawmill
      # recipes simply never load, silently.
      #
      # Nested `files` paths are safe: the module mkdir -p's the parent and its
      # cleanup removes only this exact path, so nothing else under world/ is at
      # risk.
      #
      # LISTED BY HAND, one entry per datapack. Re-check `unzip -Z1 <zip> |
      # grep ^datapacks/` on every pack bump: a datapack added upstream will not
      # appear here on its own, and its absence is invisible in-game until
      # someone notices a recipe missing.
      "world/datapacks/sawmill.zip" = "${serverPack}/datapacks/sawmill.zip";
    };
  };

  # Guarantees the -Xlog target exists and is writable before the server starts;
  # see the HAZARD note on that flag. systemd-tmpfiles-setup runs at sysinit,
  # long before the game server is pulled up, and re-asserts the directory on
  # every switch - so this holds on a fresh install and after someone deletes
  # the logs by hand.
  #
  # 0755 so the directory can be listed without sudo. This does NOT make the
  # logs readable: the unit sets UMask=0007, so the JVM creates gc.log itself as
  # 0660 minecraft:minecraft regardless of the mode here.
  systemd.tmpfiles.rules = [
    "d ${gcLogDir} 0755 minecraft minecraft - -"
  ];

  # nix-minecraft's unit is already well sandboxed (CapabilityBoundingSet="",
  # PrivateUsers, ProtectHome, ...) but misses these. The JVM JIT needs W+X so
  # MemoryDenyWriteExecute stays off, and /srv must stay writable so "full"
  # rather than "strict". This closes the escalation path from a compromised
  # modpack (433 mods + KubeJS, all executing arbitrary code as the minecraft
  # user) toward the root-owned CI runner token and WireGuard key on this box.
  systemd.services.minecraft-server-atm10aero.serviceConfig = {
    NoNewPrivileges = true;
    ProtectSystem = "full";
    # journald's default burst limit would drop console lines, and a 433-mod
    # server at boot outruns it easily. Dropped lines here are dropped crash
    # traces, which is the whole reason the console goes to the journal.
    LogRateLimitIntervalSec = 0;
  };
}
