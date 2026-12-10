"""Bounded history access and selective, non-destructive recovery."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from .administration import _safe, _sha, _page, _atomic, _json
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
            scopes = None if scope is None else set(omm.project_catalog().family(scope))
            for _ in range(1000):
                raw = stream.readline()
                if not raw:
                    break
                if not raw.strip():
                    continue
                data = json.loads(raw)
                if scopes is not None and data.get("scope", "default") not in scopes:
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


def _receipt_marker(raw):
    return bool(re.search(rb"(?i)omm[-a-z]*?(?:retirement|curation)[-a-z0-9]*", raw))


def _restore_guard(omm, path, target):
    # Refuse to replace receipts, including legacy curation receipts.
    if target.is_file():
        if target.stat().st_size > MAX_SOURCE:
            raise ValueError("Fonte excede o limite.")
        raw = target.read_bytes()
        if _receipt_marker(raw):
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
        if _receipt_marker(raw):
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


def _history_records(omm, staged, actor):
    """Deterministic identity makes recovery after a partial write nonduplicating."""
    from uuid import UUID, uuid5
    from .models import MemoryRecord
    catalog = omm.project_catalog()
    workstream = staged.get("workstream_id")
    if workstream and not any(w["id"] == workstream for w in omm.store.workstreams()):
        raise ValueError("Frente de trabalho desconhecida.")
    records = []
    for i, value in enumerate(staged["records"]):
        r = MemoryRecord(
            id=str(uuid5(UUID("66031f32-81b6-4f05-a375-955dfce0c2bc"), staged["id"] + ":" + str(i))),
            kind=value["kind"], title=value["title"], content=value["content"],
            source=value.get("source") or staged["source_ref"], created_by=actor,
            created_at=staged["staged_at"], status="active",
            confidence=value.get("confidence"), role=value.get("role"),
            evidence=list(value.get("evidence", [])) + [staged["source_ref"]],
            tags=list(value.get("tags", [])) + ["source-platform:" + staged["platform"]],
            scope=catalog.write_scope(value.get("scope", "default")),
            session_id=staged["session_id"], workstream_id=workstream)
        omm._validate_memory_input(r)
        records.append(r)
    return records


def stage_import(omm, bundle, request_id):
    from .history import _validate_bundle
    from .models import now_iso
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", request_id):
        raise ValueError("Identificador inválido.")
    raw = _json(bundle)
    if len(raw) > 1024 * 1024 or find_credentials(raw.decode()):
        raise ValueError("Importação grande demais ou com possível credencial.")
    value = _validate_bundle(raw)
    if len(value["records"]) > 100:
        raise ValueError("Divida a importação em lotes de até 100 anotações.")
    with omm.operation_lock():
        path = _safe(omm.root, "memory/imports/native-" + request_id + ".json")
        digest = _sha(raw)
        if path.exists():
            existing = path.read_bytes()
            data = json.loads(existing)
            if data.get("input_sha256") != digest:
                raise ValueError("Identificador já usado com outra importação.")
            return {"id": data["id"], "status": data["status"], "sha256": _sha(existing)}
        staged = {"id": path.stem, "format": value["format"], "platform": value["platform"],
                  "session_id": value["session_id"], "source_ref": value["source_ref"],
                  "workstream_id": value.get("workstream_id"), "status": "pending_review",
                  "records": value["records"], "staged_at": now_iso(), "input_sha256": digest}
        _history_records(omm, staged, "pending-review")
        encoded = _json(staged)
        _atomic(path, encoded)
        return {"id": staged["id"], "status": staged["status"], "sha256": _sha(encoded)}


def review_import(omm, import_id, expected_sha256, approve, actor):
    from .models import now_iso
    from .history import _validate_bundle
    from uuid import UUID
    native = bool(re.fullmatch(r"native-[A-Za-z0-9][A-Za-z0-9_-]{0,79}", import_id))
    if not native:
        try:
            if str(UUID(import_id)) != import_id:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Identificador de importação inválido.") from None
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 120 or find_credentials(actor):
        raise ValueError("Informe o responsável pela revisão.")
    with omm.operation_lock():
        path = _safe(omm.root, "memory/imports/" + import_id + ".json")
        raw = path.read_bytes()
        staged = json.loads(raw)
        if _sha(raw) != expected_sha256:
            raise ValueError("Importação mudou; leia o SHA atual.")
        if staged.get("id") != import_id or staged["status"] not in {"pending_review", "applying"}:
            raise ValueError("Importação já revisada ou identidade inválida.")
        if not native:
            if len(raw) > 1024 * 1024 or len(staged.get("records", [])) > 100 or find_credentials(raw.decode()):
                raise ValueError("Importação legada excede os limites ou contém possível credencial.")
            _validate_bundle(raw)
            if staged["status"] == "applying" and staged.get("admin_review_version") != 1:
                raise ValueError("A revisão anterior não tem identidade nativa.")
            if staged["status"] == "pending_review":
                # The old CLI wrote records with random IDs before updating the
                # import. A matching session or source could mean partial prior
                # acceptance; refuse both approval and rejection until reviewed.
                source_ref = staged["source_ref"]
                session_id = staged["session_id"]
                if any(r.session_id == session_id or r.source == source_ref
                       or source_ref in r.evidence for r in omm.records()):
                    raise ValueError("Há anotações com a mesma sessão ou origem; concilie antes de revisar o lote legado.")
        if staged["status"] == "applying":
            if not approve or staged.get("approved_by") != actor:
                raise ValueError("Retome a aprovação anterior com o mesmo responsável.")
        elif not approve:
            staged.update(status="rejected", reviewed_by=actor, reviewed_at=now_iso())
            _atomic(path, _json(staged))
            return {"id": import_id, "status": "rejected"}
        records = _history_records(omm, staged, actor)
        # Mark intent before writing the batch. The stable records are checked on retry.
        if staged["status"] != "applying":
            staged.update(status="applying", approved_by=actor, admin_review_version=1)
            _atomic(path, _json(staged))
        current = {r.id: r for r in omm.records()}
        pending = []
        for r in records:
            if r.id in current:
                if current[r.id].to_json() != r.to_json():
                    raise ValueError("Anotação já importada divergiu; revisão necessária.")
            else:
                pending.append(r)
        available, was_current = omm._note_index_snapshot()
        omm.store.append_many(pending)
        index_pending = omm._index_written_notes(pending, available, was_current) if pending else True
        staged.update(status="accepted", accepted_by=actor, accepted_at=now_iso(),
                      record_ids=[r.id for r in records])
        _atomic(path, _json(staged))
        return {"id": import_id, "status": "accepted", "records": len(records),
                "index_pending": index_pending}


def _registry_path(omm, kind, name):
    part = r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}"
    if kind == "skill" and re.fullmatch(part, name):
        return _safe(omm.root, "skills/" + name + "/SKILL.md")
    if kind == "role" and re.fullmatch(part + r"(?:/" + part + r")*", name):
        return _safe(omm.root, "memory/roles/" + name + ".md")
    raise ValueError("Nome inválido.")


def registry_retire(omm, kind, name, expected_sha256, dry_run):
    """Conservative literal-reference check; unknown/invalid files block retirement."""
    from urllib.parse import unquote_to_bytes
    with omm.operation_lock():
        target = _registry_path(omm, kind, name)
        if not target.is_file():
            raise FileNotFoundError("Registro ausente.")
        raw = target.read_bytes()
        if _sha(raw) != expected_sha256:
            raise ValueError("Registro mudou desde a leitura.")
        relative = target.relative_to(omm.root).as_posix()
        token = name.encode().lower()
        # Name boundaries avoid matching substrings, while full paths cover
        # references such as role_file or Markdown links.
        pattern = re.compile(rb"(?<![a-z0-9_.-])" + re.escape(token) + rb"(?![a-z0-9_.-])")
        full = relative.encode().lower()
        blockers = []
        count = 0
        for base in ("memory", "skills", "sources"):
            directory = _safe(omm.root, base)
            import os
            for parent, dirs, files in os.walk(directory, followlinks=False):
                p = Path(parent)
                if any((p / d).is_symlink() for d in dirs):
                    raise ValueError("Há um diretório simbólico no acervo; revise a integridade.")
                for filename in files:
                    path = p / filename
                    if path == target or path.suffix.lower() not in {".md", ".json", ".jsonl"}:
                        continue
                    if path.is_symlink() or not path.is_file():
                        raise ValueError("Há um arquivo não regular no acervo.")
                    with path.open("rb") as stream:
                        for line in stream:
                            lower = line.lower()
                            if b"%" in lower:
                                lower += b"\n" + unquote_to_bytes(lower)
                            if full in lower or pattern.search(lower):
                                count += 1
                                if len(blockers) < 50:
                                    blockers.append(path.relative_to(omm.root).as_posix())
                                break
        result = {"path": relative, "sha256": expected_sha256, "dry_run": dry_run,
                  "reference_count": count, "references": blockers,
                  "eligible": count == 0}
        if not dry_run and count == 0:
            target.unlink()
            result["deleted"] = True
        else:
            result["deleted"] = False
        return result



def _source_references(omm, path, sha, ignore=()):
    """Conservative literal references, including historical and escaped paths."""
    import html
    import os
    from urllib.parse import unquote_to_bytes
    name = PurePosixPath(path).name
    tokens = {v.lower().encode("utf-8") for v in (path, name, sha, sha[:8])}
    for value in (path, name):
        tokens.add(json.dumps(value, ensure_ascii=True)[1:-1].lower().encode())
    ignored = {path, *ignore}
    count, examples = 0, []
    for base in ("memory", "skills", "sources"):
        directory = _safe(omm.root, base)
        for parent, dirs, files in os.walk(directory, followlinks=False):
            folder = Path(parent)
            if any((folder / d).is_symlink() for d in dirs):
                raise ValueError("Diretório simbólico no acervo; confira a integridade.")
            for file in files:
                target = folder / file
                if target.suffix.lower() not in {".md", ".json", ".jsonl", ".txt", ".yaml", ".yml"}:
                    continue
                relative = target.relative_to(omm.root).as_posix()
                if relative in ignored:
                    continue
                if target.is_symlink() or not target.is_file():
                    raise ValueError("Arquivo irregular no acervo; confira a integridade.")
                with target.open("rb") as stream:
                    for line in stream:
                        lower = line.lower()
                        if any(t in lower for t in tokens):
                            matched = True
                        else:
                            decoded = unquote_to_bytes(line) if b"%" in line else line
                            if b"&" in decoded:
                                decoded = html.unescape(decoded.decode("utf-8", errors="replace")).encode()
                            if b"\\" in decoded:
                                decoded = re.sub(rb"\\([^a-zA-Z0-9\s])", rb"\1", decoded)
                            matched = decoded != line and any(t in decoded.lower() for t in tokens)
                        if matched:
                            count += 1
                            if len(examples) < 50:
                                examples.append(relative)
                            break
    return {"reference_count": count, "references": examples,
            "truncated": count > len(examples),
            "limits": "Referências textuais literais; não garante consumidores externos, indiretos ou binários."}


def source_references(omm, path, expected_sha256):
    with omm.operation_lock():
        source = _plain_source(omm, path)
        if not source.is_file() or source.stat().st_size > MAX_SOURCE:
            raise ValueError("Fonte ausente ou grande demais.")
        if _sha(source.read_bytes()) != expected_sha256:
            raise ValueError("Fonte mudou desde a leitura.")
        return {"path": path, "sha256": expected_sha256} | _source_references(omm, path, expected_sha256)


def move_source(omm, path, destination, expected_sha256, reviewed_relative_links, dry_run):
    """Copy before removal; a crash can leave two exact copies, never only a stub."""
    with omm.operation_lock():
        source = _plain_source(omm, path)
        target = _plain_source(omm, destination)
        if source == target or not source.is_file() or source.stat().st_size > MAX_SOURCE:
            raise ValueError("Origem e destino precisam ser fontes distintas; confira a origem.")
        raw = source.read_bytes()
        if _sha(raw) != expected_sha256 or find_credentials(raw.decode("utf-8")):
            raise ValueError("Fonte mudou ou contém possível credencial.")
        _restore_guard(omm, path, source)
        _restore_guard(omm, destination, target)
        maintenance_backup.validate_maintenance(omm.root, check_receipts=False)
        if target.exists() and (not target.is_file() or target.stat().st_size != len(raw)
                                or _sha(target.read_bytes()) != expected_sha256):
            raise ValueError("Destino ocupado por conteúdo diferente.")
        already_copied = target.exists()
        refs = _source_references(omm, path, expected_sha256, [destination] if already_copied else [])
        result = {"path": path, "destination": destination, "sha256": expected_sha256,
                  "bytes": len(raw), "dry_run": dry_run, "already_copied": already_copied,
                  "eligible": refs["reference_count"] == 0 and reviewed_relative_links,
                  "moved": False} | refs
        if dry_run or not result["eligible"]:
            return result
        if not already_copied:
            copy_source(omm, path, destination, expected_sha256, False)
        if not target.is_file() or _sha(target.read_bytes()) != expected_sha256:
            raise ValueError("A cópia de destino não confere; a origem foi preservada.")
        omm.delete_source(path, expected_sha256)
        return result | {"moved": True, "git_history_changed": False}
