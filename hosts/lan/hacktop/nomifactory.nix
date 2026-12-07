# hosts/lan/hacktop/nomifactory.nix
#
# Nomifactory CEu (Minecraft 1.12.2, Forge 14.23.5.2860), EXPERT mode - the
# third modpack server on this box. Like atm10aero.nix, which one of the packs
# is actually running is decided at runtime by minecraft-active.nix; read that
# first for why only one may be up and where `nomi-up` / `nomi-down` come from.
#
# Different from the other two packs in ways that matter:
#
#   - nix-minecraft has no Forge (as opposed to NeoForge) servers, so there is
#     no `pkgs.forgeServers.*` to point `package` at. It does not need one: the
#     pack's server zip ships Forge already installed - the forge jar, the
#     vanilla server jar and libraries/ - and the forge jar's manifest
#     Class-Path names all of them RELATIVE TO THE JAR. So they run straight
#     from the store, and `nomiServer` below is only a java wrapper.
#   - Java 8. Forge 1.12.2 does not start on anything newer (the pack's own
#     launch.sh: "The expected java version is 1.8. Not higher, not lower").
#     That also means the GC log flags are the Java 8 -Xloggc family, not the
#     -Xlog syntax the 1.21 packs use.
#   - Pack mode is applied at BUILD time. Upstream's pack-mode-switcher.sh
#     copies config-overrides/<mode>/ over config/; that is done once in
#     `serverPack`, and since config/ is re-copied from the store on every
#     start the mode cannot drift. Every client must be on the same mode -
#     players pick Expert in the client's pack-mode switcher too.
#
# Source: the GitHub release asset (same file as the CurseForge server pack).
{
  config,
  pkgs,
  lib,
  ...
}:

let
  version = "1.7.7";
  mode = "expert";

  serverFiles = pkgs.fetchurl {
    url = "https://github.com/Nomi-CEu/Nomi-CEu/releases/download/${version}/nomi-ceu-${version}-server.zip";
    hash = "sha256-uZFdBGsbasLz0C6nMdJIpLzW491M64Gh3+zcNQNHKVo=";
  };

  # The zip has no top-level directory. Its top level is config/
  # config-overrides/ groovy/ local/ mods/ resources/ (empty) scripts/, the
  # forge + vanilla jars and libraries/, plus launch/pack-mode scripts and a
  # server.properties - the scripts are dropped and the properties are
  # re-declared below.
  serverPack = pkgs.stdenvNoCC.mkDerivation {
    pname = "nomifactory-server-pack";
    inherit version;
    src = serverFiles;
    nativeBuildInputs = [ pkgs.unzip ];
    sourceRoot = ".";
    installPhase = ''
      # What pack-mode-switcher.sh does, minus writing .mode (only the switcher
      # itself reads that).
      cp -rf config-overrides/${mode}/. config/
      grep -qi ${mode} config/packmode.cfg

      mkdir -p $out/forge
      cp -r config groovy local mods scripts server-icon.png $out/
      cp -r forge-1.12.2-14.23.5.2860.jar minecraft_server.1.12.2.jar libraries $out/forge/
    '';
  };

  # What nix-minecraft runs as `${getExe package} ${jvmOpts}`, with the server
  # directory as cwd. Forge resolves its own jars relative to itself (the store)
  # and mods/config/world relative to cwd (/srv/minecraft/nomifactory).
  nomiServer =
    (pkgs.writeShellScriptBin "minecraft-server" ''
      exec ${pkgs.jdk8_headless}/bin/java "$@" \
        -jar ${serverPack}/forge/forge-1.12.2-14.23.5.2860.jar nogui
    '').overrideAttrs
      { meta.mainProgram = "minecraft-server"; };

  # JVM GC log target, outside the backed-up server directory - same reasoning
  # as atm10aero.nix.
  gcLogDir = "/var/log/minecraft-nomifactory";
in
{
  # The nix-minecraft module import and overlay come from minecraft.nix.

  services.minecraft-servers.servers.nomifactory = {
    enable = true;

    # Started only by minecraft-active.nix, never by the boot target - see the
    # same note in atm10aero.nix.
    autoStart = false;

    package = nomiServer;
    # 25565, opened centrally by minecraft-active.nix.
    openFirewall = false;

    managementSystem = {
      tmux.enable = false;
      systemd-socket.enable = true;
    };

    # Non-durable in-game /op, as in atm10aero.nix: ops live here.
    operators.br1gg_s = {
      uuid = "525337e6-f77e-413a-8e56-c7d81899a5f5";
      level = 4;
    };

    # 8 GB fixed heap: a 136-mod 1.12.2 pack is far lighter than the 400-mod
    # 1.21 ones, but late-game GregTech bases are not small. Same Aikar-style
    # G1 set as the other packs - every flag here exists on Java 8.
    #
    # RAM budget: 8 GB heap + ~2 GB non-heap + ~9 GB CI peak, comfortably inside
    # 31 GiB, and like the others it only ever runs alone.
    jvmOpts = [
      "-Xms8G"
      "-Xmx8G"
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

      # Java 8's equivalent of the -Xlog line in atm10aero.nix: GC detail plus
      # every stop-the-world pause (ApplicationStoppedTime), rotated 5 x 32 MB.
      "-Xloggc:${gcLogDir}/gc.log"
      "-XX:+PrintGCDetails"
      "-XX:+PrintGCDateStamps"
      "-XX:+PrintGCApplicationStoppedTime"
      "-XX:+UseGCLogFileRotation"
      "-XX:NumberOfGCLogFiles=5"
      "-XX:GCLogFileSize=32M"

      # Forge 14.23.5.2860 ships log4j 2.15.0, which fixed Log4Shell's default
      # path but not CVE-2021-45046. This is a public server; switch lookups
      # off outright rather than rely on the logging config never using one.
      "-Dlog4j2.formatMsgNoLookups=true"

      # A world that lost a mod's registry entries makes 1.12 Forge stop and
      # ask for confirmation on stdin - which here is the console FIFO, so it
      # would sit at that prompt forever looking like a hang. Answer it.
      "-Dfml.queryResult=confirm"
    ];

    # The pack's server.properties, re-declared: nix-minecraft only writes the
    # keys set here. level-type=lostcities is the pack's world generator and
    # only takes effect at world creation.
    serverProperties = {
      motd = "Nomifactory CEu ${version} - Expert";
      level-type = "lostcities";
      difficulty = 1;
      allow-flight = true;
      max-tick-time = 60000;
      view-distance = 10;
      snooper-enabled = false;
      # Open to anyone, with Mojang auth pinned - the same call, and the same
      # compensating controls, as atm10aero.nix.
      white-list = false;
      online-mode = true;
    };

    # Everything here is a writable copy, refreshed from the store on every
    # start - INCLUDING mods/, unlike the 1.21 packs. 1.12 Forge extracts jars
    # bundled inside mods (EnderCore's coremod, ChickenASM, ...) into
    # mods/memory_repo and mods/1.12.2 at launch; with mods/ a read-only store
    # symlink that extraction fails, and the server then dies on
    # NoClassDefFoundError: EnderCorePlugin. 163 MB of cp per start is the
    # price. Forge also rewrites config/ at startup, and GroovyScript /
    # CraftTweaker may touch their script dirs. local/ftbutilities/ranks.txt is
    # FTB Utilities' rank definitions; the rest of local/ is its runtime data
    # and is left alone.
    files = {
      mods = "${serverPack}/mods";
      config = "${serverPack}/config";
      groovy = "${serverPack}/groovy";
      scripts = "${serverPack}/scripts";
      "local/ftbutilities/ranks.txt" = "${serverPack}/local/ftbutilities/ranks.txt";
      "server-icon.png" = "${serverPack}/server-icon.png";
    };
  };

  # Guarantees the -Xloggc target exists before the server starts.
  systemd.tmpfiles.rules = [
    "d ${gcLogDir} 0755 minecraft minecraft - -"
  ];

  # Same hardening as the other packs, for the same reason.
  systemd.services.minecraft-server-nomifactory.serviceConfig = {
    NoNewPrivileges = true;
    ProtectSystem = "full";
    LogRateLimitIntervalSec = 0;
  };
}
