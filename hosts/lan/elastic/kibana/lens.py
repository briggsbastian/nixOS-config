"""Shared helpers for the Kibana dashboard generators (Lens saved objects)."""
import json

DV = "homelab-logs"            # logs-* data view id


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


def lens(id_, title, vis_type, columns, order, visualization, query="", data_view=None):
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
        "references": [{"type": "index-pattern", "id": data_view or DV, "name": "indexpattern-datasource-layer-L"}],
    }


def xy_stacked(title, id_, query, split_field, split_label, count_label, data_view=None):
    cols = {"t": col_time(), "s": col_terms(split_field, split_label, "c"), "c": col_count(count_label)}
    vis = {"legend": {"isVisible": True, "position": "right"}, "valueLabels": "hide",
           "preferredSeriesType": "bar_stacked", "fittingFunction": "None",
           "layers": [{"layerId": "L", "layerType": "data", "seriesType": "bar_stacked",
                       "accessors": ["c"], "xAccessor": "t", "splitAccessor": "s", "position": "top",
                       "showGridlines": False}]}
    return lens(id_, title, "lnsXY", cols, ["s", "t", "c"], vis, query, data_view)


def table(title, id_, query, rows, metrics, data_view=None):
    cols, order = {}, []
    first_metric = metrics[0][0]
    for cid, field, label, size in rows:
        cols[cid] = col_terms(field, label, first_metric, size, other=False)
        order.append(cid)
    for cid, c in metrics:
        cols[cid] = c
        order.append(cid)
    vis = {"layerId": "L", "layerType": "data", "columns": [{"columnId": c} for c in order]}
    return lens(id_, title, "lnsDatatable", cols, order, vis, query, data_view)


def dashboard(id_, title, description, panels, time_from="now-24h"):
    """panels: [(object id, x, y, w, h[, saved-object type])] on Kibana's 48-column grid."""
    panels_json, refs = [], []
    for n, (oid, x, y, w, h, *kind) in enumerate(panels, 1):
        kind = kind[0] if kind else "lens"
        pid = f"p{n}"
        panels_json.append({"type": kind, "panelIndex": pid, "gridData": {"x": x, "y": y, "w": w, "h": h, "i": pid},
                            "embeddableConfig": {}, "panelRefName": f"panel_{pid}"})
        refs.append({"name": f"panel_{pid}", "type": kind, "id": oid})
    return {
        "id": id_, "type": "dashboard", "typeMigrationVersion": "8.9.0", "coreMigrationVersion": "8.8.0",
        "attributes": {
            "title": title, "description": description,
            "timeRestore": True, "timeFrom": time_from, "timeTo": "now",
            "refreshInterval": {"pause": False, "value": 60000},
            "panelsJSON": json.dumps(panels_json),
            "optionsJSON": json.dumps({"useMargins": True, "syncColors": True, "syncCursor": True,
                                       "syncTooltips": False, "hidePanelTitles": False}),
            "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})},
        },
        "references": refs,
    }
