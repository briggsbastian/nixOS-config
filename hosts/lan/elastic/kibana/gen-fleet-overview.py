"""Generate fleet-overview.ndjson: a data view + Lens panels + dashboard.

Run:  python3 gen-fleet-overview.py > fleet-overview.ndjson
The ndjson is what elastic-kibana-rules.service imports (overwrite) on every
deploy, so edit this generator, regenerate, commit both.
"""
import json

DV = "homelab-logs"            # data view id
ERRORS = 'attributes.level : ("error" or "crit" or "alert" or "emerg")'
SURICATA = 'attributes.job : "suricata"'


def col_time():
    return {"label": "@timestamp", "dataType": "date", "operationType": "date_histogram",
            "sourceField": "@timestamp", "isBucketed": True, "scale": "interval",
            "params": {"interval": "auto", "includeEmptyRows": True, "dropPartials": False}}


def col_terms(field, label, order_col, size=10, other=True):
    return {"label": label, "dataType": "string", "operationType": "terms", "sourceField": field,
            "isBucketed": True, "scale": "ordinal",
            "params": {"size": size, "orderBy": {"type": "column", "columnId": order_col},
                       "orderDirection": "desc", "otherBucket": other, "missingBucket": False,
                       "parentFormat": {"id": "terms"}}}


def col_count(label):
    return {"label": label, "dataType": "number", "operationType": "count",
            "sourceField": "___records___", "isBucketed": False, "scale": "ratio",
            "params": {"emptyAsNull": False}, "customLabel": True}


def col_last_seen():
    return {"label": "Last seen", "dataType": "date", "operationType": "last_value",
            "sourceField": "@timestamp", "isBucketed": False, "scale": "ratio",
            "params": {"sortField": "@timestamp", "showArrayValues": False}, "customLabel": True}


def lens(id_, title, vis_type, columns, order, visualization, query=""):
    return {
        "id": id_, "type": "lens", "typeMigrationVersion": "8.9.0", "coreMigrationVersion": "8.8.0",
        "attributes": {
            "title": title, "visualizationType": vis_type,
            "state": {
                "datasourceStates": {"formBased": {"layers": {"L": {
                    "columns": columns, "columnOrder": order, "incompleteColumns": {},
                    "sampling": 1, "ignoreGlobalFilters": False}}}},
                "visualization": visualization,
                "query": {"query": query, "language": "kuery"},
                "filters": [], "adHocDataViews": {}, "internalReferences": [],
            },
        },
        "references": [{"type": "index-pattern", "id": DV, "name": "indexpattern-datasource-layer-L"}],
    }


def xy_stacked(title, id_, query, split_field, split_label, count_label):
    cols = {"t": col_time(), "s": col_terms(split_field, split_label, "c"), "c": col_count(count_label)}
    vis = {"legend": {"isVisible": True, "position": "right"}, "valueLabels": "hide",
           "preferredSeriesType": "bar_stacked", "fittingFunction": "None",
           "layers": [{"layerId": "L", "layerType": "data", "seriesType": "bar_stacked",
                       "accessors": ["c"], "xAccessor": "t", "splitAccessor": "s", "position": "top",
                       "showGridlines": False}]}
    return lens(id_, title, "lnsXY", cols, ["s", "t", "c"], vis, query)


def table(title, id_, query, rows, metrics):
    cols, order = {}, []
    first_metric = metrics[0][0]
    for cid, field, label, size in rows:
        cols[cid] = col_terms(field, label, first_metric, size, other=False)
        order.append(cid)
    for cid, c in metrics:
        cols[cid] = c
        order.append(cid)
    vis = {"layerId": "L", "layerType": "data", "columns": [{"columnId": c} for c in order]}
    return lens(id_, title, "lnsDatatable", cols, order, vis, query)


objects = [
    {"id": DV, "type": "index-pattern", "typeMigrationVersion": "8.0.0", "coreMigrationVersion": "8.8.0",
     "attributes": {"title": "logs-*", "name": "Homelab logs", "timeFieldName": "@timestamp"},
     "references": []},
    xy_stacked("Log lines per host", "fleet-lines-by-host", "", "attributes.host", "Host", "Log lines"),
    table("Hosts: last seen", "fleet-last-seen", "",
          [("h", "attributes.host", "Host", 20)],
          [("c", col_count("Lines (range)")), ("l", col_last_seen())]),
    xy_stacked("Errors per host", "fleet-errors-by-host", ERRORS, "attributes.host", "Host", "Error lines"),
    table("Top erroring units", "fleet-top-error-units", ERRORS,
          [("h", "attributes.host", "Host", 10), ("u", "attributes.unit", "Unit", 15)],
          [("c", col_count("Errors"))]),
    table("Suricata alerts", "fleet-suricata", SURICATA,
          [("sig", "suricata.alert.signature", "Signature", 10), ("src", "src_host.name", "From", 10),
           ("dst", "dest_host.name", "To", 10)],
          [("c", col_count("Alerts"))]),
]

panels = [  # (object id, x, y, w, h)
    ("fleet-lines-by-host", 0, 0, 32, 14),
    ("fleet-last-seen", 32, 0, 16, 14),
    ("fleet-errors-by-host", 0, 14, 24, 14),
    ("fleet-top-error-units", 24, 14, 24, 14),
    ("fleet-suricata", 0, 28, 48, 12),
]
panels_json, refs = [], []
for n, (oid, x, y, w, h) in enumerate(panels, 1):
    pid = f"p{n}"
    panels_json.append({"type": "lens", "panelIndex": pid, "gridData": {"x": x, "y": y, "w": w, "h": h, "i": pid},
                        "embeddableConfig": {}, "panelRefName": f"panel_{pid}"})
    refs.append({"name": f"panel_{pid}", "type": "lens", "id": oid})

objects.append({
    "id": "fleet-overview", "type": "dashboard", "typeMigrationVersion": "8.9.0", "coreMigrationVersion": "8.8.0",
    "attributes": {
        "title": "Fleet overview",
        "description": "Homelab logs at a glance. Generated by hosts/lan/elastic/kibana/gen-fleet-overview.py - edit there, not in the UI.",
        "timeRestore": True, "timeFrom": "now-24h", "timeTo": "now",
        "refreshInterval": {"pause": False, "value": 60000},
        "panelsJSON": json.dumps(panels_json),
        "optionsJSON": json.dumps({"useMargins": True, "syncColors": True, "syncCursor": True,
                                   "syncTooltips": False, "hidePanelTitles": False}),
        "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})},
    },
    "references": refs,
})

for o in objects:
    print(json.dumps(o))
