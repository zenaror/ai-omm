"""Local, read-only Codex usage observations; never a billing calculator.

Only session_meta and event_msg/token_count cumulative counters are supported.
No prompts, messages, credentials, filenames or raw session IDs are exported.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys

SCHEMA = "omm-local-usage-v1"
FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
          "reasoning_output_tokens")
MAX_LINE = 16 * 1024 * 1024
MAX_RECEIPT = 32 * 1024 * 1024


def utc(value):
    if not isinstance(value, str):
        raise ValueError("timestamp inválido")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp sem fuso")
    return dt.astimezone(timezone.utc)


def stamp(dt):
    return dt.astimezone(timezone.utc).isoformat()


def hashed(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def counters(value):
    if not isinstance(value, dict):
        raise ValueError("contador inválido")
    result = {}
    for key in FIELDS:
        n = value.get(key)
        if type(n) is not int or not 0 <= n <= 2**63 - 1:
            raise ValueError("contador ausente ou inválido")
        result[key] = n
    if (result["cached_input_tokens"] > result["input_tokens"]
            or result["reasoning_output_tokens"] > result["output_tokens"]):
        raise ValueError("subconjunto de tokens inválido")
    return result


def add(values):
    return {key: sum(v[key] for v in values) for key in FIELDS}


def observed_total(value):
    # Reasoning and cached input are subsets, not additional tokens.
    return value["input_tokens"] + value["output_tokens"]


def nondecreasing(old, new):
    return all(new[key] >= old[key] for key in FIELDS)


def lines(path, stats):
    # Never follow symlinks. Bound each read, including a malformed huge line.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("não é arquivo comum")
        while True:
            raw = stream.readline(MAX_LINE + 1)
            if not raw:
                break
            if len(raw) > MAX_LINE:
                stats["oversize_lines"] += 1
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(MAX_LINE + 1)
                continue
            if not raw.endswith(b"\n"):
                stats["partial_lines"] += 1
                continue
            # Don't parse arbitrary messages/tool output; only these envelopes.
            # Fast path is not a classifier: validate exact types after parsing.
            if b'"session_meta"' not in raw and b'"token_count"' not in raw:
                continue
            try:
                item = json.loads(raw)
                if not isinstance(item, dict):
                    raise ValueError()
            except (ValueError, UnicodeError, RecursionError):
                stats["invalid_lines"] += 1
                continue
            yield item


def read_session(path, project, cutoff, stats):
    identity = None
    current = None
    malformed = False
    matched = project is None
    saw_usage = False
    for event in lines(path, stats):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if event.get("type") == "session_meta":
            session_id = payload.get("id")
            if not isinstance(session_id, str) or not re.fullmatch(
                    r"[a-zA-Z0-9_-]{1,128}", session_id):
                malformed = True
                continue
            new_identity = hashed(session_id)
            if identity is not None and identity != new_identity:
                malformed = True
            identity = new_identity
            if project is not None:
                cwd = payload.get("cwd")
                try:
                    candidate = Path(cwd) if isinstance(cwd, str) else None
                    matched = bool(candidate and candidate.is_absolute()
                                   and candidate.resolve().is_relative_to(project))
                except (OSError, RuntimeError, ValueError):
                    malformed = True
                    matched = False
            continue
        if event.get("type") != "event_msg" or payload.get("type") != "token_count":
            continue
        saw_usage = True
        info = payload.get("info")
        if info is None:
            continue  # rate-limit-only observation; not a zero token count
        try:
            if not isinstance(info, dict):
                raise ValueError()
            when = utc(event.get("timestamp"))
            if when > cutoff:
                continue
            value = counters(info.get("total_token_usage"))
        except (ValueError, TypeError, OverflowError):
            stats["unsupported_usage_events"] += 1
            malformed = True
            continue
        if current and (when < utc(current["timestamp"]) or
                        not nondecreasing(current["counters"], value)):
            malformed = True
        if current and when == utc(current["timestamp"]) and value != current["counters"]:
            malformed = True
        current = {"timestamp": stamp(when), "counters": value}
    if not identity:
        stats["no_session_identity"] += 1
        return None
    if not matched:
        return None
    if not current:
        stats["sessions_without_counters"] += 1
    # If a session had a counter we could not interpret, don't silently count it.
    return identity, current, malformed or (saw_usage and current is None)


def files_under(root):
    if root.is_symlink() or not root.is_dir():
        return
    for folder, dirs, names in os.walk(root, followlinks=False):
        parent = Path(folder)
        dirs[:] = [name for name in dirs if not (parent / name).is_symlink()]
        for name in names:
            path = parent / name
            if name.endswith(".jsonl") and not path.is_symlink():
                yield path


def snapshot(home, scope, project=None, quota=None, now=None):
    home = Path(home).expanduser().resolve()
    project = Path(project).expanduser().resolve() if project else None
    if not home.is_dir() or (project is not None and not project.is_dir()):
        raise ValueError("diretório de sessões ou projeto indisponível")
    cutoff = now or datetime.now(timezone.utc)
    stats = dict.fromkeys(("files", "unreadable_files", "invalid_lines",
                           "oversize_lines", "partial_lines", "no_session_identity",
                           "sessions_without_counters", "unsupported_usage_events",
                           "duplicate_files"), 0)
    sessions, conflicts = {}, set()
    for root in (home / "sessions", home / "archived_sessions"):
        for path in files_under(root):
            stats["files"] += 1
            try:
                found = read_session(path, project, cutoff, stats)
            except (OSError, ValueError, RecursionError):
                stats["unreadable_files"] += 1
                continue
            if found is None:
                continue
            identity, item, invalid = found
            if invalid:
                conflicts.add(identity)
            if item is None:
                continue
            previous = sessions.get(identity)
            if previous is not None:
                stats["duplicate_files"] += 1
                earlier, later = sorted((previous, item), key=lambda x: utc(x["timestamp"]))
                if (not nondecreasing(earlier["counters"], later["counters"])
                        or (earlier["timestamp"] == later["timestamp"] and
                            earlier["counters"] != later["counters"])):
                    conflicts.add(identity)
                sessions[identity] = later
            else:
                sessions[identity] = item
    for identity in conflicts:
        sessions.pop(identity, None)
    return {"schema": SCHEMA, "kind": "snapshot", "scope": scope,
            "selection": hashed(str(home) + "\0" + str(project)),
            "captured_at": stamp(cutoff), "sessions": sessions,
            "conflicting_sessions": len(conflicts), "coverage": stats, "quota": quota}


def summarize(receipt):
    value = add([item["counters"] for item in receipt["sessions"].values()])
    return {key: receipt[key] for key in ("schema", "scope", "captured_at",
                                         "conflicting_sessions", "coverage", "quota")} | {
        "observed_sessions": len(receipt["sessions"]), "cumulative_counters": value,
        "observed_input_plus_output": observed_total(value),
        "measurement": "Contadores cumulativos locais observados, não custo faturado."}


def load_receipt(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_RECEIPT + 1)
    if len(raw) > MAX_RECEIPT:
        raise ValueError("recibo acima do limite")
    receipt = json.loads(raw)
    if not isinstance(receipt, dict) or receipt.get("schema") != SCHEMA or receipt.get("kind") != "snapshot":
        raise ValueError("recibo incompatível")
    cutoff = utc(receipt["captured_at"])
    if not isinstance(receipt.get("sessions"), dict):
        raise ValueError("sessões inválidas")
    for identity, item in receipt["sessions"].items():
        if not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise ValueError("identidade inválida")
        if utc(item["timestamp"]) > cutoff:
            raise ValueError("evento posterior ao recibo")
        counters(item["counters"])
    return receipt


def quota_observation(window, used, reset):
    if window is None and used is None and reset is None:
        return None
    if (not isinstance(window, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", window)
            or type(used) not in (int, float) or not math.isfinite(used)
            or not 0 <= used <= 100 or reset is None):
        raise ValueError("informe janela, percentual usado (0–100) e reset ISO com fuso")
    return {"window": window, "used_percent": used, "resets_at": stamp(utc(reset)),
            "source": "manual_official_meter"}


def compare(before, after, accepted=None):
    if (before["scope"], before["selection"]) != (after["scope"], after["selection"]):
        raise ValueError("recibos de seleções diferentes")
    if utc(after["captured_at"]) <= utc(before["captured_at"]):
        raise ValueError("ordem temporal inválida")
    left, right = before["sessions"], after["sessions"]
    shared, new = left.keys() & right.keys(), right.keys() - left.keys()
    deltas, comparable, regressions = [], 0, 0
    for identity in shared:
        old, current = left[identity], right[identity]
        if (utc(current["timestamp"]) < utc(old["timestamp"]) or
                not nondecreasing(old["counters"], current["counters"])):
            regressions += 1
            continue
        comparable += 1
        deltas.append({key: current["counters"][key] - old["counters"][key] for key in FIELDS})
    value = add(deltas)
    new_value = add([right[i]["counters"] for i in new])
    result = {"schema": SCHEMA, "kind": "interval", "scope": before["scope"],
              "start": before["captured_at"], "end": after["captured_at"],
              "comparable_sessions": comparable, "new_sessions": len(new),
              "missing_sessions": len(left.keys() - right.keys()),
              "regressed_sessions": regressions, "matched_session_delta": value,
              "matched_input_plus_output": observed_total(value),
              "new_session_cumulative_observed": new_value,
              "new_sessions_input_plus_output": observed_total(new_value),
              "coverage_before": before["coverage"], "coverage_after": after["coverage"],
              "conflicts_before": before["conflicting_sessions"],
              "conflicts_after": after["conflicting_sessions"],
              "measurement": "Delta observado das sessões comparáveis. Sessões novas ficam separadas: início real/herança não provados. Não é consumo total, custo ou cota atribuível."}
    a, b = before.get("quota"), after.get("quota")
    result["account_quota_delta_percentage_points"] = None
    if a and b:
        try:
            a = quota_observation(a["window"], a["used_percent"], a["resets_at"])
            b = quota_observation(b["window"], b["used_percent"], b["resets_at"])
            if (a["window"] == b["window"] and a["resets_at"] == b["resets_at"]
                    and utc(after["captured_at"]) < utc(b["resets_at"])
                    and b["used_percent"] >= a["used_percent"]):
                result["account_quota_delta_percentage_points"] = round(b["used_percent"] - a["used_percent"], 6)
        except (ValueError, TypeError, KeyError, OverflowError):
            pass
    if accepted is not None:
        if type(accepted) is not int or accepted < 1:
            raise ValueError("quantidade de entregáveis aceitos deve ser positiva")
        result["accepted_deliverables"] = accepted
        result["matched_observed_tokens_per_deliverable"] = round(observed_total(value) / accepted, 2)
    return result


def delivery_receipt(before, after, accepted, transport=None):
    """Export selected aggregates, never raw logs/session, task or project IDs."""
    local = compare(before, after, accepted)
    if accepted is None:
        raise ValueError("informe a quantidade de entregas aceitas")
    def count(value):
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ValueError("contador agregado inválido")
        return value
    def coverage(value):
        fields = ("files", "duplicate_files", "unreadable_files", "oversize_lines", "partial_lines",
                  "invalid_lines", "unsupported_usage_events", "no_session_identity", "sessions_without_counters")
        return {key: count(value[key]) for key in fields if key in value}
    result = {"schema": "omm-delivery-usage-v1", "accepted_deliverables": accepted,
              "interval": {"start": stamp(utc(local["start"])), "end": stamp(utc(local["end"])), "timezone": "UTC"},
              "local_observations": {
                  "matched_session_delta": counters(local["matched_session_delta"]),
                  "new_session_cumulative_observed": counters(local["new_session_cumulative_observed"]),
                  **{key: count(local[key]) for key in ("comparable_sessions", "new_sessions", "missing_sessions",
                                                      "regressed_sessions", "conflicts_before", "conflicts_after")},
                  "coverage_before": coverage(local["coverage_before"]),
                  "coverage_after": coverage(local["coverage_after"]),
                  "matched_observed_tokens_per_deliverable": local["matched_observed_tokens_per_deliverable"]},
              "account_quota": {"source": "manual_official_meter",
                                "observed_delta_percentage_points": local["account_quota_delta_percentage_points"],
                                "attributable_to_delivery": False},
              "transport": {"available": False, "reason": "not_supplied", "totals": None},
              "measurement": "Recibo agregado observado. Transporte MCP, contadores locais e cota manual são medidas separadas; não provam custo, economia ou consumo total atribuível."}
    if transport is not None:
        if (not isinstance(transport, dict) or transport.get("schema") != "omm-usage-delta-v1"
                or type(transport.get("compatible")) is not bool):
            raise ValueError("comparação de transporte incompatível")
        compatible = transport["compatible"]
        reason = transport.get("reason")
        allowed = {None, "baseline_missing", "dataset_reset", "retention_changed", "retention_expired",
                   "selection_changed", "incomplete_snapshot", "time_reversed", "missing_counter_groups",
                   "invalid_counters", "counter_regression", "classification_changed", "collection_disabled"}
        if (reason is not None and not isinstance(reason, str)) or reason not in allowed or compatible != (reason is None):
            raise ValueError("motivo de comparação inválido")
        section = {"available": compatible, "reason": reason, "totals": None}
        if compatible:
            values = transport.get("totals")
            if not isinstance(values, dict):
                raise ValueError("totais de transporte ausentes")
            section["totals"] = {key: count(values.get(key)) for key in ("calls", "failures", "input_chars", "output_chars")}
            window = transport.get("interval", {})
            known, groups, truncated = (transport.get(key, {}) for key in ("coverage", "groups", "truncated"))
            if any(not isinstance(value, dict) for value in (window, known, groups, truncated)):
                raise ValueError("formato agregado de transporte inválido")
            rows = groups.get("origins", [])
            if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
                raise ValueError("declarações agregadas inválidas")
            section["interval"] = {key: stamp(utc(window.get(key))) for key in ("start", "end")}
            section["coverage"] = {key: count(known[key]) for key in
                ("classified_failures", "unclassified_failures", "declared_calls", "unknown_origin_calls", "unknown_delivery_calls") if key in known}
            # Keep only categorical summaries; task IDs and arbitrary fields
            # never enter a delivery receipt even in a tampered input file.
            from .usage_context import ORIGINS, PURPOSES, DELIVERIES
            by_declaration = {}
            for row in rows:
                key = tuple(row.get(field) for field in ("origin", "purpose", "delivery"))
                if any(not isinstance(value, str) or value not in allowed
                       for value, allowed in zip(key, (ORIGINS, PURPOSES, DELIVERIES))):
                    raise ValueError("categoria de transporte inválida")
                totals = by_declaration.setdefault(key, {field: 0 for field in section["totals"]})
                for field in totals:
                    totals[field] += count(row.get(field))
            if by_declaration:
                section["declarations"] = [dict(zip(("origin", "purpose", "delivery"), key), **values,
                                                confidence="client_declared") for key, values in sorted(by_declaration.items())]
                section["declarations_truncated"] = bool(truncated.get("origins", False))
        result["transport"] = section
    result["receipt_id"] = hashed(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    return result


def load_transport(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("comparação de transporte acima do limite")
    return json.loads(raw)


def save_new(path, receipt):
    encoded = (json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(encoded) > MAX_RECEIPT:
        raise ValueError("recibo acima do limite")
    # Private local output; no overwrite and no automatic upload.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot")
    snap.add_argument("--codex-home", default=os.getenv("CODEX_HOME") or "~/.codex")
    snap.add_argument("--scope", required=True)
    snap.add_argument("--project-root")
    snap.add_argument("--save", type=Path, required=True)
    snap.add_argument("--quota-window")
    snap.add_argument("--quota-used", type=float)
    snap.add_argument("--quota-reset")
    delta = sub.add_parser("delta")
    delta.add_argument("before", type=Path)
    delta.add_argument("after", type=Path)
    delta.add_argument("--accepted", type=int)
    delta.add_argument("--save", type=Path)
    delivery = sub.add_parser("delivery", help="Recibo agregado de entregas, sem sessões ou logs brutos.")
    delivery.add_argument("before", type=Path)
    delivery.add_argument("after", type=Path)
    delivery.add_argument("--accepted", type=int, required=True)
    delivery.add_argument("--transport", type=Path, help="JSON do modo delta de usage_report, opcional.")
    delivery.add_argument("--save", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", args.scope):
                raise ValueError("escopo inválido")
            quota = quota_observation(args.quota_window, args.quota_used, args.quota_reset)
            receipt = snapshot(args.codex_home, args.scope, args.project_root, quota)
            save_new(args.save, receipt)
            result = summarize(receipt)
        elif args.command == "delivery":
            result = delivery_receipt(load_receipt(args.before), load_receipt(args.after), args.accepted,
                                      load_transport(args.transport) if args.transport else None)
            if args.save:
                save_new(args.save, result)
        else:
            result = compare(load_receipt(args.before), load_receipt(args.after), args.accepted)
            if args.save:
                save_new(args.save, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        # Never print an exception containing a path, JSON body or credential.
        print("Falha na leitura/validação. Confira caminhos, formato, seleção e destino (não sobrescrever).",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
