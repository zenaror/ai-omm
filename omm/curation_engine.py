"""Consolidate a frozen historical artifact batch; defaults to read-only simulation.

No archive member is extracted to its original path. Canonical data changes only
inside the native OMM lock after a verified content-addressed nucleus exists.
"""
from __future__ import annotations
import base64
from contextlib import nullcontext
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile

VERSION = "2026.12.08.1-large"
HASH = re.compile(r"[a-f0-9]{64}")
HEX_RUN = re.compile(rb"[A-Fa-f0-9]{8,}")
MAX_TEXT_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024 * 1024
MAX_PART_BYTES = 8 * 1024 * 1024
CHUNK = 1024 * 1024
CARD_MARKER = b"\n<!-- omm-artifact-v1 -->\n```json\n"
RECEIPT_TAG = "\n<!-- omm-large-retirement-receipt-v1 -->\n```json\n"

class StopCleanup(RuntimeError):
    def __init__(self, message, blockers=None):
        super().__init__(message)
        self.blockers = list(blockers or [])

def digest(raw):
    return hashlib.sha256(raw).hexdigest()

def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")

def checked_root(value):
    raw = Path(value)
    if ".." in raw.parts:
        raise StopCleanup("Informe o caminho direto da pasta de dados, sem '..'.")
    root = raw.absolute()
    cursor = Path(root.anchor)
    for part in root.parts[1:]:
        cursor /= part
        if cursor.is_symlink():
            raise StopCleanup("A pasta de dados não pode atravessar um link simbólico.")
    if not root.is_dir() or not (root / "sources").is_dir() or not (root / "memory").is_dir():
        raise StopCleanup("A pasta indicada não parece ser a pasta de dados da OMM.")
    for rel in ("sources", "memory", ".git", ".omm", ".omm-write.lock", ".git/omm-write.lock"):
        safe_path(root, rel)
    return root

def safe_path(root, relative):
    if not isinstance(relative, str) or any(ord(c) < 32 for c in relative):
        raise StopCleanup("Caminho relativo inválido.")
    parts = relative.split("/")
    if not relative or relative.startswith("/") or "\\" in relative or any(p in {"", ".", ".."} for p in parts):
        raise StopCleanup("Caminho relativo inválido.")
    cursor = root
    for part in parts:
        cursor /= part
        if cursor.is_symlink():
            raise StopCleanup("Link simbólico não permitido: " + relative)
    return cursor

def read_regular(path, max_bytes=None):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise StopCleanup("O caminho não é arquivo comum: " + str(path))
        if max_bytes is not None and info.st_size > max_bytes:
            raise StopCleanup("Arquivo maior que o limite de verificação: " + str(path))
        data = stream.read()
        final = os.fstat(stream.fileno())
        if (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns):
            raise StopCleanup("Arquivo mudou durante a conferência: " + str(path))
    return data, info

def verify_file(root, rel, sha256, size):
    path = safe_path(root, rel)
    raw, info = read_regular(path, max_bytes=max(size, 1))
    if len(raw) != size or digest(raw) != sha256:
        raise StopCleanup("SHA/tamanho diferente do auditado: " + rel)
    if info.st_nlink != 1:
        raise StopCleanup("Há outro vínculo físico para o arquivo: " + rel)
    return raw, info

def markdown_paths(root):
    for folder in ("sources", "memory", "skills"):
        base = safe_path(root, folder)
        if not base.exists() and folder == "skills":
            continue
        if not base.is_dir():
            raise StopCleanup("Diretório canônico inválido: " + folder)
        for parent, directories, names in os.walk(base, followlinks=False):
            for name in directories:
                path = Path(parent) / name
                if path.is_symlink():
                    raise StopCleanup("Diretório com link simbólico impede conferir consumidores: " + path.relative_to(root).as_posix())
            for name in names:
                if name.endswith(".md"):
                    path = Path(parent) / name
                    yield safe_path(root, path.relative_to(root).as_posix())

def jsonl_rows(root, relative):
    path = safe_path(root, relative)
    if not path.exists():
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise StopCleanup("Registro não é arquivo comum: " + relative)
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError()
            except (ValueError, TypeError) as exc:
                raise StopCleanup(f"JSON inválido em {relative}, linha {number}.") from exc
            yield row

def current_records(root):
    for filename in ("records", "policies"):
        for row in jsonl_rows(root, f"memory/{filename}.jsonl"):
            if row.get("status", "active") in {"active", "unverified"}:
                yield filename, str(row.get("id", "")), row
    workstreams = {}
    for row in jsonl_rows(root, "memory/workstreams.jsonl"):
        workstreams[str(row.get("id", ""))] = row
    for key, row in workstreams.items():
        if row.get("status") in {"active", "paused"}:
            yield "workstreams", key, row
    for row in jsonl_rows(root, "memory/proposals.jsonl"):
        if row.get("status") == "pending":
            yield "proposals", str(row.get("id", "")), row
    latest, latest_scope = {}, {}
    for row in jsonl_rows(root, "memory/handoffs.jsonl"):
        scope = row.get("scope", "default")
        key = (scope, row.get("workstream_id"))
        latest[key] = row
        latest_scope[scope] = row
    for key, row in latest.items():
        yield "handoffs", json.dumps(key, separators=(",", ":")), row
    for scope, row in latest_scope.items():
        yield "handoff_scope", str(scope), row
    state = safe_path(root, "memory/state.json")
    if state.exists():
        raw, _ = read_regular(state, MAX_TEXT_BYTES)
        row = json.loads(raw)
        yield "state", "state", row
    # Catalog/topology and any other current JSON are canonical data as well.
    for path in safe_path(root, "memory").rglob("*.json"):
        rel = path.relative_to(root).as_posix()
        if rel == "memory/state.json":
            continue
        raw, _ = read_regular(safe_path(root, rel), MAX_TEXT_BYTES)
        yield "current_json", rel, json.loads(raw)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    if temporary.exists() or temporary.is_symlink():
        raise StopCleanup("Arquivo temporário inesperado: " + str(temporary))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json_bytes(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fsync_dir(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def normalize_manifest(value):
    m = json.loads(json.dumps(value))
    if "closure" not in m and "closure_path" in m:
        m["closure"] = {"path": m["closure_path"], "sha256": m["closure_sha256"],
                        "bytes": m["closure_bytes"]}
    m.setdefault("allow_sources", {})
    for item in m.get("allowed_markdown_consumers", []):
        m["allow_sources"][item["path"]] = {k: item[k] for k in ("sha256", "bytes") if k in item}
    m.setdefault("allow_records", {})
    for item in m.get("allowed_current_records", []):
        m["allow_records"][item["kind"] + ":" + item["id"]] = item["sha256"]
    m.setdefault("guards", [])
    m.setdefault("reference_tokens", [])
    m.setdefault("external_metadata", [])
    m.setdefault("state_guards", [])
    for archive in m.get("archives", []):
        archive.setdefault("format", "tar.gz")
        archive.setdefault("known_extra_members", [])
        archive.setdefault("keep_members", [])
        for entry in archive.get("members", []) + archive.get("known_extra_members", []):
            entry.setdefault("kind", "file")
    return m


def valid_hash(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def valid_scope(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}", value) is not None


def canonical_read_path(relative):
    """Read-only guards may span projects, but never server configuration."""
    safe_path(Path("/manifest-validation"), relative)
    if relative.split("/", 1)[0] not in {"sources", "memory", "skills"}:
        raise StopCleanup("A referência precisa estar no conteúdo canônico da OMM.")


def validate_manifest(m):
    if m.get("schema") != "omm-large-retirement-v1" or not valid_scope(m.get("scope")):
        raise StopCleanup("Manifesto ou escopo não reconhecido.")
    if not isinstance(m.get("batch_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", m["batch_id"]):
        raise StopCleanup("Identificador do lote inválido.")
    files = m.get("files")
    if not isinstance(files, list) or not files:
        raise StopCleanup("Lote vazio ou lista de arquivos inválida.")
    seen = {}
    base = f"sources/{m['scope']}/artifacts/"
    for item in files:
        if (not valid_hash(item.get("sha256")) or type(item.get("bytes")) is not int
                or not 1 <= item["bytes"] <= MAX_PART_BYTES + 16000
                or item.get("kind") not in {"descriptor", "payload"}):
            raise StopCleanup("Arquivo inválido no manifesto.")
        path = item.get("path", "")
        if not path.startswith(base) or "/" in path[len(base):]:
            raise StopCleanup("Retirada fora da pasta de artefatos do projeto.")
        if item["kind"] == "payload":
            if path != base + item["sha256"] + ".blob" or item["bytes"] > MAX_PART_BYTES:
                raise StopCleanup("Nome/tamanho do blob não corresponde ao SHA.")
        elif not re.fullmatch(r"[a-f0-9]{64}\.artifact\.md", path[len(base):]):
            raise StopCleanup("Descritor inválido no lote.")
        if path in seen:
            raise StopCleanup("Caminho contado duas vezes; forneça a união dos arquivos.")
        seen[path] = item
    closure = m.get("closure", {})
    if (not isinstance(closure.get("path"), str)
            or not closure["path"].startswith(f"sources/{m['scope']}/")
            or not closure["path"].endswith(".md")
            or "/artifacts/" in closure["path"] or not valid_hash(closure.get("sha256"))
            or type(closure.get("bytes")) is not int or not 1 <= closure["bytes"] <= MAX_TEXT_BYTES):
        raise StopCleanup("Fechamento canônico inválido.")
    safe_path(Path("/manifest-validation"), closure["path"])
    archive_hashes = set()
    for archive in m.get("archives", []):
        if not valid_hash(archive.get("sha256")) or archive["sha256"] in archive_hashes:
            raise StopCleanup("SHA de pacote inválido ou repetido.")
        archive_hashes.add(archive["sha256"])
        if archive.get("format") not in {"tar", "tar.gz", "tar.xz"}:
            raise StopCleanup("Formato de pacote não reconhecido.")
        if type(archive.get("bytes")) is not int or archive["bytes"] <= 0:
            raise StopCleanup("Tamanho de pacote inválido.")
        if not archive.get("parts") or sum(p["bytes"] for p in archive["parts"]) != archive["bytes"]:
            raise StopCleanup("Partes não somam o tamanho do pacote.")
        for part in archive["parts"]:
            file = seen.get(part["path"])
            if file is None or file["kind"] != "payload" or any(file[k] != part[k] for k in ("sha256", "bytes")):
                raise StopCleanup("Parte não pertence à união exata dos blobs.")
        expected = {}
        for entry in archive.get("members", []) + archive.get("known_extra_members", []):
            path = entry.get("path")
            if not isinstance(path, str) or not path or "\x00" in path or len(path) > 8192:
                raise StopCleanup("Nome de membro inválido.")
            if path in expected:
                raise StopCleanup("Membro duplicado no inventário: " + path)
            if entry["kind"] not in {"file", "symlink", "hardlink", "directory"}:
                raise StopCleanup("Tipo de membro não autorizado.")
            if type(entry.get("bytes")) is not int or entry["bytes"] < 0:
                raise StopCleanup("Tamanho de membro inválido.")
            if entry["kind"] == "file" and not valid_hash(entry.get("sha256")):
                raise StopCleanup("Membro regular sem SHA exato.")
            if entry["kind"] in {"symlink", "hardlink"} and not isinstance(entry.get("linkname"), str):
                raise StopCleanup("Link sem destino declarado.")
            expected[path] = entry
        if not expected:
            raise StopCleanup("Pacote sem inventário de membros; não pode integrar este lote.")
        keep_seen = set()
        for entry in archive["keep_members"]:
            path = entry["path"]
            if path in keep_seen or path not in expected:
                raise StopCleanup("Seleção de núcleo repetida ou fora do inventário.")
            keep_seen.add(path)
            ref = expected[path]
            for field in ("sha256", "bytes"):
                if field in entry and entry[field] != ref.get(field):
                    raise StopCleanup("Seleção do núcleo diverge do inventário.")
        kept = set(keep_seen)
        for entry in archive["known_extra_members"]:
            if type(entry.get("keep")) is not bool:
                raise StopCleanup("Membro adicional precisa de decisão explícita de preservação.")
            if entry["keep"] != (entry.get("disposition") == "keep"):
                raise StopCleanup("Decisões contraditórias para membro adicional.")
            if entry["keep"]:
                kept.add(entry["path"])
        for path, entry in expected.items():
            if entry.get("disposition") not in {"keep", "retire"}:
                raise StopCleanup("Membro sem decisão explícita de preservar ou retirar: " + path)
            if (entry["disposition"] == "keep") != (path in kept):
                raise StopCleanup("Decisão de membro diverge da lista preservada: " + path)
    if not archive_hashes:
        raise StopCleanup("Nenhum pacote selecionado.")
    # Every selected blob must have a declared interpretation. A spare blob
    # cannot be hidden in the delete union without an audited archive or index.
    accounted_payloads = {part["path"] for archive in m["archives"] for part in archive["parts"]}
    metadata_seen = set()
    for item in m["external_metadata"]:
        ref = seen.get(item.get("path"))
        descriptor = seen.get(item.get("descriptor_path"))
        if (ref is None or ref["kind"] != "payload" or item["path"] in metadata_seen
                or any(ref[k] != item.get(k) for k in ("sha256", "bytes"))
                or descriptor is None or descriptor["kind"] != "descriptor"
                or descriptor["sha256"] != item.get("descriptor_sha256")
                or descriptor["bytes"] != item.get("descriptor_bytes")
                or item.get("keep_in_core") is not True):
            raise StopCleanup("Índice externo não corresponde a um par exato do lote preservado no núcleo.")
        metadata_seen.add(item["path"])
        accounted_payloads.add(item["path"])
    if accounted_payloads != {path for path, item in seen.items() if item["kind"] == "payload"}:
        raise StopCleanup("Há arquivo selecionado sem pacote ou metadado qualificado.")
    for path, rule in m["allow_sources"].items():
        canonical_read_path(path)
        if (not path.endswith(".md") or not valid_hash(rule.get("sha256"))
                or ("bytes" in rule and (type(rule["bytes"]) is not int or rule["bytes"] < 0))):
            raise StopCleanup("Referência documental sem identidade exata.")
    if any(not isinstance(x, str) or not x for x in m["reference_tokens"]):
        raise StopCleanup("Referência textual vazia ou inválida.")
    if any(not isinstance(key, str) or not valid_hash(value) for key, value in m["allow_records"].items()):
        raise StopCleanup("Referência de registro sem identidade exata.")
    for item in m["guards"]:
        if (not valid_hash(item.get("sha256")) or type(item.get("bytes")) is not int
                or not 0 <= item["bytes"] <= MAX_TEXT_BYTES):
            raise StopCleanup("Guarda sem tamanho/SHA.")
        canonical_read_path(item["path"])
    state_keys = set()
    for item in m["state_guards"]:
        key = (item.get("kind"), item.get("id"))
        if (not all(isinstance(x, str) and x for x in key) or key in state_keys
                or not valid_hash(item.get("sha256"))):
            raise StopCleanup("Guarda de estado inválida ou repetida.")
        state_keys.add(key)


def prepare_manifest(value):
    """Validate JSON data and return its unmodified canonical identity.

    Normalization is for interpretation only. Existing receipts bind the JSON
    supplied by their original plan, including any legacy optional fields.
    """
    if not isinstance(value, dict):
        raise StopCleanup("O plano precisa ser um objeto JSON.")
    try:
        raw = json_bytes(value)
        copied = json.loads(raw)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise StopCleanup("O plano precisa conter somente dados JSON válidos.") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise StopCleanup("O plano excede o limite de tamanho.")
    try:
        validate_manifest(normalize_manifest(copied))
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise StopCleanup("O plano está incompleto ou contém campos inválidos.") from exc
    return copied, digest(raw)


def native_api(progress=None):
    try:
        from omm import artifacts
        from omm.image_evidence import safe_path as native_safe_path
        from omm.locking import data_lock, data_lock_held
        from omm.source_documents import replace_source_markdown
        from omm.service import OMM
    except ImportError as exc:
        raise StopCleanup("O módulo de gestão não está disponível neste servidor.") from exc
    api = {"read_artifact": artifacts._read, "upload_artifact": artifacts.upload_artifact,
            "safe_path": native_safe_path, "lock": data_lock, "lock_held": data_lock_held,
            "replace_source": replace_source_markdown, "rebuild": lambda root: OMM(root).rebuild()}
    if progress is not None:
        if not callable(progress):
            raise StopCleanup("O acompanhamento precisa ser uma função instalada.")
        api["event"] = progress
    return api


def event(api, name, **detail):
    callback = api.get("event")
    if callback:
        callback(name, detail)


def reference_matcher(m):
    hashes = {f["sha256"].encode("ascii") for f in m["files"]}
    hashes.update(PurePosixPath(f["path"]).name.split(".")[0].encode("ascii") for f in m["files"])
    hashes.update(a["sha256"].encode("ascii") for a in m["archives"])
    retained_contents = {x["sha256"] for x in m["external_metadata"]}
    retired_contents = set()
    for archive in m["archives"]:
        keep = {x["path"] for x in archive["keep_members"]}
        keep.update(x["path"] for x in archive["known_extra_members"] if x.get("keep", True))
        for member in archive["members"] + archive["known_extra_members"]:
            if member["kind"] == "file":
                (retained_contents if member["path"] in keep else retired_contents).add(member["sha256"])
    # An internal dependency can cite a member without mentioning its outer TAR.
    # Exact content kept elsewhere in this same nucleus is not being retired.
    hashes.update(x.encode("ascii") for x in retired_contents - retained_contents)
    prefixes = {}
    for value in hashes:
        prefixes.setdefault(value[:8], []).append(value)
    tokens = [x.encode("utf-8").lower() for x in m["reference_tokens"] if x]
    def matches(raw):
        normalized = raw.lower()
        if b"%" in raw:
            from urllib.parse import unquote_to_bytes
            normalized += b"\n" + unquote_to_bytes(raw).lower()
        if any(token in normalized for token in tokens):
            return True
        for match in HEX_RUN.finditer(normalized):
            value = match.group().lower()
            if len(value) >= 64:
                if any(value[i:i+64] in hashes for i in range(len(value)-63)):
                    return True
            else:
                for i in range(len(value)-7):
                    if any(h.startswith(value[i:]) for h in prefixes.get(value[i:i+8], [])):
                        return True
        return False
    return matches


def check_references(root, m, automatic=None):
    automatic = automatic or {}
    selected = {f["path"] for f in m["files"] if f["kind"] == "descriptor"}
    payloads = {f["path"] for f in m["files"] if f["kind"] == "payload"}
    matches = reference_matcher(m)
    allowed = {**m["allow_sources"], **automatic}
    blockers = []
    scanned = 0
    for path in markdown_paths(root):
        relative = path.relative_to(root).as_posix()
        if relative in selected:
            continue
        raw, _ = read_regular(path, MAX_TEXT_BYTES)
        scanned += 1
        if path.name.endswith(".artifact.md"):
            try:
                _, tag, encoded = raw.rpartition(CARD_MARKER)
                if not tag or not encoded.endswith(b"\n```\n"):
                    raise ValueError()
                card = json.loads(encoded[:-5])
                filename = card["artifact"]["filename"]
                if not isinstance(filename, str) or "/" in filename or "\\" in filename:
                    raise ValueError()
                target = (PurePosixPath(relative).parent / filename).as_posix()
            except (ValueError, KeyError, TypeError) as exc:
                raise StopCleanup("Descritor externo não pôde ser conferido: " + relative) from exc
            if target in payloads:
                blockers.append({"reason": "shared_blob_outside_batch", "path": relative, "payload_path": target})
        if matches(raw):
            expected = allowed.get(relative)
            if (expected is None or digest(raw) != expected.get("sha256")
                    or ("bytes" in expected and len(raw) != expected["bytes"])):
                blockers.append({"reason": "new_or_changed_source_reference", "path": relative,
                                 "sha256": digest(raw), "bytes": len(raw)})
    count = 0
    for kind, key, row in current_records(root):
        count += 1
        raw = json_bytes(row)
        if matches(raw) and m["allow_records"].get(kind + ":" + key) != digest(raw):
            blockers.append({"reason": "current_record_reference", "kind": kind,
                             "id": key, "sha256": digest(raw)})
    if blockers:
        raise StopCleanup("Consumidor compartilhado, novo ou alterado exige revisão; nada será forçado.", blockers)
    return {"markdown_scanned": scanned, "current_records_scanned": count}


def verify_guards(root, m, closure=True):
    for item in m["guards"] + ([m["closure"]] if closure else []):
        if not closure and item["path"] == m["closure"]["path"]:
            continue
        verify_file(root, item["path"], item["sha256"], item["bytes"])
    wanted = {(x["kind"], x["id"]): x["sha256"] for x in m["state_guards"]}
    if wanted:
        found = {}
        for kind, key, row in current_records(root):
            if (kind, key) in wanted:
                observed = digest(json_bytes(row))
                if observed != wanted[(kind, key)]:
                    raise StopCleanup("O estado vigente do projeto mudou; a sucessão precisa ser revista: " + kind + ":" + key)
                found[(kind, key)] = observed
        if set(found) != set(wanted):
            raise StopCleanup("Um registro de estado protegido deixou de estar vigente.")


def verify_files_and_pairs(root, m, api):
    observed = {}
    for item in m["files"]:
        raw, info = verify_file(root, item["path"], item["sha256"], item["bytes"])
        observed[item["path"]] = info
        if api["safe_path"](root, item["path"]) != safe_path(root, item["path"]):
            raise StopCleanup("Resolução nativa de caminho divergiu.")
    payloads = {f["path"]: f for f in m["files"] if f["kind"] == "payload"}
    referenced = set()
    for item in m["files"]:
        if item["kind"] != "descriptor":
            continue
        card, raw = api["read_artifact"](root, item["path"])
        part = card["artifact"]
        path = str(PurePosixPath(item["path"]).parent / part["filename"])
        expected = payloads.get(path)
        if (expected is None or part["sha256"] != expected["sha256"]
                or part["bytes"] != expected["bytes"] or len(raw) != expected["bytes"]
                or digest(raw) != expected["sha256"]):
            raise StopCleanup("Par nativo não corresponde à união do lote: " + item["path"])
        referenced.add(path)
    if referenced != set(payloads):
        raise StopCleanup("Há blob do lote sem descritor auditado.")
    inodes = [(s.st_dev, s.st_ino) for s in observed.values()]
    if len(set(inodes)) != len(inodes):
        raise StopCleanup("Caminhos diferentes do lote usam o mesmo inode.")
    return observed


class PartsReader(io.RawIOBase):
    """Bounded ordered read with both per-part and full archive hashes."""
    def __init__(self, root, parts):
        self.root, self.parts = root, parts
        self.index = 0
        self.stream = None
        self.part_hasher = None
        self.full_hasher = hashlib.sha256()
        self.total = 0
        self.part_total = 0
        self.initial = None

    def readable(self):
        return True

    def _open_next(self):
        if self.index >= len(self.parts):
            return False
        item = self.parts[self.index]
        path = safe_path(self.root, item["path"])
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        self.stream = os.fdopen(fd, "rb")
        self.initial = os.fstat(fd)
        if (not stat.S_ISREG(self.initial.st_mode) or self.initial.st_nlink != 1
                or self.initial.st_size != item["bytes"]):
            self.stream.close()
            self.stream = None
            raise StopCleanup("Parte ausente, alterada ou com vínculo: " + item["path"])
        self.part_hasher, self.part_total = hashlib.sha256(), 0
        return True

    def _finish_part(self):
        item = self.parts[self.index]
        final = os.fstat(self.stream.fileno())
        initial = self.initial
        self.stream.close()
        self.stream = None
        if ((initial.st_dev, initial.st_ino, initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns)
                != (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns)
                or self.part_total != item["bytes"] or self.part_hasher.hexdigest() != item["sha256"]):
            raise StopCleanup("Parte mudou ou seu SHA divergiu: " + item["path"])
        self.index += 1

    def read(self, size=-1):
        if size is None or size < 0:
            chunks = []
            while True:
                data = self.read(CHUNK)
                if not data:
                    return b"".join(chunks)
                chunks.append(data)
        result = bytearray()
        while len(result) < size:
            if self.stream is None and not self._open_next():
                break
            block = self.stream.read(size-len(result))
            if not block:
                self._finish_part()
                continue
            self.part_hasher.update(block)
            self.full_hasher.update(block)
            self.part_total += len(block)
            self.total += len(block)
            result.extend(block)
        return bytes(result)

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def finish(self, archive):
        while self.read(CHUNK):
            pass
        if self.total != archive["bytes"] or self.full_hasher.hexdigest() != archive["sha256"]:
            raise StopCleanup("SHA integral do pacote divergiu: " + archive["sha256"])

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        super().close()


class HashingSink:
    def __init__(self, stream=None):
        self.stream, self.hasher, self.count = stream, hashlib.sha256(), 0
    def write(self, data):
        if self.stream is not None:
            self.stream.write(data)
        self.hasher.update(data)
        self.count += len(data)
        return len(data)
    def flush(self):
        if self.stream is not None:
            self.stream.flush()


class HashingMember:
    def __init__(self, source, expected):
        self.source, self.expected = source, expected
        self.hasher, self.count = hashlib.sha256(), 0
    def read(self, size=-1):
        data = self.source.read(size)
        self.hasher.update(data)
        self.count += len(data)
        return data
    def finish(self):
        while self.read(CHUNK):
            pass
        if self.count != self.expected["bytes"] or self.hasher.hexdigest() != self.expected["sha256"]:
            raise StopCleanup("Membro não confere: " + self.expected["path"])


def tar_kind(info):
    if info.isfile():
        return "file"
    if info.isdir():
        return "directory"
    if info.issym():
        return "symlink"
    if info.islnk():
        return "hardlink"
    return "unsupported"


def safe_tar_info(name, size):
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = size, 0, 0o444
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def build_nucleus(root, m, manifest_sha, output=None, api=None):
    sink = HashingSink(output)
    objects, aliases, retired, links, directories, observations = {}, [], [], [], [], []
    metadata_aliases = []
    core_manifest = None
    with gzip.GzipFile(fileobj=sink, mode="wb", filename="", mtime=0, compresslevel=6) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as destination:
            for archive in m["archives"]:
                expected = {x["path"]: x for x in archive["members"] + archive["known_extra_members"]}
                keep = {x["path"] for x in archive["keep_members"]}
                keep.update(x["path"] for x in archive["known_extra_members"] if x.get("keep", True))
                seen = set()
                reader = PartsReader(root, archive["parts"])
                try:
                    if archive["format"] == "tar.gz":
                        opener = gzip.GzipFile(fileobj=reader, mode="rb")
                    elif archive["format"] == "tar.xz":
                        opener = lzma.LZMAFile(reader, mode="rb")
                    else:
                        opener = nullcontext(reader)
                    with opener as decoded:
                        with tarfile.open(fileobj=decoded, mode="r|", bufsize=512) as source:
                            for info in source:
                                kind = tar_kind(info)
                                entry = expected.get(info.name)
                                if info.name in seen:
                                    raise StopCleanup("Nome TAR repetido: " + info.name)
                                seen.add(info.name)
                                if kind == "directory" and entry is None:
                                    directories.append({"archive_sha256": archive["sha256"], "path": info.name,
                                                        "mode": info.mode, "retained_as_metadata": True})
                                    continue
                                if entry is None or kind != entry["kind"] or info.size != entry["bytes"]:
                                    raise StopCleanup("Membro TAR inesperado ou diferente: " + info.name)
                                if "mode" in entry and entry["mode"] != info.mode:
                                    raise StopCleanup("Modo TAR mudou: " + info.name)
                                common = {"archive_sha256": archive["sha256"], "path": info.name,
                                          "kind": kind, "bytes": info.size, "mode": info.mode}
                                if kind in {"symlink", "hardlink"}:
                                    if info.linkname != entry["linkname"]:
                                        raise StopCleanup("Destino de link TAR mudou: " + info.name)
                                    # Link names are opaque metadata, never filesystem operations.
                                    links.append({**common, "linkname": info.linkname,
                                                  "retained": info.name in keep})
                                    continue
                                if kind == "directory":
                                    directories.append({**common, "retained_as_metadata": True})
                                    continue
                                stream = source.extractfile(info)
                                if stream is None:
                                    raise StopCleanup("Membro regular não pôde ser lido.")
                                hashed = HashingMember(stream, entry)
                                record = {**common, "sha256": entry["sha256"]}
                                if "reason" in entry:
                                    record["reason"] = entry["reason"]
                                if info.name in keep:
                                    key = entry["sha256"]
                                    if key in objects and objects[key]["bytes"] != info.size:
                                        raise StopCleanup("Mesmo SHA declarado com tamanhos diferentes.")
                                    if key not in objects:
                                        destination.addfile(safe_tar_info("objects/" + key, info.size), hashed)
                                        objects[key] = {"sha256": key, "bytes": info.size}
                                    hashed.finish()
                                    aliases.append(record)
                                else:
                                    hashed.finish()
                                    retired.append(record)
                            # tarfile stops at the first zero header; drain the same stream,
                            # requiring zero padding, to validate gzip/xz EOF and checksum.
                            while True:
                                tail = source.fileobj.read(CHUNK)
                                if not tail:
                                    break
                                if tail.strip(b"\0"):
                                    raise StopCleanup("Dados TAR não nulos após o final do pacote.")
                        while decoded.read(CHUNK):
                            raise StopCleanup("Dados descomprimidos não contabilizados no TAR.")
                    reader.finish(archive)
                finally:
                    reader.close()
                missing = set(expected) - seen
                if missing:
                    raise StopCleanup("Membros previstos ausentes: " + ", ".join(sorted(missing)[:3]))
                observations.append({"sha256": archive["sha256"], "bytes": archive["bytes"],
                                     "parts_verified": len(archive["parts"]), "members_verified": len(expected),
                                     "kept_aliases": len(keep)})
                if api:
                    event(api, "archive_verified", sha256=archive["sha256"], archives=len(observations))
            for entry in m["external_metadata"]:
                raw, _ = verify_file(root, entry["path"], entry["sha256"], entry["bytes"])
                key = entry["sha256"]
                if key in objects and objects[key]["bytes"] != len(raw):
                    raise StopCleanup("Índice externo tem SHA já declarado com outro tamanho.")
                if key not in objects:
                    destination.addfile(safe_tar_info("objects/" + key, len(raw)), io.BytesIO(raw))
                    objects[key] = {"sha256": key, "bytes": len(raw)}
                metadata_aliases.append(dict(entry))
            core_manifest = {"schema": "omm-curated-recovery-nucleus-v1", "batch_manifest_sha256": manifest_sha,
                             "scope": m["scope"], "batch_id": m["batch_id"],
                             "archives": observations, "objects": sorted(objects.values(), key=lambda x: x["sha256"]),
                             "retained_members": aliases, "retired_members": retired,
                             "links": links, "directories": directories,
                             "external_metadata": metadata_aliases,
                             "retired_files": m["files"],
                             "meaning": "Original member paths are metadata only. Retired bytes are intentionally unavailable; this nucleus is not a complete replica of the old archives."}
            encoded = json_bytes(core_manifest) + b"\n"
            destination.addfile(safe_tar_info("MANIFEST.json", len(encoded)), io.BytesIO(encoded))
    sink.flush()
    return {"sha256": sink.hasher.hexdigest(), "bytes": sink.count,
            "manifest_sha256": digest(json_bytes(core_manifest) + b"\n"),
            "objects": len(objects), "retained_member_aliases": len(aliases),
            "retained_external_metadata_aliases": len(metadata_aliases),
            "retained_object_bytes": sum(x["bytes"] for x in objects.values()),
            "retired_member_occurrence_bytes": sum(x["bytes"] for x in retired),
            "manifest": core_manifest}


def verify_nucleus_stream(stream, core):
    seen = set()
    known_manifest = core.get("manifest")
    expected = ({"objects/" + x["sha256"]: x for x in known_manifest["objects"]}
                if known_manifest is not None else None)
    observed_objects = {}
    observed_manifest = None
    with gzip.GzipFile(fileobj=stream, mode="rb") as decoded:
        with tarfile.open(fileobj=decoded, mode="r|", bufsize=512) as archive:
            for info in archive:
                if not info.isfile() or info.name in seen or info.mode != 0o444:
                    raise StopCleanup("Núcleo contém tipo, modo ou nome inesperado.")
                seen.add(info.name)
                content = archive.extractfile(info)
                if info.name == "MANIFEST.json":
                    if not 0 < info.size <= MAX_MANIFEST_BYTES:
                        raise StopCleanup("Mapa interno do núcleo excede o limite de leitura.")
                    raw = content.read(info.size + 1)
                    if len(raw) != info.size or digest(raw) != core["manifest_sha256"]:
                        raise StopCleanup("SHA do manifesto do núcleo não confere.")
                    observed_manifest = json.loads(raw)
                    if raw != json_bytes(observed_manifest) + b"\n":
                        raise StopCleanup("Mapa interno do núcleo não é JSON canônico.")
                    if known_manifest is not None and observed_manifest != known_manifest:
                        raise StopCleanup("Manifesto do núcleo não confere.")
                else:
                    if not re.fullmatch(r"objects/[a-f0-9]{64}", info.name):
                        raise StopCleanup("Caminho não permitido no núcleo.")
                    entry = {"sha256": info.name[8:], "bytes": info.size}
                    if expected is not None and expected.get(info.name) != entry:
                        raise StopCleanup("Objeto inesperado no núcleo.")
                    HashingMember(content, {**entry, "path": info.name}).finish()
                    observed_objects[info.name] = entry
            while True:
                data = archive.fileobj.read(CHUNK)
                if not data:
                    break
                if data.strip(b"\0"):
                    raise StopCleanup("Dados extras no núcleo.")
        while decoded.read(CHUNK):
            raise StopCleanup("Conteúdo extra após TAR do núcleo.")
    if observed_manifest is None:
        raise StopCleanup("Mapa interno ausente do núcleo.")
    expected = {"objects/" + x["sha256"]: x for x in observed_manifest["objects"]}
    if (len(expected) != len(observed_manifest["objects"]) or observed_objects != expected
            or seen != set(expected) | {"MANIFEST.json"}):
        raise StopCleanup("Núcleo incompleto.")
    return observed_manifest


def verify_nucleus_file(path, core):
    hasher, count = hashlib.sha256(), 0
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        initial = os.fstat(stream.fileno())
        if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
            raise StopCleanup("Arquivo temporário de núcleo inválido.")
        while True:
            data = stream.read(CHUNK)
            if not data:
                break
            count += len(data)
            hasher.update(data)
        if count != core["bytes"] or hasher.hexdigest() != core["sha256"]:
            raise StopCleanup("SHA/tamanho do núcleo temporário divergiu.")
        stream.seek(0)
        verify_nucleus_stream(stream, core)
        final = os.fstat(stream.fileno())
        if (initial.st_ino, initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns) != (final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns):
            raise StopCleanup("Núcleo temporário mudou durante a conferência.")


def stage_path(root, manifest_sha, scope):
    if not valid_scope(scope) or not valid_hash(manifest_sha):
        raise StopCleanup("Escopo ou identidade da área de trabalho inválidos.")
    return safe_path(root, f"sources/{scope}/artifacts/.omm-large-curation-" + manifest_sha[:16])


def held_path(stage, item):
    return stage / "held" / (PurePosixPath(item["path"]).name + ".held")


def check_stage(stage, m):
    if not stage.exists():
        return
    if stage.is_symlink() or not stat.S_ISDIR(stage.stat(follow_symlinks=False).st_mode):
        raise StopCleanup("Área temporária não é diretório comum.")
    names = {"journal.json", "journal.json.tmp", "core.pending", "core.tar.gz", "held"}
    for path in stage.iterdir():
        if path.name not in names or path.is_symlink():
            raise StopCleanup("Conteúdo inesperado na área temporária: " + path.name)
        info = path.stat(follow_symlinks=False)
        if path.name == "held":
            if not stat.S_ISDIR(info.st_mode):
                raise StopCleanup("Área de retenção não é diretório.")
            allowed = {held_path(stage, item).name for item in m["files"]}
            for held in path.iterdir():
                meta = held.stat(follow_symlinks=False)
                if (held.name not in allowed or held.is_symlink()
                        or not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1):
                    raise StopCleanup("Arquivo inesperado na retenção temporária: " + held.name)
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StopCleanup("Arquivo de controle com vínculo/tipo inesperado.")


def same_filesystem(root, stage, m):
    parent = safe_path(root, f"sources/{m['scope']}/artifacts")
    reference = parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(reference.st_mode):
        raise StopCleanup("Pasta de artefatos inválida.")
    paths = [stage, stage / "held"]
    paths += [safe_path(root, f["path"]) for f in m["files"]]
    paths += [held_path(stage, f) for f in m["files"]]
    checked = 0
    for path in paths:
        if path.is_symlink():
            raise StopCleanup("Link simbólico na operação de retirada.")
        if path.exists():
            info = path.stat(follow_symlinks=False)
            if info.st_dev != reference.st_dev:
                raise StopCleanup("Original e área temporária estão em sistemas de arquivos diferentes.")
            if path not in {stage, stage / "held"}:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StopCleanup("Original/retido possui tipo ou vínculo inesperado.")
                checked += 1
    return {"same_filesystem": True, "artifacts_device": reference.st_dev,
            "files_checked": checked, "path": stage.relative_to(root).as_posix()}


def verify_held(path, item):
    raw, info = read_regular(path, item["bytes"])
    if len(raw) != item["bytes"] or digest(raw) != item["sha256"] or info.st_nlink != 1:
        raise StopCleanup("Original temporariamente retido mudou: " + item["path"])


def marker(manifest_sha, phase):
    return f"<!-- omm-large-retirement-v1 manifest={manifest_sha} phase={phase} -->\n"


def phase_of(raw, manifest_sha):
    for phase in ("committed", "purged"):
        if raw.startswith(marker(manifest_sha, phase).encode()):
            return phase
    return None


def public_core(core):
    return {k: v for k, v in core.items() if k != "manifest"}


def receipt_data(m, manifest_sha, journal):
    return {"schema": "omm-large-retirement-receipt-v1", "manifest_sha256": manifest_sha,
            "batch_id": m["batch_id"], "created_at": journal["created_at"],
            "core": public_core(journal["core"]), "core_parts": journal["core_receipts"],
            "created_core_files": journal["created_core_files"],
            "archives": [{"sha256": a["sha256"], "bytes": a["bytes"]} for a in m["archives"]],
            "retired_files": len(m["files"]),
            "retired_payload_files": sum(f["kind"] == "payload" for f in m["files"]),
            "logical_retired_file_bytes": sum(f["bytes"] for f in m["files"]),
            "native_link_recoveries": journal.get("native_link_recoveries", []),
            "physical_space_freed_measured": False, "git_history_changed": False}


def closure_text(original, m, manifest_sha, journal, phase):
    core = journal["core"]
    data = receipt_data(m, manifest_sha, journal)
    outcome = ("Os arquivos antigos saíram do acervo ativo; a remoção da área temporária ainda precisa terminar."
               if phase == "committed" else
               "Os arquivos antigos saíram do acervo ativo e sua remoção temporária foi concluída.")
    section = ("\n\n## Recibo da consolidação dos pacotes históricos\n\n"
               + outcome + "\n\n"
               + f"- Data UTC: `{journal['created_at']}`.\n"
               + f"- Manifesto do lote: `{manifest_sha}`.\n"
               + f"- Pacotes tratados: {len(m['archives'])}; arquivos antigos distintos: {len(m['files'])}.\n"
               + f"- Núcleo preservado: {core['bytes']} bytes comprimidos; SHA-256 `{core['sha256']}`.\n"
               + f"- Objetos preservados distintos: {core['objects']}; caminhos de origem preservados: {core['retained_member_aliases']}.\n"
               + "- O núcleo é um único TAR.GZ lógico, dividido somente para o limite de envio da OMM. "
                 "Concatenar as partes na ordem abaixo; `MANIFEST.json` conserva os mapas e as retiradas, "
                 "e `objects/<sha256>` conserva cada objeto necessário uma única vez. "
                 "Os nomes originais, inclusive os absolutos, são metadados; nunca destinos de extração automática.\n"
               + "- Não foi medido espaço físico livre. A soma lógica dos arquivos retirados é distinta "
                 "do tamanho dos membros internos, e versões anteriores podem continuar no Git.\n\n"
               + "### Partes do núcleo recuperável\n\n"
               + "| Ordem | Descritor | Blob | Offset | Bytes | SHA-256 |\n|---|---|---|---:|---:|---|\n")
    for index, part in enumerate(journal["core_receipts"], 1):
        section += f"| {index} | `{part['path']}` | `{part['blob_path']}` | {part['offset']} | {part['bytes']} | `{part['sha256']}` |\n"
    section += ("\n### Mapa exato e procedência\n\n"
                "O bloco curto seguinte permite localizar e conferir o núcleo. Concatenar os blobs na ordem indicada, "
                "conferir tamanho e SHA de cada parte e do TAR.GZ inteiro, e ler `MANIFEST.json` dentro dele. "
                "Esse mapa relaciona pacote e caminho de origem ao objeto, SHA, tamanho e modo preservados, "
                "e identifica separadamente as retiradas deliberadas. Para recuperar um insumo, localizar seu objeto "
                "`objects/<sha256>` e gravá-lo num destino escolhido e seguro; não aplicar automaticamente caminhos "
                "absolutos, travessias ou links antigos. Os executáveis e as evidências aposentados não são prometidos como restauráveis.\n"
                + RECEIPT_TAG + json_bytes(data).decode("utf-8") + "\n```\n")
    text = marker(manifest_sha, phase) + original.decode("utf-8") + section
    if len(text.encode("utf-8")) > 20 * 1024 * 1024:
        raise StopCleanup("Fechamento excederia o limite nativo de Markdown.")
    return text


def parse_completed_receipt(raw, m, manifest_sha):
    phase = phase_of(raw, manifest_sha)
    if phase is None:
        return None
    start = len(marker(manifest_sha, phase).encode())
    original = raw[start:start + m["closure"]["bytes"]]
    if digest(original) != m["closure"]["sha256"]:
        raise StopCleanup("Texto técnico do fechamento foi alterado depois do lote.")
    _, tag, encoded = raw.rpartition(RECEIPT_TAG.encode())
    if not tag or not encoded.endswith(b"\n```\n"):
        raise StopCleanup("Recibo final ausente ou incompleto.")
    data = json.loads(encoded[:-5])
    if (data.get("schema") != "omm-large-retirement-receipt-v1"
            or data.get("manifest_sha256") != manifest_sha or data.get("batch_id") != m["batch_id"]):
        raise StopCleanup("Recibo final pertence a outro lote.")
    journal = {"created_at": data["created_at"], "core": data["core"], "core_receipts": data["core_parts"],
               "created_core_files": data["created_core_files"],
               "native_link_recoveries": data.get("native_link_recoveries", [])}
    if closure_text(original, m, manifest_sha, journal, phase).encode("utf-8") != raw:
        raise StopCleanup("Recibo final ou sua descrição sofreu alteração.")
    return phase, original, data


def validate_core_binding(m, manifest_sha, core):
    if (not valid_hash(core.get("sha256")) or type(core.get("bytes")) is not int or core["bytes"] <= 0
            or digest(json_bytes(core.get("manifest")) + b"\n") != core.get("manifest_sha256")
            or core["manifest"].get("batch_manifest_sha256") != manifest_sha
            or core["manifest"].get("retired_files") != m["files"]
            or core["manifest"].get("external_metadata") != m["external_metadata"]):
        raise StopCleanup("Núcleo ou mapa não corresponde ao manifesto do lote.")
    expected_keep, expected_retired, expected_objects = {}, {}, {}
    for archive in m["archives"]:
        keep = {x["path"] for x in archive["keep_members"]}
        keep.update(x["path"] for x in archive["known_extra_members"] if x.get("keep", True))
        for entry in archive["members"] + archive["known_extra_members"]:
            if entry["kind"] != "file":
                continue
            key = (archive["sha256"], entry["path"])
            (expected_keep if entry["path"] in keep else expected_retired)[key] = entry
            if entry["path"] in keep:
                expected_objects[entry["sha256"]] = entry["bytes"]
    for item in m["external_metadata"]:
        expected_objects[item["sha256"]] = item["bytes"]
    for field, expected in (("retained_members", expected_keep), ("retired_members", expected_retired)):
        observed = {}
        for entry in core["manifest"][field]:
            key = (entry["archive_sha256"], entry["path"])
            ref = expected.get(key)
            if (key in observed or ref is None or entry.get("kind") != "file"
                    or any(entry.get(k) != ref[k] for k in ("sha256", "bytes"))
                    or ("mode" in ref and entry.get("mode") != ref["mode"])):
                raise StopCleanup("Mapa de membro do núcleo divergiu da seleção qualificada.")
            observed[key] = entry
        if set(observed) != set(expected):
            raise StopCleanup("Mapa do núcleo não cobre todos os membros qualificados.")
    objects = core["manifest"].get("objects", [])
    actual_objects = {x["sha256"]: x["bytes"] for x in objects}
    if actual_objects != expected_objects or len(actual_objects) != len(objects):
        raise StopCleanup("Objetos do núcleo não correspondem à união dos membros preservados.")


def validate_journal(root, m, manifest_sha, journal):
    if (not isinstance(journal, dict) or journal.get("schema") != "omm-large-retirement-journal-v1"
            or journal.get("manifest_sha256") != manifest_sha or journal.get("root") != str(root)
            or journal.get("closure_before_sha256") != m["closure"]["sha256"]
            or journal.get("phase") not in {"preparing", "core_ready", "publishing", "published", "moving", "committed", "purged", "indexed"}):
        raise StopCleanup("Diário temporário não pertence a este lote.")
    try:
        timestamp = datetime.fromisoformat(journal["created_at"])
        if timestamp.tzinfo is None:
            raise ValueError()
    except (ValueError, KeyError, TypeError) as exc:
        raise StopCleanup("Data inválida no diário.") from exc
    for key in ("closure_committed_sha256", "closure_purged_sha256"):
        if journal.get(key) is not None and not valid_hash(journal[key]):
            raise StopCleanup("Hash de recibo inválido no diário.")
    core = journal.get("core")
    if core is not None:
        validate_core_binding(m, manifest_sha, core)
    # All native targets must remain in the exact artifact folder, distinct from originals.
    selected = {f["path"] for f in m["files"]}
    for part in journal.get("core_intents", []):
        meta = artifact_metadata(m, manifest_sha, core, part["index"], part["offset"], part["bytes"])
        predicted = predict_artifact_path(m["scope"], part["sha256"], part["bytes"], meta)
        if part["path"] != predicted or part["path"] in selected or part["blob_path"] in selected:
            raise StopCleanup("Destino do núcleo inválido ou sobreposto ao lote antigo.")
        if part["blob_path"] != f"sources/{m['scope']}/artifacts/{part['sha256']}.blob":
            raise StopCleanup("Caminho do núcleo fora do projeto.")


def read_journal(stage, root, m, manifest_sha):
    raw, _ = read_regular(stage / "journal.json", MAX_MANIFEST_BYTES)
    journal = json.loads(raw)
    validate_journal(root, m, manifest_sha, journal)
    # A stale atomic-write temporary file is ours only after the durable journal
    # identity is established. It can never contain originals from the batch.
    temporary = stage / "journal.json.tmp"
    if temporary.exists():
        _, info = read_regular(temporary, MAX_MANIFEST_BYTES)
        if info.st_nlink != 1:
            raise StopCleanup("Diário temporário possui outro vínculo.")
        temporary.unlink()
        fsync_dir(stage)
    return journal


def save_journal(stage, journal):
    atomic_json(stage / "journal.json", journal)


def rollback_originals(root, stage, m):
    check_stage(stage, m)
    same_filesystem(root, stage, m)
    for item in m["files"]:
        source, held = safe_path(root, item["path"]), held_path(stage, item)
        if source.exists() == held.exists():
            raise StopCleanup("Original e temporário coexistem ou ambos faltam; restauração bloqueada: " + item["path"])
        if held.exists():
            verify_held(held, item)
        else:
            verify_file(root, item["path"], item["sha256"], item["bytes"])
    for item in reversed(m["files"]):
        source, held = safe_path(root, item["path"]), held_path(stage, item)
        if held.exists():
            if source.exists():
                raise StopCleanup("Um arquivo reapareceu durante a restauração; não será sobrescrito.")
            os.rename(held, source)
    fsync_dir(stage / "held")
    fsync_dir(stage.parent)


def artifact_metadata(m, manifest_sha, core, index, offset, size):
    return {"title": f"Núcleo histórico {m['batch_id']} — parte {index+1}",
            "description": (f"Parte do único TAR.GZ consolidado SHA256 {core['sha256']}, "
                            f"total {core['bytes']} bytes; offset {offset}, length {size}. "
                            "Concatenar em ordem. MANIFEST.json descreve objetos, caminhos originais e retiradas. "
                            "Conteúdo preservado por curadoria, sem execução de produto."),
            "origin": f"Lote {manifest_sha}; fechamento {m['closure']['path']}"}


def predict_artifact_path(scope, sha256, size, metadata):
    card = {"version": 1, "metadata": metadata,
            "artifact": {"sha256": sha256, "bytes": size, "filename": sha256 + ".blob"}}
    return f"sources/{scope}/artifacts/{digest(json_bytes(card))}.artifact.md"


def plan_core_parts(root, stage, m, manifest_sha, journal, api):
    if journal.get("core_intents"):
        return
    parts, before = [], {}
    offset = 0
    with (stage / "core.tar.gz").open("rb") as stream:
        while True:
            raw = stream.read(MAX_PART_BYTES)
            if not raw:
                break
            index, sha256 = len(parts), digest(raw)
            metadata = artifact_metadata(m, manifest_sha, journal["core"], index, offset, len(raw))
            path = predict_artifact_path(m["scope"], sha256, len(raw), metadata)
            blob_path = f"sources/{m['scope']}/artifacts/{sha256}.blob"
            if path in {f["path"] for f in m["files"]} or blob_path in {f["path"] for f in m["files"]}:
                raise StopCleanup("Núcleo novo reutilizaria um arquivo selecionado para retirada.")
            part = {"index": index, "offset": offset, "path": path, "blob_path": blob_path,
                    "sha256": sha256, "bytes": len(raw)}
            for relative in (path, blob_path):
                target = safe_path(root, relative)
                if relative not in before:
                    before[relative] = target.exists()
            if before[path]:
                card, data = api["read_artifact"](root, path)
                if data != raw or card["metadata"] != metadata:
                    raise StopCleanup("Descritor existente do núcleo não corresponde.")
            elif before[blob_path]:
                data, _ = read_regular(safe_path(root, blob_path), len(raw))
                if data != raw:
                    raise StopCleanup("Blob existente do núcleo divergiu.")
            parts.append(part)
            offset += len(raw)
    if offset != journal["core"]["bytes"]:
        raise StopCleanup("Núcleo mudou antes de planejar as partes.")
    journal["core_intents"] = parts
    journal["core_files_existed_before"] = before
    journal["phase"] = "publishing"
    save_journal(stage, journal)


def recover_native_import_links(root, stage, m, manifest_sha, journal, api):
    """Recover only an interrupted native create proven by a prior call journal.

    Native _atomic_create links .omm-image-* into its immutable target and then
    removes the temporary name. A killed process may leave those two names for
    exactly one inode. No unrelated prefix match is ever removed here.
    """
    call = journal.get("native_import_inflight")
    if call is None:
        return
    parts = journal.get("core_intents", [])
    index = call.get("index")
    if type(index) is not int or not 0 <= index < len(parts):
        raise StopCleanup("Registro de importação nativa interrompida inválido.")
    part = parts[index]
    if (call.get("part") != part or not isinstance(call.get("temporary_names_before"), list)
            or set(call.get("target_present_before", {})) != {part["path"], part["blob_path"]}
            or any(type(x) is not bool for x in call["target_present_before"].values())):
        raise StopCleanup("Intenção anterior de importação não confere.")
    before = set(call["temporary_names_before"])
    if any(not isinstance(x, str) or not x.startswith(".omm-image-") or "/" in x for x in before):
        raise StopCleanup("Fotografia anterior de temporários nativos inválida.")
    metadata = artifact_metadata(m, manifest_sha, journal["core"], index, part["offset"], part["bytes"])
    for relative in (part["blob_path"], part["path"]):
        target = safe_path(root, relative)
        if not target.exists():
            continue
        info = target.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise StopCleanup("Destino de importação nativa deixou de ser arquivo comum.")
        if info.st_nlink == 1:
            continue
        if info.st_nlink != 2 or call["target_present_before"][relative]:
            raise StopCleanup("Vínculo do núcleo não pode ser atribuído à importação interrompida.")
        if relative == part["blob_path"]:
            raw, read_info = read_regular(target, part["bytes"])
            if len(raw) != part["bytes"] or digest(raw) != part["sha256"]:
                raise StopCleanup("Blob nativo interrompido não confere com sua intenção.")
        else:
            card, payload = api["read_artifact"](root, relative)
            if card["metadata"] != metadata or len(payload) != part["bytes"] or digest(payload) != part["sha256"]:
                raise StopCleanup("Descritor nativo interrompido divergiu da intenção.")
            raw, read_info = read_regular(target, 16000)
        identity = (info.st_dev, info.st_ino)
        if (read_info.st_dev, read_info.st_ino) != identity or read_info.st_nlink != 2:
            raise StopCleanup("Destino nativo mudou durante a recuperação.")
        candidates = []
        for path in stage.parent.iterdir():
            if not path.name.startswith(".omm-image-") or path.name in before or path.is_symlink():
                continue
            other = path.stat(follow_symlinks=False)
            if stat.S_ISREG(other.st_mode) and (other.st_dev, other.st_ino) == identity:
                candidates.append(path)
        if len(candidates) != 1:
            raise StopCleanup("Não há um único temporário nativo novo com o mesmo inode; nada será removido.")
        temporary = candidates[0]
        temporary_raw, temporary_info = read_regular(temporary, len(raw))
        final = target.stat(follow_symlinks=False)
        if (temporary_raw != raw or temporary_info.st_nlink != 2 or final.st_nlink != 2
                or (temporary_info.st_dev, temporary_info.st_ino) != identity
                or (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns)
                != (read_info.st_dev, read_info.st_ino, read_info.st_size, read_info.st_mtime_ns, read_info.st_ctime_ns)):
            raise StopCleanup("Temporário nativo mudou durante a prova de identidade.")
        temporary.unlink()
        fsync_dir(stage.parent)
        checked, final = read_regular(target, len(raw))
        if checked != raw or final.st_nlink != 1 or (final.st_dev, final.st_ino) != identity:
            raise StopCleanup("Readback da recuperação nativa não confere.")
        journal.setdefault("native_link_recoveries", []).append({
            "path": relative, "temporary_name": temporary.name, "sha256": digest(raw),
            "bytes": len(raw), "device": final.st_dev, "inode": final.st_ino,
            "proof": "durable pre-call intent; target absent; temporary name absent; same inode, SHA and size; exactly two links"})
    journal["native_import_inflight"] = None
    save_journal(stage, journal)


def publish_core(root, stage, m, manifest_sha, journal, api):
    plan_core_parts(root, stage, m, manifest_sha, journal, api)
    recover_native_import_links(root, stage, m, manifest_sha, journal, api)
    receipts = []
    with (stage / "core.tar.gz").open("rb") as stream:
        for part in journal["core_intents"]:
            raw = stream.read(part["bytes"])
            if len(raw) != part["bytes"] or digest(raw) != part["sha256"]:
                raise StopCleanup("Parte temporária do núcleo mudou.")
            metadata = artifact_metadata(m, manifest_sha, journal["core"], part["index"], part["offset"], part["bytes"])
            # This durable observation predates the native call. It only grants
            # recovery of a new temporary name hardlinked to a known new target.
            journal["native_import_inflight"] = {
                "index": part["index"], "part": dict(part),
                "temporary_names_before": sorted(p.name for p in stage.parent.iterdir()
                                                  if p.name.startswith(".omm-image-")),
                "target_present_before": {relative: safe_path(root, relative).exists()
                                          for relative in (part["path"], part["blob_path"])}}
            save_journal(stage, journal)
            result = api["upload_artifact"](root, m["scope"], base64.b64encode(raw).decode("ascii"),
                                             part["sha256"], **metadata)
            if result["path"] != part["path"] or result["sha256"] != part["sha256"]:
                raise StopCleanup("Recibo de importação divergiu do núcleo planejado.")
            card, actual = api["read_artifact"](root, result["path"])
            if actual != raw or card["metadata"] != metadata:
                raise StopCleanup("Readback nativo do núcleo divergiu.")
            descriptor, descriptor_info = read_regular(safe_path(root, part["path"]), 16000)
            blob_info = safe_path(root, part["blob_path"]).stat(follow_symlinks=False)
            if descriptor_info.st_nlink != 1 or blob_info.st_nlink != 1:
                raise StopCleanup("Núcleo publicado usa vínculo físico inesperado.")
            receipts.append({**part, "descriptor_sha256": digest(descriptor), "descriptor_bytes": len(descriptor)})
            fsync_dir(stage.parent)
            journal["core_receipts"] = receipts
            journal["native_import_inflight"] = None
            save_journal(stage, journal)
            event(api, "core_part_published", index=part["index"])
    unique = {}
    for part in receipts:
        unique[part["path"]] = {"path": part["path"], "sha256": part["descriptor_sha256"], "bytes": part["descriptor_bytes"]}
        unique[part["blob_path"]] = {"path": part["blob_path"], "sha256": part["sha256"], "bytes": part["bytes"]}
    journal["created_core_files"] = [item for path, item in sorted(unique.items())
                                     if not journal["core_files_existed_before"][path]]
    journal["phase"] = "published"
    save_journal(stage, journal)
    verify_published_core(root, journal["core"], receipts, api)


def verify_published_core(root, core, receipts, api):
    if sum(p["bytes"] for p in receipts) != core["bytes"]:
        raise StopCleanup("Núcleo publicado incompleto.")
    parts = []
    for index, part in enumerate(receipts):
        if part["index"] != index or part["offset"] != sum(p["bytes"] for p in receipts[:index]):
            raise StopCleanup("Ordem das partes publicadas divergiu.")
        verify_file(root, part["path"], part["descriptor_sha256"], part["descriptor_bytes"])
        card, raw = api["read_artifact"](root, part["path"])
        if len(raw) != part["bytes"] or digest(raw) != part["sha256"]:
            raise StopCleanup("Parte preservada deixou de conferir.")
        parts.append({"path": part["blob_path"], "sha256": part["sha256"], "bytes": part["bytes"]})
    reader = PartsReader(root, parts)
    try:
        manifest = verify_nucleus_stream(reader, core)
        reader.finish(core)
    finally:
        reader.close()
    return manifest


def automatic_sources(m, journal, closure_raw=None):
    result = {p["path"]: {"sha256": p["descriptor_sha256"], "bytes": p["descriptor_bytes"]}
              for p in journal.get("core_receipts", [])}
    if closure_raw is not None:
        result[m["closure"]["path"]] = {"sha256": digest(closure_raw), "bytes": len(closure_raw)}
    else:
        result[m["closure"]["path"]] = {"sha256": m["closure"]["sha256"], "bytes": m["closure"]["bytes"]}
    return result


def clear_stage_after_success(stage, m, journal):
    check_stage(stage, m)
    if (stage / "held").exists() and any((stage / "held").iterdir()):
        raise StopCleanup("Área de retenção não está vazia após descarte.")
    if (stage / "core.pending").exists():
        raise StopCleanup("Núcleo parcial inesperado depois da conclusão.")
    core_path = stage / "core.tar.gz"
    if core_path.exists():
        verify_nucleus_file(core_path, journal["core"])
        core_path.unlink()
    if (stage / "held").exists():
        (stage / "held").rmdir()
    fsync_dir(stage)
    (stage / "journal.json").unlink()
    fsync_dir(stage)
    stage.rmdir()
    fsync_dir(stage.parent)


def complete_committed(root, stage, m, manifest_sha, journal, api, report):
    check_stage(stage, m)
    same_filesystem(root, stage, m)
    closure_path = safe_path(root, m["closure"]["path"])
    raw, _ = read_regular(closure_path, MAX_TEXT_BYTES)
    phase = phase_of(raw, manifest_sha)
    if phase not in {"committed", "purged"} or digest(raw) != journal.get("closure_" + phase + "_sha256"):
        raise StopCleanup("Recibo de commit ausente ou alterado; nenhum descarte adicional.")
    verify_guards(root, m, closure=False)
    verify_published_core(root, journal["core"], journal["core_receipts"], api)
    report.update(check_references(root, m, automatic_sources(m, journal, raw)))
    for item in m["files"]:
        if safe_path(root, item["path"]).exists():
            raise StopCleanup("Um original reapareceu depois do commit: " + item["path"])
        held = held_path(stage, item)
        if held.exists():
            verify_held(held, item)
    # The full nucleus and all remaining held files were verified BEFORE first unlink.
    event(api, "before_purge")
    for index, item in enumerate(m["files"]):
        held = held_path(stage, item)
        if held.exists():
            held.unlink()
            event(api, "after_unlink", index=index)
    if (stage / "held").exists():
        fsync_dir(stage / "held")
    original = raw[len(marker(manifest_sha, phase).encode()):][:m["closure"]["bytes"]]
    if digest(original) != m["closure"]["sha256"]:
        raise StopCleanup("Corpo técnico do fechamento divergiu.")
    final = closure_text(original, m, manifest_sha, journal, "purged").encode("utf-8")
    if digest(final) != journal["closure_purged_sha256"]:
        raise StopCleanup("Recibo final reconstruído divergiu do diário.")
    if phase != "purged":
        api["replace_source"](root, m["closure"]["path"], final.decode("utf-8"), digest(raw))
        fsync_dir(closure_path.parent)
    actual, _ = read_regular(closure_path, MAX_TEXT_BYTES)
    if actual != final:
        raise StopCleanup("Readback do recibo final divergiu.")
    journal["phase"] = "purged"
    save_journal(stage, journal)
    event(api, "after_purged_receipt")
    if not journal.get("index_updated"):
        try:
            count = api["rebuild"](root)
            journal["indexed_records"] = count
            journal["index_updated"] = True
            journal["phase"] = "indexed"
            save_journal(stage, journal)
        except Exception as exc:
            report.update(status="retired_index_pending", index_status="pending", index_error_type=type(exc).__name__,
                          message="Retirada concluída; o diário permite repetir apenas a atualização pendente do índice.")
            return report
    report.update(index_status="updated", indexed_records=journal.get("indexed_records"))
    new_bytes = sum(x["bytes"] for x in journal["created_core_files"])
    growth = len(final) - m["closure"]["bytes"]
    retired_bytes = sum(x["bytes"] for x in m["files"])
    report.update(status="completed", files_removed=len(m["files"]),
                  logical_bytes_removed=retired_bytes, new_core_file_bytes=new_bytes,
                  closure_bytes_after=len(final), closure_growth_bytes=growth,
                  logical_net_reduction=retired_bytes-new_bytes-growth,
                  native_temporary_links_recovered=len(journal.get("native_link_recoveries", [])),
                  closure_path=m["closure"]["path"], core=public_core(journal["core"]))
    clear_stage_after_success(stage, m, journal)
    return report


def base_report(m, manifest_sha, apply):
    return {"script_version": VERSION, "manifest_sha256": manifest_sha, "scope": m["scope"],
            "mode": "apply" if apply else "simulation", "physical_space_freed_measured": False,
            "git_history_changed": False, "files_in_union": len(m["files"]),
            "payload_files_in_union": sum(f["kind"] == "payload" for f in m["files"]),
            "descriptor_files_in_union": sum(f["kind"] == "descriptor" for f in m["files"]),
            "logical_payload_bytes": sum(f["bytes"] for f in m["files"] if f["kind"] == "payload"),
            "logical_descriptor_bytes": sum(f["bytes"] for f in m["files"] if f["kind"] == "descriptor")}


def run_cleanup(root, m, manifest_sha, api, apply=False):
    """Apply or simulate a frozen data-only plan using installed code."""
    root = checked_root(root)
    raw_manifest, actual_sha = prepare_manifest(m)
    if not valid_hash(manifest_sha) or actual_sha != manifest_sha:
        raise StopCleanup("O plano não corresponde à identidade informada.")
    m = normalize_manifest(raw_manifest)
    report = base_report(m, manifest_sha, apply)
    stage = stage_path(root, manifest_sha, m["scope"])
    with api["lock"](root):
        if not api["lock_held"](root):
            raise StopCleanup("Lock nativo não foi confirmado.")
        check_stage(stage, m)
        report["staging"] = same_filesystem(root, stage, m)
        original, _ = read_regular(safe_path(root, m["closure"]["path"]), MAX_TEXT_BYTES)
        phase = phase_of(original, manifest_sha)
        if stage.exists() and not (stage / "journal.json").exists():
            entries = set(p.name for p in stage.iterdir())
            held_empty = not (stage / "held").exists() or not any((stage / "held").iterdir())
            if not held_empty or entries - {"held", "journal.json.tmp"}:
                raise StopCleanup("Área temporária sem diário contém dados; recuperação exige revisão.")
            if phase == "purged":
                if any(safe_path(root, f["path"]).exists() for f in m["files"]):
                    raise StopCleanup("Originais reapareceram após retirada.")
            elif digest(original) != m["closure"]["sha256"] or not all(safe_path(root, f["path"]).exists() for f in m["files"]):
                raise StopCleanup("Área sem diário não corresponde a uma interrupção inicial/final reconhecida.")
            if not apply:
                report.update(status="recovery_pending", message="Execução anterior interrompida; retome esta operação após conferir seu estado.")
                return report
            for name in ("journal.json.tmp",):
                if (stage / name).exists():
                    (stage / name).unlink()
            if (stage / "held").exists():
                (stage / "held").rmdir()
            stage.rmdir()
            fsync_dir(stage.parent)
        if not stage.exists() and phase is not None:
            if phase != "purged" or any(safe_path(root, f["path"]).exists() for f in m["files"]):
                raise StopCleanup("Recibo incompleto sem diário, ou original reaparecido.")
            _, _, receipt = parse_completed_receipt(original, m, manifest_sha)
            core = receipt["core"]
            core_manifest = verify_published_core(root, core, receipt["core_parts"], api)
            validate_core_binding(m, manifest_sha, {**core, "manifest": core_manifest})
            report.update(status="already_completed", index_status="not_rebuilt_on_repeat",
                          message="Este lote já foi concluído; nenhum arquivo foi alterado.")
            return report
        journal = None
        if stage.exists():
            if not apply:
                report.update(status="recovery_pending", message="Há execução anterior; retome esta operação para restaurar ou concluir conforme o recibo.")
                return report
            journal = read_journal(stage, root, m, manifest_sha)
            if phase in {"committed", "purged"}:
                return complete_committed(root, stage, m, manifest_sha, journal, api, report)
            if digest(original) != m["closure"]["sha256"]:
                raise StopCleanup("Fechamento mudou antes do commit; originais retidos não serão sobrescritos.")
            if (stage / "held").exists() and any((stage / "held").iterdir()):
                rollback_originals(root, stage, m)
                report["recovered_precommit_interruption"] = True
                journal["phase"] = "published" if journal.get("core_receipts") else "core_ready" if journal.get("core") else "preparing"
                save_journal(stage, journal)

        verify_guards(root, m)
        stats = verify_files_and_pairs(root, m, api)
        report["allocated_blocks_bytes_observed_before"] = sum(getattr(s, "st_blocks", 0)*512 for s in stats.values())
        report.update(check_references(root, m, automatic_sources(m, journal or {})))
        if not apply:
            core = build_nucleus(root, m, manifest_sha, api=api)
            # Native lock guarantees all cooperative writers stayed out; hashes verify
            # all actual source bytes rather than an index-size guess.
            verify_guards(root, m)
            report.update(status="simulation_ok", source_writes=False, core=public_core(core),
                          message="Todos os pacotes/membros, pares e consumidores conferiram. Núcleo medido em fluxo; nenhuma fonte foi alterada.")
            return report

        if journal is None:
            stage.mkdir(mode=0o700)
            (stage / "held").mkdir(mode=0o700)
            fsync_dir(stage.parent)
            journal = {"schema": "omm-large-retirement-journal-v1", "manifest_sha256": manifest_sha,
                       "root": str(root), "closure_before_sha256": m["closure"]["sha256"],
                       "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                       "phase": "preparing", "core": None, "core_intents": [], "core_receipts": [],
                       "created_core_files": [], "index_updated": False}
            save_journal(stage, journal)
        else:
            (stage / "held").mkdir(mode=0o700, exist_ok=True)
        event(api, "journal_ready")
        try:
            if journal.get("core") is None:
                for name in ("core.pending", "core.tar.gz"):
                    path = stage / name
                    if path.exists():
                        # Durable journal, intact originals and known temporary name
                        # prove this is only an unfinished generated nucleus.
                        info = path.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise StopCleanup("Núcleo temporário possui vínculo externo.")
                        path.unlink()
                fd = os.open(stage / "core.pending", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as output:
                    core = build_nucleus(root, m, manifest_sha, output, api)
                    output.flush()
                    os.fsync(output.fileno())
                verify_nucleus_file(stage / "core.pending", core)
                os.rename(stage / "core.pending", stage / "core.tar.gz")
                fsync_dir(stage)
                journal["core"] = core
                journal["phase"] = "core_ready"
                save_journal(stage, journal)
                event(api, "core_ready")
            else:
                verify_nucleus_file(stage / "core.tar.gz", journal["core"])
            publish_core(root, stage, m, manifest_sha, journal, api)
            event(api, "core_verified")
            verify_guards(root, m)
            verify_files_and_pairs(root, m, api)
            report.update(check_references(root, m, automatic_sources(m, journal)))
            original, _ = verify_file(root, m["closure"]["path"], m["closure"]["sha256"], m["closure"]["bytes"])
            committed = closure_text(original, m, manifest_sha, journal, "committed").encode("utf-8")
            purged = closure_text(original, m, manifest_sha, journal, "purged").encode("utf-8")
            journal["closure_committed_sha256"] = digest(committed)
            journal["closure_purged_sha256"] = digest(purged)
            journal["phase"] = "moving"
            save_journal(stage, journal)
            same_filesystem(root, stage, m)
            for index, item in enumerate(m["files"]):
                source, held = safe_path(root, item["path"]), held_path(stage, item)
                verify_file(root, item["path"], item["sha256"], item["bytes"])
                if held.exists() or held.is_symlink():
                    raise StopCleanup("Destino temporário já existe.")
                os.rename(source, held)
                event(api, "after_move", index=index)
            fsync_dir(stage.parent)
            fsync_dir(stage / "held")
            for item in m["files"]:
                if safe_path(root, item["path"]).exists():
                    raise StopCleanup("Original reapareceu antes do commit.")
                verify_held(held_path(stage, item), item)
            verify_published_core(root, journal["core"], journal["core_receipts"], api)
            verify_guards(root, m)
            report.update(check_references(root, m, automatic_sources(m, journal)))
            event(api, "before_commit")
            api["replace_source"](root, m["closure"]["path"], committed.decode("utf-8"), digest(original))
            fsync_dir(safe_path(root, m["closure"]["path"]).parent)
            event(api, "after_commit_write")
            actual, _ = read_regular(safe_path(root, m["closure"]["path"]), MAX_TEXT_BYTES)
            if actual != committed:
                raise StopCleanup("Readback do commit divergiu.")
            journal["phase"] = "committed"
            save_journal(stage, journal)
            return complete_committed(root, stage, m, manifest_sha, journal, api, report)
        except BaseException:
            # CAS can succeed before an I/O exception. Restore originals only when
            # the exact precommit Markdown is still authoritative.
            try:
                actual, _ = read_regular(safe_path(root, m["closure"]["path"]), MAX_TEXT_BYTES)
                if digest(actual) == m["closure"]["sha256"]:
                    rollback_originals(root, stage, m)
                    journal["phase"] = "published" if journal.get("core_receipts") else "core_ready" if journal.get("core") else "preparing"
                    save_journal(stage, journal)
            except BaseException:
                # Leave the durable journal and held originals for a later checked
                # resume; never improvise a forced overwrite or partial purge.
                pass
            raise
