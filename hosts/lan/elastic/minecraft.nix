# hosts/lan/elastic/minecraft.nix
#
# mc-watch (mc-watch.py): Minecraft security alerting. hacktop's server logs
# and cloud1's connection logs are already in Elastic; this joins them up
# (who logged in, from which real address, where in the world) and alerts on
# anything that isn't the known players: ntfy topic `minecraft`, Alertmanager
# (deck Health page + homelab-alerts), and :9202/status for the deck's
# "MC watch" page. Events land in the homelab-minecraft index (Kibana:
# "Minecraft" dashboard).
{ pkgs, ... }:
let
  # The players who belong here (name -> UUID; not secret: both are public on
  # Mojang's API). Anyone else joining is a critical alert, because the server
  # runs without a whitelist (evolution2.nix: white-list = false).
  knownPlayers = {
    br1gg_s = "525337e6-f77e-413a-8e56-c7d81899a5f5";
  };
  config' = pkgs.writeText "mc-watch.json" (
    builtins.toJSON {
      inherit knownPlayers;
      tunnelIp = "10.100.0.1"; # cloud1's end of wg-mc: what hacktop sees for internet players
      ntfyUrl = "https://ntfy.mgmt.lan/";
      ntfyTopic = "minecraft";
      alertmanagerUrl = "https://alerts.mgmt.lan/api/v2/alerts";
      dashboardUrl = "https://kibana.mgmt.lan/app/dashboards#/view/minecraft";
      port = 9202;
      interval = 5;
    }
  );
in
{
  systemd.services.mc-watch = {
    description = "Minecraft join/login/scan alerting (reads Elastic, serves :9202/status)";
    wantedBy = [ "multi-user.target" ];
    after = [ "podman-elasticsearch.service" ];
    environment = {
      MC_WATCH_CONFIG = "${config'}";
      ROOT_CA = "${../../../modules/certs/mgmt-root.crt}";
    };
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./mc-watch.py}";
      EnvironmentFile = "/var/lib/elastic/elastic.env";
      StateDirectory = "mc-watch";
      Restart = "always";
      RestartSec = 10;
      DynamicUser = true;
    };
  };
  networking.firewall.allowedTCPPorts = [ 9202 ]; # read-only status for the deck
}
