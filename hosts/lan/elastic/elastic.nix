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
{ lib, pkgs, ... }:
let
  version = "9.5.7";
  esHeap = "3g"; # half-ish of the VM's 8 GB, the rest for Kibana + page cache
  dir = "/var/lib/elastic";
  rules = import ./kibana-rules.nix { inherit lib; };
  # IP -> name table for Suricata alerts, from the same host list Colmena and
  # Prometheus use, plus the boxes that aren't NixOS hosts.
  fleetHosts = import ../../../fleet-hosts.nix;
  hostTable =
    lib.mapAttrsToList (name: h: { inherit name; ip = h.ip; role = "fleet"; }) fleetHosts
    ++ [
      { name = "playground"; ip = "192.168.1.217"; role = "proxmox"; }
      { name = "nas"; ip = "192.168.1.213"; role = "nas"; }
      { name = "desktop"; ip = "192.168.1.107"; role = "workstation"; }
      { name = "gateway"; ip = "192.168.1.1"; role = "router"; }
    ];
  hostsBulk = pkgs.writeText "homelab-hosts.ndjson" (
    lib.concatMapStrings (h: ''
      {"index":{"_index":"homelab-hosts","_id":"${h.ip}"}}
      ${builtins.toJSON h}
    '') hostTable
  );
  # Index the fields the enrich pipeline adds; the otel mapping ignores
  # unknown fields, so without this they're stored but not searchable/chartable.
  extraMappings = builtins.toJSON {
    properties = {
      src_host.properties = { name.type = "keyword"; role.type = "keyword"; ip.type = "keyword"; };
      dest_host.properties = { name.type = "keyword"; role.type = "keyword"; ip.type = "keyword"; };
      suricata.properties = {
        event_type.type = "keyword";
        src_ip.type = "keyword";
        dest_ip.type = "keyword";
        dest_port.type = "long";
        proto.type = "keyword";
        alert.properties = {
          signature.type = "keyword";
          category.type = "keyword";
          severity.type = "long";
        };
      };
    };
  };
  # Every log line passes through this (final_pipeline via logs@custom), so it
  # bails out immediately for anything that isn't Suricata.
  enrichPipeline = pkgs.writeText "homelab-logs.json" (builtins.toJSON {
    description = "Suricata: parse eve.json, add host names for src/dest IP";
    processors = [
      { json = { field = "body.text"; target_field = "suricata"; "if" = "ctx.attributes?.job == 'suricata'"; ignore_failure = true; }; }
      { enrich = { policy_name = "homelab-hosts"; field = "suricata.src_ip"; target_field = "src_host"; "if" = "ctx.suricata?.src_ip != null"; ignore_missing = true; }; }
      { enrich = { policy_name = "homelab-hosts"; field = "suricata.dest_ip"; target_field = "dest_host"; "if" = "ctx.suricata?.dest_ip != null"; ignore_missing = true; }; }
    ];
  });
  rulesDir = pkgs.linkFarm "kibana-rules" (
    map (r: {
      name = "${r.id}.json";
      path = pkgs.writeText "${r.id}.json" (builtins.toJSON r.body);
    }) rules
  );
  rootCa = ../../../modules/certs/mgmt-root.crt;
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
      # OTLP/HTTP over TLS only (step-ca cert for elastic.mgmt.lan). The plain
      # :4318 listener was closed 2026-12-06 once every agent had moved.
      receivers."otlp/tls".protocols.http = {
        endpoint = "0.0.0.0:4319";
        tls = {
          cert_file = "\${env:CREDENTIALS_DIRECTORY}/cert.pem";
          key_file = "\${env:CREDENTIALS_DIRECTORY}/key.pem";
        };
      };
      processors.batch = { };
      exporters.elasticsearch = {
        endpoints = [ "http://127.0.0.1:9200" ];
        user = "elastic";
        password = "\${env:ELASTIC_PASSWORD}";
      };
      service.pipelines.logs = {
        receivers = [ "otlp/tls" ];
        processors = [ "batch" ];
        exporters = [ "elasticsearch" ];
      };
    };
  };
  systemd.services.opentelemetry-collector = {
    after = [
      "elastic-kibana-password.service"
      "acme-elastic.mgmt.lan.service"
    ];
    wants = [
      "elastic-kibana-password.service"
      "acme-elastic.mgmt.lan.service"
    ];
    serviceConfig.EnvironmentFile = "${dir}/elastic.env";
    # The collector runs as a DynamicUser, so it gets the cert as credentials.
    serviceConfig.LoadCredential = [
      "cert.pem:/var/lib/acme/elastic.mgmt.lan/fullchain.pem"
      "key.pem:/var/lib/acme/elastic.mgmt.lan/key.pem"
    ];
  };

  # TLS cert for the OTLP intake, from mgmt's step-ca (ACME defaults come from
  # internal-ca.nix). HTTP-01 on :80; step-ca reaches this box by name through
  # the /etc/hosts pin siem-lite puts on every agent (mgmt included).
  security.acme.certs."elastic.mgmt.lan" = {
    listenHTTP = ":80";
    reloadServices = [ "opentelemetry-collector.service" ];
  };

  # Upsert every rule in kibana-rules.nix.
  systemd.services.elastic-kibana-rules = {
    description = "Provision Kibana alert rules";
    wantedBy = [ "multi-user.target" ];
    after = [ "podman-kibana.service" ];
    requires = [ "podman-kibana.service" ];
    restartTriggers = [ rulesDir ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.curl pkgs.jq pkgs.coreutils ];
    script = ''
      . ${dir}/elastic.env
      k=http://127.0.0.1:5601
      api() { curl -sS -u "elastic:$ELASTIC_PASSWORD" -H 'kbn-xsrf: true' -H 'Content-Type: application/json' -o /tmp/r -w '%{http_code}' "$@"; }
      for _ in $(seq 90); do
        [ "$(api $k/api/status)" = 200 ] && jq -e '.status.overall.level == "available"' /tmp/r >/dev/null && break
        sleep 4
      done

      # Single node: no replica can ever be placed, which leaves every index
      # (and the cluster) yellow. Zero replicas, for new and existing indices.
      e() { curl -sS -u "elastic:$ELASTIC_PASSWORD" -H 'Content-Type: application/json' "$@"; echo; }
      # Host table + enrich policy (re-executed each deploy so edits land),
      # then the pipeline, then logs@custom ties it all in.
      e -X PUT http://127.0.0.1:9200/homelab-hosts \
        -d '{"mappings":{"properties":{"ip":{"type":"keyword"},"name":{"type":"keyword"},"role":{"type":"keyword"}}},"settings":{"number_of_replicas":0}}' || true
      curl -fsS -u "elastic:$ELASTIC_PASSWORD" -H 'Content-Type: application/x-ndjson' \
        -X POST 'http://127.0.0.1:9200/_bulk?refresh=true' --data-binary @${hostsBulk} \
        | jq -c '{bulk_errors: .errors, items: (.items | length), first_error: ([.items[] | .index.error // empty][0])}'
      e -X PUT http://127.0.0.1:9200/_enrich/policy/homelab-hosts \
        -d '{"match":{"indices":"homelab-hosts","match_field":"ip","enrich_fields":["name","role"]}}' || true
      e -X POST http://127.0.0.1:9200/_enrich/policy/homelab-hosts/_execute
      e -X PUT http://127.0.0.1:9200/_ingest/pipeline/homelab-logs -d @${enrichPipeline}
      # Retention: roll over daily, delete each daily index 30 days after its
      # rollover, so logs are kept ~30-31 days. (Elastic's built-in "logs"
      # policy rolls over at 30d and never deletes.)
      e -X PUT http://127.0.0.1:9200/_ilm/policy/homelab-logs-30d -d '{
        "policy": {"phases": {
          "hot":    {"actions": {"rollover": {"max_age": "1d", "max_primary_shard_size": "10gb"}}},
          "delete": {"min_age": "30d", "actions": {"delete": {}}}
        }}}'
      e -X PUT http://127.0.0.1:9200/_component_template/logs@custom \
        -d '{"template":{"mappings":${extraMappings},"settings":{"index":{"number_of_replicas":0,"final_pipeline":"homelab-logs","lifecycle":{"name":"homelab-logs-30d"}}}}}'
      e -X PUT 'http://127.0.0.1:9200/logs-*/_mapping' -d '${extraMappings}'
      # The current backing indices only see template changes at rollover.
      e -X PUT 'http://127.0.0.1:9200/logs-*/_settings' \
        -d '{"index":{"final_pipeline":"homelab-logs","lifecycle":{"name":"homelab-logs-30d"}}}'
      e -X PUT 'http://127.0.0.1:9200/_all/_settings?expand_wildcards=all' \
        -d '{"index":{"number_of_replicas":0}}'

      # Discover: open on the Homelab logs view with real columns instead of
      # one summary blob per doc. (The public settings API is disabled in 9.x.)
      c=$(api -X POST "$k/internal/kibana/settings" -H 'x-elastic-internal-origin: kibana' \
        -d '{"changes":{"defaultIndex":"homelab-logs","defaultColumns":["attributes.host","attributes.unit","attributes.level","body.text"]}}')
      echo "kibana settings: HTTP $c"

      # Dashboards as code (kibana/*.ndjson, generated by kibana/gen-*.py).
      for nd in ${./kibana}/*.ndjson; do
        c=$(curl -sS -u "elastic:$ELASTIC_PASSWORD" -H 'kbn-xsrf: true' -o /tmp/r -w '%{http_code}' \
          -X POST "$k/api/saved_objects/_import?overwrite=true" -F "file=@$nd")
        echo "import $(basename "$nd"): HTTP $c $(jq -c '{success, successCount}' /tmp/r)"
      done

      for f in ${rulesDir}/*.json; do
        id=$(basename "$f" .json)
        c=$(api -X POST "$k/api/alerting/rule/$id" -d @"$f")
        if [ "$c" = 409 ]; then
          c=$(api -X PUT "$k/api/alerting/rule/$id" -d "$(jq '{name, tags, schedule, params, actions}' "$f")")
        fi
        echo "rule $id: HTTP $c"; [ "''${c#2}" != "$c" ] || { cat /tmp/r; echo; }
      done
    '';
  };

  # Claude's working access (approved by the user 2026-12-06): a scoped role +
  # API key. No superuser, no security/user management, no index deletion.
  # The key is minted once into /var/lib/elastic-claude/api-key (group users,
  # 0640, so the deploy user can read it for the one-time copy to the desktop).
  # The role is re-applied on every deploy. To revoke: invalidate the key
  # (POST /_security/api_key/_invalidate {"name":"claude-operator"}) and delete
  # the file; to rotate, just delete the file and redeploy.
  systemd.services.elastic-claude-access = {
    description = "Scoped Elastic/Kibana API key for Claude";
    wantedBy = [ "multi-user.target" ];
    after = [ "elastic-kibana-password.service" ];
    requires = [ "elastic-kibana-password.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      StateDirectory = "elastic-claude";
      StateDirectoryMode = "0750";
      Group = "users";
    };
    path = [ pkgs.curl pkgs.jq pkgs.coreutils ];
    script = ''
      . ${dir}/elastic.env
      es() { curl -fsS -u "elastic:$ELASTIC_PASSWORD" -H 'Content-Type: application/json' "$@"; }
      role='{
        "cluster": ["monitor", "manage_index_templates", "manage_ilm", "manage_pipeline", "read_ilm"],
        "indices": [
          {"names": ["logs-*", ".alerts-*", "homelab-*"],
           "privileges": ["read", "view_index_metadata", "monitor"]}
        ],
        "applications": [
          {"application": "kibana-.kibana", "privileges": ["all"], "resources": ["space:default"]}
        ]
      }'
      es -X PUT http://127.0.0.1:9200/_security/role/claude_operator -d "$role"; echo
      k=/var/lib/elastic-claude/api-key
      if [ ! -s "$k" ]; then
        es -X POST http://127.0.0.1:9200/_security/api_key \
          -d "{\"name\": \"claude-operator\", \"role_descriptors\": {\"claude_operator\": $role}}" \
          | jq -r .encoded > "$k.tmp"
        mv "$k.tmp" "$k"
        echo "minted a new claude-operator API key"
      fi
      chgrp users "$k"; chmod 0640 "$k"
    '';
  };

  # Kibana alerts -> mgmt's Alertmanager (see am-bridge.py for why a bridge).
  systemd.services.kibana-am-bridge = {
    description = "Forward active Kibana alerts to Alertmanager; serve :9201/status";
    wantedBy = [ "multi-user.target" ];
    after = [ "podman-elasticsearch.service" ];
    environment.ROOT_CA = "${rootCa}";
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./am-bridge.py}";
      EnvironmentFile = "${dir}/elastic.env";
      Restart = "always";
      RestartSec = 10;
      DynamicUser = true;
    };
  };

  # Prints one recent log document (fields only) to the journal, so the field
  # names the collector produces can be read without the password.
  systemd.services.elastic-sample-doc = {
    description = "Print a sample shipped log document (field names)";
    wantedBy = [ "multi-user.target" ];
    after = [ "opentelemetry-collector.service" ];
    serviceConfig.Type = "oneshot";
    path = [ pkgs.curl pkgs.jq ];
    script = ''
      . ${dir}/elastic.env
      curl -fsS -u "elastic:$ELASTIC_PASSWORD" -H 'Content-Type: application/json' \
        'http://127.0.0.1:9200/logs-*/_search?size=1' \
        -d '{"sort":[{"@timestamp":"desc"}],"query":{"exists":{"field":"attributes.unit"}}}' \
        | jq -c '.hits.hits[0]._source | (.body |= (tostring | .[0:80]))'
      echo "== who logs the deck test string (last 30 min, per host/unit)"
      curl -fsS -u "elastic:$ELASTIC_PASSWORD" -H 'Content-Type: application/json' \
        'http://127.0.0.1:9200/logs-*/_search?size=0' \
        -d '{"query":{"bool":{"must":[{"match_phrase":{"body.text":"DECK-ALERT-TEST"}},{"range":{"@timestamp":{"gte":"now-30m"}}}]}},"aggs":{"h":{"terms":{"field":"attributes.host"},"aggs":{"u":{"terms":{"field":"attributes.unit"}}}}}}' \
        | jq -c '.aggregations.h.buckets[] | {host: .key, units: [.u.buckets[] | {(.key): .doc_count}]}'
      curl -fsS -u "elastic:$ELASTIC_PASSWORD" 'http://127.0.0.1:9200/_cat/indices/*logs*?h=index,docs.count'
    '';
  };

  networking.firewall.allowedTCPPorts = [
    9200
    5601
    4319 # OTLP/HTTP over TLS from the fleet's Alloy
    80 # ACME HTTP-01 for elastic.mgmt.lan
    9201 # am-bridge read-only status (Stream Deck "Elastic" key)
  ];
}
