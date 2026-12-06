# Elasticsearch + Kibana, official images pinned to an exact version and run
# declaratively by podman. Deliberately NOT a hand-rolled Nix package: that's
# what made Wazuh break (commit bba5490, ai-docs/40-history.md).
#
# Passwords never enter the repo: elastic-secrets.service generates them on the
# box at first boot (/var/lib/elastic/*.env, root 0600), and
# elastic-kibana-password.service sets kibana_system's password through the API.
# The `elastic` superuser password is in /var/lib/elastic/elastic.env.
#
# Ports (LAN only, firewall below): 9200 Elasticsearch, 5601 Kibana.
# Bump: change `version`, check the release notes, deploy. Data in
# /var/lib/elastic/data survives.
{ pkgs, ... }:
let
  version = "9.5.7";
  esHeap = "3g"; # half-ish of the VM's 8 GB, the rest for Kibana + page cache
  dir = "/var/lib/elastic";
in
{
  virtualisation.podman.enable = true;
  virtualisation.oci-containers.backend = "podman";

  # Elasticsearch refuses to start below this.
  boot.kernel.sysctl."vm.max_map_count" = 262144;

  systemd.services.elastic-secrets = {
    description = "Generate Elastic passwords on first boot";
    wantedBy = [ "multi-user.target" ];
    before = [
      "podman-elasticsearch.service"
      "podman-kibana.service"
    ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.openssl pkgs.coreutils ];
    script = ''
      umask 077
      mkdir -p ${dir}/data
      chown 1000:0 ${dir}/data   # the image runs as uid 1000
      [ -f ${dir}/elastic.env ] || echo "ELASTIC_PASSWORD=$(openssl rand -hex 24)" > ${dir}/elastic.env
      [ -f ${dir}/kibana.env ] || echo "ELASTICSEARCH_PASSWORD=$(openssl rand -hex 24)" > ${dir}/kibana.env
      [ -f ${dir}/kibana-keys.env ] || {
        echo "XPACK_SECURITY_ENCRYPTIONKEY=$(openssl rand -hex 32)"
        echo "XPACK_ENCRYPTEDSAVEDOBJECTS_ENCRYPTIONKEY=$(openssl rand -hex 32)"
        echo "XPACK_REPORTING_ENCRYPTIONKEY=$(openssl rand -hex 32)"
      } > ${dir}/kibana-keys.env
    '';
  };

  virtualisation.oci-containers.containers = {
    elasticsearch = {
      image = "docker.elastic.co/elasticsearch/elasticsearch:${version}";
      environment = {
        "discovery.type" = "single-node";
        "xpack.security.enabled" = "true";
        # Plain HTTP on the LAN for now, with auth. TLS via mgmt's step-ca is
        # the follow-up (same as the other *.mgmt.lan services).
        "xpack.security.http.ssl.enabled" = "false";
        "ES_JAVA_OPTS" = "-Xms${esHeap} -Xmx${esHeap}";
      };
      environmentFiles = [ "${dir}/elastic.env" ];
      volumes = [ "${dir}/data:/usr/share/elasticsearch/data" ];
      extraOptions = [ "--network=host" ];
    };
    kibana = {
      image = "docker.elastic.co/kibana/kibana:${version}";
      dependsOn = [ "elasticsearch" ];
      environment = {
        ELASTICSEARCH_HOSTS = "http://127.0.0.1:9200";
        ELASTICSEARCH_USERNAME = "kibana_system";
        SERVER_HOST = "0.0.0.0";
        # Served to browsers as https://kibana.mgmt.lan by mgmt's nginx.
        SERVER_PUBLICBASEURL = "https://kibana.mgmt.lan";
      };
      environmentFiles = [
        "${dir}/kibana.env"
        "${dir}/kibana-keys.env"
      ];
      extraOptions = [ "--network=host" ];
    };
  };

  systemd.services.podman-elasticsearch = {
    requires = [ "elastic-secrets.service" ];
    after = [ "elastic-secrets.service" ];
  };
  systemd.services.podman-kibana = {
    requires = [ "elastic-secrets.service" ];
    after = [ "elastic-secrets.service" ];
  };

  # kibana_system's password lives only in the ES security index, so set it
  # from the generated file once ES answers. Idempotent.
  systemd.services.elastic-kibana-password = {
    description = "Set kibana_system's password in Elasticsearch";
    wantedBy = [ "multi-user.target" ];
    after = [ "podman-elasticsearch.service" ];
    requires = [ "podman-elasticsearch.service" ];
    before = [ "podman-kibana.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.curl pkgs.coreutils ];
    script = ''
      . ${dir}/elastic.env
      . ${dir}/kibana.env
      for _ in $(seq 120); do
        curl -fs -u "elastic:$ELASTIC_PASSWORD" http://127.0.0.1:9200/_cluster/health >/dev/null && break
        sleep 2
      done
      curl -fsS -u "elastic:$ELASTIC_PASSWORD" -H 'Content-Type: application/json' \
        -X POST http://127.0.0.1:9200/_security/user/kibana_system/_password \
        -d "{\"password\": \"$ELASTICSEARCH_PASSWORD\"}"
    '';
  };

  # Shadow-mode intake: every host's Alloy sends its journal here as OTLP (as
  # well as to Loki), and this collector writes it into Elasticsearch. Only this
  # box holds Elastic credentials (read from the generated env file), so the
  # fleet needs no Elastic secrets. Lands in the logs-generic.otel-default data
  # stream; in Kibana, Discover -> logs-*.
  services.opentelemetry-collector = {
    enable = true;
    package = pkgs.opentelemetry-collector-contrib;
    settings = {
      receivers.otlp.protocols.http.endpoint = "0.0.0.0:4318";
      processors.batch = { };
      exporters.elasticsearch = {
        endpoints = [ "http://127.0.0.1:9200" ];
        user = "elastic";
        password = "\${env:ELASTIC_PASSWORD}";
      };
      service.pipelines.logs = {
        receivers = [ "otlp" ];
        processors = [ "batch" ];
        exporters = [ "elasticsearch" ];
      };
    };
  };
  systemd.services.opentelemetry-collector = {
    after = [ "elastic-kibana-password.service" ];
    wants = [ "elastic-kibana-password.service" ];
    serviceConfig.EnvironmentFile = "${dir}/elastic.env";
  };

  networking.firewall.allowedTCPPorts = [
    9200
    5601
    4318 # OTLP/HTTP from the fleet's Alloy
  ];
}
