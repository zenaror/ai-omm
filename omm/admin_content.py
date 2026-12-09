"""Bounded history access and selective, non-destructive recovery."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from .administration import _safe, _sha, _page
from .redaction import find_credentials
from .source_documents import _editable_source
from . import maintenance_backup

MAX_SOURCE = 20 * 1024 * 1024


def list_imports(omm, cursor, limit):
    with omm.operation_lock():
        directory = _safe(omm.root, "memory/imports")
        items = []
        for path in directory.glob("*.json"):
            if path.is_symlink() or not path.is_file():
                continue
            raw = path.read_bytes()
            data = json.loads(raw)
            items.append({"id": path.stem, "status": data.get("status"),
                          "platform": data.get("platform"), "records": len(data.get("records", [])),
                          "sha256": _sha(raw)})
        return _page(items, "id", cursor, limit)


def read_import(omm, import_id, offset, limit, expected_sha256=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", import_id) or offset < 0 or not 1 <= limit <= 20:
        raise ValueError("Identificador ou janela inválida.")
    with omm.operation_lock():
        raw = _safe(omm.root, "memory/imports/" + import_id + ".json").read_bytes()
        sha = _sha(raw)
        if expected_sha256 is not None and sha != expected_sha256:
            raise ValueError("A importação mudou desde a leitura.")
        data = json.loads(raw)
        rows = data.get("records", [])
        return {"id": import_id, "sha256": sha, "status": data.get("status"),
                "items": rows[offset:offset + limit],
                "next_offset": offset + limit if offset + limit < len(rows) else None}


def list_handoffs(omm, scope, cursor, limit, expected_snapshot):
    if cursor < 0 or not 1 <= limit <= 50:
        raise ValueError("Janela inválida.")
    with omm.operation_lock():
        path = _safe(omm.root, "memory/handoffs.jsonl")
        with path.open("rb") as stream:
            import os
            st = os.fstat(stream.fileno())
            snapshot = _sha(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}".encode())
            if cursor and expected_snapshot != snapshot:
                raise ValueError("O histórico mudou; reinicie a listagem.")
            if cursor > st.st_size:
                raise ValueError("Cursor inválido.")
            if cursor:
                stream.seek(cursor - 1)
                if stream.read(1) != b"\n":
                    raise ValueError("Use o cursor devolvido pela listagem.")
            rows = []
            for _ in range(1000):
                raw = stream.readline()
                if not raw:
                    break
                if not raw.strip():
                    continue
                data = json.loads(raw)
                if scope is not None and data.get("scope", "default") not in omm.project_catalog().family(scope):
                    continue
                rows.append({k: data.get(k) for k in ("scope", "status", "updated_at", "updated_by",
                                                      "workstream_id", "git_revision")} |
                            {"summary_preview": str(data.get("summary", ""))[:500], "sha256": _sha(raw)})
                if len(rows) >= limit:
                    break
            offset = stream.tell()
        return {"items": rows, "snapshot": snapshot, "next_cursor": offset if offset < st.st_size else None}


def _plain_source(omm, path):
    if not isinstance(path, str) or "\\" in path or any(ord(c) < 32 for c in path):
        raise ValueError("Caminho inválido.")
    parts = PurePosixPath(path).parts
    if (len(parts) < 3 or parts[0] != "sources" or path != "/".join(parts)
            or any(p.startswith(".") for p in parts) or not path.endswith(".md")):
        raise ValueError("Use um Markdown comum em sources/<projeto>/.")
    _editable_source(path)
    if omm.project_catalog().canonical(parts[1]) != parts[1]:
        raise ValueError("Use o caminho canônico atual, não um alias.")
    return _safe(omm.root, path)


def _restore_guard(omm, path, target):
    # Refuse to replace receipts, including legacy curation receipts.
    if target.is_file():
        if target.stat().st_size > MAX_SOURCE:
            raise ValueError("Fonte excede o limite.")
        raw = target.read_bytes()
        if b"omm-curation" in raw.lower() or b"omm-large-curation" in raw.lower():
            raise ValueError("Recibo de curadoria: use o fluxo de retomada.")
    # New native maintenance plans/receipts have exact paths.
    # Inspect their input independently: an unrelated legacy stage must not
    # disable ordinary selective recovery.
    from . import maintenance as mt
    for scope_dir in (omm.root / "sources").iterdir():
        if scope_dir.is_symlink() or not scope_dir.is_dir():
            continue
        folder = scope_dir / "artifacts" / ".omm-maintenance"
        if not folder.exists():
            continue
        # Use validator rather than guessing a pending plan's dependencies.
        result = maintenance_backup.validate_maintenance(omm.root, check_receipts=False)
        if path in maintenance_backup.receipt_paths(result["jobs"]):
            raise ValueError("Fonte protegida por um plano de manutenção.")
        break


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=30, check=False)
    if result.returncode:
        raise ValueError("A versão não está disponível no histórico Git local.")
    return result.stdout


def list_source_versions(omm, path, limit):
    if not 1 <= limit <= 50:
        raise ValueError("Limite inválido.")
    with omm.operation_lock():
        _plain_source(omm, path)
        raw = _git(omm.root, "log", "-n", str(limit), "--format=%H%x09%aI", "HEAD", "--", path)
        return {"path": path, "items": [{"revision": a, "date": b}
                    for a, b in (line.split("\t", 1) for line in raw.decode().splitlines())]}


def restore_source(omm, path, revision, expected_current_sha256, expected_version_sha256, dry_run):
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Informe a revisão Git completa da listagem.")
    with omm.operation_lock():
        target = _plain_source(omm, path)
        _restore_guard(omm, path, target)
        _git(omm.root, "merge-base", "--is-ancestor", revision, "HEAD")
        entry = _git(omm.root, "ls-tree", "-z", revision, "--", path)
        if not entry.startswith((b"100644 blob ", b"100755 blob ")) or entry.count(b"\0") != 1:
            raise ValueError("A versão não é um arquivo Markdown comum.")
        object_ref = revision + ":" + path
        size = int(_git(omm.root, "cat-file", "-s", object_ref))
        if not 0 < size <= MAX_SOURCE:
            raise ValueError("Versão vazia ou grande demais.")
        raw = _git(omm.root, "cat-file", "blob", object_ref)
        content = raw.decode("utf-8")
        if len(raw) != size or not content.strip() or find_credentials(content):
            raise ValueError("Versão inválida ou com possível credencial.")
        if b"omm-curation" in raw.lower():
            raise ValueError("Não restaure recibos por esta operação.")
        before = _sha(target.read_bytes()) if target.exists() else None
        after = _sha(raw)
        result = {"path": path, "revision": revision, "before_sha256": before,
                  "version_sha256": after, "bytes": size, "dry_run": dry_run}
        if dry_run:
            return result
        if before != expected_current_sha256 or after != expected_version_sha256:
            raise ValueError("Confirme os dois hashes da simulação.")
        if before is None:
            parts = PurePosixPath(path).parts
            omm.import_source(parts[1], "/".join(parts[2:]), content)
        else:
            omm.replace_source(path, content, before)
        return result | {"restored": True, "git_history_changed": False}


def copy_source(omm, path, destination, expected_sha256, dry_run):
    with omm.operation_lock():
        source = _plain_source(omm, path)
        target = _plain_source(omm, destination)
        _restore_guard(omm, path, source)
        if not source.is_file() or target.exists() or source.stat().st_size > MAX_SOURCE:
            raise ValueError("Origem ausente ou destino ocupado.")
        raw = source.read_bytes()
        if _sha(raw) != expected_sha256:
            raise ValueError("Origem mudou desde a leitura.")
        content = raw.decode("utf-8")
        if find_credentials(content):
            raise ValueError("Possível credencial.")
        if not dry_run:
            parts = PurePosixPath(destination).parts
            omm.import_source(parts[1], "/".join(parts[2:]), content)
        return {"path": path, "destination": destination, "sha256": expected_sha256,
                "dry_run": dry_run, "original_retained": True,
                "note": "Referências relativas não são reescritas. Revise o destino antes de retirar a origem."}
