# Living-room console mode, via Jovian-NixOS (flake input `jovian`).
#
# The box boots straight into SteamOS's Gaming Mode (gamescope + Steam Deck UI)
# on the TV. Steam's "Switch to Desktop" drops into Plasma for coding; logging
# out of Plasma returns to Gaming Mode. This replaces the idea of a SteamOS
# dual-boot: SteamOS would ship the same amdgpu/RADV/vkd3d-proton stack, so it
# would not have avoided the vkd3d_queue "Illegal opcode" GPU hangs anyway.
#
# Under Plasma, those hangs' MODE1 reset lost VRAM, which killed Xwayland and
# took Steam and Discord down with it. In Gaming Mode the session is restarted
# back into Steam instead.
#
# Input is meant to be the Steam Controller (2026, via its USB puck, 28de:1304)
# alone. Gaming Mode handles that natively; the rest of this file makes Desktop
# Mode usable without a keyboard and mouse too.
{ pkgs, ... }:

let
  returnToGamingMode = pkgs.makeDesktopItem {
    name = "return-to-gaming-mode";
    desktopName = "Return to Gaming Mode";
    exec = "steamosctl switch-to-game-mode";
    icon = "steam";
    categories = [ "Game" ];
  };
in
{
  # Desktop Mode, controller-only. Steam's controller support lives inside the
  # Steam client: with no Steam running, the controller does nothing in Plasma.
  # SteamOS starts it silently on desktop login, so do the same. Its Desktop
  # Configuration then gives trackpad = mouse, triggers = clicks, and
  # Steam+X = on-screen keyboard. OnlyShowIn keeps it out of Gaming Mode, where
  # gamescope-session already runs Steam.
  environment.etc."xdg/autostart/steam-desktop-mode.desktop".text = ''
    [Desktop Entry]
    Type=Application
    Name=Steam (Desktop Mode controller support)
    Exec=steam -silent
    OnlyShowIn=KDE;
    X-KDE-autostart-phase=2
  '';

  # Logging out of Plasma also lands back in Gaming Mode (SDDM relogin), but a
  # single icon on the desktop and in the menu is much easier to hit with a trackpad.
  environment.systemPackages = [ returnToGamingMode ];

  home-manager.users.briggs =
    { lib, ... }:
    {
      home.file."Desktop/Return to Gaming Mode.desktop" = {
        source = "${returnToGamingMode}/share/applications/return-to-gaming-mode.desktop";
        executable = true;
      };

      # With autologin and no keyboard, a lock screen asking for the password is
      # a dead end. Written with kwriteconfig6 rather than as a managed file, so
      # the file stays writable from System Settings.
      home.activation.consoleNoScreenLock = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
        run ${pkgs.kdePackages.kconfig}/bin/kwriteconfig6 --file kscreenlockerrc --group Daemon --key Autolock false
        run ${pkgs.kdePackages.kconfig}/bin/kwriteconfig6 --file kscreenlockerrc --group Daemon --key LockOnResume false
      '';
    };

  jovian = {
    steam = {
      enable = true;
      autoStart = true; # also turns on SDDM autologin and makes Gaming Mode the default session
      user = "briggs";
      desktopSession = "plasma";
    };

    hardware.has.amd.gpu = true; # RX 7900 (Navi 31) on card1; also the Raphael iGPU

    # Jovian's SteamOS defaults are left on: HDMI-CEC for the TV, automounting
    # removable drives, Valve's sysctls, and Valve's amdgpu cmdline (which also
    # cuts the GFX hang timeout from 10s to 5s). The exceptions:
    steamos = {
      # systemd-oomd already covers user slices (configuration.nix). A second
      # killer racing it would only add confusion when diagnosing OOMs.
      enableEarlyOOM = false;
      # zram stays; Jovian only sets mkDefaults, so configuration.nix's
      # deliberately modest memoryPercent = 25 still wins.
    };
  };
}
