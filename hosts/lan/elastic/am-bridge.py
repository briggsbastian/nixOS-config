"""Forward active Kibana alerts to Alertmanager.

Kibana's Basic license has no webhook connector, but every stack rule writes
its alerts to the .alerts-stack.alerts-default index ("alerts as data"). This
reads the active ones every 30 s and posts them to Alertmanager's v2 API with
a short endsAt, so they stay up while active and resolve on their own when
Kibana stops reporting them. Labelled source="elastic".
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


STATUS = {"ok": False, "error": "starting"}


def es_get(path, body=None):
    req = urllib.request.Request(
        f"{ES}{path}", data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": AUTH, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def compute_status():
    """Cluster health + newest log per host: a host whose newest document is
    old has a broken shipper, which is how things here break silently."""
    health = es_get("/_cluster/health")
    aggs = es_get("/logs-*/_search", {
        "size": 0, "query": {"range": {"@timestamp": {"gte": "now-24h"}}},
        "aggs": {"h": {"terms": {"field": "attributes.host", "size": 50},
                       "aggs": {"newest": {"max": {"field": "@timestamp"}}}}}})
    now = time.time()
    hosts = {}
    for b in aggs["aggregations"]["h"]["buckets"]:
        newest = (b["newest"].get("value") or 0) / 1000
        hosts[b["key"]] = {"age_s": int(now - newest) if newest else None, "docs_24h": b["doc_count"]}
    return {"ok": True, "cluster": health.get("status"), "hosts": hosts,
            "active_alerts": STATUS.get("active_alerts", 0), "checked": int(now)}


class Status(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(STATUS).encode()
        self.send_response(200 if self.path == "/status" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def get(d, dotted):
    if dotted in d:
        return d[dotted]
    for part in dotted.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


def main():
    port = int(os.environ.get("STATUS_PORT", "9201"))
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", port), Status).serve_forever,
                     daemon=True).start()
    while True:
        try:
            st = compute_status()
            STATUS.clear()
            STATUS.update(st)
        except Exception as e:
            STATUS.clear()
            STATUS.update({"ok": False, "error": str(e)[:200], "checked": int(time.time())})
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
            STATUS["active_alerts"] = len(out)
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
