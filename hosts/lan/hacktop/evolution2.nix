# hosts/lan/hacktop/evolution2.nix
#
# FTB Evolution 2 (Minecraft 26.1.2, NeoForge 26.1.2.126, Java 25) - the
# sixth modpack server on this box, alias `evo2` (`evo2-up` / `evo2-down`).
# As with the others, which pack is actually running is decided at runtime by
# minecraft-active.nix.
#
# The server files arrive the same way as skies2aero.nix, and for the same
# reason: FTB publishes no server zip, so `serverPack` is a fixed-output
# derivation that fetches the manifest's non-clientonly files (~10k of them,
# ~800 MB) and pins the tree by `outputHash`. Read the header of
# skies2aero.nix for the full rationale; the build script below is a copy.
#
# This is the first pack here NOT on 1.21.1. It needs a nix-minecraft new
# enough to know NeoForge 26.1.2.126, and Java 25, not 21.
#
# THAUMATURGE IS ADDED BY HAND, ON TOP OF THE PACK
#
# Evolution 2 1.0.0 shipped Thaumaturge (CurseForge 1628024), its AE2 addon
# Applied Thaumaturge (CurseForge 1718689) and a Thaumaturge quest chapter.
# All three went in 1.0.1, over a copyright dispute about the mod's math that
# has since been settled upstream; FTB has not re-added it yet. The pack kept
# everything else that hooks into it: KubeJS research -> gamestage sync, FTB
# Evolution Companion hooks, recipes, ores, bees, Apotheosis bosses, and
# config/appliedthaumaturge-server.toml. All of it is gated on the mods being
# loaded, so adding the jars is what turns it back on. Three changes here:
#
#   1. Both jars go into mods/ (`thaumaturge`, `appliedThaumaturge` below).
#      Drop all of this once FTB ships them again - the serverConfig build
#      fails if the pack gains its own Thaumaturge chapter, as a reminder.
#   2. The `thaumaturge-absent` datapack is NOT deployed. Its own pack.mcmeta
#      says "Delete this folder when Thaumaturge returns": it replaces the
#      mod's biomes with stand-ins and hides its items from JEI.
#   3. The quest chapter from 1.0.0 is put back into config/ftbquests. The
#      current pack has no Thaumaturge chapter at all, so nothing restores it
#      automatically. Checked before restoring: all 103 thaumaturge: items it
#      names exist in Thaumaturge 1.1.0, its chapter group (Magic) still
#      exists, it has no dependencies on quests in other chapters, and its 8
#      gamestage tasks are exactly the stages
#      kubejs/server_scripts/systems/thaumaturge_research.js still grants.
#      Its title (in the shared chapter.json5) is put back too. Its 6 images
#      (kubejs/assets/ftb/textures/quests/{renders/thaum_*,titles_and_logos/
#      thaumaturge}.png, also gone since 1.0.1) are client resources, so they
#      are restored in the Prism instance only, not here.
#   4. Thaumaturge 1.1.0 is PATCHED (`thaumaturgePatched`). On the first
#      server tick it builds an aspect index by calling assemble() on every
#      crafting/cooking recipe, and assumes the result is never null. Some
#      recipe in this pack returns null, so the stock jar crashes the server
#      ~15 s after "Done", every start ("output" is null, at
#      CraftingAspectContributor.beginBuild). thaumaturge-nullsafe/Patch.java
#      wraps those assemble() calls so null reads as an empty stack, which
#      the indexer already skips. Drop the patch once upstream null-checks.
#
# Clients need the same two jars (the Prism instance `ftbevolution2` on the
# desktop has them). The quest book itself is synced from the server.
{
  config,
  pkgs,
  lib,
  ...
}:

let
  version = "1.8.1";

  # FTB API ids. Pack 135 is "FTB Evolution 2" (pack 125 is the original FTB
  # Evolution). Version id 100605 is release 1.8.1. On a bump, change both
  # `version` and `versionId` and re-derive `outputHash` (set it to
  # lib.fakeHash and build), then check the new manifest still has no
  # Thaumaturge chapter of its own before keeping `questChapter`.
  packId = 135;
  versionId = 100605;
  minecraftVersion = "26.1.2";
  neoforgeVersion = "26.1.2.126";

  serverPack = pkgs.stdenvNoCC.mkDerivation {
    pname = "ftb-evolution2-server-pack";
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
             and any(.targets[]; .name == "minecraft" and .version == "${minecraftVersion}")' \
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
        # entries are made here instead.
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
    outputHash = "sha256-iEMQuXg5tOwGZCOwxkLQGYKXTgVN0f0Xa0zCfdKMkeU=";
  };

  # Thaumaturge 1.1.0 for 26.1.2 (CurseForge project 1628024, file 9428045).
  # Its required deps (Curios >= 15, Lithostitched >= 1.7.13) are already in
  # the pack. Bump together with the client instance.
  thaumaturge = pkgs.fetchurl {
    name = "thaumaturge-26.1.2-NeoForge-1.1.0.jar";
    urls = [
      "https://mediafilez.forgecdn.net/files/9428/45/thaumaturge-26.1.2-NeoForge-1.1.0.jar"
      "https://www.curseforge.com/api/v1/mods/1628024/files/9428045/download"
    ];
    hash = "sha256-3/3G/JyP2NmLAzqhqvZy767AEL3DkNbP4X0eb32u6Hg=";
  };

  # ASM, only to run the patcher at build time.
  asm = pkgs.fetchurl {
    url = "https://repo1.maven.org/maven2/org/ow2/asm/asm/9.9.1/asm-9.9.1.jar";
    hash = "sha256-bzgoohXJIAWaXvovtVwjPWxU7FytypnOGxvdEAd8fd0=";
  };

  # Thaumaturge with null-safe assemble() calls in its aspect indexer - see
  # point 4 in the header. Only the classes under content/aspect are touched;
  # the patcher fails the build if it finds no call sites to guard.
  thaumaturgePatched =
    pkgs.runCommand "thaumaturge-26.1.2-NeoForge-1.1.0-nullsafe.jar"
      {
        nativeBuildInputs = [
          pkgs.jdk25_headless
          pkgs.zip
          pkgs.unzip
        ];
      }
      ''
        # javac wants a public class's file named after it, not <hash>-Patch.java.
        cp ${./thaumaturge-nullsafe/Patch.java} Patch.java
        javac -d patcher -cp ${asm} Patch.java
        mkdir classes
        unzip -q ${thaumaturge} 'com/leclowndu93150/thaumaturge/content/aspect/*' -d classes
        java -cp ${asm}:patcher Patch classes/com/leclowndu93150/thaumaturge/content/aspect/*.class
        cp ${thaumaturge} $out
        chmod u+w $out
        (cd classes && zip -q -X $out com/leclowndu93150/thaumaturge/content/aspect/*.class)
      '';

  # Applied Thaumaturge 1.1.0-BETA for 26.1.2 (CurseForge 1718689, file
  # 9497832) - the AE2 addon. This build needs Thaumaturge >= 1.1.0 and
  # AE2 >= 26.1.12-beta (pack: 26.1.13-beta); its optional AE2WTLib range
  # [26.1.1-beta,27) covers the pack's 26.1.2-beta. The older 1.0.0 release
  # was built against Thaumaturge 1.0.x. Bump together with `thaumaturge`.
  appliedThaumaturge = pkgs.fetchurl {
    name = "appliedthaumaturge-1.1.0-BETA.jar";
    urls = [
      "https://mediafilez.forgecdn.net/files/9497/832/appliedthaumaturge-1.1.0-BETA.jar"
      "https://www.curseforge.com/api/v1/mods/1718689/files/9497832/download"
    ];
    hash = "sha256-ghOh6muCQdvMZuEyszu4R7YvFYO4Ee8ZT3okvXe/DvY=";
  };

  # The Thaumaturge quest chapter and its English text, exactly as FTB shipped
  # them in pack 1.0.0 (version id 100549). FTB's blob store is
  # content-addressed by sha256, so these URLs cannot drift.
  questChapter = pkgs.fetchurl {
    name = "thaumaturge-chapter.json5";
    url = "https://files.feed-the-beast.com/blob/b6/b6cccda7db667d21c3468f9a8755104fbfdf1ca3ebe0aadc43bd6c7b310c85b0.json5";
    hash = "sha256-ubM4hBkmQPU6R6g2w2FJTS30Qpc2LiRBe1gylX8YTas=";
  };
  questLang = pkgs.fetchurl {
    name = "thaumaturge-lang-en_us.json5";
    url = "https://files.feed-the-beast.com/blob/ee/ee5d14bf75a2701d19b385b7890be7cbd068d19eb7f58edc3cc73b400a85a4c6.json5";
    hash = "sha256-HIk4pKfm/PIEznGLKRWZHXtMaB0y20j654hp6fwCkrc=";
  };

  # The manifest's server mods plus Thaumaturge and Applied Thaumaturge.
  # Per-jar symlinks keep the mods out of a second store copy.
  serverMods = pkgs.runCommand "ftb-evolution2-server-mods-${version}" { } ''
    mkdir $out
    for f in ${serverPack}/mods/*; do
      ln -s "$f" $out/
    done
    ln -s ${thaumaturgePatched} $out/${thaumaturge.name}
    ln -s ${appliedThaumaturge} $out/${appliedThaumaturge.name}
  '';

  # The pack's config/ with the 1.0.0 quest chapter put back.
  serverConfig = pkgs.runCommand "ftb-evolution2-server-config-${version}" { } ''
    cp -r --no-preserve=mode ${serverPack}/config $out
    q=$out/ftbquests/quests
    if [ -e $q/chapters/thaumaturge.json5 ]; then
      echo "the pack now ships its own Thaumaturge chapter - drop questChapter" >&2
      exit 1
    fi
    cp ${questChapter} $q/chapters/thaumaturge.json5
    cp ${questLang} $q/lang/en_us/chapters/thaumaturge.json5

    # The chapter's title is not in its own lang file: FTB Quests keeps every
    # chapter title in the shared lang/en_us/chapter.json5, and 1.0.1 dropped
    # this one from it, so the chapter shows as "Unnamed". Put the 1.0.0 entry
    # back as the first key of the object.
    t=$q/lang/en_us/chapter.json5
    if [ "$(head -n1 $t)" != "{" ]; then
      echo "$t no longer starts with '{' - re-check how to add the title" >&2
      exit 1
    fi
    if ! grep -q 'chapter.6EF52A92C93BE7E0.title' $t; then
      sed -i '1a\  "chapter.6EF52A92C93BE7E0.title": "Thaumaturge",' $t
    fi
  '';

  # The pack's datapacks/ minus thaumaturge-absent (see the header).
  serverDatapacks = pkgs.runCommand "ftb-evolution2-server-datapacks-${version}" { } ''
    cp -r --no-preserve=mode ${serverPack}/datapacks $out
    rm -r $out/thaumaturge-absent
  '';

  # JVM GC/safepoint log target, outside the backed-up server directory - same
  # reasoning as atm10aero.nix.
  gcLogDir = "/var/log/minecraft-evolution2";
in
{
  # The nix-minecraft module import and overlay come from minecraft.nix.

  services.minecraft-servers.servers.evolution2 = {
    enable = true;

    # Started only by minecraft-active.nix, never by the boot target - see the
    # same note in atm10aero.nix.
    autoStart = false;

    # The loader build the manifest names (checked in `serverPack`). The JVM
    # is pinned for the same reason as the 1.21.1 packs: so a nix-minecraft
    # bump cannot move it silently. FTB's manifest pins Java 25.
    package = pkgs.neoforgeServers.neoforge-26_1_2-26_1_2_126.override {
      jre_headless = pkgs.jdk25_headless;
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

    # 10 GB fixed heap. FTB lists 6 GB minimum / 8 GB recommended, but this is
    # a ~400-mod kitchen sink closer to atm10aero (12 GB) than to Skies 2.
    # RAM budget only holds because the servers are mutually exclusive:
    #   10 GB heap + ~3.6 GB non-heap + ~9 GB CI peak = ~22.6 GB of 31 GiB.
    # The flags were checked to start on jdk25.
    jvmOpts = [
      "-Xms10G"
      "-Xmx10G"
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

    # The pack ships default-server.properties, which only applies when no
    # server.properties exists - and nix-minecraft always writes one. So its
    # keys are restated here. max-tick-time is raised as the pack asks, so the
    # watchdog does not kill a slow world-gen tick on a kitchen-sink pack.
    serverProperties = {
      motd = "FTB Evolution 2 ${version}";
      difficulty = "normal";
      allow-flight = true;
      enable-command-block = true;
      max-tick-time = 180000;
      sync-chunk-writes = false;
      spawn-protection = 0;
      simulation-distance = 10;
      view-distance = 10;
      max-players = 20;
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
    # Not deployed: resourcepacks/, shaderpacks/ and configureddefaults/
    # (client options and keybinds) - nothing on a dedicated server reads them.
    symlinks = {
      mods = serverMods;
    };
    files = {
      config = serverConfig;
      kubejs = "${serverPack}/kubejs";
      # Global datapacks, loaded from <server>/datapacks by FTB Obsidian. A
      # copy rather than a symlink, as in skies2.nix.
      datapacks = serverDatapacks;
    };
  };

  # Guarantees the -Xlog target exists and is writable before the server starts.
  systemd.tmpfiles.rules = [
    "d ${gcLogDir} 0755 minecraft minecraft - -"
  ];

  # Same hardening as the other packs, for the same reason.
  systemd.services.minecraft-server-evolution2.serviceConfig = {
    NoNewPrivileges = true;
    ProtectSystem = "full";
    LogRateLimitIntervalSec = 0;
  };
}
