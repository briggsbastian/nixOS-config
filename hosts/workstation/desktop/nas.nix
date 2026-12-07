# NAS share, mounted on the desktop and surfaced in Dolphin's Places sidebar.
#
# Same export the media box uses (hosts/lan/media/arr.nix): the NAS at
# 192.168.1.213 serves /srv/media over NFSv4 to the whole 192.168.1.0/24, so no
# credentials are involved - the export trusts the LAN and passes uid/gid
# straight through. The library is owned uid=1000 gid=1000 mode=775, and briggs
# here is uid 1000, so writes land as the right owner by *owner* match on the
# uid alone - not on the uid/gid pair. briggs' primary group is `users` (gid
# 100), which does not match the files' gid 1000 and plays no part in this.
# The uid is pinned for exactly this reason; see modules/users.nix.
#
# Unlike the media box this host runs no services off the mount, so none of the
# wait-for-nas ordering dance from arr.nix is needed: nothing starts at boot that
# would fail if the NAS is slow to answer. The mount is lazy (automount) and
# nofail, so a NAS that is down costs a stalled `ls`, not a stalled boot.
{ pkgs, ... }:

let
  # Splice-in block for Dolphin's Places sidebar. Indentation matches what
  # Dolphin itself writes, so the file stays readable after it rewrites it.
  nasBookmark = pkgs.writeText "nas-place.xbel-fragment" ''
    <bookmark href="file:///mnt/nas">
     <title>NAS</title>
     <info>
      <metadata owner="http://freedesktop.org">
       <bookmark:icon name="folder-network"/>
      </metadata>
      <metadata owner="http://www.kde.org">
       <ID>nixos-nas-mnt-nas</ID>
       <isSystemItem>false</isSystemItem>
      </metadata>
     </info>
    </bookmark>
  '';

  # Only used when there is no Dolphin profile yet; Dolphin fills in its own
  # Home/Desktop/Downloads system items the first time it starts.
  emptyPlaces = pkgs.writeText "user-places.xbel" ''
    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE xbel>
    <xbel xmlns:bookmark="http://www.freedesktop.org/standards/desktop-bookmarks" xmlns:kdepriv="http://www.kde.org/kdepriv" xmlns:mime="http://www.freedesktop.org/standards/shared-mime-info">
    </xbel>
  '';
in
{
  boot.supportedFilesystems = [ "nfs" ];

  fileSystems."/mnt/nas" = {
    device = "192.168.1.213:/srv/media";
    fsType = "nfs";
    options = [
      "nfsvers=4.2"
      "noatime"
      # Never block boot on the NAS; mount on first access instead.
      "nofail"
      "x-systemd.automount"
      "_netdev"
      # Give up an *attempt* after 10s rather than wedging the automount trigger;
      # the next access retries. Deliberately NOT `soft` - a soft NFS mount turns
      # a transient blip into a truncated write, and this share holds files big
      # enough to make that likely.
      "x-systemd.mount-timeout=10"
      # Drop the mount after 10 min idle so a NAS reboot doesn't leave a stale
      # handle for Dolphin to hang on.
      "x-systemd.idle-timeout=600"
    ];
  };

  # Dolphin rewrites ~/.local/share/user-places.xbel whenever you add, remove or
  # reorder an entry. So this is seeded idempotently rather than symlinked from
  # the store: a read-only store symlink would work exactly once and then break
  # every bookmark change made from the GUI.
  home-manager.users.briggs =
    { lib, ... }:
    {
      home.activation.dolphinNasPlace = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
        places="$HOME/.local/share/user-places.xbel"

        if [ ! -e "$places" ]; then
          $DRY_RUN_CMD mkdir -p "$HOME/.local/share"
          $DRY_RUN_CMD install -m 644 ${emptyPlaces} "$places"
        fi

        if ${pkgs.gnugrep}/bin/grep -q 'file:///mnt/nas' "$places"; then
          # Already bookmarked - leave the user's ordering and edits alone.
          :
        else
          # </xbel> is the closing tag on its own final line; drop it, append the
          # bookmark, put it back.
          new="$(mktemp)"
          ${pkgs.gnugrep}/bin/grep -v '</xbel>' "$places" > "$new"
          cat ${nasBookmark} >> "$new"
          echo '</xbel>' >> "$new"
          $DRY_RUN_CMD install -m 644 "$new" "$places"
          rm -f "$new"
        fi
      '';
    };
}
