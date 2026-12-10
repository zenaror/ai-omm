"""Persistent, data-only artifact maintenance; no commands or uploaded code run."""
from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import threading
import time

from . import artifacts
from .image_evidence import safe_path, scope_name
from .locking import data_lock, data_lock_held

SCHEMA = "omm-artifact-curation-plan-v1"
JOB_SCHEMA = "omm-maintenance-job-v1"
MAX_PLAN_BYTES = 128 * 1024 * 1024
MAX_TRANSFER_BYTES = 32 * 1024 * 1024
MAX_STATE_BYTES = 8 * 1024 * 1024
ATOMIC_TARGETS = {"input.json": MAX_PLAN_BYTES + 1, "state.json": MAX_STATE_BYTES + 1,
                  "result.json": 2 * 1024 * 1024 + 1}
HASH = re.compile(r"[a-f0-9]{64}\Z")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}\Z")
ACTIVE = {"queued", "validating", "applying", "inspecting"}
FINALIZED = {"completed", "completed_after_resume"}
FINISHED = FINALIZED | {"already_completed"}
VALIDATED = FINISHED | {"simulation_ok", "dependency_pending", "recovery_pending"}
_threads: dict[str, threading.Thread] = {}
_threads_lock = threading.Lock()


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _hash(value):
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise ValueError("Informe a identidade completa, com 64 caracteres hexadecimais.")
    return value


def _folder(root, scope, job_id=None):
    scope_name(scope)
    relative = f"sources/{scope}/artifacts/.omm-maintenance"
    if job_id is not None:
        relative += "/" + _hash(job_id)
    return safe_path(Path(root), relative)


def _read(path, maximum):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum:
            raise ValueError("O registro de manutenção tem tipo, vínculo ou tamanho inesperado.")
        raw = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(raw) > maximum or any(getattr(before, k) != getattr(after, k) for k in fields):
            raise ValueError("O registro mudou durante a leitura; confira novamente.")
        return raw


def _json(path, maximum=MAX_STATE_BYTES):
    raw = _read(path, maximum)
    value = json.loads(raw)
    if _bytes(value) + b"\n" != raw:
        raise ValueError("O registro de manutenção não confere com seu formato canônico.")
    return value


def _recover_write(path, value, binding=None):
    """Discard only a reserved draft in an operation bound to a verified input.

    Callers own control (input/state) or worker (result). A draft is never
    promoted: confirmed state and engine receipts remain authoritative.
    """
    if path.name not in ATOMIC_TARGETS:
        raise ValueError("Destino de gravação de manutenção desconhecido.")
    pending = path.with_name("." + path.name + ".pending")
    if not pending.exists() and not pending.is_symlink():
        return pending
    folder = path.parent
    payload = _json(folder / "input.json", MAX_PLAN_BYTES) if (folder / "input.json").exists() else value if path.name == "input.json" else None
    state = _state(folder) if (folder / "state.json").exists() else value if path.name == "state.json" else None
    authority = binding or state
    if not isinstance(authority, dict) or payload is None:
        raise ValueError("O rascunho precisa de uma entrada confirmada antes da retomada.")
    operation, scope = authority.get("operation"), authority.get("scope")
    identity = _sha(_bytes(payload))
    if (operation not in {"curation", "inspect", "read_member"}
            or authority.get("input_sha256") != identity
            or _sha(_bytes({"operation": operation, "scope": scope, "identity": identity})) != folder.name
            or folder.parent.name != ".omm-maintenance" or folder.parent.parent.name != "artifacts"
            or folder.parent.parent.parent.name != scope
            or (path.name == "result.json" and operation != "read_member")
            or (state is not None and any(state.get(k) != authority.get(k) for k in ("operation", "scope", "input_sha256")))):
        raise ValueError("O rascunho não pertence a uma operação com entrada íntegra.")
    _read(pending, ATOMIC_TARGETS[path.name])  # Bounded regular file, one link, no symlink/FIFO.
    pending.unlink()
    return pending


def _atomic(path, value, *, binding=None):
    raw = _bytes(value) + b"\n"
    if path.exists():
        _read(path, max(MAX_STATE_BYTES, MAX_PLAN_BYTES))
    temporary = _recover_write(path, value, binding)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def _state(folder):
    # Coordinate only this small snapshot, never the long-running data lock.
    # Otherwise os.replace by a progress writer can unlink an open old inode.
    with _control(folder):
        value = _json(folder / "state.json")
    if (value.get("schema") != JOB_SCHEMA or value.get("job_id") != folder.name
            or type(value.get("revision")) is not int or value["revision"] < 1):
        raise ValueError("O estado salvo não pertence a esta operação.")
    return value


def _save(folder, state):
    state["revision"] += 1
    state["updated_at"] = _now()
    _atomic(folder / "state.json", state)


def _control(folder):
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise ValueError("A operação precisa de uma pasta de manutenção existente e regular.")
    target = folder / "control"
    if target.is_symlink():
        raise ValueError("A coordenação da operação não pode usar um link.")
    return data_lock(target)


def _worker_lock(folder):
    target = folder / "worker"
    if target.is_symlink():
        raise ValueError("A execução não pode usar um link.")
    return target


def _public(folder, state):
    result = json.loads(json.dumps(state))
    result["state_sha256"] = _sha(_bytes(state))
    result["control_sha256"] = _control_identity(state)
    running = data_lock_held(_worker_lock(folder))
    result["worker_active"] = running
    if state["status"] in ACTIVE and not running and state["status"] != "queued":
        result["status"] = "interrupted"
        result["next_action"] = "Retome esta operação com a mesma identidade; os recibos serão conferidos."
    result["physical_space_freed_measured"] = False
    return result


def _control_identity(state):
    """Progress updates do not invalidate a pause for the same execution."""
    return _sha(_bytes({k: state[k] for k in ("job_id", "input_sha256", "generation")}))


def get_job(root, scope, job_id, members_offset=0, members_limit=0, include_result=False):
    """Status does not acquire the canonical-data or running-worker locks."""
    folder = _folder(root, scope, job_id)
    state = _state(folder)
    if state.get("scope") != scope:
        raise ValueError("A operação pertence a outro projeto.")
    result = _public(folder, state)
    if include_result and state.get("operation") == "read_member" and state["status"] == "completed":
        member = _json(folder / "result.json", 2 * 1024 * 1024)
        if _sha(_bytes(member)) != state.get("result_sha256"):
            raise ValueError("O conteúdo salvo da leitura mudou depois da verificação.")
        result["member"] = member
    if members_limit:
        if state.get("operation") != "inspect" or state["status"] != "completed":
            raise ValueError("O inventário de membros só fica disponível depois da inspeção completa.")
        from .artifact_inventory import read_inspection_members
        result["members"] = read_inspection_members(folder / "inspection", members_offset, members_limit,
            expected_inspection_sha256=state["inspection"]["inspection_sha256"])
    return result


def verify_archive_members(root, scope, inspection_id, expected_inspection_sha256, members):
    from .artifact_inventory import verify_inspection_members
    folder = _folder(root, scope, inspection_id)
    state = _state(folder)
    if (state.get("scope") != scope or state.get("operation") != "inspect" or state["status"] != "completed"
            or state["inspection"]["inspection_sha256"] != _hash(expected_inspection_sha256)):
        raise ValueError("Use a identidade de uma inspeção concluída no mesmo projeto.")
    return verify_inspection_members(root, scope, folder / "inspection", expected_inspection_sha256, members)


def list_jobs(root, scope, cursor=None, limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Use limit entre 1 e 100.")
    if cursor is not None:
        _hash(cursor)
    parent = _folder(root, scope)
    names = []
    if parent.exists():
        for path in parent.iterdir():
            if path.is_symlink():
                raise ValueError("A pasta de manutenção contém um link inesperado.")
            if HASH.fullmatch(path.name) and path.is_dir() and (cursor is None or path.name > cursor):
                names.append(path.name)
    selected = sorted(names)[:limit]
    items = []
    for name in selected:
        state = get_job(root, scope, name)
        items.append({k: state[k] for k in ("job_id", "scope", "operation", "status", "updated_at", "state_sha256", "control_sha256", "input_sha256", "worker_active")})
    return {"items": items, "next_cursor": selected[-1] if len(names) > len(selected) else None}


def _engines():
    from . import curation_engine, curation_copies
    return {"large-v1": curation_engine, "copies-v2": curation_copies}


def validate_plan(value, scope):
    scope_name(scope)
    if not isinstance(value, dict) or set(value) != {"schema", "scope", "batches"} or value["schema"] != SCHEMA or value["scope"] != scope:
        raise ValueError("Envie um plano de curadoria de dados, com o projeto e formato esperados.")
    if len(_bytes(value)) > MAX_PLAN_BYTES:
        raise ValueError("O plano excede o limite de tamanho.")
    batches = value["batches"]
    if not isinstance(batches, list) or not 1 <= len(batches) <= 100:
        raise ValueError("O plano precisa conter entre 1 e 100 lotes.")
    names, closure_paths, removed_paths = set(), set(), set()
    engines = _engines()
    for batch in batches:
        if (not isinstance(batch, dict) or set(batch) != {"name", "engine", "manifest", "manifest_sha256", "script_sha256"}
                or not isinstance(batch["name"], str) or not NAME.fullmatch(batch["name"])
                or batch["name"] in names or batch["engine"] not in engines):
            raise ValueError("Cada lote precisa de nome único, motor instalado e manifesto de dados.")
        names.add(batch["name"])
        _hash(batch["script_sha256"])
        manifest, identity = engines[batch["engine"]].prepare_manifest(batch["manifest"])
        if identity != _hash(batch["manifest_sha256"]) or manifest.get("scope") != scope:
            raise ValueError("O manifesto de um lote não corresponde ao hash ou projeto informado.")
        normalized = engines[batch["engine"]].normalize_manifest(manifest) if hasattr(engines[batch["engine"]], "normalize_manifest") else manifest
        closure = normalized.get("closure", {}).get("path") or normalized.get("closure_path")
        if closure in closure_paths:
            raise ValueError("Dois lotes não podem reescrever o mesmo fechamento.")
        closure_paths.add(closure)
        for item in normalized.get("files", normalized.get("items", [])):
            if item["path"] in removed_paths:
                raise ValueError("Dois lotes não podem retirar o mesmo caminho.")
            removed_paths.add(item["path"])
    if closure_paths & removed_paths:
        raise ValueError("Um fechamento necessário à recuperação não pode ser retirado por outro lote do plano.")
    by_name = {b["name"]: b for b in batches}
    seen = set()
    for batch in batches:
        if batch["engine"] == "copies-v2":
            m = batch["manifest"]
            for dependency in [m["nucleus_script"]] + m.get("other_batch_scripts", []):
                reference = by_name.get(dependency["name"])
                if (reference is None or dependency["name"] not in seen or reference["engine"] != "large-v1"
                        or reference["script_sha256"] != dependency["sha256"]):
                    raise ValueError("A dependência precisa ser um lote anterior do plano com a mesma identidade.")
        seen.add(batch["name"])
    return json.loads(json.dumps(value)), _sha(_bytes(value))


def _plan_from_artifacts(root, scope, parts, encoding):
    if not isinstance(parts, list) or not 1 <= len(parts) <= 16 or encoding not in {"json", "json.gz"}:
        raise ValueError("Envie de 1 a 16 partes de um plano JSON ou JSON.GZ.")
    joined = bytearray()
    for part in parts:
        if not isinstance(part, dict) or set(part) != {"path", "sha256"}:
            raise ValueError("Cada parte do plano precisa de path e sha256.")
        prefix = f"sources/{scope}/artifacts/"
        if not isinstance(part["path"], str) or not part["path"].startswith(prefix) or "/" in part["path"][len(prefix):]:
            raise ValueError("As partes precisam ser artefatos do projeto informado.")
        card, raw = artifacts._read(Path(root), part["path"])
        if card["artifact"]["sha256"] != _hash(part["sha256"]):
            raise ValueError("Uma parte do plano mudou de identidade.")
        joined.extend(raw)
        if len(joined) > MAX_TRANSFER_BYTES:
            raise ValueError("As partes do plano excedem o limite de transporte.")
    if encoding == "json.gz":
        with gzip.GzipFile(fileobj=io.BytesIO(joined)) as source:
            raw = source.read(MAX_PLAN_BYTES + 1)
            if len(raw) > MAX_PLAN_BYTES or source.read(1):
                raise ValueError("O plano descomprimido excede o limite de tamanho.")
    else:
        raw = bytes(joined)
    if len(raw) > MAX_PLAN_BYTES:
        raise ValueError("O plano excede o limite de tamanho.")
    return validate_plan(json.loads(raw), scope)


def _create(root, scope, operation, payload, identity):
    job_id = _sha(_bytes({"operation": operation, "scope": scope, "identity": identity}))
    folder = _folder(root, scope, job_id)
    with data_lock(Path(root)):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        _folder(root, scope, job_id)
        with _control(folder):
            path = folder / "input.json"
            if path.exists():
                if _json(path, MAX_PLAN_BYTES) != payload:
                    raise ValueError("A identidade da operação já existe com outra entrada.")
            else:
                _atomic(path, payload, binding={"operation": operation, "scope": scope, "input_sha256": identity})
            if (folder / "state.json").exists():
                state = _state(folder)
                if state.get("input_sha256") != identity or state.get("scope") != scope or state.get("operation") != operation:
                    raise ValueError("O estado existente não corresponde à operação solicitada.")
            else:
                state = {"schema": JOB_SCHEMA, "job_id": job_id, "scope": scope, "operation": operation,
                         "input_sha256": identity, "plan_sha256": identity if operation == "curation" else None,
                         "revision": 1, "generation": 0, "status": "created", "mode": None,
                         "created_at": _now(), "updated_at": _now(), "pause_requested": False,
                         "data_changes_possible": False, "transaction_pending": False,
                         "results": {}, "progress": {}, "error": None}
                _atomic(folder / "state.json", state)
    return job_id


def prepare_curation(root, scope, plan_parts, encoding="json.gz"):
    scope_name(scope)
    with data_lock(Path(root)):
        plan, identity = _plan_from_artifacts(root, scope, plan_parts, encoding)
    job_id = _create(root, scope, "curation", plan, identity)
    state = get_job(root, scope, job_id)
    if state["status"] not in {"ready", "completed", "paused"} and not state["data_changes_possible"]:
        _launch(root, scope, job_id, "validate")
    return get_job(root, scope, job_id)


def inspect_archive(root, scope, parts, archive_sha256, archive_bytes, format="tar.gz"):
    from .artifact_inventory import ARCHIVE_FORMATS
    scope_name(scope)
    _hash(archive_sha256)
    if type(archive_bytes) is not int or archive_bytes <= 0 or format not in ARCHIVE_FORMATS:
        raise ValueError("Informe tamanho positivo e um dos formatos TAR, TAR.GZ, TAR.XZ ou ZIP.")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 100000 or len(_bytes(parts)) > MAX_PLAN_BYTES:
        raise ValueError("Informe a lista ordenada de partes do pacote.")
    payload = {"scope": scope, "parts": parts, "archive_sha256": archive_sha256,
               "archive_bytes": archive_bytes, "format": format}
    identity = _sha(_bytes(payload))
    job_id = _create(root, scope, "inspect", payload, identity)
    if get_job(root, scope, job_id)["status"] != "completed":
        _launch(root, scope, job_id, "inspect")
    return get_job(root, scope, job_id)


def read_archive_member(root, scope, inspection_id, member_index, expected_sha256, offset=0, max_bytes=65536):
    source_folder = _folder(root, scope, inspection_id)
    source_state = _state(source_folder)
    if source_state.get("operation") != "inspect" or source_state["status"] != "completed":
        raise ValueError("Conclua a inspeção do pacote antes de pedir o conteúdo de um membro.")
    if (type(member_index) is not int or member_index < 0 or type(offset) is not int or offset < 0
            or type(max_bytes) is not int or not 1 <= max_bytes <= 262144):
        raise ValueError("Use índice e offset a partir de zero e max_bytes entre 1 e 262144.")
    payload = {"inspection_id": inspection_id, "inspection_input_sha256": source_state["input_sha256"],
               "inspection_sha256": source_state["inspection"]["inspection_sha256"],
               "member_index": member_index, "expected_sha256": _hash(expected_sha256),
               "offset": offset, "max_bytes": max_bytes}
    identity = _sha(_bytes(payload))
    job_id = _create(root, scope, "read_member", payload, identity)
    if get_job(root, scope, job_id)["status"] != "completed":
        _launch(root, scope, job_id, "read_member")
    return get_job(root, scope, job_id)


def apply_curation(root, scope, job_id, expected_plan_sha256):
    folder = _folder(root, scope, job_id)
    state = _state(folder)
    if state.get("operation") != "curation" or state.get("plan_sha256") != _hash(expected_plan_sha256):
        raise ValueError("A identidade não corresponde a este plano de curadoria.")
    if state["status"] == "completed":
        return get_job(root, scope, job_id)
    if not state.get("validation"):
        raise ValueError("Aguarde a conferência do plano antes de iniciar a retirada.")
    _launch(root, scope, job_id, "apply")
    return get_job(root, scope, job_id)


def pause_job(root, scope, job_id, expected_control_sha256):
    folder = _folder(root, scope, job_id)
    with _control(folder):
        state = _state(folder)
        if _control_identity(state) != _hash(expected_control_sha256):
            raise ValueError("Outra execução foi iniciada; consulte o estado antes de pedir a pausa.")
        if state["status"] == "completed":
            return _public(folder, state)
        state["pause_requested"] = True
        _save(folder, state)
    result = get_job(root, scope, job_id)
    result["pause_meaning"] = "A pausa ocorre antes do próximo lote. Um lote em andamento termina sua transação; a pausa não desfaz retiradas concluídas."
    return result


def resume_job(root, scope, job_id, expected_input_sha256):
    folder = _folder(root, scope, job_id)
    state = _state(folder)
    if state["input_sha256"] != _hash(expected_input_sha256):
        raise ValueError("A entrada da operação mudou; confira sua identidade.")
    if state["status"] == "completed":
        return get_job(root, scope, job_id)
    mode = state.get("mode") or (state["operation"] if state["operation"] in {"inspect", "read_member"} else "validate")
    if mode == "apply" and not state.get("validation"):
        raise ValueError("A validação anterior não está disponível para retomar esta retirada.")
    _launch(root, scope, job_id, mode)
    return get_job(root, scope, job_id)


def _launch(root, scope, job_id, mode):
    root = Path(root)
    folder = _folder(root, scope, job_id)
    if data_lock_held(_worker_lock(folder)):
        return
    with data_lock(root), _control(folder):
        state = _state(folder)
        if data_lock_held(_worker_lock(folder)):
            return
        with _threads_lock:
            previous = _threads.get(str(folder))
            if previous is not None and previous.is_alive():
                return
        state["generation"] += 1
        generation = state["generation"]
        state.update(status="queued", mode=mode, pause_requested=False, error=None)
        _save(folder, state)
        thread = threading.Thread(target=_run, args=(root, scope, job_id, mode, generation),
                                  name="omm-maintenance-" + job_id[:12], daemon=True)
        with _threads_lock:
            _threads[str(folder)] = thread
    thread.start()


def _update(folder, generation, **changes):
    with _control(folder):
        state = _state(folder)
        if state["generation"] != generation:
            raise RuntimeError("A posse da operação mudou; este executor não pode continuar.")
        state.update(changes)
        _save(folder, state)
        return state


def _recovered_accounting(root, batch, result, engine):
    """Recover figures only from a receipt the installed engine just verified."""
    if batch["engine"] == "copies-v2":
        return result  # This engine already derives its figures from its receipt.
    manifest = engine.normalize_manifest(batch["manifest"])
    with data_lock(root):
        raw, _ = engine.read_regular(engine.safe_path(root, manifest["closure"]["path"]), engine.MAX_TEXT_BYTES)
        _, _, receipt = engine.parse_completed_receipt(raw, manifest, batch["manifest_sha256"])
        gross = sum(item["bytes"] for item in manifest["files"])
        created = sum(item["bytes"] for item in receipt["created_core_files"])
        growth = len(raw) - manifest["closure"]["bytes"]
        return {**result, "files_removed": len(manifest["files"]), "logical_bytes_removed": gross,
                "new_core_file_bytes": created, "closure_growth_bytes": growth,
                "logical_net_reduction": gross - created - growth,
                "accounting_recovered_from_verified_receipt": True}


def _unchanged_before_staging(root, batch):
    """Prove a failed attempt did not begin a transaction; never infer from error text."""
    engine = _engines()[batch["engine"]]
    raw, identity = engine.prepare_manifest(batch["manifest"])
    if identity != batch["manifest_sha256"]:
        return False
    if batch["engine"] == "large-v1":
        manifest = engine.normalize_manifest(raw)
        stage = engine.stage_path(root, identity, manifest["scope"])
        files = manifest["files"]
        closure = manifest["closure"]
    else:
        manifest = raw
        stage = engine.stage_path(root, manifest, identity)
        files = engine.planned_files(manifest)
        closure = {"path": manifest["closure_path"], "sha256": manifest["closure_sha256"], "bytes": manifest["closure_bytes"]}
    with data_lock(root):
        if stage.exists() or stage.is_symlink():
            return False
        for item in [closure, *files]:
            engine.verify_file(root, item["path"], item["sha256"], item["bytes"])
    return True


def _run(root, scope, job_id, mode, generation):
    folder = _folder(root, scope, job_id)
    with data_lock(_worker_lock(folder)):
        state = _state(folder)
        if state["generation"] != generation:
            return
        active_batch = None
        try:
            payload = _json(folder / "input.json", MAX_PLAN_BYTES)
            if _sha(_bytes(payload)) != state["input_sha256"]:
                raise ValueError("A entrada persistida mudou depois da conferência.")
            _update(folder, generation, status={"validate": "validating", "apply": "applying", "inspect": "inspecting", "read_member": "inspecting"}[mode])
            last_progress = [0.0]

            def progress(event, detail=None, **kwargs):
                now = time.monotonic()
                if now - last_progress[0] < 0.25 and event not in {"archive_verified", "before_commit", "after_commit", "after_purged_receipt"}:
                    return
                last_progress[0] = now
                _update(folder, generation, progress={"event": event, **(detail or {}), **kwargs})

            if mode == "inspect":
                from .artifact_inventory import inspect_archive as inspect
                result = inspect(root, scope, payload["parts"], payload["archive_sha256"],
                                 payload["archive_bytes"], payload["format"], folder / "inspection", progress=progress)
                _update(folder, generation, status="completed", inspection=result)
                return
            if mode == "read_member":
                from .artifact_inventory import read_member
                source_folder = _folder(root, scope, payload["inspection_id"])
                source_state = _state(source_folder)
                request = _json(source_folder / "input.json", MAX_PLAN_BYTES)
                if (source_state["status"] != "completed" or source_state.get("operation") != "inspect"
                        or _sha(_bytes(request)) != payload["inspection_input_sha256"]
                        or source_state["input_sha256"] != payload["inspection_input_sha256"]
                        or source_state["inspection"]["inspection_sha256"] != payload["inspection_sha256"]):
                    raise ValueError("A inspeção usada como origem não confere mais.")
                result = read_member(root, scope, request, source_folder / "inspection", payload["member_index"],
                                     payload["expected_sha256"], payload["offset"], payload["max_bytes"], progress=progress,
                                     expected_inspection_sha256=payload["inspection_sha256"])
                _atomic(folder / "result.json", result)
                _update(folder, generation, status="completed", result_available=True, result_sha256=_sha(_bytes(result)))
                return
            plan, identity = validate_plan(payload, scope)
            if identity != state["plan_sha256"]:
                raise ValueError("O plano persistido mudou de identidade.")
            engines = _engines()
            dependencies = {b["name"]: {"script_sha256": b["script_sha256"], "manifest_sha256": b["manifest_sha256"],
                                        "manifest": b["manifest"]} for b in plan["batches"] if b["engine"] == "large-v1"}
            results = state.get("results", {}) if mode == "apply" and state.get("data_changes_possible") else {}
            for index, batch in enumerate(plan["batches"]):
                if _state(folder).get("pause_requested"):
                    _update(folder, generation, status="paused", results=results)
                    return
                attempts = _state(folder).get("batch_attempts", {})
                if mode == "apply" and batch["name"] not in attempts:
                    attempts[batch["name"]] = {"manifest_sha256": batch["manifest_sha256"], "started_at": _now(),
                        "validation_status": state.get("validation", {}).get("batches", {}).get(batch["name"])}
                _update(folder, generation, current_batch=batch["name"], batch_number=index + 1,
                        batches_total=len(plan["batches"]), data_changes_possible=(mode == "apply" or state.get("data_changes_possible", False)))
                if mode == "apply":
                    _update(folder, generation, batch_attempts=attempts, transaction_pending=True)
                    active_batch = batch
                engine = engines[batch["engine"]]
                api = engine.native_api(progress=progress)
                api["dependency_manifests"] = dependencies
                result = engine.run_cleanup(root, batch["manifest"], batch["manifest_sha256"], api, apply=mode == "apply")
                prior = results.get(batch["name"])
                if mode == "apply" and result.get("status") in FINISHED:
                    baseline = attempts[batch["name"]]["validation_status"]
                    result["completion_basis"] = "before_validation" if baseline == "already_completed" else "after_validation"
                    if result["status"] == "already_completed" and result["completion_basis"] == "after_validation":
                        result = _recovered_accounting(root, batch, result, engine)
                        result["executor_attribution"] = "completion_observed_after_validation"
                if not (mode == "apply" and prior and prior.get("status") in FINISHED and result.get("status") == "already_completed"):
                    results[batch["name"]] = result
                _update(folder, generation, results=results,
                        **({"transaction_pending": False} if mode == "apply" and result.get("status") in FINISHED else {}))
                if mode == "apply" and result.get("status") in FINISHED:
                    active_batch = None
                allowed = FINISHED if mode == "apply" else VALIDATED
                if result.get("status") not in allowed:
                    _update(folder, generation, status="needs_resume", results=results)
                    return
            if mode == "validate":
                _update(folder, generation, status="ready", validation={"at": _now(), "plan_sha256": identity,
                    "batches": {k: v["status"] for k, v in results.items()},
                    "meaning": "Cada lote informa sua conferência. Dependências futuras e recuperação pendente serão verificadas novamente na aplicação."}, results={})
            else:
                applied = [r for r in results.values() if r.get("status") in FINISHED and r.get("completion_basis") == "after_validation"]
                _update(folder, generation, status="completed", transaction_pending=False, results=results,
                        accounting={"batches_completed_since_validation": len(applied),
                          "already_completed_at_validation": sum(r.get("completion_basis") == "before_validation" for r in results.values()),
                          "logical_net_reduction": sum(r.get("logical_net_reduction", r.get("logical_net_source_reduction", 0)) for r in applied),
                          "meaning": "Lotes cuja conclusão foi observada depois da validação, inclusive retomadas; não atribui todas as exclusões a esta chamada ou executor. Conclusões já verificadas na validação não são somadas novamente; espaço físico livre não foi medido."})
        except Exception as exc:
            from . import curation_engine, curation_copies
            known = isinstance(exc, (curation_engine.StopCleanup, curation_copies.StopCleanup, ValueError))
            blockers = getattr(exc, "blockers", [])
            error = {"type": type(exc).__name__, "message": str(exc)[:4000] if known else "A operação parou. Consulte o estado e retome sem remover seus registros.",
                     "blockers": blockers[:200], "blockers_count": len(blockers),
                     "write_outcome": "check_receipts" if mode == "apply" else "cleanup_not_started"}
            changes = {}
            if mode == "apply" and active_batch is not None:
                try:
                    if _unchanged_before_staging(root, active_batch):
                        changes["transaction_pending"] = False
                        error["write_outcome"] = "current_batch_unchanged_verified"
                except Exception:
                    pass  # Unknown or changed bytes require the ordinary receipt-based resume.
            _update(folder, generation, status="failed", error=error, **changes)


def guard_sync(root):
    """Do not merge or back up a partially applied new maintenance transaction."""
    sources = Path(root) / "sources"
    if not sources.exists():
        return
    for scope_dir in sources.iterdir():
        if not scope_dir.is_dir() or scope_dir.is_symlink():
            continue
        parent = _folder(root, scope_dir.name)
        if not parent.exists():
            continue
        for folder in parent.iterdir():
            if not HASH.fullmatch(folder.name):
                continue
            safe_path(Path(root), folder.relative_to(root).as_posix())
            state = _state(folder)
            pending = state.get("transaction_pending", state.get("data_changes_possible", False))
            if pending and state["status"] != "completed":
                raise ValueError("Há uma manutenção aplicada parcialmente. Retome-a antes de sincronizar ou enviar o backup.")


def is_maintenance_path(path):
    parts = Path(path).parts
    return ".omm-maintenance" in parts or any(p.startswith((".omm-large-curation-", ".omm-copy-retire-", ".omm-copy-retirement-", ".omm-text-retirement-")) for p in parts)
