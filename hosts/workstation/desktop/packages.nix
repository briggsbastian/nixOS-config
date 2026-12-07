{ pkgs, ... }:

{

  nixpkgs.config.allowUnfree = true;

  environment.systemPackages = with pkgs; [
    #terminal
    tmux
    git
    gh
    fastfetch
    lsd
    alacritty
    starship
    opencode
    btop
    fzf
    #tools
    age # decrypt backups (see MAINTENANCE.md)
    efibootmgr
    obs-studio
    sox # `rec` for Claude Code /voice dictation
    obsidian
    # python3 + psutil/pywinctl/typing-extensions: PTY backend for the Obsidian "Terminal" plugin
    (python3.withPackages (
      ps: with ps; [
        psutil
        pywinctl
        typing-extensions
      ]
    ))
    tidal-hifi
    proton-pass
    proton-vpn
    wootility
    eddie
    reaper
    bitwig-studio
    vlc
    spotify
    blender
    # Discord comes from a newer nixpkgs than the rest of the desktop. The
    # 1.0.166 host in the locked nixpkgs tells the voice engine to load
    # libopenh264-2.5.1, but Discord's (server-side, always-current) renderer
    # downloads 2.7.0 and cleans the old one out of discord_asset_cache. The
    # H.264 decoder then fails ("avcodec_open2 error" in
    # ~/.config/discord/logs/discord-webrtc_*), so nobody's Go Live stream
    # renders (video-stream-receiver-ready-timeout). 1.0.171 asks for 2.7.0.
    # The packaging changed between revs too, so this takes the whole package
    # expression from that rev, not just a newer `source`. Fixed-hash tarball:
    # no extra nixpkgs in flake.lock. Drop it once the flake's nixpkgs has
    # discord >= 1.0.171.
    (callPackage "${
      builtins.fetchTarball {
        url = "https://github.com/NixOS/nixpkgs/archive/c555305170f8bdcc9d420912c04cdf3d6d61d08c.tar.gz";
        sha256 = "sha256-P2MPChVGraSc3Lt8RCUpTwu07reSinLxqmVV/rzq2io=";
      }
    }/pkgs/by-name/di/discord/package.nix" { })
    brave
    virt-viewer
    gimp
    godot
    # Game launcher for non-Steam stores (Battle.net). Lutris downloads its own
    # Wine/Proton runners and umu into ~/.local/share/lutris at runtime, and the
    # nixpkgs build wraps it in an FHS env so those generic-linux binaries run.
    # Install Battle.net from Lutris's own installer (Add game > Search Lutris.net).
    # winetricks/zenity: the Battle.net installer script calls both.
    (lutris.override {
      extraPkgs = pkgs: [
        pkgs.winetricks
        pkgs.zenity
      ];
    })
    # Minecraft client for the hacktop packs. Instances are hand-made state in
    # ~/.local/share/PrismLauncher, not managed here. jdk8 is for Nomifactory
    # (Forge 1.12.2 won't start on anything newer); jdk21 for the 1.21 packs.
    # jdk25 is for the 26.x packs (FTB Evolution 2).
    # Pin the Java per instance: auto-detect picks the first in this list.
    (prismlauncher.override {
      jdks = [
        jdk21
        jdk17
        jdk8
        jdk25
      ];
    })
  ];

  services.flatpak = {
    enable = true;
    remotes = [
      {
        name = "flathub";
        location = "https://flathub.org/repo/flathub.flatpakrepo";
      }
    ];
    packages = [
      "com.github.iwalton3.jellyfin-media-player"
      "me.proton.Mail"
      "org.DolphinEmu.dolphin-emu"
      # Wine prefix manager, for Battle.net/WoW. Flatpak rather than
      # pkgs.bottles on purpose: Flatpak is the ONLY packaging upstream
      # supports, and Bottles leans on the Flatpak sandbox for the runner and
      # dependency downloads it does at runtime. Its state (the bottles
      # themselves) lives in ~/.var/app/com.usebottles.bottles, not here.
      "com.usebottles.bottles"
    ];
    update.auto = {
      enable = false;
      onCalendar = "weekly";
    };
  };

  programs.firefox = {
    enable = true;
    policies.Certificates.ImportEnterpriseRoots = true;
  };

  programs.steam = {
    enable = true;
    remotePlay.openFirewall = true;
    dedicatedServer.openFirewall = true;
    # package is set by Jovian (console.nix): Gaming Mode needs its Steam build.
  };

  programs.zsh = {
    enable = true;
  };

  # AppImages are generic-linux ELFs, so they die on the stub ld. binfmt
  # registers the AppImage magic with the kernel so ./Foo.AppImage execs
  # through appimage-run (an FHS env) without having to prefix it by hand.
  #
  # appimage-run's FHS env only carries a fixed library list. AppImages are
  # supposed to bundle everything past a "base system", but many assume
  # libraries that every Ubuntu/Fedora install has and NixOS's env doesn't
  # (e.g. lichii: libgpg-error). Widen the env once here instead of fixing
  # apps one at a time. Leave Qt out: AppImages bundle their own, and a
  # system Qt next to it causes plugin version clashes.
  programs.appimage = {
    enable = true;
    binfmt = true;
    package = pkgs.appimage-run.override {
      extraPkgs =
        pkgs: with pkgs; [
          # crypto / keyring (Electron, Tauri, anything using libsecret)
          libgpg-error
          libgcrypt
          libsodium
          # Tauri / GTK webview apps
          webkitgtk_4_1
          libsoup_3
          gtk4
          libadwaita
          # tray icons and notifications
          libayatana-appindicator
          libappindicator-gtk3
          libnotify
          # X11 / GPU bits Electron and games reach for
          libxkbfile
          libxshmfence
          libxcb-cursor
          libva
          # misc runtime libs
          libjpeg8
          icu74
          libxml2
          pcre2
        ];
    };
  };

  programs.obs-studio = {
    enable = true;
    enableVirtualCamera = true;
  };

  fonts = {
    enableDefaultPackages = true;
    fontconfig.enable = true;
    packages = with pkgs; [
      nerd-fonts.jetbrains-mono
    ];
  };
}
