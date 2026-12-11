from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import re
from pathlib import Path
from threading import Lock
from typing import Iterable
from datetime import datetime, timezone

from .models import MemoryRecord
from .errors import OMMError
from .redaction import find_credentials


WORKSTREAM_STATUSES = frozenset({"active", "paused", "completed", "archived"})


class CanonicalStore:
    """Plain-file canonical store. It intentionally has no database dependency."""

    def __init__(self, root: Path):
        self.root = root
        self.memory = root / "memory"
        self.records_path = self.memory / "records.jsonl"
        self.policies_path = self.memory / "policies.jsonl"
        self.handoffs_path = self.memory / "handoffs.jsonl"
        self.workstreams_path = self.memory / "workstreams.jsonl"
        self.proposals_path = self.memory / "proposals.jsonl"
        self.state_path = self.memory / "state.json"
        self._handoff_lock = Lock()
        self._handoff_signature: tuple[int, ...] | None = None
        self._handoff_latest: dict[tuple[str | None, str | None], dict] = {}

    def initialize(self) -> None:
        (self.memory / "roles").mkdir(parents=True, exist_ok=True)
        (self.memory / "imports").mkdir(parents=True, exist_ok=True)
        for path in (self.records_path, self.policies_path, self.handoffs_path,
                     self.workstreams_path, self.proposals_path):
            if not path.exists():
                path.touch()
        if not self.state_path.exists():
            self.write_state({
                "schema_version": 1, "status": "not_started", "summary": "",
                "blockers": [], "open_questions": [], "next_actions": [],
                "updated_at": None, "updated_by": None,
            })

    def append(self, record: MemoryRecord) -> None:
        record.validate()
        self.initialize()
        with self.records_path.open("a", encoding="utf-8") as stream:
            stream.write(record.to_json() + "\n")

    def append_many(self, records: list[MemoryRecord]) -> None:
        """Publish a validated batch atomically; caller holds the data lock."""
        if not records:
            return
        for record in records:
            record.validate()
        self.initialize()
        original = self.records_path.read_text(encoding="utf-8")
        if original and not original.endswith("\n"):
            original += "\n"
        temporary = self.records_path.with_suffix(".jsonl.tmp")
        temporary.write_text(original + "".join(record.to_json() + "\n" for record in records),
                             encoding="utf-8")
        temporary.replace(self.records_path)

    def update_record_status(self, record_id: str, status: str) -> MemoryRecord:
        """Change one record's status without discarding its provenance."""
        if status not in {"active", "superseded", "retracted", "unverified"}:
            raise ValueError("status must be active, superseded, retracted, or unverified")
        records = list(self.records())
        for record in records:
            if record.id == record_id:
                record.status = status
                record.validate()
                lines = [item.to_json() for item in records]
                temporary = self.records_path.with_suffix(".jsonl.tmp")
                temporary.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
                temporary.replace(self.records_path)
                return record
        raise KeyError(record_id)

    def replace_record_content(self, record_id: str, content: str,
                               expected_sha256: str) -> MemoryRecord:
        """Replace only the body of a non-active record after a SHA-256 check."""
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content cannot be empty")
        if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                or any(char not in "0123456789abcdef" for char in expected_sha256.lower())):
            raise ValueError("expected_sha256 must be a 64-character SHA-256 digest")
        records = list(self.records())
        for record in records:
            if record.id != record_id:
                continue
            if record.status == "active":
                raise ValueError("active memory records cannot be redacted")
            actual_sha256 = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
            if actual_sha256 != expected_sha256.lower():
                raise ValueError("The memory record changed since it was reviewed")
            record.content = content
            record.validate()
            lines = [item.to_json() for item in records]
            temporary = self.records_path.with_suffix(".jsonl.tmp")
            temporary.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            temporary.replace(self.records_path)
            return record
        raise KeyError(record_id)

    def delete_retracted_record(self, record_id: str) -> MemoryRecord:
        """Permanently remove an already retracted record from current files."""
        records = list(self.records())
        target = next((record for record in records if record.id == record_id), None)
        if target is None:
            raise KeyError(record_id)
        if target.status != "retracted":
            raise ValueError("archive the record before permanently deleting it")
        remaining = [record for record in records if record.id != record_id]
        temporary = self.records_path.with_suffix(".jsonl.tmp")
        temporary.write_text("\n".join(item.to_json() for item in remaining) +
                             ("\n" if remaining else ""), encoding="utf-8")
        temporary.replace(self.records_path)
        return target

    def records(self) -> Iterable[MemoryRecord]:
        if not self.records_path.exists():
            return
        with self.records_path.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        yield MemoryRecord.from_json(line)
                    except (ValueError, TypeError, json.JSONDecodeError) as exc:
                        raise ValueError(f"Invalid record at {self.records_path}:{number}: {exc}") from exc

    def read_state(self, workstream_id: str | None = None, scope: str | None = None) -> dict:
        if (workstream_id or (scope and scope != "default")) and self.handoffs_path.exists():
            latest = self._read_latest_handoff(workstream_id or None, scope)
            if latest is not None:
                return latest
        if scope and scope not in {"default", "global"}:
            return {"schema_version": 1, "scope": scope, "status": "not_started", "summary": "",
                    "blockers": [], "open_questions": [], "next_actions": [],
                    "updated_at": None, "updated_by": None, "session_id": None, "workstream_id": None}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    @staticmethod
    def _handoff_file_signature(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    @staticmethod
    def _index_handoff(latest: dict, item: dict) -> None:
        scope = item.get("scope", "default")
        workstream = item.get("workstream_id")
        latest[(None, None)] = item
        if isinstance(scope, str):
            latest[(scope, None)] = item
        if isinstance(workstream, str) and workstream:
            latest[(None, workstream)] = item
            if isinstance(scope, str):
                latest[(scope, workstream)] = item

    def _read_latest_handoff(self, workstream_id: str | None, scope: str | None) -> dict | None:
        with self._handoff_lock:
            for _ in range(3):
                try:
                    signature = self._handoff_file_signature(self.handoffs_path.stat())
                except FileNotFoundError:
                    self._handoff_signature = None
                    self._handoff_latest = {}
                    return None
                if signature == self._handoff_signature:
                    return deepcopy(self._handoff_latest.get((scope, workstream_id)))
                latest = {}
                try:
                    with self.handoffs_path.open(encoding="utf-8") as stream:
                        if self._handoff_file_signature(os.fstat(stream.fileno())) != signature:
                            continue
                        for line in stream:
                            if line.strip():
                                self._index_handoff(latest, json.loads(line))
                    if self._handoff_file_signature(self.handoffs_path.stat()) != signature:
                        continue
                except FileNotFoundError:
                    continue
                self._handoff_latest = latest
                self._handoff_signature = signature
                return deepcopy(latest.get((scope, workstream_id)))
            raise OMMError("VERSION_CONFLICT", "O histórico mudou durante a leitura.",
                           "Repita a leitura do handoff após a atualização.")

    def write_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.state_path)

    def append_handoff(self, handoff: dict) -> None:
        self.initialize()
        encoded = (json.dumps(handoff, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        with self._handoff_lock:
            with self.handoffs_path.open("a+b") as stream:
                before = self._handoff_file_signature(os.fstat(stream.fileno()))
                stream.seek(-1 if before[2] else 0, os.SEEK_END)
                boundary = not before[2] or stream.read(1) == b"\n"
                stream.write(encoded)
                stream.flush()
                after = self._handoff_file_signature(os.fstat(stream.fileno()))
                if (before == self._handoff_signature and boundary and
                        after[:2] == before[:2] and after[2] == before[2] + len(encoded)):
                    # OMM callers hold the cross-process data lock for this append.
                    self._index_handoff(self._handoff_latest, deepcopy(handoff))
                    self._handoff_signature = after

    def create_workstream(self, workstream_id: str, title: str, created_by: str, status: str = "active",
                          scope: str | None = None) -> dict:
        if not isinstance(workstream_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", workstream_id):
            raise OMMError("INVALID_ARGUMENT", "Identificador de frente inválido.", "Use até 120 letras, números, hífens ou sublinhados; inclua o nome do projeto.")
        self._validate_workstream(title, created_by, status)
        if any(item["id"] == workstream_id for item in self.workstreams()):
            raise OMMError("ALREADY_EXISTS", "A frente já existe.", "Leia get_workstream antes de atualizar; não crie uma duplicata.")
        item = {"id": workstream_id, "title": title, "status": status,
                "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "created_by": created_by}
        if scope is not None:
            from .projects import ProjectCatalog
            item["scope"] = ProjectCatalog(self.root).write_scope(scope)
        self._append_workstream(item)
        return self.workstream_version(item)

    @staticmethod
    def _validate_workstream(title: str, actor: str, status: str) -> None:
        if status not in WORKSTREAM_STATUSES:
            raise OMMError("INVALID_ARGUMENT", "Estado de frente inválido.", "Use active, paused, completed ou archived.")
        for value, limit in ((title, 300), (actor, 200)):
            if (not isinstance(value, str) or not value.strip() or len(value) > limit
                    or any(ord(c) < 32 for c in value) or find_credentials(value)):
                raise OMMError("INVALID_ARGUMENT", "Nome ou autor da frente inválido.", "Use um nome curto e um identificador de agente, sem credenciais ou quebras de linha.")

    @staticmethod
    def workstream_version(item: dict) -> dict:
        encoded = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return {**item, "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}

    def _append_workstream(self, item: dict) -> None:
        self.initialize()
        with self.workstreams_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")

    def get_workstream(self, workstream_id: str) -> dict:
        for item in self.workstreams():
            if item["id"] == workstream_id:
                return self.workstream_version(item)
        raise OMMError("UNKNOWN_WORKSTREAM", "A frente de trabalho não está cadastrada.", "Consulte list_workstreams. Cadastre com create_workstream somente se a tarefa exigir uma nova frente autorizada.")

    def update_workstream(self, workstream_id: str, expected_sha256: str, actor: str,
                          title: str | None = None, status: str | None = None) -> dict:
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
            raise OMMError("INVALID_ARGUMENT", "SHA esperado inválido.", "Use o sha256 completo retornado por get_workstream.")
        current = self.get_workstream(workstream_id)
        if current.pop("sha256") != expected_sha256.lower():
            raise OMMError("VERSION_CONFLICT", "A frente mudou desde a leitura; nada foi gravado.", "Leia get_workstream novamente e mescle a alteração; não retire a proteção.")
        if title is None and status is None:
            raise OMMError("INVALID_ARGUMENT", "Nenhuma alteração informada.", "Informe title ou status.")
        updated = {**current, "title": current["title"] if title is None else title,
                   "status": current["status"] if status is None else status}
        self._validate_workstream(updated["title"], actor, updated["status"])
        if updated != current:
            updated.update(updated_by=actor, updated_at=datetime.now(timezone.utc).isoformat())
            self._append_workstream(updated)
        return self.workstream_version(updated)

    def workstreams(self) -> list[dict]:
        if not self.workstreams_path.exists():
            return []
        # Legacy files have one snapshot per ID. New revisions append snapshots;
        # readers see only the latest, while the original remains recoverable.
        latest = {}
        with self.workstreams_path.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    item = json.loads(line)
                    latest[item["id"]] = item
        return list(latest.values())

    def proposals(self, pending_only: bool = False) -> list[dict]:
        if not self.proposals_path.exists():
            return []
        items = [json.loads(line) for line in self.proposals_path.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
        return [item for item in items if item.get("status") == "pending"] if pending_only else items

    def append_proposal(self, proposal: dict) -> None:
        self.initialize()
        with self.proposals_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(proposal, ensure_ascii=False, sort_keys=True) + "\n")

    def update_proposal(self, proposal_id: str, status: str, record_id: str | None = None) -> dict:
        if status not in {"accepted", "rejected"}:
            raise ValueError("proposal status must be accepted or rejected")
        items = self.proposals()
        proposal = next((item for item in items if item.get("id") == proposal_id), None)
        if proposal is None:
            raise KeyError(proposal_id)
        if proposal.get("status") != "pending":
            raise ValueError("this proposal has already been reviewed")
        proposal["status"] = status
        proposal["reviewed_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        if record_id:
            proposal["record_id"] = record_id
        temporary = self.proposals_path.with_suffix(".jsonl.tmp")
        temporary.write_text("\n".join(json.dumps(item, ensure_ascii=False, sort_keys=True)
                                        for item in items) + "\n", encoding="utf-8")
        temporary.replace(self.proposals_path)
        return proposal

    def update_proposals(self, updates: dict[str, str | None], status: str) -> None:
        """Write a reviewed batch once; caller holds the operation lock."""
        if status not in {"accepted", "rejected"}:
            raise ValueError("proposal status must be accepted or rejected")
        items = self.proposals()
        reviewed_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        for item in items:
            if item.get("id") in updates and item.get("status") == "pending":
                item["status"] = status
                item["reviewed_at"] = reviewed_at
                if updates[item["id"]]:
                    item["record_id"] = updates[item["id"]]
        temporary = self.proposals_path.with_suffix(".jsonl.tmp")
        temporary.write_text("\n".join(json.dumps(item, ensure_ascii=False, sort_keys=True)
                                        for item in items) + "\n", encoding="utf-8")
        temporary.replace(self.proposals_path)
