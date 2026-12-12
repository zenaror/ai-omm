"""Small, declarative source notices; never project state or authorization.

Notices live in the original Markdown. The existing source manifest supplies the
version of indexed excerpts; a changed file cannot lend new metadata to an old
excerpt. Header/hash caches are disposable, bounded and keyed by file identity.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re


MARKER = b"<!-- omm-source"
MAX_HEADER_BYTES = 4096
MAX_ENVELOPE_BYTES = 1536
MAX_REFERENCE_DEPTH = 8
MAX_HASH_BYTES = 20 * 1024 * 1024
_SCOPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}")
_HASH = re.compile(r"[a-f0-9]{64}")
_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,119}")


def unknown(problem: str | None = None, truncated: bool = False) -> dict:
    result = {"status": "unknown", "authority": "documentary"}
    if problem:
        result["problem"] = problem
    if truncated:
        result["truncated"] = True
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reference_path(value) -> bool:
    if not isinstance(value, str) or len(value.encode("utf-8")) > 512:
        return False
    path = PurePosixPath(value)
    return (not any(ord(c) < 32 or c in "\\<>" for c in value)
            and path.as_posix() == value and not path.is_absolute()
            and len(path.parts) >= 3 and path.parts[0] == "sources"
            and bool(_SCOPE.fullmatch(path.parts[1])) and path.suffix.lower() == ".md"
            and not any(p in {".", ".."} for p in path.parts))


def parse_header(raw: bytes, total_bytes: int | None = None) -> dict:
    """Parse only an explicit leading opt-in block, never infer from prose."""
    head = raw[:MAX_HEADER_BYTES + 1]
    prefix_bytes = 0
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
        prefix_bytes = 3
    stripped = head.lstrip(b" \t\r\n")
    prefix_bytes += len(head) - len(stripped)
    head = stripped
    if not head.startswith(MARKER):
        return unknown()
    end = head.find(b"-->", len(MARKER))
    if end >= 0 and prefix_bytes + end + 3 > MAX_HEADER_BYTES:
        return unknown("metadata_limit", True)
    if end < 0:
        limited = (total_bytes if total_bytes is not None else len(raw)) > MAX_HEADER_BYTES
        return unknown("metadata_limit" if limited else "invalid_metadata", limited)
    try:
        value = json.loads(head[len(MARKER):end].decode("utf-8"), object_pairs_hook=_unique_object)
        if (not isinstance(value, dict) or set(value) - {"status", "reference", "conditions_revision"}
                or value.get("status") not in {"current", "historical", "superseded", "unknown"}):
            return unknown("invalid_metadata")
        reference = value.get("reference")
        if "reference" in value and (not isinstance(reference, dict)
                or set(reference) - {"path", "sha256"} or not _reference_path(reference.get("path"))
                or ("sha256" in reference and (not isinstance(reference["sha256"], str)
                    or not _HASH.fullmatch(reference["sha256"])))):
            return unknown("invalid_metadata")
        revision = value.get("conditions_revision")
        if "conditions_revision" in value and (not isinstance(revision, str) or not _REVISION.fullmatch(revision)):
            return unknown("invalid_metadata")
        from .redaction import find_credentials
        if any(find_credentials(item) for item in (revision, reference.get("path") if reference else None) if item):
            return unknown("invalid_metadata")
        return {"authority": "documentary", **value}
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return unknown("invalid_metadata")


def _signature(stat) -> tuple:
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=256)
def _header(path: str, signature: tuple) -> dict:
    with open(path, "rb") as stream:
        before = _signature(os.fstat(stream.fileno()))
        raw = stream.read(MAX_HEADER_BYTES + 1)
        after = _signature(os.fstat(stream.fileno()))
    if before != signature or after != signature:
        raise ValueError("source changed")
    return parse_header(raw, signature[2])


@lru_cache(maxsize=128)
def _digest(path: str, signature: tuple) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        if _signature(os.fstat(stream.fileno())) != signature:
            raise ValueError("source changed")
        remaining = signature[2]
        while remaining:
            chunk = stream.read(min(65536, remaining))
            if not chunk:
                raise ValueError("source changed")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1) or _signature(os.fstat(stream.fileno())) != signature:
            raise ValueError("source changed")
    return digest.hexdigest()


class SourceEditorialResolver:
    """Resolve a few notices within the caller's scope and bounded read budget."""

    def __init__(self, root: Path, scopes: list[str] | None = None):
        self.root = root.resolve()
        self.scopes = None if scopes is None else set(scopes)
        self.hash_bytes_left = MAX_HASH_BYTES

    def _path(self, source: str):
        from .source_documents import _managed_source_path
        target = _managed_source_path(self.root, source)
        canonical = target.relative_to(self.root).as_posix()
        if self.scopes is not None and PurePosixPath(canonical).parts[1] not in self.scopes:
            raise PermissionError("outside selected scopes")
        signature = _signature(target.stat())
        return target, canonical, signature

    def _visible(self, source: str) -> bool:
        parts = PurePosixPath(source).parts
        return len(parts) >= 3 and parts[0] == "sources" and (self.scopes is None or parts[1] in self.scopes)

    def resolve(self, source: str, *, raw: bytes | None = None,
                indexed_signature: str | None = None, indexed: bool = False) -> dict:
        try:
            if not self._visible(source):
                return unknown("outside_scope")
            target, canonical, signature = self._path(source)
            if indexed and (indexed_signature is None or
                    indexed_signature != json.dumps(list(signature[2:]))):
                return unknown("source_version_changed")
            metadata = parse_header(raw, len(raw)) if raw is not None else _header(str(target), signature)
            result = dict(metadata)
            if "reference" in metadata:
                result["reference"] = dict(metadata["reference"])
                # A declared locator belongs to the source, but do not expand or
                # echo a cross-scope reference when the caller excluded it.
                if not self._visible(metadata["reference"]["path"]):
                    result.pop("reference", None)
                check, checked = self._chain(canonical, metadata)
                result.update(reference_check=check, checked_links=checked)
                if check in {"depth_limit", "read_limit", "target_metadata_limit"}:
                    result["truncated"] = True
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_ENVELOPE_BYTES:
                return unknown("metadata_limit", True)
            return result
        except (OSError, ValueError, UnicodeError):
            return unknown("source_unavailable")

    def _chain(self, source: str, metadata: dict) -> tuple[str, int]:
        visited = {source}
        checked, all_pinned = 0, True
        while "reference" in metadata:
            if checked >= MAX_REFERENCE_DEPTH:
                return "depth_limit", checked
            reference = metadata["reference"]
            path = reference["path"]
            if not self._visible(path):
                return "outside_scope", checked
            try:
                target, canonical, signature = self._path(path)
                if canonical in visited:
                    return "cycle", checked
                if "sha256" in reference:
                    if signature[2] > self.hash_bytes_left:
                        return "read_limit", checked
                    self.hash_bytes_left -= signature[2]
                    if _digest(str(target), signature) != reference["sha256"]:
                        return "sha_mismatch", checked
                else:
                    all_pinned = False
                visited.add(canonical)
                checked += 1
                metadata = _header(str(target), signature)
                if metadata.get("truncated"):
                    return "target_metadata_limit", checked
                if "problem" in metadata:
                    return "invalid_target_metadata", checked
            except PermissionError:
                return "outside_scope", checked
            except FileNotFoundError:
                return "missing", checked
            except (OSError, ValueError, UnicodeError):
                return "unavailable", checked
        return ("matched" if all_pinned else "unpinned"), checked


def direct_resolver(root: Path, source: str) -> SourceEditorialResolver:
    """A path-only read does not grant access to other projects or global."""
    from .projects import ProjectCatalog
    scope = PurePosixPath(source).parts[1]
    return SourceEditorialResolver(root, ProjectCatalog(root).family(scope))
