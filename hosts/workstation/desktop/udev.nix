{ pkgs, ... }:
{
  services.udev.extraRules = ''
    # Wooting keyboards - grant hidraw access for Wootility and rgb.net
    KERNEL=="hidraw*", ATTRS{idVendor}=="03eb", ATTRS{idProduct}=="ff01", MODE="0660", TAG+="uaccess"
    KERNEL=="hidraw*", ATTRS{idVendor}=="03eb", ATTRS{idProduct}=="ff02", MODE="0660", TAG+="uaccess"
    KERNEL=="hidraw*", ATTRS{idVendor}=="31e3", MODE="0660", TAG+="uaccess"
    # Elgato Stream Deck (vendor 0fd9): ONLY deckd-gate's group, no uaccess.
    # Keeping the desktop session (and Claude Code) off the device is what
    # makes a key press trustworthy - see deckd.nix. hidapi's libusb backend
    # opens the USB node; hidraw covers any hidraw-backend tool.
    # TAG-= is load-bearing: two earlier rules hand the deck to the seat user
    # anyway - Jovian's blanket `SUBSYSTEMS=="usb", TAG+="uaccess"` (also in
    # this 99-local file, above us) and systemd's 70-uaccess, because hwdb
    # marks Stream Decks ID_AV_PRODUCTION_CONTROLLER=1. Verify after changes:
    # The 99 lines only fix the *current* tags; systemd's 73-seat-late queues
    # the ACL grant before 99 runs, so 72-deckd.rules (below) strips the tag
    # in between. Check: `udevadm test /sys/bus/usb/devices/<deck>` must not
    # list `RUN{builtin} : uaccess`, and getfacl on the deck's /dev/bus/usb
    # node must show no user:briggs entry.
    SUBSYSTEM=="usb", ATTRS{idVendor}=="0fd9", GROUP="deckd", MODE="0660", TAG-="uaccess"
    KERNEL=="hidraw*", ATTRS{idVendor}=="0fd9", GROUP="deckd", MODE="0660", TAG-="uaccess"
  '';

  # Runs after systemd's 70-uaccess and before 73-seat-late: see above.
  services.udev.packages = [
    (pkgs.writeTextDir "lib/udev/rules.d/72-deckd.rules" ''
      SUBSYSTEM=="usb", ATTRS{idVendor}=="0fd9", TAG-="uaccess"
      KERNEL=="hidraw*", ATTRS{idVendor}=="0fd9", TAG-="uaccess"
    '')
  ];

  # uinput is required by wii-u-gc-adapter to create virtual controllers
  boot.kernelModules = [ "uinput" ];

}
