"""Native administration; no remote shell or arbitrary caller paths."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from threading import Lock, Thread

from .backup_state import read_backup_state
from .backup_worker import BackupError, backup_once, _source_problems, _validate_memory
from .errors import OMMError, error_report
from .locking import data_lock, data_lock_held
from .models import STATUSES, now_iso
from .projects import ProjectCatalog
from .redaction import find_credentials
from .sync import preview_sync, sync_with_backup_report
from .topology import load_topology

PRIVILEGED = {"apply_artifact_curation", "prepare_artifact_curation",
              "resume_maintenance_job", "pause_maintenance_job", "merge_scope",
              "rebuild_index", "redact_memory_content", "redact_source_spans",
              "delete_source", "delete_image_evidence", "save_skill", "save_role",
              "add_historical_source", "set_memory_status"}
OPERATIONS = {"rebuild_lexical", "rebuild_semantic", "compact_index", "backup_local", "sync_backup", "verify_backup"}
CATALOGS = {"projects": "projects.json", "topology": "agent-topology.json"}
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}")
_guard = Lock()
_threads = {}


def require_admin(role):
    if os.getenv("OMM_MCP_ADMIN_TOKEN") and role != "admin":
        raise OMMError("PERMISSION_DENIED", "Esta operação exige a conexão ADM.",
                       "Use a credencial administrativa configurada pelo operador.")


def capabilities():
    return {"authorization": "separate_admin_token" if os.getenv("OMM_MCP_ADMIN_TOKEN") else "legacy_shared_access",
            "operations": sorted(OPERATIONS), "privileged_existing_tools": sorted(PRIVILEGED),
            "limits": ["Sem shell ou controle do Docker.", "Sem isolamento por projeto.",
                       "Restauração destrutiva e purga de Git não implementadas.",
                       "Recibos de manutenção geral ficam no volume local do índice."]}


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _page(items, key, cursor, limit):
    if not 1 <= limit <= 100:
        raise ValueError("Limite entre 1 e 100.")
    selected = sorted((i for i in items if cursor is None or i[key] > cursor), key=lambda i: i[key])
    page = selected[:limit]
    return {"items": page, "next_cursor": page[-1][key] if len(selected) > limit else None}


def _safe(root, relative):
    root = Path(root).resolve()
    path = root
    for part in Path(relative).parts:
        if part in {".", "..", "/"}:
            raise ValueError("Caminho inválido.")
        path = path / part
        if path.is_symlink():
            raise ValueError("Links simbólicos não são permitidos.")
    if not path.is_relative_to(root):
        raise ValueError("Caminho fora da OMM.")
    return path


def _json(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _atomic(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".omm-admin-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def list_memories(omm, scope, status, cursor, limit):
    if status is not None and status not in STATUSES:
        raise ValueError("Estado inválido.")
    with omm.operation_lock():
        scopes = None if scope is None else set(omm.project_catalog().family(scope))
        return _page(({"id": r.id, "scope": r.scope, "status": r.status, "kind": r.kind,
                       "title": r.title[:300], "created_at": r.created_at,
                       "sha256": _sha(r.to_json().encode())}
                      for r in omm.records() if (scopes is None or r.scope in scopes)
                      and (status is None or r.status == status)), "id", cursor, limit)


def delete_memory(omm, record_id, expected_sha256):
    with omm.operation_lock():
        r = omm.get_record(record_id)
        if r.status != "retracted" or _sha(r.to_json().encode()) != expected_sha256:
            raise ValueError("A anotação mudou ou não está retirada.")
        omm.delete_retracted_record(record_id)
        return {"id": record_id, "deleted": True, "git_history_changed": False}


def list_sources(omm, scope, cursor, limit, *, summary_only=False):
    with omm.operation_lock():
        root = _safe(omm.root, "sources")
        scopes = None if scope is None else set(omm.project_catalog().family(scope))
        items = []
        classes = {}
        if summary_only and cursor is not None:
            raise ValueError("O resumo não usa cursor.")
        for parent, dirs, files in os.walk(root, followlinks=False):
            p = Path(parent)
            dirs[:] = [d for d in dirs if not d.startswith(".") and not (p / d).is_symlink()]
            for name in files:
                path = p / name
                if name.startswith(".") or path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(root)
                actual = rel.parts[0] if len(rel.parts) > 1 else "global"
                if scopes is None or actual in scopes:
                    size = path.stat().st_size
                    if not summary_only:
                        items.append({"path": path.relative_to(omm.root).as_posix(), "scope": actual, "bytes": size})
                        continue
                    kind = ("artifact_description" if name.endswith(".artifact.md")
                            else "image_description" if name.endswith(".image-evidence.md")
                            else "blob" if path.suffix == ".blob"
                            else "markdown" if path.suffix.lower() == ".md"
                            else "other")
                    item = classes.setdefault(kind, {"kind": kind, "files": 0, "logical_bytes": 0})
                    item["files"] += 1
                    item["logical_bytes"] += size
        if summary_only:
            return {"scope": scope, "classes": sorted(classes.values(), key=lambda item: item["kind"]),
                    "files": sum(item["files"] for item in classes.values()),
                    "listing_consistency": "live", "payloads_read": False,
                    "descriptor_integrity_checked": False}
        return _page(items, "path", cursor, limit)


def _catalog_path(omm, kind):
    return _safe(omm.root, "memory/" + CATALOGS[kind])


def read_catalog(omm, kind):
    with omm.operation_lock():
        path = _catalog_path(omm, kind)
        if not path.exists():
            return {"exists": False, "sha256": None, "content": None}
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("Cadastro excede o limite.")
        raw = path.read_bytes()
        return {"exists": True, "sha256": _sha(raw), "content": json.loads(raw)}


def write_catalog(omm, kind, content, expected_sha256, dry_run):
    with omm.operation_lock():
        current = read_catalog(omm, kind)
        if current["sha256"] != expected_sha256:
            raise ValueError("Cadastro mudou desde a leitura.")
        raw = _json(content)
        if not isinstance(content, dict) or len(raw) > 1024 * 1024 or find_credentials(raw.decode()):
            raise ValueError("Cadastro inválido ou com possível credencial.")
        if kind == "projects":
            ProjectCatalog(omm.root, candidate=content)
        else:
            load_topology(omm.root, candidate=content)
        if not dry_run:
            _atomic(_catalog_path(omm, kind), raw)
        return {"dry_run": dry_run, "before_sha256": expected_sha256, "sha256": _sha(raw)}


def _diagnostic_page(entries, offset, limit):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Informe posição a partir de zero e limite de 1 a 100.")
    items, count, by_kind = [], 0, {}
    for kind, path in entries:
        if offset <= count < offset + limit:
            path = path if not find_credentials(path) and path.isprintable() else "[caminho protegido]"
            items.append({"kind": kind, "path": path[:500]})
        by_kind[kind] = by_kind.get(kind, 0) + 1
        count += 1
    return {"items": items, "total": count, "by_kind": by_kind,
            "next_offset": offset + len(items) if offset + len(items) < count else None}


def _data_problems(root, checks, *, full=False):
    for key, check, path in (("memory", _validate_memory, "memory"),
                             ("projects", ProjectCatalog, "memory/projects.json")):
        if key == "projects" and not full:
            continue
        checks[key] = "ok"
        try:
            check(root)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            checks[key] = "needs_review"
            yield f"{key}_invalid", path
    checks["sources"] = "ok"
    try:
        for kind, path, _ in _source_problems(root):
            checks["sources"] = "needs_review"
            yield kind, path
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        checks["sources"] = "needs_review"
        yield "sources_unavailable", "sources"


def integrity(omm, offset=0, limit=25):
    checks = {}
    with omm.operation_lock():
        def problems():
            yield from _data_problems(omm.root, checks, full=True)
            db = _safe(omm.root, ".omm/index.sqlite3")
            try:
                with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3) as con:
                    checks["index"] = "ok" if con.execute("PRAGMA quick_check(1)").fetchone() == ("ok",) else "needs_rebuild"
            except sqlite3.Error:
                checks["index"] = "unavailable"
            if checks["index"] != "ok":
                yield "index_" + checks["index"], ".omm/index.sqlite3"
        page = _diagnostic_page(problems(), offset, limit)
    return {"checks": checks, "diagnostics": page, "canonical_data_changed": False}


def backup_status(omm):
    state = read_backup_state(omm.root)
    keys = ("state", "updated_at", "last_attempt_at", "local_head", "remote_head",
            "error_category", "last_success_at", "last_push_at")
    return {k: state[k] for k in keys if k in state}


def _backup_args():
    return dict(remote=os.getenv("OMM_GIT_BACKUP_REMOTE", "origin"),
                branch=os.getenv("OMM_GIT_BACKUP_BRANCH", "main"),
                repository_url=os.getenv("OMM_GIT_BACKUP_REPOSITORY_URL", ""),
                username=os.getenv("OMM_GIT_BACKUP_USERNAME", ""),
                token=os.getenv("OMM_GIT_BACKUP_TOKEN", ""))


def preview_backup(omm, offset=0, limit=25, changes_offset=0):
    issues = None

    def check(root):
        nonlocal issues
        issues = _diagnostic_page(_data_problems(root, {}), offset, limit)
        if issues["total"]:
            raise BackupError("dados canônicos com bloqueios; confira a página de diagnóstico")

    # Validate pagination before the check that preview_sync wraps as a data blocker.
    _diagnostic_page((), offset, limit)
    _diagnostic_page((), changes_offset, limit)
    with omm.operation_lock():
        result = preview_sync(omm.root, local_data_check=check, **_backup_args())
    paths = result["local_changes"]
    changes = _diagnostic_page(((kind, path) for kind, values in paths.items() for path in values),
                               changes_offset, limit)
    git_blockers = {
        "staged_paths": len(paths["staged_paths"]),
        "outside_paths": len(paths["outside_paths"]),
    }
    return {k: result[k] for k in ("ok", "dry_run", "local_head", "remote_head", "relationship",
                                    "conflicts_checked") if k in result} | {
        "blocking_reason_count": len(result.get("blocking_reasons", [])),
        "diagnostics": issues, "local_changes": changes, "git_blockers": git_blockers}


def _job_path(omm, request_id):
    if not _ID.fullmatch(request_id):
        raise ValueError("Identificador inválido.")
    return _safe(omm.root, ".omm/admin-operations/" + request_id + ".json")


def _job_lock(omm):
    return _safe(omm.root, ".omm/admin-operations-lock")


def operation_status(omm, request_id):
    path = _job_path(omm, request_id)
    state = json.loads(path.read_bytes())
    with _guard:
        thread = _threads.get(str(path))
        if state["status"] in {"queued", "running"} and not (thread and thread.is_alive()):
            if not data_lock_held(_job_lock(omm)):
                state["status"] = "interrupted"
                state["note"] = "Confira o resultado real antes de iniciar novo pedido."
    return state


def _execute(omm, operation, scopes, revision=None, request_id=None):
    if operation == "verify_backup":
        from .backup_verify import verify_revision
        return verify_revision(omm, revision, request_id)
    if operation == "rebuild_lexical":
        return {"records": omm.rebuild()}
    if operation == "rebuild_semantic":
        return {"indexed_entries": omm.rebuild_semantic(scopes)}
    if operation == "compact_index":
        return omm.compact_semantic_index()
    args = _backup_args() | dict(author_name=os.getenv("OMM_GIT_BACKUP_AUTHOR_NAME", "OMM Backup"),
                                 author_email=os.getenv("OMM_GIT_BACKUP_AUTHOR_EMAIL", "omm@localhost"))
    if operation == "backup_local":
        backup_once(omm.root, push_enabled=False, **args)
        return {"backup": backup_status(omm)}
    result = sync_with_backup_report(omm.root, **args)
    return {k: result[k] for k in ("ok", "pushed", "local_changes_committed",
                                    "conflicts_preserved", "local_copies_preserved") if k in result}


def start_operation(omm, operation, request_id, confirmed, scopes, revision=None):
    if operation not in OPERATIONS or not confirmed:
        raise ValueError("Operação conhecida e confirmação explícita são obrigatórias.")
    if scopes is not None and (operation != "rebuild_semantic" or not scopes):
        raise ValueError("Escopos só podem ser usados na reconstrução semântica.")
    if operation == "verify_backup":
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("Informe uma revisão Git completa.")
    elif revision is not None:
        raise ValueError("Revisão só é usada para verificar backup.")
    path = _job_path(omm, request_id)
    identity = {"operation": operation, "scopes": scopes}
    if revision is not None:
        identity["revision"] = revision
    with _guard, data_lock(_safe(omm.root, ".omm/admin-operations-reserve")):
        if path.exists():
            prior = json.loads(path.read_bytes())
            if prior["input"] != identity:
                raise ValueError("Identificador já usado com outro pedido.")
            return prior
        initial = {"request_id": request_id, "input": identity, "status": "queued", "created_at": now_iso()}
        _atomic(path, _json(initial))

        def run():
            with data_lock(_job_lock(omm)):
                state = initial | {"status": "running", "started_at": now_iso()}
                _atomic(path, _json(state))
                try:
                    state.update(status="completed", result=_execute(omm, operation, scopes, revision, request_id))
                except Exception as exc:
                    state.update(status="failed", error=error_report(exc, operation)["error"])
                _atomic(path, _json(state | {"finished_at": now_iso()}))

        thread = Thread(target=run, daemon=True, name="omm-admin-operation")
        _threads[str(path)] = thread
        thread.start()
    return initial


def read_settings(omm):
    from . import runtime_settings as settings
    with omm.operation_lock():
        overrides, raw = settings.read_overrides(omm.root)
        return {"overrides": overrides, "sha256": _sha(raw) if raw is not None else None,
                "effective": settings.effective(omm.root)}


def write_settings(omm, overrides, expected_sha256, dry_run):
    from . import runtime_settings as settings
    with omm.operation_lock():
        current = read_settings(omm)
        if current["sha256"] != expected_sha256:
            raise ValueError("A configuração mudou; releia antes de gravar.")
        settings.validate(overrides)
        raw = _json(overrides)
        if len(raw) > 16384:
            raise ValueError("Configuração grande demais.")
        if not dry_run:
            _atomic(settings.settings_path(omm.root), raw)
        return {"dry_run": dry_run, "sha256": _sha(raw), "overrides": overrides,
                "previous_sha256": expected_sha256}
