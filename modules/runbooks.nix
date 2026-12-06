# modules/runbooks.nix
#
# Server side of the Stream Deck runbooks (/etc/nixos/runbooks.nix has the
# catalog and the trust story). On each server this adds:
#   - a `runbook` system user whose only authorized key is deckd's, forced to
#     the dispatcher below (`restrict`: no pty, no forwarding);
#   - the dispatcher: `list` prints this host's runbooks as JSON, `<name>` runs
#     that one script through sudo; anything else is refused;
#   - sudo rules letting `runbook` run exactly those script store paths as root.
# Inert until runbooks.nix has a deckdKey and this host has entries.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  catalog = import ../runbooks.nix;
  mine = catalog.hosts.${config.networking.hostName} or { };
  scripts = lib.mapAttrs (
    name: rb:
    pkgs.writeShellScript "runbook-${name}" ''
      set -o pipefail
      export PATH=${
        lib.makeBinPath [
          pkgs.coreutils
          pkgs.openssl
          config.systemd.package
        ]
      }:/run/current-system/sw/bin
      ${rb.command}
    ''
  ) mine;
  listJson = pkgs.writeText "runbooks.json" (
    builtins.toJSON (lib.mapAttrs (_: rb: { inherit (rb) label description; }) mine)
  );
  dispatcher = pkgs.writeShellScript "runbook-dispatch" ''
    set -u
    cmd="''${SSH_ORIGINAL_COMMAND:-}"
    case "$cmd" in
      list) exec ${pkgs.coreutils}/bin/cat ${listJson} ;;
    ${lib.concatStrings (
      lib.mapAttrsToList (name: s: ''
        ${name})
          ${pkgs.util-linux}/bin/logger -t runbook "deck runbook ${name} started"
          /run/wrappers/bin/sudo -n ${s} 2>&1
          rc=$?
          ${pkgs.util-linux}/bin/logger -t runbook "deck runbook ${name} exited $rc"
          exit $rc ;;
      '') scripts
    )}
      *) echo "unknown runbook: $cmd" >&2; exit 64 ;;
    esac
  '';
in
{
  config = lib.mkIf (catalog.deckdKey != null && mine != { }) {
    users.users.runbook = {
      isSystemUser = true;
      group = "runbook";
      useDefaultShell = true;
      description = "Stream Deck runbooks (forced command)";
      openssh.authorizedKeys.keys = [
        ''command="${dispatcher}",restrict ${catalog.deckdKey}''
      ];
    };
    users.groups.runbook = { };

    security.sudo.extraRules = [
      {
        users = [ "runbook" ];
        commands = lib.mapAttrsToList (_: s: {
          command = "${s}";
          options = [ "NOPASSWD" ];
        }) scripts;
      }
    ];
  };
}
