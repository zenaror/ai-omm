"""Read-only storage inventory and bounded, verified archive inspection.

Callers coordinate reads with the native data lock. Archive member names are
metadata only: this module never extracts them or executes stored content.
Inspection output is confined to the maintenance job's durable directory.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import re
import stat
import struct
import tarfile
import tempfile
import zipfile
import zlib

from . import artifacts
from .errors import OMMError
from .image_evidence import scope_name

_HASH = re.compile(r"[a-f0-9]{64}\Z")
_CARD = re.compile(r"[a-f0-9]{64}\.artifact\.md\Z")
_CHUNK = 1024 * 1024
ARCHIVE_FORMATS = frozenset({"tar", "tar.gz", "tar.xz", "zip"})
_ZIP_MAX_BYTES = 2 * 1024**3
_ZIP_MAX_EXPANDED_BYTES = 16 * 1024**3
_ZIP_MAX_RATIO = 1000
_LIMITS = {
    "archive_bytes": 100 * 1024**3,
    "decompressed_bytes": 256 * 1024**3,
    "parts": 100000,
    "members": 1000000,
    "tar_metadata_bytes": 16 * 1024**2,
    "descriptor_bytes": 128 * 1024**2,
    "manifest_bytes": 512 * 1024**2,
    "member_metadata_bytes": 1024 * 1024,
    "xz_memory_bytes": 256 * 1024**2,
    "nested_metadata_headers": 32,
}


def _error(code, message, recovery="Confira o inventário; nenhum original foi alterado."):
    raise OMMError(code, message, recovery)


def _hash(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        _error("INVALID_ARGUMENT", "Informe um SHA-256 completo.")
    return value


def _integer(value, minimum, maximum, message):
    if type(value) is not int or not minimum <= value <= maximum:
        _error("INVALID_ARGUMENT", message)
    return value


def _limits(values):
    if values is None:
        return dict(_LIMITS)
    if not isinstance(values, dict) or set(values) - set(_LIMITS):
        _error("INVALID_ARGUMENT", "Limites de inspeção inválidos.")
    result = dict(_LIMITS)
    for key, value in values.items():
        result[key] = _integer(value, 1, _LIMITS[key], "Limite de inspeção fora do intervalo permitido.")
    return result


def _path(root, relative):
    """Do not apply scope aliases to immutable part identities."""
    if (not isinstance(relative, str) or "\\" in relative or "\0" in relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))):
        _error("INVALID_ARGUMENT", "Caminho de arquivo inválido.")
    name = Path(relative)
    if name.is_absolute():
        _error("INVALID_ARGUMENT", "Use um caminho interno da OMM.")
    target = Path(root).resolve()
    for part in name.parts:
        target /= part
        if target.is_symlink():
            _error("UNSAFE_PATH", "O caminho contém um link simbólico.")
    return target


def _open_regular(path, maximum=None):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (maximum is not None and info.st_size > maximum)):
        os.close(fd)
        _error("UNSAFE_FILE", "O arquivo precisa ser regular, sem vínculos adicionais e dentro do limite.")
    return os.fdopen(fd, "rb"), info


def _unchanged(before, after):
    if any(getattr(before, key) != getattr(after, key) for key in
           ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")):
        _error("VERSION_CONFLICT", "Um arquivo mudou durante a leitura.")


def _small(path, maximum):
    stream, before = _open_regular(path, maximum)
    with stream:
        raw = stream.read(maximum + 1)
        _unchanged(before, os.fstat(stream.fileno()))
    if len(raw) != before.st_size or len(raw) > maximum:
        _error("VERSION_CONFLICT", "O tamanho do arquivo mudou durante a leitura.")
    return raw


def _descriptor(root, scope, relative, expected=None):
    pieces = Path(relative).parts if isinstance(relative, str) else ()
    if (len(pieces) != 4 or pieces[:3] != ("sources", scope_name(scope), "artifacts")
            or not _CARD.fullmatch(pieces[-1])):
        _error("INVALID_ARGUMENT", "Use um descritor de artefato do projeto informado.")
    target = _path(root, relative)
    raw = _small(target, artifacts.MAX_CARD_BYTES)
    observed = hashlib.sha256(raw).hexdigest()
    if expected is not None and observed != _hash(expected):
        _error("VERSION_CONFLICT", "A descrição do arquivo mudou após a leitura.")
    try:
        _, marker, payload = raw.decode("utf-8").rpartition(artifacts.MARKER)
        if not marker or not payload.endswith("\n```\n"):
            raise ValueError
        card = json.loads(payload[:-5])
        if set(card) != {"version", "metadata", "artifact", "recorded_at"} or card["version"] != 1:
            raise ValueError
        meta, blob = card["metadata"], card["artifact"]
        if artifacts._metadata(**meta) != meta or set(blob) != {"bytes", "sha256", "filename"}:
            raise ValueError
        if (not isinstance(blob["sha256"], str) or not _HASH.fullmatch(blob["sha256"])
                or type(blob["bytes"]) is not int or not 1 <= blob["bytes"] <= artifacts.MAX_BYTES
                or blob["filename"] != blob["sha256"] + ".blob"
                or target.name != artifacts._core_id(card) + artifacts.CARD_SUFFIX
                or raw != artifacts._render(card)):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        _error("INVALID_ARTIFACT_DESCRIPTOR", "A descrição do arquivo não confere com o formato da OMM.")
    return card, observed, len(raw)


def list_artifacts(root, scope, cursor=None, limit=50, *, sha256=None, min_bytes=None, max_bytes=None, compact=False):
    """List live descriptors and cheap blob status; never read blob payloads."""
    scope_name(scope)
    _integer(limit, 1, 200, "Peça de 1 a 200 arquivos por página.")
    if sha256 is not None:
        _hash(sha256)
    lower = 1 if min_bytes is None else _integer(min_bytes, 1, artifacts.MAX_BYTES, "Tamanho mínimo inválido.")
    upper = artifacts.MAX_BYTES if max_bytes is None else _integer(max_bytes, lower, artifacts.MAX_BYTES, "Tamanho máximo inválido.")
    filters = {"sha256": sha256, "min_bytes": min_bytes, "max_bytes": max_bytes} if any(
        value is not None for value in (sha256, min_bytes, max_bytes)) else None
    after = ""
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or len(cursor) > 1024:
                raise ValueError
            token = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
            if (set(token) != ({"scope", "after", "filters"} if filters else {"scope", "after"})
                    or token["scope"] != scope or token.get("filters") != filters
                    or not isinstance(token["after"], str) or not 1 <= len(token["after"]) <= 255
                    or any(c in token["after"] for c in ("/", "\\", "\0"))):
                raise ValueError
            after = token["after"]
        except (ValueError, TypeError, KeyError, UnicodeError):
            _error("INVALID_ARGUMENT", "Use o cursor devolvido para o mesmo projeto.")
    folder = _path(root, f"sources/{scope}/artifacts")
    if not folder.exists():
        names = []
    else:
        if not folder.is_dir():
            _error("UNSAFE_PATH", "A pasta de artefatos não é um diretório.")
        names = sorted(entry.name for entry in os.scandir(folder)
                       if entry.name.endswith(artifacts.CARD_SUFFIX) and entry.name > after)
    items = []
    for name in names:
        relative = f"sources/{scope}/artifacts/{name}"
        try:
            card, sha, size = _descriptor(root, scope, relative)
            blob = card["artifact"]
            if not lower <= blob["bytes"] <= upper or (sha256 is not None and sha256 != blob["sha256"]):
                continue
            # The folder was checked above. lstat the final entry so an unsafe
            # blob link is reported without hiding its valid descriptor.
            blob_path = folder / blob["filename"]
            try:
                info = blob_path.stat(follow_symlinks=False)
            except FileNotFoundError:
                blob_status = "missing"
            else:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    blob_status = "unsafe_type_or_link"
                elif info.st_size != blob["bytes"]:
                    blob_status = "size_mismatch"
                else:
                    blob_status = "present_unverified"
            item = {"path": relative, "descriptor_sha256": sha, "descriptor_bytes": size,
                    "descriptor_status": "valid", "sha256": blob["sha256"], "bytes": blob["bytes"],
                    "blob_status": blob_status, "blob_hash_verified": False}
            if not compact:
                item.update(metadata=card["metadata"], recorded_at=card["recorded_at"])
            items.append(item)
        except (OMMError, OSError) as exc:
            if filters:
                continue
            items.append({"path": relative, "descriptor_status": "unavailable_or_invalid",
                          "error_code": getattr(exc, "code", "STORAGE_UNAVAILABLE"), "blob_hash_verified": False})
        if len(items) > limit:
            break
    next_cursor = None
    if len(items) > limit:
        items.pop()
        token = {"scope": scope, "after": items[-1]["path"].rsplit("/", 1)[-1]}
        if filters:
            token["filters"] = filters
        next_cursor = base64.urlsafe_b64encode(json.dumps(token, separators=(",", ":")).encode("ascii")).decode("ascii")
    return {"schema": "omm-artifact-list-v1", "scope": scope, "items": items, "next_cursor": next_cursor,
            "listing_consistency": "live_lexicographic", "payloads_read": False}


def _stats():
    return {"files": 0, "directories": 0, "logical_bytes": 0, "allocated_bytes_observed": 0,
            "allocated_bytes_supported": True, "symlinks_skipped": 0, "special_files_skipped": 0,
            "unreadable_entries": 0, "hardlink_aliases": 0}


def _measure(path, overall_inodes, *, file_classes=None):
    result, inodes = _stats(), set()
    overall = _stats()
    def walk(fd, depth, top_folder=None):
        if depth > 128:
            _error("RESOURCE_LIMIT", "A árvore de arquivos excede a profundidade permitida.")
        result["directories"] += 1
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.name == ".git":
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        result["symlinks_skipped"] += 1
                    elif stat.S_ISDIR(info.st_mode):
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                        try:
                            opened = os.fstat(child)
                            if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
                                _error("VERSION_CONFLICT", "Uma pasta mudou durante a medição.")
                            walk(child, depth + 1, top_folder or entry.name)
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode):
                        result["files"] += 1
                        result["logical_bytes"] += info.st_size
                        key = info.st_dev, info.st_ino
                        blocks = getattr(info, "st_blocks", None)
                        if file_classes is not None:
                            if top_folder in {"imports", "snapshots", "roles"}:
                                label = top_folder
                            elif depth == 0 and entry.name in {
                                "handoffs.jsonl", "records.jsonl", "policies.jsonl",
                                "workstreams.jsonl", "proposals.jsonl", "state.json",
                            }:
                                label = entry.name.split(".", 1)[0]
                            else:
                                label = "other"
                            item, seen = file_classes.setdefault(label, (_stats(), set()))
                            item["files"] += 1
                            item["logical_bytes"] += info.st_size
                            item["allocated_bytes_supported"] &= blocks is not None
                            if key in seen:
                                item["hardlink_aliases"] += 1
                            else:
                                seen.add(key)
                                item["allocated_bytes_observed"] += (blocks or 0) * 512
                        result["allocated_bytes_supported"] &= blocks is not None
                        if key in inodes:
                            result["hardlink_aliases"] += 1
                        else:
                            inodes.add(key)
                            result["allocated_bytes_observed"] += (blocks or 0) * 512
                        if key not in overall_inodes:
                            overall_inodes.add(key)
                            overall["allocated_bytes_observed"] += (blocks or 0) * 512
                    else:
                        result["special_files_skipped"] += 1
                except OSError:
                    result["unreadable_entries"] += 1
    if path.is_symlink():
        result["symlinks_skipped"] = 1
    elif path.exists():
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            walk(fd, 0)
        finally:
            os.close(fd)
    return result, overall["allocated_bytes_observed"]


def storage_report(root, scope=None):
    """Observe current canonical files, excluding Git; no free-space claim."""
    root = Path(root).resolve()
    if scope is not None:
        scope_name(scope)
    areas, scopes, overall_inodes, allocated_total = [], [], set(), 0
    groups = [("memory", _path(root, "memory")), ("skills", _path(root, "skills"))] if scope is None else []
    sources = _path(root, "sources")
    if scope is not None:
        source_root = _path(root, f"sources/{scope}")
        groups.append(("sources", source_root))
        scope_paths = [(scope, source_root)]
    elif sources.exists():
        groups.append(("sources", sources))
        scope_paths = []
        for entry in sorted(os.scandir(sources), key=lambda value: value.name):
            if entry.name == ".git":
                continue
            try:
                scope_name(entry.name)
            except ValueError:
                continue
            if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                scope_paths.append((entry.name, Path(entry.path)))
    else:
        groups.append(("sources", sources))
        scope_paths = []
    memory_classes = {}
    for area, path in groups:
        measured, allocation = _measure(
            path, overall_inodes, file_classes=memory_classes if area == "memory" else None)
        allocated_total += allocation
        areas.append({"area": area, **measured})
    for project, path in scope_paths:
        measured, _ = _measure(path, set())
        scopes.append({"scope": project, **measured})
    totals = _stats()
    for area in areas:
        for key in totals:
            totals[key] = totals[key] and area[key] if key == "allocated_bytes_supported" else totals[key] + area[key]
    totals["allocated_bytes_observed"] = allocated_total
    return {"schema": "omm-storage-report-v1", "scope": scope, "areas": areas, "scopes": scopes,
            "totals": totals, "physical_space_freed_measured": False,
            "memory_classes": [{"class": name, **item} for name, (item, _) in sorted(memory_classes.items())],
            "memory_class_allocation_basis": "unique_inodes_within_class_only",
            "excludes_derived_index_and_backup": True, "git_history_inspected": False,
            "scope_filter_applies_to": "sources_only" if scope is not None else "all_canonical_areas",
            "allocation_basis": "unique_inodes_per_group_and_unique_inodes_across_all_groups_for_totals",
            "accounting_basis": "Arquivos atuais; bytes alocados observados por inode. Não mede espaço liberado nem histórico Git."}


def _parts(root, scope, parts, archive_sha256, archive_bytes, bounds):
    scope_name(scope)
    _hash(archive_sha256)
    _integer(archive_bytes, 1, bounds["archive_bytes"], "O pacote excede o limite de bytes comprimidos.")
    if not isinstance(parts, list) or not 1 <= len(parts) <= bounds["parts"]:
        _error("RESOURCE_LIMIT", "A quantidade de partes excede o limite de inspeção.")
    checked, total, metadata = [], 0, 0
    for part in parts:
        if not isinstance(part, dict) or set(part) - {"path", "sha256", "descriptor_sha256"} or not {"path", "sha256"} <= set(part):
            _error("INVALID_ARGUMENT", "Cada parte precisa de path, sha256 e, opcionalmente, descriptor_sha256.")
        card, card_sha, count = _descriptor(root, scope, part["path"], part.get("descriptor_sha256"))
        blob = card["artifact"]
        if _hash(part["sha256"]) != blob["sha256"]:
            _error("VERSION_CONFLICT", "Uma parte não corresponde ao SHA solicitado.")
        total += blob["bytes"]
        metadata += count
        if total > bounds["archive_bytes"] or metadata > bounds["descriptor_bytes"]:
            _error("RESOURCE_LIMIT", "As partes ou descrições excedem o limite de inspeção.")
        checked.append({"path": part["path"], "descriptor_sha256": card_sha, **blob})
    if total != archive_bytes:
        _error("VERSION_CONFLICT", "A soma das partes não corresponde ao tamanho do pacote.")
    return checked


def _part_chunks(root, scope, parts, archive_sha256, progress):
    whole, total = hashlib.sha256(), 0
    for index, part in enumerate(parts):
        # Re-read the descriptor immediately before opening this part.
        _descriptor(root, scope, part["path"], part["descriptor_sha256"])
        stream, before = _open_regular(_path(root, f"sources/{scope}/artifacts/{part['filename']}"), artifacts.MAX_BYTES)
        if before.st_size != part["bytes"]:
            stream.close()
            _error("VERSION_CONFLICT", "O tamanho de uma parte mudou.")
        digest, count = hashlib.sha256(), 0
        with stream:
            while True:
                raw = stream.read(_CHUNK)
                if not raw:
                    break
                digest.update(raw)
                whole.update(raw)
                count += len(raw)
                total += len(raw)
                yield raw
            _unchanged(before, os.fstat(stream.fileno()))
        if count != part["bytes"] or digest.hexdigest() != part["sha256"]:
            _error("INTEGRITY_ERROR", "Os bytes de uma parte não conferem com a identidade registrada.")
        if progress:
            progress("reading_archive", {"parts_completed": index + 1, "parts_total": len(parts), "compressed_bytes_read": total})
    if whole.hexdigest() != archive_sha256:
        _error("INTEGRITY_ERROR", "O SHA do pacote completo não confere.")


def _decoded(chunks, format, bounds):
    if format == "tar":
        yield from chunks
        return
    if format not in {"tar.gz", "tar.xz"}:
        _error("INVALID_ARGUMENT", "Use tar, tar.gz ou tar.xz.")
    decoder = (zlib.decompressobj(16 + zlib.MAX_WBITS) if format == "tar.gz"
               else lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=bounds["xz_memory_bytes"]))
    finished, padding = False, 0
    try:
        for raw in chunks:
            if finished:
                if raw.strip(b"\0"):
                    _error("INVALID_ARCHIVE", "O pacote comprimido tem dados adicionais ou streams concatenados não suportados.")
                padding += len(raw)
                continue
            pending = raw
            while True:
                data = decoder.decompress(pending, max_length=_CHUNK)
                if data:
                    yield data
                if decoder.eof:
                    tail = decoder.unused_data
                    if tail.strip(b"\0"):
                        _error("INVALID_ARCHIVE", "O pacote comprimido tem dados adicionais ou streams concatenados não suportados.")
                    padding += len(tail)
                    finished = True
                    break
                if format == "tar.gz":
                    pending = decoder.unconsumed_tail
                    if not pending:
                        break
                elif decoder.needs_input:
                    break
                else:
                    pending = b""
        if not finished or (format == "tar.xz" and padding % 4):
            _error("INVALID_ARCHIVE", "O pacote comprimido está incompleto ou tem preenchimento inválido.")
    except lzma.LZMAError as exc:
        if "Memory usage limit exceeded" in str(exc):
            _error("RESOURCE_LIMIT", "O pacote XZ exige mais memória que o limite de inspeção.")
        _error("INVALID_ARCHIVE", "O pacote comprimido está danificado ou incompleto.")
    except (zlib.error, EOFError):
        _error("INVALID_ARCHIVE", "O pacote comprimido está danificado ou incompleto.")


class _ChunkReader(io.RawIOBase):
    def __init__(self, chunks, limit):
        self.chunks, self.limit = iter(chunks), limit
        self.pending, self.position = b"", 0
        self.total, self.last_nonzero = 0, -1

    def readable(self):
        return True

    def readinto(self, target):
        if not target:
            return 0
        if self.position == len(self.pending):
            try:
                self.pending = next(self.chunks)
            except StopIteration:
                return 0
            self.position = 0
            previous = self.total
            self.total += len(self.pending)
            if self.total > self.limit:
                _error("RESOURCE_LIMIT", "O conteúdo descomprimido excede o limite de inspeção.")
            nonzero = len(self.pending.rstrip(b"\0"))
            if nonzero:
                self.last_nonzero = previous + nonzero - 1
        count = min(len(target), len(self.pending) - self.position)
        target[:count] = self.pending[self.position:self.position + count]
        self.position += count
        return count


def _kind(member):
    if member.isreg():
        return "file"
    for check, name in ((member.isdir, "directory"), (member.issym, "symlink"), (member.islnk, "hardlink"),
                        (member.ischr, "character_device"), (member.isblk, "block_device"), (member.isfifo, "fifo")):
        if check():
            return name
    return "other"


def _zip_directory(stream, size, bounds):
    """Bound the central directory before ZipFile loads it into memory."""
    stream.seek(max(0, size - 65557))
    tail = stream.read(65557)
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) - end < 22:
        _error("INVALID_ARCHIVE", "O ZIP não contém um diretório central completo.")
    disk, directory_disk, here, count, length, start, comment = struct.unpack_from("<4H2LH", tail, end + 4)
    end_offset = size - len(tail) + end
    zip64 = False
    if end_offset >= 20:
        stream.seek(end_offset - 20)
        zip64 = stream.read(4) == b"PK\x06\x07"
    if zip64 or disk or directory_disk or here != count or count == 0xffff or 0xffffffff in (length, start):
        _error("UNSUPPORTED_ARCHIVE", "ZIP64 e ZIP dividido em discos não são aceitos.")
    if end + 22 + comment != len(tail) or start + length != end_offset:
        _error("INVALID_ARCHIVE", "Os limites do diretório central do ZIP são inválidos.")
    if count > bounds["members"] or length > bounds["tar_metadata_bytes"]:
        _error("RESOURCE_LIMIT", "O diretório central do ZIP excede o limite.")
    return count


def _zip_path(member, seen):
    name = member.orig_filename
    path = name.removesuffix("/")
    if (not path or "\\" in name or ":" in name or any(ord(c) < 32 for c in name)
            or any(p in {"", ".", ".."} for p in path.split("/"))):
        _error("UNSAFE_PATH", "O ZIP contém um caminho de membro inválido.")
    if path in seen:
        _error("INVALID_ARCHIVE", "O ZIP contém membros com o mesmo caminho.")
    seen.add(path)
    return path


def _walk_zip(chunks, archive_sha256, archive_bytes, parts_count, bounds, on_member, on_data, progress):
    if archive_bytes > _ZIP_MAX_BYTES:
        _error("RESOURCE_LIMIT", "A inspeção aceita ZIP de até 2 GiB.")
    with tempfile.TemporaryFile() as stream:
        for chunk in chunks:
            stream.write(chunk)
        count = _zip_directory(stream, archive_bytes, bounds)
        try:
            with zipfile.ZipFile(stream, "r", allowZip64=False) as archive:
                members = archive.infolist()
                if len(members) != count:
                    _error("INVALID_ARCHIVE", "A contagem de membros do ZIP não confere.")
                seen, payload, manifest = set(), 0, 0
                for index, member in enumerate(members):
                    path = _zip_path(member, seen)
                    directory = member.is_dir()
                    mode = member.external_attr >> 16
                    kind = stat.S_IFMT(mode) if member.create_system == 3 else 0
                    if kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
                        _error("UNSUPPORTED_ARCHIVE", "O ZIP contém um link ou membro especial.")
                    if (member.extract_version >= 45 or member.flag_bits & (1 | 32 | 64)
                            or member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}):
                        _error("UNSUPPORTED_ARCHIVE", "Use ZIP comum, sem criptografia, com método Stored ou Deflate.")
                    if directory and member.file_size:
                        _error("INVALID_ARCHIVE", "Um diretório do ZIP declara conteúdo.")
                    if (member.file_size > min(bounds["decompressed_bytes"], _ZIP_MAX_EXPANDED_BYTES) - payload
                            or member.file_size > max(1, member.compress_size) * _ZIP_MAX_RATIO):
                        _error("RESOURCE_LIMIT", "A expansão do ZIP excede o limite de inspeção.")
                    row = {"index": index, "path": path, "kind": "directory" if directory else "file",
                           "bytes": member.file_size, "mode": mode & 0o7777, "sha256": None}
                    digest, position, crc = hashlib.sha256(), 0, 0
                    with archive.open(member) as content:
                        while chunk := content.read(_CHUNK):
                            if position + len(chunk) > member.file_size:
                                _error("INVALID_ARCHIVE", "Um membro do ZIP excede o tamanho declarado.")
                            digest.update(chunk)
                            crc = zlib.crc32(chunk, crc)
                            if on_data and not directory:
                                on_data(row, position, chunk)
                            position += len(chunk)
                    if position != member.file_size or crc != member.CRC:
                        _error("INVALID_ARCHIVE", "O tamanho ou CRC de um membro do ZIP não confere.")
                    if not directory:
                        row["sha256"] = digest.hexdigest()
                    payload += position
                    line = json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
                    manifest += len(line)
                    if len(line) > bounds["member_metadata_bytes"] or manifest > bounds["manifest_bytes"]:
                        _error("RESOURCE_LIMIT", "O inventário do ZIP excede o limite de metadados.")
                    on_member(row, line)
                    if progress and (index + 1) % 100 == 0:
                        progress("inspecting_members", {"members_completed": index + 1, "payload_bytes_read": payload})
        except (zipfile.BadZipFile, UnicodeError, EOFError, zlib.error, OverflowError):
            _error("INVALID_ARCHIVE", "O ZIP está incompleto ou danificado.")
    return {"archive_sha256": archive_sha256, "archive_bytes": archive_bytes, "format": "zip",
            "parts_verified": parts_count, "members": count, "payload_bytes": payload,
            "decompressed_bytes": payload, "archive_verified": True,
            "member_names_are_metadata_only": True, "content_executed": False, "originals_changed": False}


def _walk_archive(root, scope, parts, archive_sha256, archive_bytes, format, bounds,
                  on_member, on_data=None, progress=None):
    checked = _parts(root, scope, parts, archive_sha256, archive_bytes, bounds)
    if format == "zip":
        return _walk_zip(_part_chunks(root, scope, checked, archive_sha256, progress), archive_sha256,
                         archive_bytes, len(checked), bounds, on_member, on_data, progress)
    metadata, depth = [0], [0]
    class LimitedTarInfo(tarfile.TarInfo):
        def _proc_member(self, archive):
            if self.type == tarfile.GNUTYPE_SPARSE:
                _error("UNSUPPORTED_ARCHIVE", "Arquivos TAR esparsos exigem uma inspeção específica.")
            if self.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
                             tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
                metadata[0] += self.size
                if self.size < 0 or metadata[0] > bounds["tar_metadata_bytes"]:
                    _error("RESOURCE_LIMIT", "Os cabeçalhos adicionais do TAR excedem o limite.")
                depth[0] += 1
                try:
                    if depth[0] > bounds["nested_metadata_headers"]:
                        _error("RESOURCE_LIMIT", "O TAR contém cabeçalhos adicionais aninhados demais.")
                    return super()._proc_member(archive)
                finally:
                    depth[0] -= 1
            return super()._proc_member(archive)
    reader = _ChunkReader(_decoded(_part_chunks(root, scope, checked, archive_sha256, progress), format, bounds),
                          bounds["decompressed_bytes"])
    count, payload_bytes, manifest_bytes = 0, 0, 0
    try:
        with tarfile.open(fileobj=reader, mode="r|", tarinfo=LimitedTarInfo) as archive:
            for member in archive:
                count += 1
                if count > bounds["members"]:
                    _error("RESOURCE_LIMIT", "A quantidade de membros do TAR excede o limite.")
                if member.sparse is not None or any(key.startswith("GNU.sparse") for key in member.pax_headers):
                    _error("UNSUPPORTED_ARCHIVE", "Arquivos TAR esparsos exigem uma inspeção específica.")
                if member.size < 0 or member.size > bounds["decompressed_bytes"]:
                    _error("RESOURCE_LIMIT", "Um membro do TAR tem tamanho inválido ou excede o limite.")
                kind = _kind(member)
                record = {"index": count - 1, "path": member.name, "kind": kind,
                          "type_hex": member.type.hex(), "bytes": member.size, "mode": member.mode,
                          "linkname": member.linkname, "uid": member.uid, "gid": member.gid,
                          "uname": member.uname, "gname": member.gname, "mtime": member.mtime,
                          "pax_headers": member.pax_headers, "sha256": None}
                encoded = json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
                if len(encoded) > bounds["member_metadata_bytes"]:
                    _error("RESOURCE_LIMIT", "Os metadados de um membro excedem o limite.")
                if kind == "file" or (kind == "other" and member.type not in tarfile.SUPPORTED_TYPES):
                    stream = archive.extractfile(member)
                    if stream is None:
                        _error("INVALID_ARCHIVE", "O corpo de um membro regular está ausente.")
                    digest, position = hashlib.sha256(), 0
                    with stream:
                        while True:
                            raw = stream.read(_CHUNK)
                            if not raw:
                                break
                            digest.update(raw)
                            if on_data:
                                on_data(record, position, raw)
                            position += len(raw)
                    if position != member.size:
                        _error("INVALID_ARCHIVE", "Um membro do TAR está incompleto.")
                    payload_bytes += position
                    record["sha256"] = digest.hexdigest()
                elif member.size != 0:
                    _error("UNSUPPORTED_ARCHIVE", "Um membro não regular contém bytes que precisam de revisão específica.")
                line = json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode() + b"\n"
                manifest_bytes += len(line)
                if manifest_bytes > bounds["manifest_bytes"]:
                    _error("RESOURCE_LIMIT", "O inventário do pacote excede o limite de metadados.")
                on_member(record, line)
                # No link resolution is used; retaining every TarInfo would turn
                # a streaming inspection into an unbounded in-memory catalog.
                archive.members.clear()
                if progress and count % 100 == 0:
                    progress("inspecting_members", {"members_completed": count, "payload_bytes_read": payload_bytes})
            end = archive.offset
        while reader.read(_CHUNK):
            pass
        if reader.total < end + 1024 or reader.total % 512 or reader.last_nonzero >= end:
            _error("INVALID_ARCHIVE", "O fim do TAR está incompleto ou contém dados não examinados.")
    except (tarfile.TarError, UnicodeError, OverflowError):
        _error("INVALID_ARCHIVE", "O pacote TAR está danificado ou usa um formato não suportado.")
    return {"archive_sha256": archive_sha256, "archive_bytes": archive_bytes, "format": format,
            "parts_verified": len(checked), "members": count, "payload_bytes": payload_bytes,
            "decompressed_bytes": reader.total, "archive_verified": True,
            "member_names_are_metadata_only": True, "content_executed": False, "originals_changed": False}


def _output_directory(root, scope, output_dir):
    root = Path(root).resolve()
    output = Path(output_dir).absolute()
    try:
        relative = output.relative_to(root)
    except ValueError:
        _error("UNSAFE_PATH", "O resultado precisa ficar na pasta interna da manutenção.")
    prefix = ("sources", scope_name(scope), "artifacts", ".omm-maintenance")
    if relative.parts[:4] != prefix or len(relative.parts) < 6:
        _error("UNSAFE_PATH", "O resultado precisa ficar dentro da pasta de uma tarefa de manutenção.")
    return _path(root, relative.as_posix())


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _request_bytes(scope, parts, archive_sha256, archive_bytes, format, bounds):
    scope_name(scope)
    _hash(archive_sha256)
    _integer(archive_bytes, 1, bounds["archive_bytes"], "O pacote excede o limite de bytes comprimidos.")
    if format not in ARCHIVE_FORMATS:
        _error("INVALID_ARGUMENT", "Use tar, tar.gz, tar.xz ou zip.")
    if not isinstance(parts, list) or not 1 <= len(parts) <= bounds["parts"]:
        _error("RESOURCE_LIMIT", "A quantidade de partes excede o limite de inspeção.")
    for part in parts:
        if not isinstance(part, dict) or set(part) - {"path", "sha256", "descriptor_sha256"} or not {"path", "sha256"} <= set(part):
            _error("INVALID_ARGUMENT", "Cada parte precisa de path, sha256 e, opcionalmente, descriptor_sha256.")
        name = part["path"]
        prefix = f"sources/{scope}/artifacts/"
        if not isinstance(name, str) or not name.startswith(prefix) or not _CARD.fullmatch(name[len(prefix):]):
            _error("INVALID_ARGUMENT", "Use somente descritores do projeto informado.")
        _hash(part["sha256"])
        if "descriptor_sha256" in part:
            _hash(part["descriptor_sha256"])
    value = {"scope": scope, "parts": parts, "archive_sha256": archive_sha256,
             "archive_bytes": archive_bytes, "format": format, "limits": bounds}
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    if len(raw) > bounds["descriptor_bytes"]:
        _error("RESOURCE_LIMIT", "A lista de partes excede o limite de metadados.")
    return raw


def _summary(raw, request_sha256=None):
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("schema") != "omm-archive-inspection-v1"
                or value.get("archive_verified") is not True
                or not _HASH.fullmatch(value["members_sha256"])
                or not _HASH.fullmatch(value["request_sha256"])
                or type(value["members"]) is not int or not 0 <= value["members"] <= _LIMITS["members"]
                or type(value["members_bytes"]) is not int or not 0 <= value["members_bytes"] <= _LIMITS["manifest_bytes"]
                or raw != json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode() + b"\n"
                or (request_sha256 is not None and value["request_sha256"] != request_sha256)):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        _error("INTEGRITY_ERROR", "O resultado da inspeção não corresponde à entrada ou ao formato esperado.")
    return value


def _read_members_file(path, summary, offset, limit, *, selected=()):
    stream, before = _open_regular(path, _LIMITS["manifest_bytes"])
    digest, count, size, items = hashlib.sha256(), 0, 0, []
    with stream:
        while True:
            line = stream.readline(_LIMITS["member_metadata_bytes"] + 128)
            if not line:
                break
            if count >= summary["members"] or size + len(line) > summary["members_bytes"]:
                _error("INTEGRITY_ERROR", "O inventário contém bytes ou membros além do resultado validado.")
            if not line.endswith(b"\n"):
                _error("INTEGRITY_ERROR", "O inventário está incompleto ou contém uma linha grande demais.")
            digest.update(line)
            size += len(line)
            if offset <= count < offset + limit or count in selected:
                item = json.loads(line)
                if item.get("index") != count:
                    _error("INTEGRITY_ERROR", "A ordem dos membros no inventário mudou.")
                items.append(item)
            count += 1
        _unchanged(before, os.fstat(stream.fileno()))
    if count != summary["members"] or size != summary["members_bytes"] or digest.hexdigest() != summary["members_sha256"]:
        _error("INTEGRITY_ERROR", "O inventário não confere com o resultado validado.")
    if offset > count:
        _error("INVALID_ARGUMENT", "A posição passa do fim do inventário.")
    return items


def _resume_inspection(output, request):
    """Only known output files for the same immutable request may be resumed."""
    expected = {"request.json", "members.pending", "inspection.pending", "members.jsonl", "inspection.json"}
    present = {path.name for path in output.iterdir()}
    if present - expected:
        _error("RECOVERY_BLOCKED", "A pasta da inspeção contém arquivos que não pertencem a este resultado.")
    for name in present:
        stream, _ = _open_regular(output / name, _LIMITS["manifest_bytes"])
        stream.close()
    if "request.json" not in present:
        if present:
            _error("RECOVERY_BLOCKED", "A inspeção interrompida não possui sua entrada registrada.")
        with (output / "request.json").open("xb") as stream:
            stream.write(request)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_dir(output)
        return None
    if _small(output / "request.json", _LIMITS["descriptor_bytes"]) != request:
        _error("VERSION_CONFLICT", "A pasta pertence a outra entrada de inspeção.")
    request_sha = hashlib.sha256(request).hexdigest()
    if "inspection.json" in present:
        raw = _small(output / "inspection.json", 65536)
        value = _summary(raw, request_sha)
        _read_members_file(output / "members.jsonl", value, 0, 1)
        return value, hashlib.sha256(raw).hexdigest()
    if "inspection.pending" in present:
        raw = _small(output / "inspection.pending", 65536)
        try:
            value = _summary(raw, request_sha)
        except OMMError:
            # An interrupted write of this owned temporary has no committed
            # meaning. The source stream must be verified again below.
            value = None
        if value is not None:
            member_name = "members.jsonl" if "members.jsonl" in present else "members.pending"
            _read_members_file(output / member_name, value, 0, 1)
            if member_name != "members.jsonl":
                os.replace(output / member_name, output / "members.jsonl")
            os.replace(output / "inspection.pending", output / "inspection.json")
            _fsync_dir(output)
            return value, hashlib.sha256(raw).hexdigest()
    for name in ("members.pending", "inspection.pending", "members.jsonl"):
        if name in present:
            (output / name).unlink()
    _fsync_dir(output)
    return None


def inspect_archive(root, scope, parts, archive_sha256, archive_bytes, format, output_dir, progress=None, *, limits=None):
    bounds = _limits(limits)
    request = _request_bytes(scope, parts, archive_sha256, archive_bytes, format, bounds)
    output = _output_directory(root, scope, output_dir)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    resumed = _resume_inspection(output, request)
    if resumed:
        summary, sha = resumed
        return {**summary, "inspection_sha256": sha, "reused_verified_result": True,
                "verification_performed_this_invocation": False,
                "output_path": output.relative_to(Path(root).resolve()).as_posix()}
    pending = output / "members.pending"
    published = False
    try:
        digest, byte_count = hashlib.sha256(), 0
        with pending.open("xb") as stream:
            def append(record, line):
                nonlocal byte_count
                stream.write(line)
                digest.update(line)
                byte_count += len(line)
            summary = _walk_archive(root, scope, parts, archive_sha256, archive_bytes, format, bounds, append, progress=progress)
            stream.flush()
            os.fsync(stream.fileno())
        summary.update(schema="omm-archive-inspection-v1", scope=scope, members_sha256=digest.hexdigest(),
                       members_bytes=byte_count, limits=bounds, request_sha256=hashlib.sha256(request).hexdigest())
        raw = json.dumps(summary, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        with (output / "inspection.pending").open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, output / "members.jsonl")
        os.replace(output / "inspection.pending", output / "inspection.json")
        _fsync_dir(output)
        published = True
        return {**summary, "inspection_sha256": hashlib.sha256(raw).hexdigest(),
                "reused_verified_result": False, "verification_performed_this_invocation": True,
                "output_path": output.relative_to(Path(root).resolve()).as_posix()}
    finally:
        if not published:
            # These are owned job outputs, never sources. Keep their state so a
            # verified pair interrupted between renames can be finalized, and
            # an incomplete pair can be re-read under the same request identity.
            _fsync_dir(output)


def read_inspection_members(output_dir, offset=0, limit=50, *, expected_inspection_sha256=None):
    _integer(offset, 0, _LIMITS["members"], "Use uma posição de membro válida.")
    _integer(limit, 1, 200, "Peça de 1 a 200 membros por página.")
    output = Path(output_dir).absolute()
    for path in (output, *output.parents):
        if path.is_symlink():
            _error("UNSAFE_PATH", "O resultado da inspeção não pode usar links.")
    raw = _small(output / "inspection.json", 65536)
    sha = hashlib.sha256(raw).hexdigest()
    if expected_inspection_sha256 is not None and sha != _hash(expected_inspection_sha256):
        _error("VERSION_CONFLICT", "O resultado da inspeção mudou.")
    summary = _summary(raw)
    items = _read_members_file(output / "members.jsonl", summary, offset, limit)
    count = summary["members"]
    return {"items": items, "offset": offset, "next_offset": offset + len(items) if offset + len(items) < count else None,
            "total_members": count, "inspection_sha256": sha, "archive_sha256": summary["archive_sha256"]}


def verify_inspection_members(root, scope, output_dir, expected_inspection_sha256, members):
    """Compare multiple expected member hashes with one verified manifest scan."""
    if not isinstance(members, list) or not 1 <= len(members) <= 200:
        _error("INVALID_ARGUMENT", "Informe de 1 a 200 membros por chamada.")
    expected = {}
    for member in members:
        if not isinstance(member, dict) or set(member) != {"index", "sha256"}:
            _error("INVALID_ARGUMENT", "Informe índice e SHA-256 para cada membro.")
        index = _integer(member["index"], 0, _LIMITS["members"] - 1, "Índice de membro inválido.")
        if index in expected:
            _error("INVALID_ARGUMENT", "Informe índices distintos.")
        expected[index] = _hash(member["sha256"])
    output = _output_directory(root, scope, output_dir)
    raw = _small(output / "inspection.json", 65536)
    sha = hashlib.sha256(raw).hexdigest()
    if sha != _hash(expected_inspection_sha256):
        _error("VERSION_CONFLICT", "O resultado da inspeção mudou.")
    summary = _summary(raw)
    rows = {row["index"]: row for row in _read_members_file(output / "members.jsonl", summary, 0, 0, selected=expected)}
    items = []
    for index, expected_hash in expected.items():
        row = rows.get(index, {})
        observed = row.get("sha256")
        status = ("not_found" if not row else "not_regular" if row["kind"] != "file" else
                  "matched" if expected_hash == observed else "mismatch")
        items.append({"index": index, "path": row.get("path"), "bytes": row.get("bytes"),
                      "sha256": observed, "status": status})
    return {"inspection_sha256": sha, "archive_sha256": summary["archive_sha256"],
            "items": items, "archive_reread": False}


def read_archive_member(root, scope, parts, archive_sha256, archive_bytes, format,
                        member_index, expected_member_sha256, offset=0, max_bytes=65536, progress=None, *, limits=None):
    """Verify the complete archive, return one bounded range, never follow links.

    A large archive can take time to read. A service should run this through its
    durable job interface instead of holding a short-lived MCP request open.
    """
    bounds = _limits(limits)
    _integer(member_index, 0, bounds["members"] - 1, "Informe um índice de membro válido.")
    _integer(offset, 0, bounds["decompressed_bytes"], "Informe uma posição de byte válida.")
    _integer(max_bytes, 1, 262144, "Peça de 1 a 262144 bytes por leitura.")
    _hash(expected_member_sha256)
    collected, selected = bytearray(), []
    def take_data(record, position, raw):
        if record["index"] == member_index:
            start, end = max(offset, position), min(offset + max_bytes, position + len(raw))
            if start < end:
                collected.extend(raw[start - position:end - position])
    def take_member(record, line):
        if record["index"] == member_index:
            if record["kind"] != "file":
                _error("INVALID_ARGUMENT", "A leitura de conteúdo aceita somente um membro regular; links não são seguidos.")
            if record["sha256"] != expected_member_sha256:
                _error("VERSION_CONFLICT", "O membro não corresponde ao SHA solicitado.")
            if offset > record["bytes"]:
                _error("INVALID_ARGUMENT", "A posição passa do fim do membro.")
            selected.append(record)
    summary = _walk_archive(root, scope, parts, archive_sha256, archive_bytes, format, bounds,
                            take_member, take_data, progress)
    if not selected:
        _error("NOT_FOUND", "O membro solicitado não existe neste pacote.")
    record, raw = selected[0], bytes(collected)
    end = offset + len(raw)
    return {"archive_sha256": archive_sha256, "archive_verified": summary["archive_verified"],
            "member_index": member_index, "path": record["path"], "sha256": record["sha256"],
            "total_bytes": record["bytes"], "offset": offset, "next_offset": end if end < record["bytes"] else None,
            "chunk_sha256": hashlib.sha256(raw).hexdigest(), "content_base64": base64.b64encode(raw).decode("ascii")}


def read_member(root, scope, request, inspection_dir, member_index, expected_sha256,
                offset=0, max_bytes=65536, progress=None, *, expected_inspection_sha256=None):
    """Job adapter: bind a bounded read to a completed inspection and ordinal."""
    if (not isinstance(request, dict) or set(request) != {"scope", "parts", "archive_sha256", "archive_bytes", "format"}
            or request["scope"] != scope):
        _error("INVALID_ARGUMENT", "A leitura precisa da entrada original de inspeção do mesmo projeto.")
    output = _output_directory(root, scope, inspection_dir)
    raw = _small(output / "inspection.json", 65536)
    if expected_inspection_sha256 is not None and hashlib.sha256(raw).hexdigest() != _hash(expected_inspection_sha256):
        _error("VERSION_CONFLICT", "O resultado da inspeção mudou depois da conferência.")
    summary = _summary(raw)
    bounds = _limits(summary.get("limits"))
    identity = _request_bytes(scope, request["parts"], request["archive_sha256"], request["archive_bytes"], request["format"], bounds)
    if hashlib.sha256(identity).hexdigest() != summary["request_sha256"]:
        _error("VERSION_CONFLICT", "A entrada de leitura não corresponde à inspeção concluída.")
    _integer(member_index, 0, bounds["members"] - 1, "Informe um índice de membro válido.")
    page = read_inspection_members(output, member_index, 1, expected_inspection_sha256=hashlib.sha256(raw).hexdigest())
    if not page["items"] or page["items"][0].get("kind") != "file":
        _error("INVALID_ARGUMENT", "Escolha um membro regular do inventário; links não são seguidos.")
    if page["items"][0].get("sha256") != _hash(expected_sha256):
        _error("VERSION_CONFLICT", "O SHA não corresponde ao membro inspecionado.")
    return read_archive_member(root, scope, request["parts"], request["archive_sha256"], request["archive_bytes"],
                               request["format"], member_index, expected_sha256, offset, max_bytes, progress, limits=bounds)
