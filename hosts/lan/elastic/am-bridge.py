"""Forward active Kibana alerts to Alertmanager.

Kibana's Basic license has no webhook connector, but every stack rule writes
its alerts to the .alerts-stack.alerts-default index ("alerts as data"). This
reads the active ones every 30 s and posts them to Alertmanager's v2 API with
a short endsAt, so they stay up while active and resolve on their own when
Kibana stops reporting them. Labelled source="elastic".
"""

import json
import os
import ssl
import sys
import time
import urllib.request
from base64 import b64encode
from datetime import datetime, timedelta, timezone

ES = "http://127.0.0.1:9200"
AM = os.environ.get("AM_URL", "https://alerts.mgmt.lan/api/v2/alerts")
AUTH = "Basic " + b64encode(f"elastic:{os.environ['ELASTIC_PASSWORD']}".encode()).decode()
CTX = ssl.create_default_context(cafile=os.environ["ROOT_CA"])


def es_active():
    q = {"size": 200, "query": {"bool": {"filter": [
        {"term": {"kibana.alert.status": "active"}},
        {"term": {"kibana.alert.rule.tags": "homelab"}},
    ]}}}
    req = urllib.request.Request(
        f"{ES}/.alerts-stack.alerts-default/_search", data=json.dumps(q).encode(),
        headers={"Authorization": AUTH, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return [h["_source"] for h in json.load(r)["hits"]["hits"]]
    except urllib.error.HTTPError as e:
        if e.code == 404:  # no rule has ever fired yet: the index doesn't exist
            return []
        raise


def get(d, dotted):
    if dotted in d:
        return d[dotted]
    for part in dotted.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


def main():
    while True:
        try:
            ends = (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()
            out = []
            for a in es_active():
                host = get(a, "kibana.alert.instance.id") or "?"
                out.append({
                    "labels": {"alertname": get(a, "kibana.alert.rule.name") or "KibanaRule",
                               "severity": "warning", "instance": host, "host": host,
                               "source": "elastic"},
                    "annotations": {"summary": f"{get(a, 'kibana.alert.rule.name')} on {host} (Elastic)",
                                    "description": get(a, "kibana.alert.reason") or ""},
                    "endsAt": ends,
                })
            if out:
                req = urllib.request.Request(AM, data=json.dumps(out).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10, context=CTX).read()
                print(f"forwarded {len(out)} alert(s): {[o['labels']['alertname'] + '@' + o['labels']['host'] for o in out]}", flush=True)
        except Exception as e:  # keep going; the journal shows why
            print(f"error: {e}", file=sys.stderr, flush=True)
        time.sleep(30)


if __name__ == "__main__":
    main()
