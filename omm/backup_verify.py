"""Rehearse a local Git backup in isolated, disposable storage."""
from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess

from .administration import _safe, _atomic, _json
from .backup_state import backup_lock_root
from .backup_worker import CANONICAL_PATHS, _validate_memory, _validate_sources
from .locking import data_lock
from .projects import ProjectCatalog
from .runtime_settings import read_overrides
from .topology import load_topology

SHA = re.compile(r"[a-f0-9]{40}")
REQUEST = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}")


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            timeout=120, check=False)
    if result.returncode:
        raise ValueError("Histórico Git local indisponível ou revisão inválida.")
    return result.stdout


def list_versions(omm, limit):
    if not 1 <= limit <= 50:
        raise ValueError("Limite entre 1 e 50.")
    raw = _git(omm.root, "log", "-n", str(limit), "--format=%H%x09%aI", "HEAD")
    return {"items": [{"revision": revision, "date": date}
                      for revision, date in (line.split("\t", 1) for line in raw.decode().splitlines())],
            "origin": "local_git"}


def _stage(omm, request_id):
    if not REQUEST.fullmatch(request_id):
        raise ValueError("Identificador inválido.")
    return _safe(omm.root, ".omm/admin-backup-checks/" + request_id)


def _entries(root, revision):
    _git(root, "merge-base", "--is-ancestor", revision, "HEAD")
    raw = _git(root, "ls-tree", "-rlz", revision, "--", *CANONICAL_PATHS)
    entries = []
    seen = set()
    for line in raw.split(b"\0"):
        if not line:
            continue
        header, path_bytes = line.split(b"\t", 1)
        mode, kind, oid, size = header.decode("ascii").split()
        path = path_bytes.decode("utf-8")
        parts = PurePosixPath(path).parts
        if (len(parts) < 2 or parts[0] not in CANONICAL_PATHS or "/".join(parts) != path
                or "\\" in path or any(p in {".", ".."} or p.lower() == ".git" for p in parts)
                or any(ord(c) < 32 for c in path)
                or mode not in {"100644", "100755"} or kind != "blob" or not SHA.fullmatch(oid)
                or path in seen or not size.isdecimal()):
            raise ValueError("A árvore contém entrada não regular ou caminho inválido.")
        seen.add(path)
        entries.append((path, oid, int(size)))
    if not any(path == "memory/records.jsonl" for path, _, _ in entries):
        raise ValueError("A revisão não contém o arquivo canônico de anotações.")
    return entries


def _materialize(root, destination, entries):
    # Use one fixed Git process; no caller-selected command or path.
    with subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            for relative, oid, size in entries:
                proc.stdin.write((oid + "\n").encode("ascii"))
                proc.stdin.flush()
                if proc.stdout.readline().split() != [oid.encode(), b"blob", str(size).encode()]:
                    raise ValueError("Objeto Git não corresponde à árvore.")
                path = destination / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha1(f"blob {size}\0".encode(), usedforsecurity=False)
                remaining = size
                with path.open("xb") as out:
                    while remaining:
                        chunk = proc.stdout.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("Objeto Git incompleto.")
                        remaining -= len(chunk)
                        digest.update(chunk)
                        out.write(chunk)
                if proc.stdout.read(1) != b"\n" or digest.hexdigest() != oid:
                    raise ValueError("O conteúdo do objeto Git não confere.")
            proc.stdin.close()
            if proc.wait(timeout=30):
                raise ValueError("A leitura do backup Git não terminou corretamente.")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def verify_revision(omm, revision, request_id):
    from .service import OMM
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise ValueError("Informe a revisão Git completa da listagem.")
    stage = _stage(omm, request_id)
    with data_lock(backup_lock_root(omm.root)):
        entries = _entries(omm.root, revision)
        total = sum(size for _, _, size in entries)
        stage.parent.mkdir(parents=True, exist_ok=True)
        # An estimate, not a reservation: ENOSPC during copy is handled normally.
        if shutil.disk_usage(stage.parent).free < total + len(entries) * 4096 + 128 * 1024 * 1024:
            raise ValueError("Espaço insuficiente para ensaiar a recuperação isolada.")
        stage.mkdir(exist_ok=False)
        try:
            _atomic(stage / ".omm-backup-check.json",
                    _json({"request_id": request_id, "revision": revision}))
            _materialize(omm.root, stage, entries)
            _validate_memory(stage)
            _validate_sources(stage)
            ProjectCatalog(stage)
            read_overrides(stage)
            if (stage / "memory/agent-topology.json").exists():
                load_topology(stage)
            sandbox = OMM(stage)
            sandbox.init()
            count = len(sandbox.records())
            return {"revision": revision, "files": len(entries), "logical_bytes": total,
                    "records": count, "lexical_index_rebuilt": True,
                    "canonical_data_changed": False, "origin": "local_git",
                    "active_restore_performed": False}
        finally:
            shutil.rmtree(stage)


def discard_stage(omm, request_id):
    from .administration import operation_status, _job_lock
    state = operation_status(omm, request_id)
    if state.get("input", {}).get("operation") != "verify_backup":
        raise ValueError("Este pedido não é uma conferência de backup.")
    if state.get("status") not in {"completed", "failed", "interrupted"}:
        raise ValueError("A conferência ainda pode estar em execução.")
    with data_lock(_job_lock(omm)):
        stage = _stage(omm, request_id)
        if not stage.exists():
            return {"removed": False}
        if not stage.is_dir():
            raise ValueError("A área de conferência é irregular.")
        # Path is derived from the stored request, never accepted from the caller.
        marker = stage / ".omm-backup-check.json"
        expected = _json({"request_id": request_id, "revision": state["input"]["revision"]})
        if not marker.exists() and not any(stage.iterdir()):
            stage.rmdir()
            return {"removed": True}
        if marker.is_symlink() or not marker.is_file() or marker.read_bytes() != expected:
            raise ValueError("A identidade da área descartável não confere; nada foi removido.")
        shutil.rmtree(stage)
        return {"removed": True}
