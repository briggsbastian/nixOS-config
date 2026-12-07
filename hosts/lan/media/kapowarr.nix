# Kapowarr — comic/manga download manager, Docker-based.
# Pairs with Kavita (already on this host) for a complete comics pipeline:
#   Kapowarr downloads/organizes → Kavita serves/reads.
# Library lives on the NAS under /mnt/media/Media/Comics; downloads are staged
# in a local temp dir so the NAS only sees the final renamed files.
{ config, pkgs, ... }:

{
  virtualisation.docker.enable = true;
  virtualisation.oci-containers.backend = "docker";

  virtualisation.oci-containers.containers.kapowarr = {
    image = "mrcas/kapowarr:latest";
    ports = [ "5656:5656" ];
    volumes = [
      "kapowarr-db:/app/db"
      "/var/lib/kapowarr/temp_downloads:/app/temp_downloads"
      "/mnt/media/Media/Comics:/comics"
    ];
    environment = {
      PUID = "1000";
      PGID = "100";
      TZ = "America/Los_Angeles";
    };
  };

  # Kapowarr must wait for the NAS mount before it can see the Comics folder.
  systemd.services."docker-kapowarr".unitConfig.RequiresMountsFor = [ "/mnt/media" ];
  systemd.services."docker-kapowarr".after = [ "mnt-media.automount" ];

  # Local temp download dir (write-hot, stays off NFS).
  systemd.tmpfiles.rules = [
    "d /var/lib/kapowarr/temp_downloads 0755 media users -"
  ];

  # Mounting /comics is not enough: Kapowarr keeps its root folders in its own
  # SQLite DB and starts with none, so the library would otherwise be a manual
  # "Settings -> Media Management -> Add root folder" step in the web UI. Register
  # it through the API instead. Idempotent: only POSTs when /comics/ is missing.
  # (The download folder needs no equivalent - Kapowarr's default already is
  # /app/temp_downloads, the bind mount above.)
  systemd.services.kapowarr-root-folder = {
    description = "Register /comics as a Kapowarr root folder";
    after = [ "docker-kapowarr.service" ];
    requires = [ "docker-kapowarr.service" ];
    wantedBy = [ "docker-kapowarr.service" ];
    path = [ config.virtualisation.docker.package pkgs.curl pkgs.jq ];
    serviceConfig.Type = "oneshot";
    script = ''
      api=http://127.0.0.1:5656/api/rootfolder

      # The API key is generated on first start and lives only in the DB.
      for _ in $(seq 60); do
        key=$(docker exec kapowarr python3 -c \
          "import sqlite3; print(sqlite3.connect('/app/db/Kapowarr.db').execute(\"SELECT value FROM config WHERE key = 'api_key'\").fetchone()[0])" \
          2>/dev/null) && curl -fs "$api?api_key=$key" >/dev/null && break
        sleep 2
      done

      if curl -fs "$api?api_key=$key" | jq -e '.result | any(.folder == "/comics/")' >/dev/null; then
        echo "/comics already registered"
      else
        curl -fsS -X POST -H 'Content-Type: application/json' \
          -d '{"folder": "/comics"}' "$api?api_key=$key"
      fi
    '';
  };

  # Firewall: Kapowarr listens on 5656.
  networking.firewall.allowedTCPPorts = [ 5656 ];
}
