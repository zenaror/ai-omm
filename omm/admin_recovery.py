"""Qualify legacy transaction leftovers without a terminal or arbitrary file deletion."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import stat

from . import curation_engine as engine, maintenance
from .administration import _safe, _sha

_STAGE = re.compile(r"\.omm-(?:large-curation|copy-retire|copy-retirement|text-retirement)-[a-f0-9]{16}")


def list_stages(omm, scope):
    if not engine.valid_scope(scope):
        raise ValueError("Escopo inválido.")
    with omm.operation_lock():
        base = _safe(omm.root, f"sources/{scope}/artifacts")
        items = []
        for path in sorted(base.glob(".omm-*")):
            if not _STAGE.fullmatch(path.name):
                continue
            if path.is_symlink() or not path.is_dir():
                items.append({"path": path.relative_to(omm.root).as_posix(), "status": "unsafe_type"})
                continue
            children = sorted(path.iterdir())
            items.append({"path": path.relative_to(omm.root).as_posix(),
                          "entries": [p.name for p in children[:30]],
                          "entries_count": len(children),
                          "held_entries": len(list((path / "held").iterdir()))
                          if (path / "held").is_dir() and not (path / "held").is_symlink() else None,
                          "status": "needs_qualification"})
        return {"items": items}


def _batch(root, scope, parts, name):
    plan, _ = maintenance._plan_from_artifacts(root, scope, parts, "json.gz")
    batch = next((b for b in plan["batches"] if b["name"] == name), None)
    if not batch or batch["engine"] != "large-v1":
        raise ValueError("Informe um lote large-v1 existente no plano.")
    return batch["manifest"], batch["manifest_sha256"]


def _file_digest(path):
    meta = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        raise ValueError("Arquivo temporário com tipo/vínculo inesperado.")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    after = path.stat(follow_symlinks=False)
    if size != meta.st_size or (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns):
        raise ValueError("Arquivo temporário mudou durante a leitura.")
    return {"name": path.name, "bytes": size, "sha256": digest.hexdigest()}


def retire_superseded(omm, scope, old_parts, old_batch, new_parts, new_batch,
                      expected_stage_sha256, dry_run):
    """Only a generated, never-published nucleus superseded by a verified receipt."""
    if not engine.valid_scope(scope):
        raise ValueError("Escopo inválido.")
    with omm.operation_lock():
        root = omm.root
        old_raw, old_sha = _batch(root, scope, old_parts, old_batch)
        new_raw, new_sha = _batch(root, scope, new_parts, new_batch)
        old = engine.normalize_manifest(old_raw)
        new = engine.normalize_manifest(new_raw)
        if (old_sha == new_sha or old["closure"]["path"] != new["closure"]["path"]
                or old["closure"]["sha256"] != new["closure"]["sha256"]
                or sorted(old["files"], key=lambda f: f["path"]) != sorted(new["files"], key=lambda f: f["path"])):
            raise ValueError("A substituição não corresponde à mesma seleção e fechamento.")
        stage = engine.stage_path(root, old_sha, scope)
        # No destructive work until the successor's purged receipt, all absent
        # originals and the complete retained nucleus have been verified.
        report = engine.run_cleanup(root, new_raw, new_sha, engine.native_api(), apply=False)
        if report.get("status") != "already_completed":
            raise ValueError("O lote substituto ainda não está integralmente concluído.")
        if not stage.exists():
            return {"status": "already_absent", "path": stage.relative_to(root).as_posix()}
        engine.check_stage(stage, old)
        held = stage / "held"
        if held.exists() and any(held.iterdir()):
            raise ValueError("Há originais retidos; não podem ser retirados por esta operação.")
        entries = {p.name for p in stage.iterdir()}
        if entries - {"held", "journal.json", "core.pending"}:
            raise ValueError("A área contém resultados ou metadados inesperados; preserve-a.")
        journal_path = stage / "journal.json"
        if journal_path.exists():
            raw, _ = engine.read_regular(journal_path, engine.MAX_MANIFEST_BYTES)
            journal = json.loads(raw)
            engine.validate_journal(root, old, old_sha, journal)
            if (journal["phase"] != "preparing" or journal.get("core") is not None
                    or any(journal.get(k) for k in ("core_intents", "core_receipts", "created_core_files",
                                                    "closure_committed_sha256", "closure_purged_sha256"))):
                raise ValueError("O diário indica publicação ou movimentação; não é resíduo inicial.")
        elif "core.pending" in entries:
            raise ValueError("Núcleo sem diário; preserve para revisão.")
        files = [_file_digest(stage / name) for name in sorted(entries - {"held"})]
        identity = _sha(engine.json_bytes({"old": old_sha, "successor": new_sha, "files": files,
                                           "held_directory": held.exists()}))
        result = {"status": "eligible", "path": stage.relative_to(root).as_posix(),
                  "stage_sha256": identity, "files": files, "dry_run": dry_run,
                  "bytes": sum(f["bytes"] for f in files), "successor_verified": True}
        if dry_run:
            return result
        if expected_stage_sha256 != identity:
            raise ValueError("Confirme o SHA da área qualificada antes de retirar.")
        # Delete only generated temp bytes, then the empty held directory,
        # then the journal last. A crash never loses held originals.
        pending = stage / "core.pending"
        if pending.exists():
            pending.unlink()
            engine.fsync_dir(stage)
        if held.exists():
            held.rmdir()
        if journal_path.exists():
            journal_path.unlink()
        stage.rmdir()
        engine.fsync_dir(stage.parent)
        return result | {"status": "retired", "physical_space_freed_measured": False}
