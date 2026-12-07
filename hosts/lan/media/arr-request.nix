# hosts/lan/media/arr-request.nix
#
# arr-request (arr-request/arr_request.py): "request a movie / show" without
# handing out Radarr/Sonarr's admin API keys. Search, add (house quality
# profile + root folder, then search), status and the download queue; nothing
# can delete or change existing items, and adds are capped per day.
#
# Caller: the desktop's `arr` command (hosts/workstation/desktop/mc-claude.nix),
# which the Minecraft chat bridge uses. Only the desktop can reach the port.
{ config, pkgs, ... }:
let
  port = 9421;
  desktop = "192.168.1.107";
in
{
  systemd.services.arr-request = {
    description = "Narrow request API in front of Radarr/Sonarr";
    wantedBy = [ "multi-user.target" ];
    after = [
      "network-online.target"
      "radarr.service"
      "sonarr.service"
    ];
    wants = [ "network-online.target" ];
    environment.ARR_REQUEST_PORT = toString port;
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./arr-request/arr_request.py}";
      DynamicUser = true;
      LoadCredential = [
        "radarr_api_key:${config.sops.secrets.radarr_api_key.path}"
        "sonarr_api_key:${config.sops.secrets.sonarr_api_key.path}"
      ];
      Restart = "always";
      RestartSec = 5;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
    };
  };

  networking.firewall.extraInputRules = ''
    ip saddr ${desktop} tcp dport ${toString port} accept
  '';
}
