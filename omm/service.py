from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import replace
from contextlib import contextmanager, ExitStack, nullcontext
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock, RLock, Thread, local
from time import monotonic, perf_counter
import uuid

from .adapters import GenericMarkdownAdapter
from .continuity import checkpoint_metadata, validate_repository, validate_revision
from .errors import OMMError
from .projects import ProjectCatalog
from .models import MemoryRecord
from .retrieval import Retriever, SQLiteFTSRetriever, is_index_corruption
from .redaction import find_credentials
from .registries import save_role as save_role_file, save_skill as save_skill_file
from .source_documents import (SourceHit, delete_source_markdown, import_source_markdown,
                               read_source_chunks, redact_source_spans_markdown,
                               replace_source_markdown, patch_source_markdown)
from .source_editorial import SourceEditorialResolver
from .scope_merge import ScopeMergeError, apply_scope_merge, build_scope_merge_plan
from .semantic import OllamaSemanticIndex, SemanticSearchError
from .store import CanonicalStore
from .locking import data_lock, data_lock_held
from .timing import PhaseTimings, timed_phase
from . import image_evidence
from . import artifacts


MAX_SEARCH_RESULTS = 100
MAX_SOURCE_RESULTS = 20
DEFAULT_CONTEXT_CHARS = 5000
MAX_CONTEXT_CHARS = 12000
INDEX_CHECK_INTERVAL_SECONDS = 10.0
_REON_GID = re.compile(r"(?<![A-Za-z0-9])g[0-9]{9}(?![A-Za-z0-9])", re.IGNORECASE)
_REON_GID_MARKER = "[REON ACCOUNT ID REMOVED]"


class OMM:
    def __init__(self, root: Path, retriever: Retriever | None = None):
        self.root = root.resolve()
        self.store = CanonicalStore(self.root)
        self.retriever: Retriever = retriever or SQLiteFTSRetriever(self.root / ".omm" / "index.sqlite3")
        self.adapter = GenericMarkdownAdapter()
        self._lock = RLock()
        self.timings = PhaseTimings()
        self._timing_local = local()
        self._record_cache_signature: tuple[int, int, int] | None = None
        self._record_cache: dict[str, MemoryRecord] = {}
        self._last_index_check = 0.0
        self._index_file_signature: tuple[int, int, int] | None = None
        self._index_schema_valid = False
        self.semantic: OllamaSemanticIndex | None = None
        self._semantic_job_lock = Lock()
        self._semantic_job_state: dict[str, object] = {"status": "idle"}
        self._semantic_job_thread: Thread | None = None
        if os.getenv("OMM_SEMANTIC_ENABLED", "false").strip().lower() in {"1", "true", "yes", "sim", "on"}:
            endpoint = os.getenv("OMM_EMBEDDING_URL", "").strip()
            model = os.getenv("OMM_EMBEDDING_MODEL", "embeddinggemma").strip()
            if not endpoint:
                raise ValueError("Busca semântica ligada, mas OMM_EMBEDDING_URL está vazio.")
            if not model:
                raise ValueError("OMM_EMBEDDING_MODEL não pode ficar vazio.")
            try:
                timeout = float(os.getenv("OMM_EMBEDDING_TIMEOUT", "120"))
            except ValueError as exc:
                raise ValueError("OMM_EMBEDDING_TIMEOUT precisa ser um número de segundos.") from exc
            self.semantic = OllamaSemanticIndex(self.root / ".omm" / "index.sqlite3", endpoint, model, timeout)

    def project_catalog(self) -> ProjectCatalog:
        return ProjectCatalog(self.root)

    @timed_phase("handoff_read_state")
    def project_state(self, scope: str | None, workstream_id: str | None = None) -> dict:
        if scope is None:
            return self.store.read_state(workstream_id, scope)
        catalog = self.project_catalog()
        canonical = catalog.canonical(scope)
        state = self.store.read_state(workstream_id, canonical)
        if state.get("updated_at"):
            return state  # A legacy checkpoint must never replace the canonical one.
        histories = [self.store.read_state(workstream_id, alias) for alias in catalog.family(canonical)[1:]]
        available = [item for item in histories if item.get("updated_at")]
        return max(available, key=lambda item: item["updated_at"]) if available else state

    def _current_index_file_signature(self) -> tuple[int, int, int] | None:
        return self.retriever.file_signature()

    def _records_by_id(self) -> dict[str, MemoryRecord]:
        try:
            stat = self.store.records_path.stat()
            signature = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except FileNotFoundError:
            signature = (0, 0, 0)
        if signature != self._record_cache_signature:
            self._record_cache = {record.id: record for record in self.store.records()}
            self._record_cache_signature = signature
        return self._record_cache

    @contextmanager
    def operation_lock(self):
        outer = not getattr(self._timing_local, "depth", 0)
        with ExitStack() as stack:
            with self.timings.measure("lock_wait") if outer else nullcontext():
                stack.enter_context(self._lock)
                stack.enter_context(data_lock(self.root))
            self._timing_local.depth = getattr(self._timing_local, "depth", 0) + 1
            try:
                with self.timings.measure("operation") if outer else nullcontext():
                    yield
            finally:
                self._timing_local.depth -= 1

    def phase_report(self):
        return self.timings.report()

    def init(self) -> None:
        with self.operation_lock():
            self.store.initialize()
            self._ensure_index_current()

    def _canonical_fingerprint(self, scopes: list[str] | None = None) -> str:
        """Notice canonical edits without rereading unchanged document contents."""
        digest = hashlib.sha256(b"omm-index-v2\0")
        selected = set(scopes) if scopes is not None else None
        candidates = [self.store.records_path] if selected is None else []
        if selected is not None:
            digest.update(b"scoped-v1\0")
            for record in sorted(self.store.records(), key=lambda r: r.id):
                if record.scope in selected:
                    digest.update((record.to_json() + "\n").encode("utf-8"))
        source_root = self.root / "sources"
        if source_root.is_dir():
            candidates.extend(path for path in source_root.rglob("*.md")
                              if path.is_file() and not path.is_symlink() and
                              (selected is None or (path.relative_to(source_root).parts[0] if len(path.relative_to(source_root).parts) > 1 else "global") in selected))
        for path in sorted(candidates, key=lambda item: item.as_posix()):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            digest.update(path.relative_to(self.root).as_posix().encode("utf-8"))
            digest.update(f"\0{stat.st_size}\0{stat.st_mtime_ns}\0{stat.st_ctime_ns}\n".encode())
        return digest.hexdigest()

    def _scope_fingerprints(self, scopes, records=None):
        """One metadata walk for multiple scopes, including a full build snapshot."""
        selected = set(scopes)
        digests = {scope: hashlib.sha256(b"omm-index-v2\0scoped-v1\0") for scope in selected}
        for record in sorted(self.store.records() if records is None else records, key=lambda r: r.id):
            if record.scope in digests:
                digests[record.scope].update((record.to_json() + "\n").encode("utf-8"))
        source_root = self.root / "sources"
        for path in sorted(source_root.rglob("*.md")) if source_root.is_dir() else []:
            parts = path.relative_to(source_root).parts
            scope = parts[0] if len(parts) > 1 else "global"
            if scope not in digests or path.is_symlink() or not path.is_file():
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            digest = digests[scope]
            digest.update(path.relative_to(self.root).as_posix().encode("utf-8"))
            digest.update(f"\0{stat.st_size}\0{stat.st_mtime_ns}\0{stat.st_ctime_ns}\n".encode())
        return {scope: digest.hexdigest() for scope, digest in digests.items()}

    @timed_phase("index_rebuild")
    def _rebuild_index(self, fingerprint: str | None = None) -> int:
        started = perf_counter()
        records = list(self.store.records())
        signature = fingerprint or self._canonical_fingerprint()
        if isinstance(self.retriever, SQLiteFTSRetriever):
            self.retriever.refresh(records, self.root, signature)
        else:
            chunks = read_source_chunks(self.root)
            self.retriever.rebuild(records, chunks, signature)
        elapsed = perf_counter() - started
        if elapsed >= 1:
            logging.getLogger(__name__).warning(
                "omm_index_rebuild seconds=%.3f records=%d chunks=%d",
                elapsed, len(records), self.retriever.source_chunk_count())
        self._last_index_check = monotonic()
        self._index_file_signature = self._current_index_file_signature()
        self._index_schema_valid = True
        return len(records)

    @timed_phase("index_check")
    def _ensure_index_current(self, force: bool = False) -> None:
        now = monotonic()
        file_signature = self._current_index_file_signature()
        # Check cheaply on every use whether the index file changed. If not,
        # avoid even opening SQLite until the normal canonical-file check.
        if (not force and self._index_schema_valid and file_signature == self._index_file_signature
                and now - self._last_index_check < INDEX_CHECK_INTERVAL_SECONDS):
            return
        fingerprint = self._canonical_fingerprint()
        schema_valid = self.retriever.has_expected_schema()
        try:
            index_changed = not schema_valid or self.retriever.indexed_fingerprint() != fingerprint
        except sqlite3.Error as exc:
            if not is_index_corruption(exc):
                raise
            schema_valid = False
            index_changed = True
        if not schema_valid:
            # The SQLite file is disposable. A broken file must not block
            # access to the Git-backed records and documents.
            self.retriever.discard_index()
        if index_changed:
            self._rebuild_index(fingerprint)
        else:
            self._index_schema_valid = True
            self._index_file_signature = self._current_index_file_signature()
        self._last_index_check = now

    @staticmethod
    def _validate_memory_input(record: MemoryRecord) -> None:
        record.validate()
        if len(record.title) > 300 or len(record.content) > 20000 or len(record.source) > 1200:
            raise ValueError("A anotação está muito longa. Divida o texto ou guarde documentos em sources/.")
        if len(record.evidence) > 30 or any(len(item) > 1200 for item in record.evidence):
            raise ValueError("A anotação tem evidências demais ou muito longas. Guarde só as referências principais.")
        if len(record.tags) > 30 or any(len(item) > 80 for item in record.tags):
            raise ValueError("A anotação tem marcadores demais ou muito longos.")
        sensitive_text = "\n".join([record.title, record.content, record.source, *record.evidence])
        if find_credentials(sensitive_text):
            raise ValueError("A anotação parece conter uma senha, token ou chave privada. "
                             "Remova a credencial e tente novamente; a OMM não a salvou.")

    def _note_index_snapshot(self) -> tuple[bool, bool]:
        """Inspect the disposable index without rebuilding unrelated sources."""
        try:
            available = self.retriever.has_expected_schema()
            return available, available and self.retriever.indexed_fingerprint() == self._canonical_fingerprint()
        except (OSError, sqlite3.Error, RuntimeError):
            return False, False

    def _index_written_notes(self, records: list[MemoryRecord], available: bool,
                             was_current: bool) -> bool:
        """Best-effort indexing after canonical writes; never certify stale sources."""
        index_pending = True
        if available:
            try:
                self.retriever.add_many(records, self._canonical_fingerprint() if was_current else None)
                index_pending = not was_current
            except (OSError, sqlite3.Error, RuntimeError):
                logging.getLogger(__name__).warning("omm_note_index_pending records=%d", len(records))
        self._last_index_check = 0.0 if index_pending else monotonic()
        self._index_file_signature = self._current_index_file_signature()
        self._index_schema_valid = available
        return index_pending

    def remember(self, record: MemoryRecord) -> None:
        with self.operation_lock():
            record.scope = self.project_catalog().write_scope(record.scope)
            self._validate_memory_input(record)
            if record.workstream_id and not any(item["id"] == record.workstream_id for item in self.store.workstreams()):
                raise OMMError("UNKNOWN_WORKSTREAM", "A frente de trabalho não está cadastrada.", "Consulte list_workstreams. Cadastre com create_workstream somente se a tarefa exigir uma nova frente autorizada.")
            available, was_current = self._note_index_snapshot()
            self.store.append(record)
            self._index_written_notes([record], available, was_current)

    def propose_memory(self, record: MemoryRecord) -> dict:
        """Queue a proposed memory for human review with lexical near-match hints."""
        with self.operation_lock():
            record.scope = self.project_catalog().write_scope(record.scope)
            self._validate_memory_input(record)
            matches = self._search(record.title, 3, scopes=[record.scope])
            proposal = {
                "id": str(uuid.uuid4()), "status": "pending", "proposed_at": record.created_at,
                "record": json.loads(record.to_json()),
                "possible_matches": [{"id": item.id, "kind": item.kind, "title": item.title,
                                      "content": item.content[:300], "source": item.source,
                                      "scope": item.scope}
                                     for item in matches if item.id != record.id],
            }
            self.store.append_proposal(proposal)
            return proposal

    def proposals(self, pending_only: bool = True) -> list[dict]:
        with self.operation_lock():
            return self.store.proposals(pending_only)

    def review_proposal(self, proposal_id: str, approve: bool) -> dict:
        with self.operation_lock():
            proposal = next((item for item in self.store.proposals()
                             if item.get("id") == proposal_id), None)
            if proposal is None:
                raise KeyError(proposal_id)
            if proposal.get("status") != "pending":
                raise ValueError("Esta sugestão já foi revisada.")
            result = self.review_proposals([proposal_id], approve)
            updated = next(item for item in self.store.proposals() if item["id"] == proposal_id)
            updated["index_pending"] = result["index_pending"]
            return updated

    def review_proposals(self, proposal_ids: list[str], approve: bool) -> dict:
        """Review only the pending proposals in the caller's confirmed snapshot."""
        if (not isinstance(proposal_ids, list) or not 1 <= len(proposal_ids) <= 10000
                or any(not isinstance(item, str) or len(item) > 100 for item in proposal_ids)):
            raise ValueError("Lista de sugestões inválida. Atualize a página e tente novamente.")
        selected = set(proposal_ids)
        with self.operation_lock():
            pending = [p for p in self.store.proposals(True) if p.get("id") in selected]
            records = []
            index_pending = False
            if approve and pending:
                workstreams = {item["id"] for item in self.store.workstreams()}
                for proposal in pending:
                    record = MemoryRecord.from_json(json.dumps(proposal["record"], ensure_ascii=False))
                    record.scope = self.project_catalog().write_scope(record.scope)
                    self._validate_memory_input(record)
                    if record.workstream_id and record.workstream_id not in workstreams:
                        raise ValueError("Uma sugestão aponta para uma frente de trabalho inexistente.")
                    records.append(record)
                # Approval is canonical work, not an occasion to reindex every source.
                # Never advance an already-stale fingerprint: source searches must still
                # notice changes even when note rows have been updated incrementally.
                available, was_current = self._note_index_snapshot()
                existing = dict(self._records_by_id())
                additions = []
                for record in records:
                    if record.id not in existing:
                        additions.append(record)
                        existing[record.id] = record
                self.store.append_many(additions)
            updates = {p["id"]: p["record"]["id"] if approve else None for p in pending}
            if updates:
                self.store.update_proposals(updates, "accepted" if approve else "rejected")
            if approve and pending:
                indexed = list({r.id: existing[r.id] for r in records}.values())
                index_pending = self._index_written_notes(indexed, available, was_current)
            return {"reviewed": len(pending), "skipped": len(selected) - len(pending),
                    "index_pending": index_pending}

    def set_record_status(self, record_id: str, status: str) -> MemoryRecord:
        with self.operation_lock():
            available, was_current = self._note_index_snapshot()
            record = self.store.update_record_status(record_id, status)
            self._index_written_notes([record], available, was_current)
            return record

    def delete_retracted_record(self, record_id: str) -> MemoryRecord:
        with self.operation_lock():
            record = self.store.delete_retracted_record(record_id)
            self._rebuild_index()
            return record

    def search(self, query: str, limit: int = 10, workstream_id: str | None = None,
               scopes: list[str] | None = None) -> list[MemoryRecord]:
        with self.operation_lock():
            return self._search(query, limit, workstream_id, scopes)

    def get_record(self, record_id: str) -> MemoryRecord:
        with self.operation_lock():
            record = self._records_by_id().get(record_id)
            if record is None:
                raise KeyError(record_id)
            return record

    def get_record_digest(self, record_id: str) -> dict[str, str]:
        """Return memory metadata and body digest without exposing the body."""
        with self.operation_lock():
            record = self._records_by_id().get(record_id)
            if record is None:
                raise KeyError(record_id)
            return {
                "id": record.id,
                "scope": record.scope,
                "status": record.status,
                "content_sha256": hashlib.sha256(record.content.encode("utf-8")).hexdigest(),
            }

    def redact_record_content(self, record_id: str, redaction_rule: str,
                              expected_sha256: str) -> dict[str, object]:
        """Redact a supported identifier in a non-active record without returning its value."""
        if redaction_rule != "reon_gid":
            raise ValueError("redaction_rule must be reon_gid")
        if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                or any(char not in "0123456789abcdef" for char in expected_sha256.lower())):
            raise ValueError("expected_sha256 must be a 64-character SHA-256 digest")
        with self.operation_lock():
            record = self._records_by_id().get(record_id)
            if record is None:
                raise KeyError(record_id)
            if record.status == "active":
                raise ValueError("active memory records cannot be redacted")
            actual_sha256 = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
            if actual_sha256 != expected_sha256.lower():
                raise ValueError("The memory record changed since it was reviewed")
            redacted_content, count = _REON_GID.subn(_REON_GID_MARKER, record.content)
            if count == 0:
                raise ValueError("No REON account ID matching the selected rule was found")
            updated = MemoryRecord.from_json(record.to_json())
            updated.content = redacted_content
            self._validate_memory_input(updated)
            self.store.replace_record_content(record_id, redacted_content, expected_sha256)
            self._record_cache_signature = None
            self._rebuild_index()
            stored = self._records_by_id()[record_id]
            return {
                "id": stored.id,
                "scope": stored.scope,
                "status": stored.status,
                "redaction_rule": redaction_rule,
                "redacted_occurrences": count,
                "content_sha256": hashlib.sha256(stored.content.encode("utf-8")).hexdigest(),
            }

    def records(self) -> list[MemoryRecord]:
        """List canonical records, reusing the cache until the Git file changes."""
        with self.operation_lock():
            return list(self._records_by_id().values())

    def _search(self, query: str, limit: int, workstream_id: str | None = None,
                scopes: list[str] | None = None) -> list[MemoryRecord]:
        limit = max(0, min(int(limit), MAX_SEARCH_RESULTS))
        if limit == 0:
            return []
        if workstream_id and not any(item["id"] == workstream_id for item in self.store.workstreams()):
            raise OMMError("UNKNOWN_WORKSTREAM", "A frente de trabalho não está cadastrada.", "Consulte list_workstreams. Cadastre com create_workstream somente se a tarefa exigir uma nova frente autorizada.")
        scopes = self.project_catalog().expand(scopes)
        self._ensure_index_current()
        canonical = self._records_by_id()
        search_limit = limit if workstream_id is None else max(limit * 10, 100)
        selected = []
        while True:
            with self.timings.measure("lexical_memory_query"):
                hits = self.retriever.search(query, search_limit, scopes)
            selected = [canonical[hit.id] for hit in hits if hit.id in canonical and
                        (workstream_id is None or canonical[hit.id].workstream_id in (None, workstream_id))]
            if len(selected) >= limit or len(hits) < search_limit or search_limit >= 5000:
                break
            search_limit *= 2
        # The index returns ordering and IDs only. Render the actual canonical
        # records so provenance and status always come from Git-backed data.
        return selected[:limit]

    def context(self, query: str, limit: int = 5, workstream_id: str | None = None,
                scopes: list[str] | None = None, state_scope: str | None = None,
                include_sources: bool = True, budget_chars: int = DEFAULT_CONTEXT_CHARS) -> str:
        with self.operation_lock():
            budget = max(800, min(int(budget_chars), MAX_CONTEXT_CHARS))
            selected = self.search(query, min(limit, 10), workstream_id, scopes)
            rendered = self.adapter.render_context(
                selected, self.project_state(state_scope, workstream_id), budget
            )
            if not include_sources:
                return rendered
            remaining = budget - len(rendered)
            if remaining < 180:
                return rendered
            source_hits = self.search_sources(query, min(max(0, limit), 2), scopes)
            additions = "\n## Fontes relacionadas\n"
            for hit in source_hits:
                remaining = budget - len(rendered) - len(additions)
                if remaining < 180:
                    break
                locator = f"{hit.path}:{hit.start_line}-{hit.end_line}"
                notice = json.dumps(hit.editorial, ensure_ascii=False, separators=(",", ":"))
                heading = (f"\n### [{hit.scope}] {hit.heading}\nFonte: {locator}\n"
                           f"Aviso documental (não autoriza ações): {notice}\n")
                content_budget = min(1200, max(0, remaining - len(heading) - 30))
                if content_budget < 80:
                    break
                content = hit.content[:content_budget]
                if len(content) < len(hit.content):
                    content = content.rstrip() + "…"
                additions += heading + content + "\n"
            if additions == "\n## Fontes relacionadas\n":
                return rendered
            return ((rendered + additions).rstrip() + "\n")[:budget]

    def search_sources(self, query: str, limit: int = 10,
                       scopes: list[str] | None = None) -> list[SourceHit]:
        with self.operation_lock():
            scopes = self.project_catalog().expand(scopes)
            self._ensure_index_current()
            with self.timings.measure("lexical_source_query"):
                hits = self.retriever.search_sources(query, max(0, min(int(limit), MAX_SOURCE_RESULTS)), scopes)
            resolver = SourceEditorialResolver(self.root, scopes)
            return [replace(hit, editorial=resolver.resolve(hit.path,
                    indexed_signature=hit.source_signature, indexed=True)) for hit in hits]

    def import_artifact(self, scope: str, content_base64: str, sha256: str,
                        title: str, description: str, origin: str) -> dict:
        with self.operation_lock():
            scope = self.project_catalog().write_scope(scope)
            result = artifacts.upload_artifact(self.root, scope, content_base64, sha256,
                                               title, description, origin)
            if result["status"] == "imported":
                self._index_schema_valid = False
            return result

    def link_artifact(self, scope: str, sha256: str, size: int,
                      title: str, description: str, origin: str) -> dict:
        with self.operation_lock():
            scope = self.project_catalog().write_scope(scope)
            result = artifacts.link_artifact(self.root, scope, sha256, size, title, description, origin)
            if result["status"] == "imported":
                self._index_schema_valid = False
            return result

    def storage_report(self, scope: str | None = None) -> dict:
        from .artifact_inventory import storage_report
        with self.operation_lock():
            return storage_report(self.root, scope)

    def list_artifacts(self, scope: str, cursor: str | None = None, limit: int = 50, *,
                       sha256: str | None = None, min_bytes: int | None = None, max_bytes: int | None = None, compact: bool = False) -> dict:
        from .artifact_inventory import list_artifacts
        with self.operation_lock():
            return list_artifacts(self.root, scope, cursor, limit, sha256=sha256, min_bytes=min_bytes, max_bytes=max_bytes, compact=compact)

    def inspect_artifact_archive(self, scope: str, parts: list[dict], archive_sha256: str,
                                 archive_bytes: int, format: str = "tar.gz") -> dict:
        from .maintenance import inspect_archive
        return inspect_archive(self.root, scope, parts, archive_sha256, archive_bytes, format)

    def read_archive_member(self, scope: str, inspection_id: str, member_index: int,
                            expected_sha256: str, offset: int = 0, max_bytes: int = 65536) -> dict:
        from .maintenance import read_archive_member
        return read_archive_member(self.root, scope, inspection_id, member_index, expected_sha256, offset, max_bytes)

    def prepare_artifact_curation(self, scope: str, plan_parts: list[dict], encoding: str = "json.gz") -> dict:
        from .maintenance import prepare_curation
        return prepare_curation(self.root, scope, plan_parts, encoding)

    def apply_artifact_curation(self, scope: str, job_id: str, expected_plan_sha256: str) -> dict:
        from .maintenance import apply_curation
        return apply_curation(self.root, scope, job_id, expected_plan_sha256)

    def get_maintenance_job(self, scope: str, job_id: str, members_offset: int = 0,
                            members_limit: int = 0, include_result: bool = False) -> dict:
        from .maintenance import get_job
        return get_job(self.root, scope, job_id, members_offset, members_limit, include_result)

    def list_maintenance_jobs(self, scope: str, cursor: str | None = None, limit: int = 20) -> dict:
        from .maintenance import list_jobs
        return list_jobs(self.root, scope, cursor, limit)

    def resume_maintenance_job(self, scope: str, job_id: str, expected_input_sha256: str) -> dict:
        from .maintenance import resume_job
        return resume_job(self.root, scope, job_id, expected_input_sha256)

    def pause_maintenance_job(self, scope: str, job_id: str, expected_control_sha256: str) -> dict:
        from .maintenance import pause_job
        return pause_job(self.root, scope, job_id, expected_control_sha256)

    def import_image(self, scope: str, raw: bytes, metadata: dict) -> dict:
        with self.operation_lock():
            scope = self.project_catalog().write_scope(scope)
            result = image_evidence.import_image(self.root, scope, raw, metadata)
            self._index_schema_valid = False
            return result

    def list_images(self, scope: str, offset: int = 0, limit: int = 20) -> dict:
        with self.operation_lock():
            family = self.project_catalog().family(scope)
            if len(family) == 1:
                return image_evidence.list_images(self.root, scope, offset, limit)
            # Validate the caller's pagination before aggregating descriptions.
            image_evidence.list_images(self.root, family[0], offset, limit)
            items = []
            for name in family:
                if "/" in name or "\\" in name:
                    continue  # Path aliases are identifiers, never filesystem paths.
                page_offset = 0
                while True:
                    page = image_evidence.list_images(self.root, name, page_offset, 100)
                    items.extend(page["items"])
                    if page["next_offset"] is None:
                        break
                    page_offset = page["next_offset"]
            items.sort(key=lambda item: item.get("path", ""))
            return {"items": items[offset:offset + limit], "total": len(items),
                    "next_offset": offset + limit if offset + limit < len(items) else None}

    def describe_image(self, path: str) -> dict:
        with self.operation_lock():
            return image_evidence.describe_image(self.root, path)

    def read_image(self, path: str, variant: str = "preview") -> tuple[bytes, str, dict]:
        with self.operation_lock():
            return image_evidence.read_image(self.root, path, variant)

    def delete_image(self, path: str, expected_sha256: str) -> dict:
        with self.operation_lock():
            result = image_evidence.delete_image(self.root, path, expected_sha256)
            self._index_schema_valid = False
            return result

    def import_source(self, scope: str, relative_path: str, content: str) -> dict[str, object]:
        """Import a Markdown source into canonical data and refresh retrieval lazily."""
        if not isinstance(content, str):
            raise ValueError("O conteúdo precisa ser texto Markdown.")
        if find_credentials(content):
            raise ValueError("A fonte parece conter senha, token ou chave privada; remova o segredo antes de importar.")
        with self.operation_lock():
            scope = self.project_catalog().write_scope(scope)
            result = import_source_markdown(self.root, scope, relative_path, content)
            if result["status"] == "imported":
                self._index_schema_valid = False
        return result

    def replace_source(self, source: str, content: str,
                       expected_sha256: str) -> dict[str, object]:
        """Safely edit an existing Markdown source after checking its current hash."""
        if not isinstance(content, str):
            raise ValueError("O conteúdo precisa ser texto Markdown.")
        if find_credentials(content):
            raise ValueError("O novo conteúdo parece conter senha, token ou chave privada; remova o segredo antes de salvar.")
        with self.operation_lock():
            result = replace_source_markdown(self.root, source, content, expected_sha256)
            self._index_schema_valid = False
        return result

    def patch_source(self, source: str, edits: list[dict], expected_sha256: str) -> dict[str, object]:
        """Apply small source edits with the same lock and checks as full replacement."""
        with self.operation_lock():
            result = patch_source_markdown(self.root, source, edits, expected_sha256)
            self._index_schema_valid = False
            return result

    def redact_source_spans(self, source: str,
                            spans: list[dict[str, int]],
                            expected_sha256: str) -> dict[str, object]:
        """Redact selected source text by position without receiving its value."""
        with self.operation_lock():
            result = redact_source_spans_markdown(
                self.root, source, spans, expected_sha256
            )
            self._index_schema_valid = False
        return result

    def delete_source(self, source: str, expected_sha256: str) -> dict[str, object]:
        """Remove one source from current canonical files after a hash check."""
        with self.operation_lock():
            result = delete_source_markdown(self.root, source, expected_sha256)
            self._index_schema_valid = False
        return result

    def merge_scope(self, source_scope: str, target_scope: str, dry_run: bool = True,
                    expected_plan_sha256: str | None = None) -> dict[str, object]:
        """Move all project data from one scope into another after a guarded preview."""
        with self.operation_lock():
            if dry_run:
                plan, _ = build_scope_merge_plan(self.root, source_scope, target_scope)
                return plan
            if not expected_plan_sha256:
                raise ScopeMergeError("Execute primeiro a simulação e informe o plan_sha256 completo.")
            result = apply_scope_merge(self.root, source_scope, target_scope, expected_plan_sha256)
            self._record_cache_signature = None
            self._index_schema_valid = False
            result["indexed_records"] = self._rebuild_index()
            result["source_chunks"] = self.retriever.source_chunk_count()
            return result

    def save_skill(self, name: str, content: str,
                   expected_sha256: str | None = None) -> dict[str, object]:
        """Create a skill, or update it only when the caller confirms its current hash."""
        with self.operation_lock():
            return save_skill_file(self.root, name, content, expected_sha256)

    def save_role(self, name: str, content: str,
                  expected_sha256: str | None = None) -> dict[str, object]:
        """Create a role, or update it only when the caller confirms its current hash."""
        with self.operation_lock():
            return save_role_file(self.root, name, content, expected_sha256)

    def rebuild_semantic(self, scopes: list[str] | None = None, progress=None) -> int:
        """Create the optional vector index from canonical records and source files."""
        scopes = self.project_catalog().expand(scopes)
        if self.semantic is None:
            raise SemanticSearchError("Busca semântica desligada. Configure OMM_SEMANTIC_ENABLED=true e os dados do serviço de embeddings.")
        if scopes is not None and (not scopes or any(not isinstance(scope, str) or not scope.strip() for scope in scopes)):
            raise ValueError("Informe ao menos um escopo não vazio, ou omita --scope para reconstruir tudo.")
        return self._rebuild_semantic_snapshot(scopes, progress)

    def _rebuild_semantic_snapshot(self, scopes: list[str] | None, progress=None,
                                   only_stale: bool = False) -> int:
        assert self.semantic is not None
        # Serialize CLI/background builders across processes without holding the
        # canonical-data lock during slow HTTP/GPU work. Lock ordering matters:
        # a waiting builder must not block ordinary notes, handoffs or uploads.
        with data_lock(self.root / ".omm" / "semantic-build"):
            with self.operation_lock():
                self._ensure_index_current()
                fingerprint = self._canonical_fingerprint()
                selected = self._semantic_stale_scopes(fingerprint, scopes) if only_stale else scopes
                if selected == []:
                    if progress is not None:
                        progress(0, 0)
                    return 0
                records = list(self.store.records())
                chunks = (self.retriever.all_source_chunks(selected) if isinstance(self.retriever, SQLiteFTSRetriever)
                          else read_source_chunks(self.root))
                ready = set(selected) if selected is not None else {r.scope for r in records} | {c.scope for c in chunks}
                scope_fingerprints = self._scope_fingerprints(ready, records)
            # Changes after this snapshot deliberately leave its fingerprint
            # stale. The next semantic search can reconcile them; no lost notes.
            return self.semantic.rebuild(records, chunks, fingerprint, selected, progress, scope_fingerprints)

    def _semantic_stale_scopes(self, fingerprint: str, scopes: list[str] | None) -> list[str] | None:
        assert self.semantic is not None
        if scopes is None:
            return None if self.semantic.indexed_fingerprint() != fingerprint else []
        current = self._scope_fingerprints(scopes)
        return sorted({scope for scope in scopes
                       if self.semantic.indexed_fingerprint(scope) != current[scope]})

    def _semantic_query_current(self, query: str, mode: str, limit: int,
                                scopes: list[str] | None) -> dict[str, list[dict]]:
        """Run retrieval while the caller holds the OMM operation lock."""
        assert self.semantic is not None
        count = max(0, min(int(limit), 10))
        query_vector = None
        if mode == "all" and count and query.strip() and scopes != []:
            query_vector = self.semantic.embed_query(query)
        output: dict[str, list[dict]] = {"memories": [], "sources": []}
        if mode in {"all", "memory"}:
            canonical = self._records_by_id()
            for score, record_id in self.semantic.search_memories(query, count, scopes, query_vector):
                record = canonical.get(record_id)
                if record:
                    output["memories"].append({"id": record.id, "kind": record.kind,
                        "title": record.title, "content": record.content[:600],
                        "source": record.source, "scope": record.scope,
                        "confidence": record.confidence, "score": round(score, 4)})
        if mode in {"all", "sources"}:
            resolver = SourceEditorialResolver(self.root, scopes)
            output["sources"] = [{"id": hit.id, "heading": hit.heading,
                "content": hit.content[:1000], "source": hit.source,
                "scope": hit.scope, "score": round(score, 4), "truncated": len(hit.content) > 1000,
                "editorial": resolver.resolve(hit.path, indexed_signature=hit.source_signature, indexed=True)}
                for score, hit in self.semantic.search_sources(query, count, scopes, query_vector)]
        return output

    def _start_semantic_rebuild(self, scopes: list[str] | None) -> dict[str, object]:
        assert self.semantic is not None
        with self._semantic_job_lock:
            if self._semantic_job_state.get("status") == "building":
                return dict(self._semantic_job_state)
            self._semantic_job_state = {
                "status": "building", "scopes": scopes, "completed": 0,
                "total": None, "started_at": datetime.now(timezone.utc).isoformat(),
                "error_type": None,
            }

            def update_progress(completed: int, total: int) -> None:
                with self._semantic_job_lock:
                    self._semantic_job_state["completed"] = completed
                    self._semantic_job_state["total"] = total

            def run() -> None:
                try:
                    self._rebuild_semantic_snapshot(scopes, update_progress, only_stale=True)
                except Exception as exc:  # status carries a safe class name, not endpoint details
                    with self._semantic_job_lock:
                        self._semantic_job_state.update(status="failed", error_type=type(exc).__name__)
                else:
                    with self._semantic_job_lock:
                        self._semantic_job_state.update(status="ready", error_type=None)

            thread = Thread(target=run, name="omm-semantic-index", daemon=True)
            self._semantic_job_thread = thread
            state = dict(self._semantic_job_state)
        thread.start()
        return state

    def semantic_index_status(self, scopes: list[str] | None = None) -> dict[str, object]:
        """Report semantic index state without waiting for an embedding job."""
        scopes = self.project_catalog().expand(scopes)
        if self.semantic is None:
            return {"enabled": False, "status": "disabled", "indexed_entries": 0}
        with self._semantic_job_lock:
            job = dict(self._semantic_job_state)
        saved = self.semantic.build_progress()
        active = data_lock_held(self.root / ".omm" / "semantic-build")
        if job.get("status") == "building" or active:
            if saved and saved.get("status") == "building":
                current_job = saved
            elif job.get("status") == "building":
                current_job = job
            else:
                current_job = {"completed": 0, "total": None, "scopes": None}
            return {"enabled": True, **current_job, "status": "building",
                    "indexed_entries": self.semantic.chunk_count(),
                    "checkpointed": saved is not None and saved.get("status") == "building"}
        with self.operation_lock():
            fingerprint = self._canonical_fingerprint()
            current = (self.semantic.indexed_fingerprint() == fingerprint if scopes is None else
                       not self._semantic_stale_scopes(fingerprint, scopes))
            entries = self.semantic.chunk_count()
        unfinished = saved and saved.get("status") == "building"
        failed = job.get("status") == "failed" or (saved and saved.get("status") == "failed")
        if current:
            status = "ready"
        elif unfinished:
            status = "interrupted"
        elif failed:
            status = "failed"
        else:
            status = "stale"
        return {"enabled": True, "status": status, "scopes": scopes,
                "indexed_entries": entries,
                "error_type": saved.get("error_type") if saved else job.get("error_type"),
                "last_build": saved}

    def compact_semantic_index(self) -> dict[str, int | str | bool]:
        """Compact only the disposable SQLite index; canonical memories stay untouched."""
        with data_lock(self.root / ".omm" / "semantic-build"), self.operation_lock():
            semantic = self.semantic or OllamaSemanticIndex(
                self.root / ".omm" / "index.sqlite3", endpoint="", model="")
            return semantic.compact_storage()

    def semantic_search_nonblocking(self, query: str, mode: str = "all", limit: int = 5,
                                    scopes: list[str] | None = None) -> dict[str, object]:
        """MCP-friendly search that starts a cold index build without holding a request open."""
        scopes = self.project_catalog().expand(scopes)
        if self.semantic is None:
            raise SemanticSearchError("Busca semântica desligada. Configure OMM_SEMANTIC_ENABLED=true e reinicie a OMM.")
        if mode not in {"all", "memory", "sources"}:
            raise ValueError("mode precisa ser all, memory ou sources.")
        with self.operation_lock():
            self._ensure_index_current()
            fingerprint = self._canonical_fingerprint()
            stale_scopes = self._semantic_stale_scopes(fingerprint, scopes)
            if stale_scopes == []:
                return {"status": "ready", **self._semantic_query_current(query, mode, limit, scopes)}
        job = self._start_semantic_rebuild(stale_scopes)
        state = str(job.get("status", "building"))
        message = ("O índice semântico está sendo preparado. Use semantic_index_status para acompanhar; "
                   "a busca lexical continua disponível. Tente semantic_search novamente quando o estado for ready.")
        if state == "building" and job.get("scopes") != stale_scopes:
            message = ("Outra reconstrução semântica está em andamento. Aguarde o estado ready e tente "
                       "semantic_search novamente para este escopo.")
        return {"status": state, "index_status": job, "memories": [], "sources": [], "message": message}

    def semantic_search(self, query: str, mode: str = "all", limit: int = 5,
                        scopes: list[str] | None = None) -> dict[str, list[dict]]:
        """Search by meaning only when explicitly requested by the caller."""
        scopes = self.project_catalog().expand(scopes)
        if self.semantic is None:
            raise SemanticSearchError("Busca semântica desligada. Configure OMM_SEMANTIC_ENABLED=true e reinicie a OMM.")
        if mode not in {"all", "memory", "sources"}:
            raise ValueError("mode precisa ser all, memory ou sources.")
        with self.operation_lock():
            self._ensure_index_current()
            fingerprint = self._canonical_fingerprint()
            stale_scopes = self._semantic_stale_scopes(fingerprint, scopes)
            if stale_scopes == []:
                return self._semantic_query_current(query, mode, limit, scopes)
        self._rebuild_semantic_snapshot(scopes, only_stale=True)
        with self.operation_lock():
            return self._semantic_query_current(query, mode, limit, scopes)

    def source_chunk_count(self) -> int:
        with self.operation_lock():
            return self.retriever.source_chunk_count()

    def create_workstream(self, workstream_id: str, title: str, actor: str = "human", status: str = "active",
                          scope: str | None = None) -> dict:
        with self.operation_lock():
            if not title.strip():
                raise ValueError("workstream title cannot be empty")
            return self.store.create_workstream(workstream_id, title, actor, status, scope)

    def workstreams(self) -> list[dict]:
        with self.operation_lock():
            return self.store.workstreams()

    def list_workstreams(self, status: str | None = None, offset: int = 0, limit: int = 20) -> dict:
        from .store import WORKSTREAM_STATUSES
        if status is not None and status not in WORKSTREAM_STATUSES:
            raise ValueError("Use active, paused, completed ou archived.")
        if (isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
                or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100):
            raise ValueError("Use offset a partir de zero e limit entre 1 e 100.")
        with self.operation_lock():
            items = sorted((item for item in self.store.workstreams()
                            if status is None or item["status"] == status), key=lambda item: item["id"])
            selected = items[offset:offset + limit]
            return {"items": [self.store.workstream_version(item) for item in selected],
                    "total": len(items), "next_offset": offset + limit if offset + limit < len(items) else None}

    def get_workstream(self, workstream_id: str) -> dict:
        with self.operation_lock():
            return self.store.get_workstream(workstream_id)

    def update_workstream(self, workstream_id: str, expected_sha256: str, actor: str = "human",
                          title: str | None = None, status: str | None = None) -> dict:
        with self.operation_lock():
            return self.store.update_workstream(workstream_id, expected_sha256, actor, title, status)

    def get_handoff(self, scope: str = "default", workstream_id: str | None = None,
                    observed_revision: str | None = None, observed_repository: str | None = None) -> dict:
        """Expose the complete current state and a stable digest for guarded updates."""
        with self.operation_lock():
            scope = self.project_catalog().canonical(scope)
            if workstream_id and not any(item["id"] == workstream_id for item in self.store.workstreams()):
                raise OMMError("UNKNOWN_WORKSTREAM", "A frente de trabalho não está cadastrada.", "Consulte list_workstreams. Cadastre com create_workstream somente se a tarefa exigir uma nova frente autorizada.")
            state = self.project_state(scope, workstream_id)
            encoded = json.dumps({"scope": scope, "workstream_id": workstream_id, "state": state},
                                 ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            result = {"scope": scope, "workstream_id": workstream_id, "state": state,
                      "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}
            result.update(checkpoint_metadata(state, observed_revision, observed_repository))
            if state.get("workstream_id") != workstream_id and state.get("updated_at"):
                result["selection_warning"] = "O estado selecionado pertence a outra frente; confira a seleção antes de gravar."
            return result

    def handoff(self, status: str, summary: str, blockers: list[str], questions: list[str], next_actions: list[str], actor: str, session_id: str | None = None, workstream_id: str | None = None, scope: str = "default", expected_sha256: str | None = None, repository: str | None = None, branch: str | None = None, git_revision: str | None = None) -> None:
        validate_repository(repository)
        validate_revision(git_revision)
        if branch is not None and (not isinstance(branch, str) or len(branch) > 200
                                   or any(ord(c) < 32 for c in branch) or find_credentials(branch)):
            raise OMMError("INVALID_ARGUMENT", "O nome da branch é inválido.", "Informe apenas o nome da branch, sem comandos ou credenciais.")
        with self.operation_lock():
            scope = self.project_catalog().write_scope(scope)
            if workstream_id and not any(item["id"] == workstream_id for item in self.store.workstreams()):
                raise OMMError("UNKNOWN_WORKSTREAM", "A frente de trabalho não está cadastrada.", "Consulte list_workstreams. Cadastre com create_workstream somente se a tarefa exigir uma nova frente autorizada.")
            if expected_sha256 is not None:
                if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
                    raise OMMError("INVALID_ARGUMENT", "O SHA esperado é inválido.", "Use o sha256 completo retornado por get_handoff.")
                if self.get_handoff(scope, workstream_id)["sha256"] != expected_sha256.lower():
                    raise OMMError("VERSION_CONFLICT", "O handoff mudou desde a leitura; nada foi gravado.",
                                   "Leia get_handoff novamente, mescle o estado e use o novo SHA. Não retire a proteção.")
            state = {
                "schema_version": 1, "status": status, "summary": summary,
                "blockers": blockers, "open_questions": questions, "next_actions": next_actions, "scope": scope,
                "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "updated_by": actor, "session_id": session_id, "workstream_id": workstream_id,
            }
            if repository is not None or branch is not None or git_revision is not None:
                state.update(repository=repository, branch=branch,
                             git_revision=git_revision.lower() if git_revision else None)
            self.store.append_handoff(state)
            if workstream_id is None and scope in {"default", "global"}:
                self.store.write_state(state)

    def rebuild(self) -> int:
        with self.operation_lock():
            return self._rebuild_index()
