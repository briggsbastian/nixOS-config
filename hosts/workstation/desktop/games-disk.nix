# Second NVMe (WD SN850X, serial 22484J801116): game library for Steam and
# Lutris. Used to be the Windows drive; wiped 2026-11 when the dual-boot went.
#
# Mounted by filesystem label, not /dev/nvmeXn1: the two NVMe drives have
# swapped kernel names between boots before. Made with:
#   mkfs.ext4 -L games /dev/disk/by-id/nvme-WD_BLACK_SN850X_1000GB_22484J801116-part1
{ ... }:

{
  fileSystems."/mnt/games" = {
    device = "/dev/disk/by-label/games";
    fsType = "ext4";
    options = [
      "noatime"
      # A missing or dead drive must not drop boot to an emergency shell:
      # this box has no keyboard most of the time (console.nix).
      "nofail"
      "x-systemd.device-timeout=10s"
    ];
  };

  # The fs root is root-owned after mkfs. tmpfiles runs after local-fs, so this
  # sets the owner on the mounted drive itself, not the empty mountpoint.
  systemd.tmpfiles.rules = [ "d /mnt/games 0755 briggs users -" ];
}
