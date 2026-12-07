# hosts/workstation/desktop/mc-claude.nix
#
# Talk to Claude Code from Minecraft chat: type `@claude <message>` on
# hacktop's server and the reply comes back as a private tellraw.
#
# HOW IT GETS IN AND OUT
#
# Nothing on hacktop or mgmt is specific to this. The bridge uses the
# launchpad's game-control API through mgmt's nginx
# (hosts/lan/mgmt/modules/landing-page.nix): GET /api/games/console/<alias>
# to read chat, POST the same path to send `tellraw`. That API is LAN-only
# and needs the X-Alcove-Action header, which the script sends.
#
# WHAT CLAUDE CAN DO
#
# It runs as briggs with briggs's own Claude Code login, in ~/Code with
# /etc/nixos added. There is no one to answer a permission prompt from
# inside Minecraft, so:
#   - edits are auto-accepted (--permission-mode acceptEdits)
#   - Bash is allowed, minus a deny list (git push, colmena, nixos-rebuild,
#     sudo, systemd-run, ssh, scp)
#   - the appended system prompt says: never deploy, never touch /etc/nixos's
#     checkout directly, work in a `git worktree` on an mc/* branch.
#   - one sanctioned live action: `arr` (mc-claude/arr.py) requests movies
#     and shows through arr-request on media (hosts/lan/media/arr-request.nix),
#     which can search/add/report but never delete. The Radarr/Sonarr keys
#     stay on media.
# The deny list is BEST EFFORT: `bash -c "git push"` or a script that pushes
# gets past a prefix pattern. Accepted for now (2026-11-30, the user is the
# only player and security was deliberately postponed). Hardening later
# means a sandbox (bwrap/systemd-run --user with a read-only /etc/nixos and
# no ~/.ssh), not more patterns.
#
# WHO CAN USE IT
#
# Only `players` below, by the name chat shows. An entry is "name" or
# "chatname=account" - a nickname (<briggs> in chat) has to map back to the
# real account (br1gg_s), because tellraw only finds players by account name.
# hacktop's packs run with the whitelist OFF, so this list is the only thing between a stranger on the
# server and a shell on desktop. Keep it to your own accounts.
#
# Toggle: systemctl --user stop mc-claude  (or start). Logs: journalctl
# --user -u mc-claude. Full text of every reply: ~/.local/state/mc-claude/.
{ pkgs, ... }:

let
  user = "briggs";
  arr = pkgs.writeShellScriptBin "arr" ''
    exec ${pkgs.python3}/bin/python3 -I ${./mc-claude/arr.py} "$@"
  '';
  players = [
    "br1gg_s"
    "briggs=br1gg_s"
  ];
in
{
  systemd.user.services.mc-claude = {
    description = "Claude Code bridge for Minecraft chat on hacktop";
    wantedBy = [ "default.target" ];
    after = [ "network-online.target" ];
    unitConfig.ConditionUser = user;
    # Claude's Bash tool needs the user's ordinary tools (git, nix, rg ...),
    # and the claude binary itself lives in the per-user profile.
    path = [
      arr
      "/etc/profiles/per-user/${user}"
      "/run/current-system/sw"
      "/run/wrappers"
    ];
    environment = {
      MC_CLAUDE_MGMT = "https://mgmt.lan";
      MC_CLAUDE_PLAYERS = builtins.concatStringsSep " " players;
      MC_CLAUDE_WORKDIR = "%h/Code";
      MC_CLAUDE_ADD_DIRS = "/etc/nixos";
      MC_CLAUDE_STATE = "%h/.local/state/mc-claude";
      # internal-ca.nix puts mgmt's step-ca root in this bundle.
      SSL_CERT_FILE = "/etc/ssl/certs/ca-certificates.crt";
    };
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./mc-claude/mc_claude.py}";
      Restart = "always";
      RestartSec = 10;
      # A running turn is in its own process group; take it down with us.
      KillMode = "control-group";
    };
  };
}
