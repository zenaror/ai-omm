"""Opt-in bounded transport views and deterministic comparisons of local counters.

Snapshots contain aggregates only. There is no scheduler, alert outbox, model
call or billing estimate. A consumer owns its cursor and seen change ID.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import re

from .usage_context import request_usage_context

SCHEMA = "omm-usage-snapshot-v1"
COUNTERS = ("calls", "failures", "input_chars", "output_chars")
GROUPS = frozenset({"tools", "projects", "daily", "errors", "latency", "source_errors", "origins"})
MAX_ROWS = 10000
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_SNAPSHOTS = 16
MAX_RESPONSE_BYTES = 16384
IDENTIFIER = re.compile(r"[0-9a-f]{32}:[0-9a-f]{64}")
CHANGE_ID = re.compile(r"[0-9a-f]{64}")


def _now():
    return datetime.now(timezone.utc)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _state(payload):
    # An observer's lifetime or the UTC date alone is not new work evidence.
    # Cumulative counters distinguish two new occurrences of the same size.
    return {key: payload[key] for key in ("dataset_id", "complete", "rows", "errors", "origins", "totals")}


def _snapshot_digest(payload):
    return _digest(_state(payload) | {"selection": payload["selection"],
                                     "retention_days": payload["retention_days"],
                                     "write_failures_since_start": payload["coverage"]["write_failures_since_start"]})


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS usage_metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
    for key, value in (("dataset_id", os.urandom(16).hex()), ("task_salt", os.urandom(32).hex()),
                       ("created_at", _now().isoformat())):
        db.execute("INSERT OR IGNORE INTO usage_metadata VALUES(?,?)", (key, value))
    db.execute("""CREATE TABLE IF NOT EXISTS usage_origins_daily (
        day TEXT NOT NULL,tool TEXT NOT NULL,scope TEXT NOT NULL,
        origin TEXT NOT NULL,purpose TEXT NOT NULL,delivery TEXT NOT NULL,task_key TEXT NOT NULL,
        calls INTEGER NOT NULL,failures INTEGER NOT NULL,input_chars INTEGER NOT NULL,output_chars INTEGER NOT NULL,
        PRIMARY KEY(day,tool,scope,origin,purpose,delivery,task_key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS usage_snapshots (
        id TEXT PRIMARY KEY,captured_at TEXT NOT NULL,payload TEXT NOT NULL)""")


def record_origin(db, day, tool, scope, inputs, outputs, failed):
    declaration = request_usage_context.get()
    if declaration is None:
        return
    origin, purpose, delivery = (declaration[k] for k in ("origin", "purpose", "delivery"))
    task = declaration.get("task")
    task_key = "unknown"
    if task is not None:
        salt = bytes.fromhex(db.execute("SELECT value FROM usage_metadata WHERE key='task_salt'").fetchone()[0])
        task_key = hmac.new(salt, task.encode("ascii"), hashlib.sha256).hexdigest()
    identity = (day, tool, scope, origin, purpose, delivery, task_key)
    exists = db.execute("""SELECT 1 FROM usage_origins_daily WHERE day=? AND tool=? AND scope=?
                         AND origin=? AND purpose=? AND delivery=? AND task_key=?""", identity).fetchone()
    # Omitted declarations remain part of unknown coverage; never assign them
    # to a guessed client/project or let random task keys grow without a bound.
    if not exists and db.execute("SELECT COUNT(*) FROM usage_origins_daily WHERE day=?", (day,)).fetchone()[0] >= 512:
        return
    db.execute("""INSERT INTO usage_origins_daily VALUES(?,?,?,?,?,?,?,1,?,?,?)
        ON CONFLICT(day,tool,scope,origin,purpose,delivery,task_key) DO UPDATE SET
        calls=calls+1,failures=failures+excluded.failures,
        input_chars=input_chars+excluded.input_chars,output_chars=output_chars+excluded.output_chars""",
               (*identity, int(failed), inputs, outputs))


def origin_summary(db, filters, params, top, total_calls):
    rows = list(db.execute("SELECT origin,purpose,delivery,task_key,SUM(calls),SUM(failures),"
                           "SUM(input_chars),SUM(output_chars) FROM usage_origins_daily WHERE " + filters +
                           " GROUP BY origin,purpose,delivery,task_key ORDER BY SUM(input_chars)+SUM(output_chars) DESC,"
                           "origin,purpose,delivery,task_key", params))
    attributed = sum(row[4] for row in rows)
    known_origins = sum(row[4] for row in rows if row[0] != "unknown")
    known_deliveries = sum(row[4] for row in rows if row[2] != "unknown")
    return {"confidence": "client_declared" if known_origins else "unknown",
            "declared_calls": attributed, "unknown_calls": max(0, total_calls - known_origins),
            "unknown_delivery_calls": max(0, total_calls - known_deliveries),
            "group_count": len(rows), "truncated": len(rows) > top,
            "rows": [dict(zip(("origin", "purpose", "delivery", "task_key", *COUNTERS), row),
                          confidence="client_declared") for row in rows[:top]]}


def _groups(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > len(GROUPS) or any(
            not isinstance(x, str) or x not in GROUPS for x in value) or len(set(value)) != len(value):
        raise ValueError("Escolha grupos sem repetição: tools, projects, daily, errors, latency, source_errors, origins.")
    return sorted(value)


def _bounded(result):
    # Totals/coverage survive even when requested detail must be omitted.
    result.setdefault("truncated", {})
    while len(_json(result).encode("utf-8")) > MAX_RESPONSE_BYTES:
        choices = [(len(_json(rows)), name) for name, rows in result.get("groups", {}).items()
                   if isinstance(rows, list) and rows]
        if not choices:
            raise ValueError("Resumo acima do limite; reduza os grupos solicitados.")
        _, name = max(choices)
        result["groups"][name].pop()
        result["truncated"][name] = True
        result["response_truncated"] = True
    if "latency" in result.get("groups", {}) and "returned_latency_calls" in result["coverage"]:
        result["coverage"]["returned_latency_calls"] = sum(row["observed_calls"] for row in result["groups"]["latency"])
    return result


def compact(full, groups):
    totals = full.get("totals")
    origins = full.get("origin_summary", {})
    result = {"schema": "omm-usage-compact-v1", "enabled": full["enabled"],
              "window": {key: full[key] for key in ("start_day", "end_day", "timezone")},
              "retention_days": full["retention_days"], "totals": totals,
              "measurement": "MCP transport only; not billing, tokens or subscription quota.",
              "coverage": {"available": totals is not None,
                           "write_failures_since_start": full["write_failures_since_start"],
                           "classified_failures": full.get("classified_failures", 0),
                           "unclassified_failures": full.get("unclassified_failures", 0),
                           "declared_calls": origins.get("declared_calls", 0),
                           "unknown_origin_calls": origins.get("unknown_calls", (totals or {}).get("calls")),
                           "unknown_delivery_calls": origins.get("unknown_delivery_calls", (totals or {}).get("calls")),
                           "window_retained": full["start_day"] >= (_now() - timedelta(days=full["retention_days"] - 1)).date().isoformat(),
                           "origin_confidence": origins.get("confidence", "unknown")},
              "groups": {}, "truncated": {}}
    mapping = {"tools": ("rows", "truncated"), "projects": ("projects", "projects_truncated"),
               "daily": ("daily", None), "errors": ("error_rows", "errors_truncated"),
               "latency": ("latency_rows", "latency_truncated"),
               "source_errors": ("source_error_rows", "source_errors_truncated")}
    for name in groups:
        if name == "origins":
            result["groups"][name] = origins.get("rows", [])
            result["truncated"][name] = origins.get("truncated", False)
        else:
            field, flag = mapping[name]
            result["groups"][name] = full.get(field, [])
            result["truncated"][name] = bool(full.get(flag)) if flag else False
        if name == "latency":
            result["latency_bounds_ms"] = full["latency_bounds_ms"]
            result["coverage"]["returned_latency_calls"] = sum(r["observed_calls"] for r in full.get("latency_rows", []))
            result["coverage"]["latency_is_bounded_distribution"] = True
        if name == "source_errors":
            result["coverage"]["source_errors_overflow"] = full.get("source_errors_overflow", 0)
    return _bounded(result)


def _filters(selection):
    query, params = "day BETWEEN ? AND ?", [selection["start_day"], selection["end_day"]]
    if selection["scope"] is not None:
        query += " AND scope=?"
        params.append(selection["scope"])
    if selection["tool_names"]:
        query += " AND tool IN (" + ",".join("?" for _ in selection["tool_names"]) + ")"
        params.extend(selection["tool_names"])
    return query, params


def _selection(full, scope, tool_names, follow_today):
    from .redaction import find_credentials
    if any(find_credentials(value) for value in [scope or "", *(tool_names or [])]):
        raise ValueError("Use nomes de projeto e ferramentas sem informações privadas.")
    return {"scope": scope, "tool_names": sorted(set(tool_names)) if tool_names else None,
            "start_day": full["start_day"], "end_day": full["end_day"], "follow_today": follow_today}


def _load(db, identifier):
    row = db.execute("SELECT length(payload) FROM usage_snapshots WHERE id=?", (identifier,)).fetchone()
    if row is None or row[0] > MAX_SNAPSHOT_BYTES:
        return None
    row = db.execute("SELECT payload,captured_at FROM usage_snapshots WHERE id=?", (identifier,)).fetchone()
    try:
        payload = json.loads(row[0])
        if (not isinstance(payload, dict) or payload.get("schema") != SCHEMA
                or not isinstance(payload.get("selection"), dict) or not isinstance(payload.get("coverage"), dict)
                or not isinstance(payload.get("totals"), dict)
                or any(not isinstance(payload.get(key), list) for key in ("rows", "errors", "origins"))
                or identifier != payload["dataset_id"] + ":" + _snapshot_digest(payload)):
            return None
        for field in ("scope", "tool_names", "start_day", "end_day", "follow_today"):
            payload["selection"][field]
        for field in ("retained_from", "process_id", "write_failures_since_start"):
            payload["coverage"][field]
        if datetime.fromisoformat(row[1]).tzinfo is None:
            return None
        return {"id": identifier, "captured_at": row[1], "data": payload}
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        return None


def _capture(recorder, selection):
    now = _now()
    cutoff = (now - timedelta(days=recorder.retention_days - 1)).date().isoformat()
    filters, params = _filters(selection)
    with closing(recorder._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        metadata = dict(db.execute("SELECT key,value FROM usage_metadata"))
        totals = db.execute("SELECT COALESCE(SUM(calls),0),COALESCE(SUM(failures),0),"
                            "COALESCE(SUM(input_chars),0),COALESCE(SUM(output_chars),0)"
                            " FROM usage_daily WHERE " + filters, params).fetchone()
        rows = [list(row) for row in db.execute("SELECT day,tool,scope,calls,failures,input_chars,output_chars "
                "FROM usage_daily WHERE " + filters + " ORDER BY day,tool,scope LIMIT ?", [*params, MAX_ROWS + 1])]
        errors = [list(row) for row in db.execute("SELECT day,tool,scope,error_code,failures FROM usage_errors_daily WHERE "
                + filters + " ORDER BY day,tool,scope,error_code LIMIT ?", [*params, MAX_ROWS + 1])]
        origins = [list(row) for row in db.execute("SELECT day,tool,scope,origin,purpose,delivery,task_key,"
                "calls,failures,input_chars,output_chars FROM usage_origins_daily WHERE " + filters +
                " ORDER BY day,tool,scope,origin,purpose,delivery,task_key LIMIT ?", [*params, MAX_ROWS + 1])]
        complete = max(len(rows), len(errors), len(origins)) <= MAX_ROWS and selection["start_day"] >= cutoff
        earliest = db.execute("SELECT MIN(day) FROM usage_daily").fetchone()[0]
        payload = {"schema": SCHEMA, "dataset_id": metadata["dataset_id"], "selection": selection,
                   "retention_days": recorder.retention_days, "complete": complete,
                   "rows": rows if complete else [], "errors": errors if complete else [],
                   "origins": origins if complete else [], "totals": dict(zip(COUNTERS, totals)),
                   "coverage": {"retained_from": cutoff, "earliest_observed_day": earliest,
                                "dataset_created_at": metadata["created_at"],
                                "write_failures_since_start": recorder.write_failures,
                                "process_id": recorder.process_id}}
        raw = _json(payload)
        if len(raw.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            payload.update(complete=False, rows=[], errors=[], origins=[])
            raw = _json(payload)
        identifier = metadata["dataset_id"] + ":" + _snapshot_digest(payload)
        if _load(db, identifier) is None:
            # Repair only an invalid cache row, not the underlying counters.
            # The comparison's already-loaded baseline remains unavailable.
            db.execute("DELETE FROM usage_snapshots WHERE id=?", (identifier,))
        db.execute("INSERT OR IGNORE INTO usage_snapshots VALUES(?,?,?)", (identifier, now.isoformat(), raw))
        db.execute("DELETE FROM usage_snapshots WHERE captured_at < ? AND id!=?", (cutoff, identifier))
        db.execute("DELETE FROM usage_snapshots WHERE id!=? AND id NOT IN (SELECT id FROM usage_snapshots "
                   "WHERE id!=? ORDER BY captured_at DESC,id DESC LIMIT ?)",
                   (identifier, identifier, MAX_SNAPSHOTS - 1))
        found = _load(db, identifier)
        if found is None:
            raise ValueError("A captura não foi preservada; refaça com uma janela menor.")
        # Keep the first persisted timestamp, but expose this actual observation
        # and its process-local diagnostics without changing the counter identity.
        return {"id": identifier, "captured_at": found["captured_at"],
                "observed_at": now.isoformat(), "data": payload}


def _metrics(values):
    return dict(zip(COUNTERS, values))


def _difference(old, new, key_size):
    left = {tuple(r[:key_size]): r[key_size:] for r in old}
    right = {tuple(r[:key_size]): r[key_size:] for r in new}
    if left.keys() - right.keys():
        return None, "missing_counter_groups"
    result = {}
    for key, values in right.items():
        previous = left.get(key, [0] * len(values))
        if len(previous) != len(values) or any(type(v) is not int or v < 0 for v in [*values, *previous]):
            return None, "invalid_counters"
        delta = [v - p for v, p in zip(values, previous)]
        if any(v < 0 for v in delta):
            return None, "counter_regression"
        if any(delta):
            result[key] = delta
    return result, None


def _thresholds(value):
    result = {"calls": None, "chars": None, "failures": 1}
    if value is not None:
        if not isinstance(value, dict) or set(value) - set(result) or any(
                v is not None and (type(v) is not int or not 1 <= v <= 2**63 - 1) for v in value.values()):
            raise ValueError("Limites materiais aceitam calls, chars e failures positivos ou null.")
        result.update(value)
    return result


def _aggregate(delta, fields):
    grouped = {}
    for key, values in delta.items():
        identity = tuple(key[i] for i in fields)
        previous = grouped.setdefault(identity, [0] * len(values))
        for index, value in enumerate(values):
            previous[index] += value
    return sorted(grouped.items(), key=lambda item: (-sum(item[1][-2:]), item[0]))


def compare_snapshots(before, after, *, top=10, groups=None, seen_change_id=None,
                      material_thresholds=None, incompatibility=None):
    """Pure comparison. IDs make replay/overlap visible; the consumer advances its cursor."""
    groups = _groups(groups)
    thresholds = _thresholds(material_thresholds)
    a, b = (before or {}).get("data"), after["data"]
    reason = incompatibility
    if a is None:
        reason = reason or "baseline_missing"
    elif a["dataset_id"] != b["dataset_id"]:
        reason = reason or "dataset_reset"
    elif a["retention_days"] != b["retention_days"]:
        reason = reason or "retention_changed"
    elif a["selection"]["start_day"] < b["coverage"]["retained_from"]:
        reason = reason or "retention_expired"
    elif any(a["selection"][key] != b["selection"][key] for key in ("scope", "tool_names", "start_day", "follow_today")):
        reason = reason or "selection_changed"
    elif not a["selection"]["follow_today"] and a["selection"]["end_day"] != b["selection"]["end_day"]:
        reason = reason or "selection_changed"
    elif not a["complete"] or not b["complete"]:
        reason = reason or "incomplete_snapshot"
    elif after.get("observed_at", after["captured_at"]) < before["captured_at"]:
        reason = reason or "time_reversed"
    delta = errors = origins = {}
    if not reason:
        delta, reason = _difference(a["rows"], b["rows"], 3)
        if not reason:
            errors, reason = _difference(a["errors"], b["errors"], 4)
        if not reason:
            origins, reason = _difference(a["origins"], b["origins"], 7)
    changed_process = bool(a and a["coverage"]["process_id"] != b["coverage"]["process_id"])
    gap = (not changed_process and a is not None and
           b["coverage"]["write_failures_since_start"] > a["coverage"]["write_failures_since_start"])
    identity = {"before": (before or {}).get("id"), "after": _state(b), "reason": reason,
                "material_thresholds": thresholds,
                "telemetry_gap": [b["coverage"]["process_id"], b["coverage"]["write_failures_since_start"]] if gap else None}
    change_id = _digest(identity)
    replayed = seen_change_id == change_id
    result = {"schema": "omm-usage-delta-v1", "compatible": reason is None, "reason": reason,
              "baseline_id": (before or {}).get("id"), "next_baseline_id": after["id"],
              "change_id": change_id, "already_seen": replayed,
              "interval": {"start": (before or {}).get("captured_at"),
                           "end": after.get("observed_at", after["captured_at"]), "timezone": "UTC"},
              "state_first_observed_at": after["captured_at"],
              "measurement": "Observed MCP transport delta only; not billing or subscription quota.",
              "totals": None, "groups": {}, "truncated": {}, "material_thresholds": thresholds,
              "coverage": {"complete": b["complete"], "retention_days": b["retention_days"],
                           "observer_process_changed": changed_process,
                           "write_failures_since_start": b["coverage"]["write_failures_since_start"]}}
    if reason:
        result.update(no_material_change=False, should_analyze=not replayed, anomalies=[reason])
        return _bounded(result)
    total = [sum(row[i] for row in delta.values()) for i in range(4)]
    result["totals"] = _metrics(total)
    classified = sum(v[0] for v in errors.values())
    declared = sum(v[0] for v in origins.values())
    if classified > total[1] or declared > total[0]:
        return compare_snapshots(before, after, top=top, groups=groups, seen_change_id=seen_change_id,
                                 material_thresholds=thresholds, incompatibility="classification_changed")
    known_origins = sum(value[0] for key, value in origins.items() if key[3] != "unknown")
    known_deliveries = sum(value[0] for key, value in origins.items() if key[5] != "unknown")
    result["coverage"].update(classified_failures=classified, unclassified_failures=total[1] - classified,
                              declared_calls=declared, unknown_origin_calls=total[0] - known_origins,
                              unknown_delivery_calls=total[0] - known_deliveries,
                              origin_confidence="client_declared" if known_origins else "unknown")
    anomalies = []
    for key, value in (("calls", total[0]), ("chars", total[2] + total[3]), ("failures", total[1])):
        if thresholds[key] is not None and value >= thresholds[key]:
            anomalies.append({"calls": "call_volume", "chars": "transport_volume", "failures": "new_failures"}[key])
    if gap:
        anomalies.append("telemetry_write_gap")
    result.update(has_activity=any(total), anomalies=anomalies, no_material_change=not anomalies,
                  should_analyze=bool(anomalies) and not replayed)
    for name in groups:
        rows = []
        if name in {"tools", "projects", "daily"}:
            fields, labels = {"tools": ((1, 2), ("tool", "scope")), "projects": ((2,), ("scope",)),
                              "daily": ((0,), ("day",))}[name]
            rows = [dict(zip(labels, key), **_metrics(value)) for key, value in _aggregate(delta, fields)]
        elif name == "errors":
            rows = [dict(zip(("tool", "scope", "code"), key), failures=value[0])
                    for key, value in _aggregate(errors, (1, 2, 3))]
        elif name == "origins":
            rows = [dict(zip(("origin", "purpose", "delivery", "task_key"), key),
                         **_metrics(value), confidence="client_declared")
                    for key, value in _aggregate(origins, (3, 4, 5, 6))]
        else:
            # Historical histogram/source sample rows are not cumulative
            # snapshots here, so never subtract a top-N or a percentile.
            result["coverage"][name + "_delta_available"] = False
        result["groups"][name] = rows[:top]
        result["truncated"][name] = len(rows) > top
    return _bounded(result)


def report_view(recorder, days, scope, *, start_day, end_day, tool_names, top, mode,
                groups, baseline_id, seen_change_id, material_thresholds):
    groups = _groups(groups)
    if mode not in {"compact", "snapshot", "delta"}:
        raise ValueError("Escolha full, compact, snapshot ou delta.")
    if baseline_id is not None and (not isinstance(baseline_id, str) or not IDENTIFIER.fullmatch(baseline_id)):
        raise ValueError("Use o identificador de captura devolvido pela OMM.")
    if seen_change_id is not None and (not isinstance(seen_change_id, str) or not CHANGE_ID.fullmatch(seen_change_id)):
        raise ValueError("Use o change_id devolvido pela comparação anterior.")
    if mode != "delta" and any(v is not None for v in (baseline_id, seen_change_id, material_thresholds)):
        raise ValueError("Baseline e limites materiais são opções do modo delta.")
    if mode == "delta" and baseline_id is None:
        raise ValueError("Crie primeiro uma captura e informe seu identificador.")
    if mode == "snapshot" and groups:
        raise ValueError("Peça os grupos em compact ou delta; snapshot guarda a base completa limitada.")
    if tool_names is not None and (not isinstance(tool_names, list) or any(not isinstance(x, str) for x in tool_names)):
        raise ValueError("Informe uma lista de nomes de ferramentas MCP.")
    _thresholds(material_thresholds)
    before, reason, follow_today = None, None, end_day is None
    if mode == "delta" and recorder.enabled and recorder.path.exists():
        with closing(recorder._connect()) as db:
            before = _load(db, baseline_id)
            dataset = db.execute("SELECT value FROM usage_metadata WHERE key='dataset_id'").fetchone()[0]
        if baseline_id.split(":")[0] != dataset:
            reason = "dataset_reset"
        if before:
            selected = before["data"]["selection"]
            if ((scope is not None and scope != selected["scope"])
                    or (tool_names is not None and sorted(set(tool_names)) != selected["tool_names"])
                    or (start_day is not None and start_day != selected["start_day"])
                    or (end_day is not None and end_day != selected["end_day"])):
                reason = "selection_changed"
            else:
                follow_today = selected["follow_today"]
                scope, tool_names = selected["scope"], selected["tool_names"]
                start_day = selected["start_day"]
                end_day = _now().date().isoformat() if selected["follow_today"] else selected["end_day"]
                floor = (_now() - timedelta(days=recorder.retention_days - 1)).date().isoformat()
                if before["data"]["retention_days"] != recorder.retention_days:
                    reason = "retention_changed"
                if start_day < floor:
                    reason = reason or "retention_expired"
                    start_day = floor
                    end_day = max(end_day, floor)
            # The saved window, rather than the default days=7, selects a delta.
            if type(days) is int and days > recorder.retention_days:
                days = recorder.retention_days
    full = recorder._report(days, scope, start_day=start_day, end_day=end_day, tool_names=tool_names,
                            top=top, _origins=mode == "compact", _selection_only=mode != "compact")
    if mode == "compact":
        return compact(full, groups)
    if not recorder.enabled:
        return {"schema": "omm-usage-delta-v1" if mode == "delta" else SCHEMA,
                "enabled": False, "compatible": False, "reason": "collection_disabled", "totals": None,
                "snapshot_id": None, "next_baseline_id": None, "no_material_change": False,
                "should_analyze": False, "coverage": {"available": False}}
    selection = _selection(full, scope, tool_names, follow_today)
    after = _capture(recorder, selection)
    if mode == "delta" and baseline_id.split(":")[0] != after["data"]["dataset_id"]:
        reason = "dataset_reset"
    if mode == "snapshot":
        return {"schema": SCHEMA, "snapshot_id": after["id"], "captured_at": after["captured_at"],
                "observed_at": after["observed_at"],
                "window": {k: selection[k] for k in ("start_day", "end_day")},
                "timezone": "UTC", "totals": after["data"]["totals"],
                "coverage": {"complete": after["data"]["complete"],
                             "earliest_observed_day": after["data"]["coverage"]["earliest_observed_day"],
                             "retained_from": after["data"]["coverage"]["retained_from"]},
                "local_snapshots_limit": MAX_SNAPSHOTS,
                "measurement": "Local aggregate baseline only; no call content or billing."}
    if before is None:
        before = {"id": baseline_id, "captured_at": None}
    return compare_snapshots(before, after, top=top, groups=groups, seen_change_id=seen_change_id,
                             material_thresholds=material_thresholds, incompatibility=reason)
