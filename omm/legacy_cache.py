"""Qualify and quarantine a legacy ledger cache without opening arbitrary paths."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from . import artifact_inventory as inventory, curation_engine as engine, maintenance
from . import maintenance_backup
from .administration import _json, _page, _safe, _sha
from .errors import OMMError
from .locking import data_lock_held
from .models import now_iso
from .redaction import find_credentials

SCHEMA = "omm-exact-ledger-repair-cache-v1"
RECEIPT = "omm-legacy-ledger-quarantine-v1"
CACHE_PATTERN = re.compile(r"\.omm-ledger-repair-[a-f0-9]{16}")
MAX_CACHE = 1024 * 1024


class CacheValidationError(ValueError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _locations(omm, scope, name):
    if not engine.valid_scope(scope) or omm.project_catalog().canonical(scope) != scope:
        raise ValueError("Informe o escopo canônico.")
    if not isinstance(name, str) or not CACHE_PATTERN.fullmatch(name):
        raise ValueError("Informe apenas o nome de um cache legado de reconciliação.")
    base = f"sources/{scope}/artifacts/{name}"
    receipt = f"memory/admin-quarantine/{scope}/{name.removeprefix('.')}.json"
    return _safe(omm.root, base), _safe(omm.root, receipt)


def _cache_bytes(folder):
    if not folder.is_dir() or {path.name for path in folder.iterdir()} != {"state.json"}:
        raise CacheValidationError("unexpected_directory_entries", "O cache contém entradas inesperadas. Preserve-o para revisão.")
    return inventory._small(folder / "state.json", MAX_CACHE)


def _archive_map(raw):
    try:
        decoded = raw.decode("utf-8")
    except UnicodeError as exc:
        raise CacheValidationError("not_utf8", "O cache não tem UTF-8 válido.") from exc
    if find_credentials(decoded):
        raise CacheValidationError("possible_credential", "O cache contém uma possível credencial. Preserve-o para revisão.")
    try:
        value = json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise CacheValidationError("invalid_json", "O cache não contém JSON válido.") from exc
    if not isinstance(value, dict) or set(value) != {"schema", "identity", "identity_sha256", "records", "generated_script_sha256"}:
        raise CacheValidationError("unknown_envelope", "Estrutura de cache legado desconhecida.")
    identity, records, scripts = value["identity"], value["records"], value["generated_script_sha256"]
    if (value["schema"] != SCHEMA or not isinstance(identity, dict)
            or set(identity) != {"schema", "root", "policy", "bundle_sha256", "archives"}
            or identity["schema"] != SCHEMA
            or not isinstance(identity["root"], str) or not isinstance(identity["policy"], str)
            or not isinstance(identity["archives"], list) or not isinstance(records, list)
            or not 1 <= len(records) == len(identity["archives"]) <= 4096
            or not isinstance(scripts, dict) or not scripts
            or not all(isinstance(key, str) and engine.valid_hash(sha) for key, sha in scripts.items())
            or not engine.valid_hash(identity["bundle_sha256"])):
        raise CacheValidationError("identity_shape", "A identidade do cache legado não confere.")
    if _sha(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()) != value["identity_sha256"]:
        raise CacheValidationError("identity_digest", "O SHA da identidade do cache legado não confere.")

    archives = {}
    for record in identity["archives"]:
        if (not isinstance(record, dict)
                or set(record) != {"base_manifest_sha256", "bytes", "id", "recipe_bytes", "recipe_sha256", "script", "sha256"}
                or not all(engine.valid_hash(record[key]) for key in ("base_manifest_sha256", "recipe_sha256", "sha256"))
                or type(record["bytes"]) is not int or record["bytes"] <= 0
                or type(record["recipe_bytes"]) is not int or record["recipe_bytes"] <= 0
                or not isinstance(record["id"], str) or not isinstance(record["script"], str)
                or record["script"] not in scripts):
            raise CacheValidationError("archive_inventory", "Inventário de pacotes do cache inválido.")
        key = record["sha256"]
        if key in archives:
            raise CacheValidationError("duplicate_archive", "Pacote duplicado no cache legado.")
        archives[key] = (record["bytes"], record["script"], record["recipe_bytes"], record["recipe_sha256"])

    checked = set()
    for record in records:
        if (not isinstance(record, dict)
                or set(record) != {"archive_bytes", "archive_sha256", "declared_members_verified", "new_ledger",
                                   "parts_verified", "recipe_bytes", "recipe_sha256", "verified_utc"}
                or not engine.valid_hash(record["archive_sha256"])
                or record["archive_sha256"] in checked
                or type(record["archive_bytes"]) is not int or type(record["recipe_bytes"]) is not int
                or type(record["declared_members_verified"]) is not int or record["declared_members_verified"] < 0
                or type(record["parts_verified"]) is not int or record["parts_verified"] < 1
                or not isinstance(record["new_ledger"], dict) or not isinstance(record["verified_utc"], str)):
            raise CacheValidationError("verification_record_shape", "Resultado de verificação legado inválido.")
        key = record["archive_sha256"]
        expected = archives.get(key)
        if expected is None or (record["archive_bytes"], record["recipe_bytes"], record["recipe_sha256"]) != (
                expected[0], expected[2], expected[3]):
            raise CacheValidationError("verification_record_mismatch", "Resultado legado não corresponde ao pacote declarado.")
        checked.add(key)
    return {key: (item[0], item[1]) for key, item in archives.items()}


def _active_maintenance(root, artifacts):
    directory = inventory._path(root, (artifacts / ".omm-maintenance").relative_to(root).as_posix())
    active = []
    for folder in directory.glob("*"):
        if not maintenance.HASH.fullmatch(folder.name):
            continue
        safe = inventory._path(root, folder.relative_to(root).as_posix())
        state = maintenance._state(safe)
        if (state.get("status") in maintenance.ACTIVE or state.get("transaction_pending")
                or data_lock_held(maintenance._worker_lock(safe))):
            active.append(folder.name)
    return active


def _qualify(root, scope, job_id, archives):
    folder = maintenance._folder(root, scope, job_id)
    prefix = folder.relative_to(root).as_posix()
    maintenance_backup._check_job_files(root, folder)
    record = maintenance_backup._state_and_input(root, prefix)
    if record["state"]["operation"] != "curation" or record["state"]["status"] != "completed":
        raise ValueError("Informe uma curadoria concluída do mesmo escopo.")
    covered = set()
    for batch in record["input"]["batches"]:
        if batch["engine"] != "large-v1":
            continue
        manifest = engine.normalize_manifest(batch["manifest"])
        for package in manifest["archives"]:
            key = package["sha256"]
            if archives.get(key) == (package["bytes"], batch["name"]):
                covered.add(key)
    if covered != archives.keys():
        raise ValueError("A curadoria concluída não cobre integralmente os pacotes do cache.")
    receipts = maintenance_backup._receipts(root, {prefix: record})
    if not receipts:
        raise ValueError("Não foram encontrados recibos verificáveis.")
    return receipts


def _read_receipt(path, scope, name):
    envelope = json.loads(inventory._small(path, 2 * MAX_CACHE))
    receipt = envelope["receipt"]
    raw = base64.b64decode(envelope["payload_base64"], validate=True)
    if (receipt["schema"] != RECEIPT or receipt["scope"] != scope or receipt["cache"] != name
            or not maintenance.HASH.fullmatch(receipt["job_id"])
            or len(raw) > MAX_CACHE or receipt["bytes"] != len(raw) or receipt["sha256"] != _sha(raw)):
        raise ValueError("A cópia de contingência não confere com o recibo.")
    return receipt, raw


def validate_quarantine_file(root, path):
    parts = path.relative_to(root).parts
    if (len(parts) != 4 or not engine.valid_scope(parts[2]) or path.suffix != ".json"
            or not CACHE_PATTERN.fullmatch("." + path.stem)):
        raise ValueError("Arquivo desconhecido na área de quarentena.")
    _read_receipt(_safe(root, path.relative_to(root).as_posix()), parts[2], "." + path.stem)


def _persist(root, path, raw):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    git = root / ".git"
    if git.is_symlink():
        raise ValueError("O diretório Git é simbólico.")
    with tempfile.NamedTemporaryFile(dir=git if git.is_dir() else root, prefix=".omm-quarantine-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(pending, path)
            for parent in path.parents:
                engine.fsync_dir(parent)
                if parent == root:
                    break
        finally:
            pending.unlink(missing_ok=True)


def quarantine(omm, scope, name, job_id, expected_sha256=None, dry_run=True, confirmed=False):
    if not isinstance(job_id, str) or not maintenance.HASH.fullmatch(job_id):
        raise ValueError("Informe o ID completo da curadoria concluída.")
    if not dry_run and (confirmed is not True or not engine.valid_hash(expected_sha256)):
        raise ValueError("Confirme a retirada explicitamente e informe o SHA do cache.")
    with omm.operation_lock():
        folder, destination = _locations(omm, scope, name)
        src = folder / "state.json"
        if _active_maintenance(omm.root, folder.parent):
            raise ValueError("Há manutenção ativa ou incompleta neste escopo.")
        if destination.exists():
            receipt, saved = _read_receipt(destination, scope, name)
            if receipt["job_id"] != job_id or (expected_sha256 is not None and receipt["sha256"] != expected_sha256):
                raise ValueError("A identidade da quarentena existente é diferente.")
            if not src.exists() and not src.is_symlink():
                if folder.exists() and any(folder.iterdir()):
                    raise ValueError("O diretório agora contém outras entradas.")
                if not dry_run and folder.exists():
                    folder.rmdir()
                    engine.fsync_dir(folder.parent)
                return receipt | {"status": "quarantined", "dry_run": dry_run}
        else:
            receipt, saved = None, None

        raw = _cache_bytes(folder)
        sha = _sha(raw)
        if (expected_sha256 is not None and sha != expected_sha256) or (saved is not None and saved != raw):
            raise ValueError("O cache mudou após a conferência.")
        archives = _archive_map(raw)
        receipts = _qualify(omm.root, scope, job_id, archives)
        proposed = {"schema": RECEIPT, "scope": scope, "cache": name, "job_id": job_id,
                    "sha256": sha, "bytes": len(raw), "archives_covered": len(archives),
                    "curation_receipts": receipts, "recovery": destination.relative_to(omm.root).as_posix()}
        if dry_run:
            return proposed | {"status": "eligible", "dry_run": True}
        if receipt is None:
            receipt = proposed | {"preserved_at": now_iso()}
            _persist(omm.root, destination, _json({"receipt": receipt, "payload_base64": base64.b64encode(raw).decode("ascii")}))
        recovered, saved = _read_receipt(destination, scope, name)
        if recovered != receipt or saved != raw or _cache_bytes(folder) != raw:
            raise ValueError("A releitura não confere. O original foi preservado.")
        src.unlink()
        engine.fsync_dir(folder)
        folder.rmdir()
        engine.fsync_dir(folder.parent)
        return receipt | {"status": "quarantined", "dry_run": False}


def read_quarantine(omm, scope, name, expected_sha256, offset=0, max_bytes=65536):
    inventory._integer(offset, 0, MAX_CACHE, "Posição inválida.")
    inventory._integer(max_bytes, 1, 65536, "Peça até 65536 bytes.")
    with omm.operation_lock():
        _, path = _locations(omm, scope, name)
        receipt, raw = _read_receipt(path, scope, name)
        if receipt["sha256"] != inventory._hash(expected_sha256) or offset > len(raw):
            raise ValueError("O SHA ou a posição não corresponde à cópia.")
        chunk = raw[offset:offset + max_bytes]
        end = offset + len(chunk)
        return {"receipt": receipt, "offset": offset, "next_offset": end if end < len(raw) else None,
                "chunk_sha256": hashlib.sha256(chunk).hexdigest(), "content_base64": base64.b64encode(chunk).decode("ascii")}


def list_residues(omm, scope, cursor=None, limit=25):
    from .admin_recovery import _STAGE
    with omm.operation_lock():
        base, custody = _locations(omm, scope, ".omm-ledger-repair-" + "0" * 16)
        try:
            callers = _active_maintenance(omm.root, base.parent)
            jobs = {"active_or_pending_count": len(callers), "active_or_pending_ids": callers[:10]}
        except (OSError, ValueError, KeyError, TypeError):
            jobs = {"active_or_pending_count": None, "status": "needs_review"}
        items = []
        for path in base.parent.glob(".omm-*"):
            name = path.name
            if not (CACHE_PATTERN.fullmatch(name) or _STAGE.fullmatch(name) or name == ".omm-maintenance"):
                continue
            row = {"path": path.relative_to(omm.root).as_posix(), "bytes": None, "sha256": None,
                   "eligible": False}
            if not stat.S_ISDIR(path.stat(follow_symlinks=False).st_mode):
                row.update(type="unsafe", status="preserve")
            elif name == ".omm-maintenance":
                row.update(type="native_control", status="protected", dependencies=["recibos e operações nativas"])
            elif _STAGE.fullmatch(name):
                row.update(type="legacy_stage", status="needs_stage_review",
                           dependencies=["diário e lote sucessor"], eligibility_tool="admin_retire_superseded_stage")
                journal = path / "journal.json"
                if journal.exists():
                    try:
                        raw = inventory._small(journal, MAX_CACHE)
                    except (OSError, ValueError):
                        row["status"] = "preserve_unknown"
                    else:
                        row.update(bytes=len(raw), sha256=_sha(raw), measured_file="journal.json")
            else:
                try:
                    raw = _cache_bytes(path)
                    row.update(bytes=len(raw), sha256=_sha(raw), measured_file="state.json")
                    archives = _archive_map(raw)
                except CacheValidationError as exc:
                    row.update(type="legacy_cache", status="preserve_unknown", diagnostic=exc.reason)
                except (OSError, OMMError, ValueError, TypeError, KeyError, RecursionError):
                    row.update(type="legacy_cache", status="preserve_unknown", diagnostic="unreadable_or_invalid")
                else:
                    row.update(type="legacy_cache", status="needs_qualification",
                               dependencies=["curadoria concluída", "recibos e arquivos preservados"],
                               archives=len(archives), eligibility_tool="admin_quarantine_legacy_cache")
            items.append(row)
        for path in custody.parent.glob("omm-ledger-repair-*.json"):
            name = "." + path.stem
            if not CACHE_PATTERN.fullmatch(name):
                continue
            relative = path.relative_to(omm.root).as_posix()
            row = {"path": relative, "type": "quarantine_receipt", "eligible": False}
            try:
                receipt, _ = _read_receipt(_safe(omm.root, relative), scope, name)
            except (OSError, ValueError, TypeError, KeyError):
                row["status"] = "preserve_unknown"
            else:
                original = base.parent / name / "state.json"
                row.update(status="original_present" if original.exists() else "quarantined",
                           cache=name, sha256=receipt["sha256"], bytes=receipt["bytes"], job_id=receipt["job_id"])
            items.append(row)
        result = _page(items, "path", cursor, limit)
        return result | {"count": len(items), "ordinary_sources": "admin_list_sources",
                         "operations": "list_maintenance_jobs", "operation_locks": jobs}
