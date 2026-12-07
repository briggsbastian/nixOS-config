# hosts/lan/hacktop/skies2.nix
#
# FTB Skies 2 (Minecraft 1.21.1, NeoForge 21.1.250), the plain skyblock pack -
# the fifth modpack server on this box. NOT the same pack as skies2aero.nix
# (FTB Skies 2: Aero, pack 134); this is pack 129, and the two have separate
# worlds and separate aliases (`skies2-up` here, `skies-up` for Aero). As with
# the others, which pack is actually running is decided at runtime by
# minecraft-active.nix.
#
# The server files arrive the same way as skies2aero.nix, and for the same
# reason: FTB publishes no server zip, so `serverPack` is a fixed-output
# derivation that fetches the manifest's non-clientonly files (~5k of them,
# ~1.4 GB) and pins the tree by `outputHash`. Read the header of
# skies2aero.nix for the full rationale; the build script below is a copy of
# that one.
#
# The pack's own targets (checked in the build): MC 1.21.1, NeoForge
# 21.1.250, Java 21. FTB lists 6 GB minimum / 8 GB recommended.
#
# One difference from Aero: this pack ships its team-island templates as
# region files under ftbteambases/pregen/<island>/, alongside the lobby in
# pregen_initial/. Aero builds its islands from structures, so it has no
# pregen/ and skies2aero.nix does not deploy one.
{
  config,
  pkgs,
  lib,
  ...
}:

let
  version = "1.24.0";

  # FTB API ids. Pack 129 is plain "FTB Skies 2" (CurseForge 1294237); pack
  # 134 is Aero, in skies2aero.nix. Version id 100555 is release 1.24.0. On a
  # bump, change both `version` and
  # `versionId` and re-derive `outputHash` (set it to lib.fakeHash and build).
  packId = 129;
  versionId = 100555;
  neoforgeVersion = "21.1.250";

  serverPack = pkgs.stdenvNoCC.mkDerivation {
    pname = "ftb-skies2-server-pack";
    inherit version;

    nativeBuildInputs = [
      pkgs.curl
      pkgs.jq
      pkgs.cacert
    ];
    SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";

    dontUnpack = true;
    dontFixup = true;

    buildPhase = ''
      runHook preBuild

      curl -fsSL --retry 5 \
        https://api.feed-the-beast.com/v1/modpacks/public/modpack/${toString packId}/${toString versionId} \
        -o manifest.json

      # Guard the ids: the wrong versionId would otherwise build a perfectly
      # hash-consistent tree for the wrong pack or loader.
      jq -e '.status == "success"
             and .id == ${toString versionId} and .parent == ${toString packId}
             and .name == "${version}"
             and any(.targets[]; .name == "neoforge" and .version == "${neoforgeVersion}")
             and any(.targets[]; .name == "minecraft" and .version == "1.21.1")' \
        manifest.json >/dev/null

      # One TSV row per server-side file: url, relative path, sha256, size.
      # Paths come as "./dir" + name; normalise to "dir/name".
      jq -r '.files[] | select(.clientonly | not)
             | [ .url,
                 ((.path | sub("^\\./"; "") | sub("/$"; "")) as $d
                   | if $d == "" or $d == "." then .name else $d + "/" + .name end),
                 .hashes.sha256,
                 (.size | tostring) ]
             | @tsv' manifest.json > files.tsv

      # Refuse anything that would escape $out.
      if cut -f2 files.tsv | grep -qE '(^/|(^|/)\.\.(/|$))'; then
        echo "manifest contains an unsafe path" >&2
        exit 1
      fi

      mkdir -p $out
      : > curl.cfg
      while IFS=$'\t' read -r url path sha size; do
        mkdir -p "$out/$(dirname "$path")"
        # curl does not create an output file for an empty body, so zero-byte
        # entries (.gitkeep, empty region files) are made here instead.
        if [ "$size" = 0 ]; then
          : > "$out/$path"
        else
          printf 'url = "%s"\noutput = "%s"\n' "$url" "$out/$path" >> curl.cfg
        fi
        printf '%s  %s\n' "$sha" "$out/$path" >> sums
      done < files.tsv

      # -L: the edge.forgecdn.net mod URLs 302 to mediafilez.
      curl -fsSL --retry 5 --retry-all-errors --parallel --parallel-max 16 -K curl.cfg
      sha256sum --quiet -c sums

      echo "fetched $(wc -l < files.tsv) server files"
      runHook postBuild
    '';

    dontInstall = true;

    outputHashMode = "recursive";
    outputHashAlgo = "sha256";
    outputHash = "sha256-bCqvOgIjecVhRwt0Xpl6kDIqwQCE+B1CFFJpILJP5Do=";
  };

  # The manifest's server mod set minus Crash Assistant. FTB flags it
  # server-side, but its outer coremod jar declares mixin configs that only
  # exist inside its nested jar, so a dedicated server dies at mixin init
  # ("crash_assistant.mixins.json was invalid or could not be read") on every
  # start. It is a client crash-report GUI with nothing to do on a headless
  # server. Per-jar symlinks keep the 1 GB of mods out of a second store copy.
  serverMods = pkgs.runCommand "ftb-skies2-server-mods-${version}" { } ''
    mkdir $out
    for f in ${serverPack}/mods/*; do
      case "$(basename "$f")" in
        CrashAssistant-*) ;;
        *) ln -s "$f" $out/ ;;
      esac
    done
  '';

  # JVM GC/safepoint log target, outside the backed-up server directory - same
  # reasoning as atm10aero.nix.
  gcLogDir = "/var/log/minecraft-skies2";
in
{
  # The nix-minecraft module import and overlay come from minecraft.nix.

  services.minecraft-servers.servers.skies2 = {
    enable = true;

    # Started only by minecraft-active.nix, never by the boot target - see the
    # same note in atm10aero.nix.
    autoStart = false;

    # The loader build the manifest names (checked in `serverPack`). The JVM
    # override is load-bearing, exactly as in atm10aero.nix and minecraft.nix:
    # unpinned, nix-minecraft resolves `java_versions.getLatest 21`, which is
    # Java 25 today, and a 405-mod NeoForge 21.1 pack breaks on it. FTB's own
    # manifest pins its runtime to Java 21 too.
    package = pkgs.neoforgeServers.neoforge-1_21_1-21_1_250.override {
      jre_headless = pkgs.jdk21_headless;
    };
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

    # 8 GB fixed heap - FTB's recommendation for this pack - with the same
    # Aikar-style G1 set as the other 1.21 packs. RAM budget only holds
    # because the servers are mutually exclusive:
    #   8 GB heap + ~3.6 GB non-heap + ~9 GB CI peak = ~20.6 GB of 31 GiB.
    # If it GC-thrashes under load (405 mods, KubeJS), 12 GB is what
    # atm10aero runs with a similar mod set.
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

      # Same GC/safepoint log as atm10aero.nix, and the same HAZARD: an
      # unwritable path is a JVM that refuses to start. No `*` - jvmOpts are
      # interpolated unquoted into a bash script.
      "-Xlog:gc,gc+cpu,gc+heap,safepoint:file=${gcLogDir}/gc.log:time,uptime,level,tags:filecount=5,filesize=32M"
    ];

    # The pack ships its wanted server.properties as default-server.properties,
    # which the Default Server Properties mod copies in only when no
    # server.properties exists - and nix-minecraft always writes one. So its
    # keys are restated here (level-type=normal, generate-structures, nether,
    # gamemode, compression are vanilla defaults and left out). spawn-protection
    # 0 matters: new players spawn in the FTB Team Bases lobby at the world
    # spawn, and vanilla's 16-block protection would stop non-ops using it.
    serverProperties = {
      motd = "FTB Skies 2 ${version}";
      difficulty = "normal";
      allow-flight = true;
      spawn-protection = 0;
      simulation-distance = 10;
      view-distance = 10;
      # false: the mc-claude typing bar (desktop/mc-claude.nix) runs `title`
      # every 2s, and each one would echo to ops as a [Server: ...] chat line.
      broadcast-console-to-ops = false;
      # Open to anyone, with Mojang auth pinned - the same call, and the same
      # compensating controls, as atm10aero.nix.
      white-list = false;
      online-mode = true;
    };

    # Mods read-only from the store, as in atm10aero.nix. Everything else is a
    # writable copy, refreshed from the store on every start (edits discarded).
    #
    # Deliberately NOT deployed from the manifest's server set: resourcepacks/,
    # shaderpacks/ and configureddefaults/ (client options and keybinds) - FTB
    # flags them server-side but nothing on a dedicated server reads them.
    symlinks = {
      mods = serverMods;
    };
    files = {
      config = "${serverPack}/config";
      # Seeded into world/serverconfig/ at world creation (FTB Ranks, Chunks,
      # Quests, Team Bases defaults all live here).
      defaultconfigs = "${serverPack}/defaultconfigs";
      kubejs = "${serverPack}/kubejs";

      # Global datapacks (ftb, ftb-unification, loot: the pack's recipes and
      # loot), loaded from <server>/datapacks by FTB Obsidian - NOT
      # world/datapacks, which is why this differs from atm10aero.nix's
      # sawmill entry. A copy rather than a symlink: vanilla's pack discovery
      # runs paths through its symlink validator, and a rejected pack is a
      # warning in the log and missing recipes in game, not a failed start.
      datapacks = "${serverPack}/datapacks";

      # The pre-built lobby/island region files FTB Team Bases copies into the
      # world when it is FIRST created (config/ftbteambases-startup.snbt). A
      # copy for the same reason: a store symlink as the root of a directory
      # walk is exactly what a non-link-following walk silently skips, and the
      # result would be a void spawn on a fresh world. Nested so that the
      # mod's own runtime state beside it (ftbteambases/pending_purge.json) is
      # left alone and survives restarts.
      "ftbteambases/pregen_initial" = "${serverPack}/ftbteambases/pregen_initial";
      # The per-team island templates, copied into the world each time a team
      # creates its base - so, unlike pregen_initial, missing ones fail on
      # every new island rather than once. Copied for the same reason.
      "ftbteambases/pregen" = "${serverPack}/ftbteambases/pregen";
    };
  };

  # Guarantees the -Xlog target exists and is writable before the server starts.
  systemd.tmpfiles.rules = [
    "d ${gcLogDir} 0755 minecraft minecraft - -"
  ];

  # Same hardening as the other packs, for the same reason.
  systemd.services.minecraft-server-skies2.serviceConfig = {
    NoNewPrivileges = true;
    ProtectSystem = "full";
    LogRateLimitIntervalSec = 0;
  };
}
