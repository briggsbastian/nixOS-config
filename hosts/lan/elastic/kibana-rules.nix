# Kibana alert rules, provisioned by elastic-kibana-rules.service (idempotent
# upsert through the Kibana API on every deploy). Ported from mgmt's Loki
# rules (modules/siem-lite.nix, suricata.nix) for the shadow period.
#
# They reach Alertmanager through am-bridge.py, so they reach ntfy and the
# Stream Deck's Health page exactly like the Loki ones, labelled
# source="elastic" so the two stacks can be compared side by side.
#
# Fields (from elastic-sample-doc.service): attributes.host / .unit / .job,
# log text in body.text. Data stream logs-generic.otel-default.
{ lib }:
let
  phrase = f: q: { match_phrase.${f} = q; };
  term = f: v: { term.${f} = v; };
  rule = id: name: severity: summary: windowMin: threshold: must: mustNot: {
    inherit id;
    body = {
      inherit name;
      rule_type_id = ".es-query";
      consumer = "stackAlerts";
      schedule.interval = "1m";
      tags = [ "homelab" "ported-from-loki" ];
      params = {
        searchType = "esQuery";
        index = [ "logs-*" ];
        timeField = "@timestamp";
        esQuery = builtins.toJSON {
          query.bool = {
            inherit must;
            must_not = mustNot;
          };
        };
        size = 0;
        timeWindowSize = windowMin;
        timeWindowUnit = "m";
        threshold = [ threshold ];
        thresholdComparator = ">";
        groupBy = "top";
        termField = "attributes.host";
        termSize = 10;
        excludeHitsFromPreviousRun = false;
      };
      # No connector actions: the Basic license has no webhook. Active alerts
      # are forwarded to Alertmanager by am-bridge.py instead.
      actions = [ ];
    };
  };
in
[
  (rule "ssh-brute-force" "SSHBruteForce" "warning" "Repeated SSH auth failures" 5 10
    [ (term "attributes.unit" "sshd.service") (phrase "body.text" "Failed password") ]
    [ ])
  (rule "sudo-failure" "SudoFailure" "warning" "Multiple failed sudo attempts" 10 3
    [ (phrase "body.text" "sudo:") (phrase "body.text" "authentication failure") ]
    [ (term "attributes.unit" "loki.service") ])
  (rule "unit-crash-looping" "SystemdUnitCrashLooping" "warning" "A unit is crash-looping" 15 5
    [ (term "attributes.unit" "init.scope") (phrase "body.text" "Failed with result") ]
    [ ])
  # Pipeline test: fires only on a magic log line, which mgmt's
  # "Fire test alert" runbook writes. Resolves by itself ~5 min later.
  (rule "deck-alert-test" "DeckAlertTest" "warning" "Test alert from the Stream Deck" 5 0
    # Pinned to mgmt, where the runbook writes it: the Elastic VM logs the rule
    # definition (provisioning service, Kibana), magic string included, and the
    # rule fired on its own config twice before this.
    [ (term "attributes.host" "mgmt") (phrase "body.text" "DECK-ALERT-TEST") ]
    [ ])
  (rule "suricata-alert" "SuricataAlert" "warning" "Suricata IDS alert" 5 0
    [ (term "attributes.job" "suricata") (phrase "body.text" "\"event_type\":\"alert\"") ]
    [ (phrase "body.text" "ET INFO") (phrase "body.text" "Generic Protocol Command Decode") ])
]
