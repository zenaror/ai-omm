"""Versioned Markdown recovery manifest over the existing scoped artifact store."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from .image_evidence import scope_name
from .local_tools import digest, download, tool_call, upload

PART_BYTES = 4 * 1024 * 1024
MAX_PARTS = 512
MAX_MEMBERS = 64
_HEADER = "# Manifesto de evidências OMM\n\n"
_METADATA = {"title": "Parte de pacote OMM", "description": "Bytes de recuperação identificados por SHA-256.",
             "origin": "omm.local_tools package-upload"}
_SHA = r"[a-f0-9]{64}"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _card_path(scope, path):
    return isinstance(path, str) and bool(re.fullmatch(
        rf"sources/{re.escape(scope)}/artifacts/{_SHA}\.artifact\.md", path))


def _validate_name(name):
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Use nomes de arquivos simples e seguros.")


def _open_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        raise ValueError("Use arquivos regulares.")
    return stream


async def _publish_part(session, scope, raw, sha):
    blob = {"sha256": sha, "bytes": len(raw)}
    receipt = await tool_call(session, "preflight_artifacts", {"scope": scope, "objects": [blob]})
    items = receipt["items"]
    if receipt.get("scope") != scope or len(items) != 1 or any(items[0].get(k) != v for k, v in blob.items()):
        raise ValueError("Preflight não corresponde à parte.")
    status = items[0]["status"]
    if status == "verified":
        linked = await tool_call(session, "link_artifact", {
            "scope": scope, "sha256": sha, "size": len(raw), **_METADATA})
        sent = 0
    elif status == "absent":
        linked = await upload(session, scope, raw, **_METADATA)
        sent = len(raw)
    else:
        raise ValueError("Parte inválida no armazenamento.")
    if (not _card_path(scope, linked.get("path")) or linked.get("sha256") != sha
            or linked.get("bytes") != len(raw) or linked.get("status") not in {"imported", "already_present"}):
        raise ValueError("Recibo não corresponde à parte.")
    return {**blob, "path": linked["path"]}, sent


async def publish_package(session, scope, label, files):
    scope_name(scope)
    _validate_name(label)
    files = sorted(map(Path, files), key=lambda p: p.name)
    if not 1 <= len(files) <= MAX_MEMBERS or len({p.name.casefold() for p in files}) != len(files):
        raise ValueError("Peça até 64 arquivos com nomes distintos.")
    for path in files:
        _validate_name(path.name)
    members, objects, sent, total_parts = [], {}, 0, 0
    for path in files:
        h, parts, size = hashlib.sha256(), [], 0
        with _open_file(path) as stream:
            before = os.fstat(stream.fileno())
            while raw := stream.read(PART_BYTES):
                total_parts += 1
                if total_parts > MAX_PARTS:
                    raise ValueError("Pacote excede 512 partes.")
                sha = digest(raw)
                if sha not in objects:
                    objects[sha], sent_now = await _publish_part(session, scope, raw, sha)
                    sent += sent_now
                parts.append(sha)
                h.update(raw)
                size += len(raw)
            after = os.fstat(stream.fileno())
            if size != before.st_size or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError("Arquivo mudou durante a leitura.")
        members.append({"name": path.name, "bytes": size, "sha256": h.hexdigest(), "parts": parts})
    if not objects:
        raise ValueError("O pacote precisa conter pelo menos um arquivo não vazio.")
    manifest = {"version": 1, "scope": scope, "label": label, "members": members, "objects": objects}
    content = _HEADER + "\x60\x60\x60json\n" + json.dumps(manifest, sort_keys=True, indent=2) + "\n\x60\x60\x60\n"
    sha = digest(content.encode())
    relative = f"packages/{sha}.md"
    result = await tool_call(session, "import_source", {"scope": scope, "relative_path": relative, "content": content})
    if result.get("sha256") != sha or result.get("source") != f"sources/{scope}/{relative}":
        raise ValueError("Recibo não confirma o manifesto no escopo.")
    distinct = sum(item["bytes"] for item in objects.values())
    return {"source": result["source"], "sha256": sha, "members": len(members), "distinct_objects": len(objects),
            "payload_bytes_sent": sent, "distinct_bytes_reused": distinct - sent,
            "logical_member_bytes": sum(item["bytes"] for item in members)}


async def _read_manifest(session, scope, sha):
    if not re.fullmatch(_SHA, sha):
        raise ValueError("Use o SHA completo do manifesto.")
    path = f"sources/{scope}/packages/{sha}.md"
    pages, start = [], 0
    for _ in range(16):
        page = (await tool_call(session, "read_source_batch", {"requests": [
            {"path": path, "start_char": start, "max_chars": 32768, "expected_sha256": sha}
        ]}))["items"][0]
        body = page["content"]
        if page.get("source") != path or page.get("sha256") != sha or page.get("start_char") != start:
            raise ValueError("Página não corresponde ao manifesto.")
        pages.append(body)
        if page["next_start_char"] is None:
            break
        start += len(body)
        if not body or start != page["next_start_char"]:
            raise ValueError("Cursor inválido.")
    content = "".join(pages)
    prefix = _HEADER + "\x60\x60\x60json\n"
    if digest(content.encode()) != sha or not content.startswith(prefix) or not content.endswith("\n\x60\x60\x60\n"):
        raise ValueError("O manifesto não confere.")
    value = json.loads(content[len(prefix):-5])
    if value.get("scope") != scope or value.get("version") != 1:
        raise ValueError("Escopo ou versão do manifesto divergente.")
    return value


async def recover_package(session, scope, sha, output):
    scope_name(scope)
    manifest = await _read_manifest(session, scope, sha)
    members, objects = manifest["members"], manifest["objects"]
    if not 1 <= len(members) <= MAX_MEMBERS or sum(len(m["parts"]) for m in members) > MAX_PARTS:
        raise ValueError("Manifesto excede os limites de recuperação.")
    names, used = set(), set()
    for member in members:
        name = member["name"]
        _validate_name(name)
        if name.casefold() in names or not re.fullmatch(_SHA, member["sha256"]):
            raise ValueError("Nome repetido ou SHA inválido.")
        names.add(name.casefold())
        size = 0
        for part in member["parts"]:
            obj = objects[part]
            if (not re.fullmatch(_SHA, part) or part != obj["sha256"] or not _card_path(scope, obj["path"])
                    or type(obj["bytes"]) is not int or not 1 <= obj["bytes"] <= PART_BYTES):
                raise ValueError("Parte inválida no manifesto.")
            used.add(part)
            size += obj["bytes"]
        if member["bytes"] != size:
            raise ValueError("Tamanho de membro divergente.")
    if used != set(objects):
        raise ValueError("O manifesto contém partes sem vínculo.")
    output = Path(output)
    if output.is_symlink():
        raise ValueError("O destino precisa ser um diretório regular.")
    output.mkdir(exist_ok=True)
    if output.is_symlink():
        raise ValueError("O destino precisa ser um diretório regular.")
    with tempfile.TemporaryDirectory(prefix=".omm-package-", dir=output) as folder:
        scratch = Path(folder)
        for member in members:
            path = output / member["name"]
            if os.path.lexists(path):
                with _open_file(path) as stream:
                    if os.fstat(stream.fileno()).st_size != member["bytes"] or hashlib.file_digest(
                            stream, "sha256").hexdigest() != member["sha256"]:
                        raise ValueError("Um destino existente é divergente.")
                continue
            pending = scratch / "pending"
            h = hashlib.sha256()
            with pending.open("wb") as stream:
                for part in member["parts"]:
                    obj = objects[part]
                    original = scratch / part
                    if not original.exists():
                        await download(session, obj["path"], part, original)
                    raw = original.read_bytes()
                    if len(raw) != obj["bytes"] or digest(raw) != part:
                        raise ValueError("Parte recuperada é divergente.")
                    stream.write(raw)
                    h.update(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if h.hexdigest() != member["sha256"]:
                raise ValueError("Membro recuperado não confere.")
            os.link(pending, path)
            pending.unlink()
    return {"status": "verified", "sha256": sha, "members": len(members),
            "logical_member_bytes": sum(m["bytes"] for m in members)}
