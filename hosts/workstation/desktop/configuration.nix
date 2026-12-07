# Edit this configuration file to define what should be installed on
# your system.  Help is available in the configuration.nix(5) man page
# and in the NixOS manual (accessible by running 'nixos-help').

{ config, pkgs, ... }:

let
  # gamemode start/end hook: set the RX 7900 XT (1002:744c) power level.
  # Found by PCI ID because the DRM card number moves between boots.
  dgpuPerfLevel = pkgs.writeShellScript "dgpu-perf-level" ''
    for d in /sys/bus/pci/devices/*; do
      if [ "$(cat "$d/vendor")" = 0x1002 ] && [ "$(cat "$d/device")" = 0x744c ]; then
        echo "$1" > "$d/power_dpm_force_performance_level"
      fi
    done
  '';
in
{
  imports = [
    # Include the results of the hardware scan.
    ./hardware-configuration.nix
    ./packages.nix
    ./udev.nix
    ./nas.nix
    ./games-disk.nix # second NVMe (ex-Windows) at /mnt/games
    ./console.nix # boots into Steam Gaming Mode; Plasma is Desktop Mode
    ./deckd.nix # Stream Deck daemon (replaces StreamController)
    ./mc-claude.nix # @claude in hacktop's Minecraft chat -> Claude Code here
    ../../../modules/internal-ca.nix # trust mgmt's step-ca root so *.mgmt.lan TLS verifies
  ];
  # Bootloader: GRUB (EFI). Chosen for the Windows dual-boot, which is gone
  # (2026-11, its NVMe is now /mnt/games); kept for the themed menu.
  # The old systemd-boot install stays on the ESP as a firmware-menu fallback.
  boot.loader.efi.canTouchEfiVariables = true;
  boot.loader.grub = {
    enable = true;
    device = "nodev"; # EFI: no MBR device; grub-install goes to the ESP
    efiSupport = true;
    configurationLimit = 15; # menu entries only; older generations still roll back via nix
    theme = pkgs.catppuccin-grub;
    gfxmodeEfi = "1920x1080"; # theme renders at 640x480 without an explicit mode
  };
  # The TV on HDMI-A-1 (dGPU, card1) was disabled here from 2026-08 to 2026-09
  # with `boot.kernelParams = [ "video=HDMI-A-1:d" ]`, because its hotplug-detect
  # line flapped ~70x/day (cable/port/passthrough fault, not config) and each
  # flap crashed or wedged plasmashell. Re-enabled 2026-09-27; if the panel
  # starts vanishing/jumping monitors again, that fault is back - re-add the param.
  # NX2navi (OoT recomp, ~/Games/nx2navi-dl) >= 0.10 shares guest memory with the
  # GPU via /dev/udmabuf instead of copying it each submission (~40 -> ~60 fps on
  # RADV upstream), but only when udmabuf's limit is >= 1024 MB; the default is 64.
  boot.kernelParams = [ "udmabuf.size_limit_mb=1024" ];
  networking.hostName = "nixos"; # Define your hostname.
  # networking.wireless.enable = true;  # Enables wireless support via wpa_supplicant.
  # Configure network proxy if necessary
  # networking.proxy.default = "http://user:password@proxy:port/";
  # networking.proxy.noProxy = "127.0.0.1,localhost,internal.domain";
  # Enable networking
  networking.networkmanager.enable = true;
  # Resolve *.mgmt.lan via mgmt's AdGuard; public resolver as fallback if mgmt is
  # down. Use a public-only list to keep desktop DNS off AdGuard's filtering.
  networking.nameservers = [
    "192.168.1.222"
    "9.9.9.9"
  ];
  networking.networkmanager.dns = "none";

  # Trust mgmt's step-ca root so https://*.mgmt.lan verifies. Firefox needs
  # enterprise roots too (set in packages.nix).
  alcove.internalCa.enable = true;

  time.timeZone = "America/Los_Angeles";
  # Select internationalisation properties.
  i18n.defaultLocale = "en_US.UTF-8";
  i18n.extraLocaleSettings = {
    LC_ADDRESS = "en_US.UTF-8";
    LC_IDENTIFICATION = "en_US.UTF-8";
    LC_MEASUREMENT = "en_US.UTF-8";
    LC_MONETARY = "en_US.UTF-8";
    LC_NAME = "en_US.UTF-8";
    LC_NUMERIC = "en_US.UTF-8";
    LC_PAPER = "en_US.UTF-8";
    LC_TELEPHONE = "en_US.UTF-8";
    LC_TIME = "en_US.UTF-8";
  };
  # You can disable this if you're only using the Wayland session.
  services.xserver.enable = true;
  # Enable the KDE Plasma Desktop Environment. SDDM still runs, but only to
  # autologin into Gaming Mode (console.nix); Plasma is reached from Steam's
  # "Switch to Desktop".
  services.displayManager.sddm.enable = true;
  services.desktopManager.plasma6.enable = true;
  # Phone <-> desktop link. Pulls in the Plasma 6 build of kdeconnect-kde and
  # opens 1714-1764 tcp/udp (moot while the firewall is off, but correct if it
  # is ever turned back on).
  programs.kdeconnect.enable = true;
  # Configure keymap in X11
  services.xserver.xkb = {
    layout = "us";
    variant = "";
  };
  #Enable Hardware accelaration availability (fixes jellyfin media player)
  hardware.graphics = {
    enable = true;
    enable32Bit = true;
  };
  # Feral GameMode: while a game runs under `gamemoderun` (Steam launch option
  # `gamemoderun %command%`), switch the CPU to the performance governor and
  # renice the game. Emulators like Lichii are CPU-bound, so this is where
  # their missing frames come from on the default balanced profile.
  #
  # It also pins the RX 7900 XT to its top clocks while a game runs. Emulators
  # hand the GPU short bursts and wait on each one, so the driver's automatic
  # power management parks it around 1.26 GHz and the emulator stalls waiting.
  # "high" stays inside the card's own power/thermal limits; it is not an
  # overclock. The card is found by PCI ID, not /sys/class/drm/cardN: that
  # number depends on whether simpledrm grabbed minor 0 first at boot.
  programs.gamemode = {
    enable = true;
    settings = {
      general.renice = 10; # needs the gamemode group, see users below
      custom = {
        start = "${dgpuPerfLevel} high";
        end = "${dgpuPerfLevel} auto";
      };
    };
  };
  # Let the gamemode group write that one sysfs knob, so the hooks above run
  # as the user with no sudo. "add" covers coldplug when amdgpu bound before
  # udevd started; "bind" covers amdgpu binding later.
  services.udev.extraRules = ''
    ACTION=="add|bind", SUBSYSTEM=="pci", DRIVER=="amdgpu", ATTR{vendor}=="0x1002", ATTR{device}=="0x744c", RUN+="${pkgs.coreutils}/bin/chgrp gamemode /sys%p/power_dpm_force_performance_level", RUN+="${pkgs.coreutils}/bin/chmod g+w /sys%p/power_dpm_force_performance_level"
  '';
  # Memory headroom for big JVM games. The AllTheMons Minecraft client asks for
  # an 8 GiB heap and carries ~7 GiB of native memory on top (malloc arenas,
  # LWJGL/GL buffers, and direct buffers, whose default cap equals -Xmx), so it
  # sits near 15 GiB of a 30 GiB machine. hardware-configuration.nix leaves
  # swapDevices empty, which meant the kernel's only reclaim option was evicting
  # page cache: it fell to ~220 MiB before the OOM killer fired, and every
  # process re-reading its own executable off disk is what hung the whole
  # desktop for a minute before the game finally died.
  #
  # zram is deliberately modest. The game's heap is *hot*, and compressing hot
  # pages would just trade the freeze for in-game stutter; this is sized to park
  # genuinely cold pages (backgrounded Discord, baloo, idle shells) so they stop
  # competing with the page cache.
  zramSwap = {
    enable = true;
    memoryPercent = 25; # ~7.5 GiB device (uncompressed capacity), not 25% of RAM spent
  };
  # systemd-oomd is enabled by default but does nothing out of the box: every
  # slice ships ManagedOOMMemoryPressure=auto, i.e. off, so we always fell
  # through to the kernel's late global OOM killer. This sets it to `kill` at
  # 80% sustained pressure on user.slice and every user-owned slice, which
  # covers the app.slice scope the game runs in. Sustained 80% pressure only
  # happens in the pathological case, so ordinary heavy builds won't trip it.
  systemd.oomd.enableUserSlices = true;
  # Enable CUPS to print documents, even though I don't own a printer.
  services.printing.enable = true;
  # Out of box pipewire, everything goes through Volt 2/76 anyways.
  services.pulseaudio.enable = false;
  security.rtkit.enable = true;
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    alsa.support32Bit = true;
    pulse.enable = true;
  };
  xdg.portal = {
    enable = true;
    extraPortals = [ pkgs.xdg-desktop-portal-gtk ];
  };
  # Enable touchpad support (enabled default in most desktopManager).
  # services.xserver.libinput.enable = true;

  # The same `briggs` the servers get from modules/users.nix, kept as its own
  # definition rather than importing that module: this host has no sops, so the
  # module's hashedPasswordFile would be unresolvable, and the password here is
  # the interactive one you type at the greeter.
  #
  # uid 1000 was already what auto-allocation picked; it is written down now
  # because it became load-bearing. The NAS at 192.168.1.213 exports /srv/media
  # over NFSv4 with no identity mapping and owns the library uid=1000 gid=1000,
  # so nas.nix writes land by owner match on this number. Changing it orphans
  # ~916G. See modules/users.nix.
  users.users.briggs = {
    isNormalUser = true;
    uid = 1000;
    description = "briggs";
    shell = pkgs.zsh;
    extraGroups = [
      "networkmanager"
      "wheel"
      "gamemode"
    ];
  };
  services.openssh.enable = true;
  networking.firewall.enable = false;
  system.stateVersion = "25.11"; # Did you read the comment?
  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
}
