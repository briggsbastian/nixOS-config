# Landing page at https://mgmt.lan — single pane of glass for the fleet.
# Replaces the Homepage dashboard and Launchpad orbit page.
# Serves static HTML/CSS/JS; all data is fetched client-side via nginx-proxied
# APIs to Prometheus (:9090), Alertmanager (:9093) and NZBGet on media.
{ config, lib, ... }:

let
  nzbget = "http://192.168.1.189:6789";

  # One read-only NZBGet JSON-RPC method, exposed at /api/nzbget/<method>.
  # NZBGet has no read-only account (its "restricted" user can still pause and
  # delete), so the restriction lives here instead: exact-match locations for
  # the two methods the page needs, GET only. Credentials are added by nginx
  # and never reach the browser.
  nzbgetMethod = method: {
    proxyPass = "${nzbget}/jsonrpc/${method}";
    extraConfig = ''
      limit_except GET { deny all; }
      include ${config.sops.templates."nginx-nzbget-auth".path};
    '';
  };

  # Game-server start/stop on hacktop (hosts/lan/hacktop/game-control.nix,
  # which has the full security model). No login, by choice: anyone on the
  # LAN may use it, nobody else. GET for status, POST for actions, nothing
  # else - which also refuses the CORS preflight a cross-site page would
  # need to send the X-Alcove-Action header the daemon requires.
  gameControl = "http://192.168.1.26:8765";
  lanOnly = ''
    allow 192.168.1.0/24;
    deny all;
    proxy_connect_timeout 3s;
    proxy_read_timeout 15s;
  '';
in
{
  services.nginx.virtualHosts."mgmt.lan" = {
    default = true;
    forceSSL = true;
    enableACME = true;
    root = ./landing-page/site;
    # Proxy Prometheus and Alertmanager APIs so the page can fetch them
    # over HTTPS from the same origin (no mixed-content or CORS issues).
    locations."/api/prometheus/" = {
      proxyPass = "http://127.0.0.1:9090/";
      proxyWebsockets = true;
    };
    locations."/api/alertmanager/" = {
      proxyPass = "http://127.0.0.1:9093/";
      proxyWebsockets = true;
    };
    locations."= /api/nzbget/status" = nzbgetMethod "status";
    locations."= /api/nzbget/listgroups" = nzbgetMethod "listgroups";

    locations."= /api/games/status" = {
      proxyPass = "${gameControl}/status";
      extraConfig = lanOnly + ''
        limit_except GET { deny all; }
      '';
    };
    locations."~ ^/api/games/(up|down)/([a-z0-9]+)$" = {
      proxyPass = "${gameControl}/$1/$2";
      extraConfig = lanOnly + ''
        limit_except POST { deny all; }
      '';
    };
    # Live console: GET reads the current run's output, POST sends one
    # command (as server admin - LAN-only, logged with the sender's IP on
    # hacktop). OPTIONS stays refused, so the header check still holds.
    locations."~ ^/api/games/console/([a-z0-9]+)$" = {
      proxyPass = "${gameControl}/console/$1$is_args$args";
      extraConfig = lanOnly + ''
        limit_except GET POST { deny all; }
      '';
    };
  };

  # base64("user:password") of NZBGet's ControlUsername/ControlPassword, as
  # set in /var/lib/nzbget/nzbget.conf on media. Rotate both together.
  sops.secrets.nzbget_basic_auth.sopsFile = ../../../../secrets/mgmt.yaml;
  sops.templates."nginx-nzbget-auth" = {
    content = ''
      proxy_set_header Authorization "Basic ${config.sops.placeholder.nzbget_basic_auth}";
    '';
    owner = "nginx";
  };

  # Retire the old Homepage proxy — mgmt.lan is now served by this module.
  # home.mgmt.lan is removed from nginx.nix.
  services.homepage-dashboard.enable = lib.mkForce false;
}
