"""Only invented content, temporary repositories and local bare remotes."""
from __future__ import annotations

import base64
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from omm import artifacts, curation_engine as engine, maintenance as mt
from omm import backup_worker
from omm import administration, backup_verify, legacy_cache
from omm.backup_state import read_backup_state
from omm.backup_worker import BackupError, _validate_sources, backup_once
from omm.errors import OMMError
from omm.maintenance_backup import validate_maintenance
from omm.locking import data_lock
from omm.restore import restore_on_start
from omm.service import OMM
from omm.sync import SyncError, sync_with_backup_report


def git(root, *arguments):
    return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True, check=True).stdout.strip()


class MaintenanceBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "data"
        environment = patch.dict(os.environ, {"OMM_SEMANTIC_ENABLED": "false", "OMM_ARTIFACT_SCOPE_QUOTA_MIB": "0"})
        environment.start()
        self.addCleanup(environment.stop)
        OMM(self.root).init()
        self.scope = "invented-project"
        self.archive = io.BytesIO()
        self.contents = {"src/invented.c": b"int invented = 7;\n", "build/invented.bin": b"old build\0"}
        with tarfile.open(fileobj=self.archive, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for path, raw in self.contents.items():
                member = tarfile.TarInfo(path)
                member.size, member.mode = len(raw), 0o644
                archive.addfile(member, io.BytesIO(raw))
        raw = self.archive.getvalue()
        self.artifact = artifacts.upload_artifact(self.root, self.scope, base64.b64encode(raw).decode(), engine.digest(raw),
                                                  "Invented archive", "Disposable fixture", "test")
        descriptor = (self.root / self.artifact["path"]).read_bytes()
        files = [{"path": self.artifact["path"], "sha256": engine.digest(descriptor), "bytes": len(descriptor), "kind": "descriptor"},
                 {"path": f"sources/{self.scope}/artifacts/{engine.digest(raw)}.blob", "sha256": engine.digest(raw), "bytes": len(raw), "kind": "payload"}]
        closure = f"sources/{self.scope}/curation/invented.md"
        body = b"# Invented technical conclusion\nPreserve the source, retire the build.\n"
        (self.root / closure).parent.mkdir(parents=True)
        (self.root / closure).write_bytes(body)
        members = [{"path": path, "bytes": len(content), "sha256": engine.digest(content), "kind": "file", "mode": 0o644,
                    "disposition": "keep" if path.startswith("src/") else "retire"} for path, content in self.contents.items()]
        manifest = {"schema": "omm-large-retirement-v1", "scope": self.scope, "batch_id": "invented-case", "files": files,
                    "closure": {"path": closure, "bytes": len(body), "sha256": engine.digest(body)},
                    "archives": [{"sha256": engine.digest(raw), "bytes": len(raw), "format": "tar",
                                  "parts": [{k: files[1][k] for k in ("path", "bytes", "sha256")}],
                                  "members": members, "keep_members": [m for m in members if m["disposition"] == "keep"]}]}
        self.plan, self.identity = mt.validate_plan({"schema": mt.SCHEMA, "scope": self.scope, "batches": [
            {"name": "invented.py", "engine": "large-v1", "manifest": manifest,
             "manifest_sha256": engine.digest(engine.json_bytes(manifest)), "script_sha256": engine.digest(b"invented identity")}]}, self.scope)

    def job(self, root=None, ready=True):
        root = root or self.root
        job_id = mt._create(root, self.scope, "curation", self.plan, self.identity)
        if ready:
            self.run_job(root, job_id, "validate")
            self.assertEqual(mt.get_job(root, self.scope, job_id)["status"], "ready")
        return job_id

    def run_job(self, root, job_id, mode):
        folder = mt._folder(root, self.scope, job_id)
        state = mt._state(folder)
        state.update(mode=mode, status="queued", generation=state["generation"] + 1)
        mt._save(folder, state)
        mt._run(root, self.scope, job_id, mode, state["generation"])

    def inspection(self, root=None):
        root = root or self.root
        request = {"scope": self.scope, "parts": [{"path": self.artifact["path"], "sha256": self.artifact["sha256"]}],
                   "archive_sha256": self.artifact["sha256"], "archive_bytes": len(self.archive.getvalue()), "format": "tar"}
        job_id = mt._create(root, self.scope, "inspect", request, mt._sha(mt._bytes(request)))
        self.run_job(root, job_id, "inspect")
        self.assertEqual(mt.get_job(root, self.scope, job_id)["status"], "completed")
        return job_id

    def rejected_inspection(self, parts=None, root=None):
        # Reproduce the old admission path: it persisted a malformed request
        # before the real worker rejected it, without opening an archive.
        root = root or self.root
        request = {"scope": self.scope,
                   "parts": parts if parts is not None else [{"path": self.artifact["path"]}],
                   "archive_sha256": self.artifact["sha256"],
                   "archive_bytes": len(self.archive.getvalue()), "format": "tar"}
        job_id = mt._create(root, self.scope, "inspect", request, mt._sha(mt._bytes(request)))
        self.run_job(root, job_id, "inspect")
        state = mt.get_job(root, self.scope, job_id)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["error"]["write_outcome"], "cleanup_not_started")
        return job_id

    def initialize_git(self):
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Invented Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        self.commit(self.root, "invented base")
        self.remote, self.other = self.base / "remote.git", self.base / "other"
        subprocess.run(["git", "init", "--bare", str(self.remote)], check=True, capture_output=True)
        git(self.root, "remote", "add", "origin", str(self.remote))
        git(self.root, "push", "origin", "main")
        subprocess.run(["git", "clone", "-b", "main", str(self.remote), str(self.other)], check=True, capture_output=True)
        git(self.other, "config", "user.name", "Invented Other")
        git(self.other, "config", "user.email", "other@example.invalid")

    def commit(self, root, message):
        paths = [name for name in ("memory", "skills", "sources") if (root / name).exists()]
        git(root, "add", "-A", "--", *paths)
        git(root, "commit", "-m", message)

    def push_other(self):
        self.commit(self.other, "invented incoming change")
        git(self.other, "push", "origin", "main")

    def assert_rejected_unchanged(self):
        before = git(self.root, "rev-parse", "HEAD")
        status = git(self.root, "status", "--porcelain")
        with patch("omm.sync._send_backup") as send, self.assertRaises(SyncError):
            sync_with_backup_report(self.root)
        self.assertFalse(send.called)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.root, "status", "--porcelain"), status)
        self.assertFalse((self.root / ".git/MERGE_HEAD").exists())

    def assert_startup_rejected_unchanged(self):
        before = git(self.root, "rev-parse", "HEAD")
        status = git(self.root, "status", "--porcelain")
        self.assertEqual(restore_on_start(self.root, str(self.remote)), ("atualização adiada", 0))
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.root, "status", "--porcelain"), status)

    def test_ready_and_completed_curation_are_backed_up_with_real_receipts(self):
        job_id = self.job()
        _validate_sources(self.root)
        self.initialize_git()
        self.run_job(self.root, job_id, "apply")
        self.assertEqual(mt.get_job(self.root, self.scope, job_id)["status"], "completed")
        _validate_sources(self.root)
        outcome = backup_once(self.root, "origin", "main", True, "", "", "Invented", "test@example.invalid")
        self.assertIn("enviado ao remoto", outcome)
        git(self.other, "pull", "--ff-only", "origin", "main")
        restored = validate_maintenance(self.other)
        self.assertEqual(len(restored["receipts"]), 1)
        self.assertEqual(mt.get_job(self.other, self.scope, job_id)["status"], "completed")

    def test_inspection_and_bounded_member_result_are_backed_up_and_bound(self):
        inspection = self.inspection()
        with patch("omm.maintenance._launch"):
            job = mt.read_archive_member(self.root, self.scope, inspection, 0, engine.digest(self.contents["src/invented.c"]), 1, 5)
        self.run_job(self.root, job["job_id"], "read_member")
        _validate_sources(self.root)
        self.initialize_git()
        self.assertEqual(len(validate_maintenance(self.other)["jobs"]), 2)
        folder = mt._folder(self.root, self.scope, job["job_id"])
        value = mt._json(folder / "result.json")
        value["content_base64"] = base64.b64encode(b"wrong").decode()
        mt._atomic(folder / "result.json", value)
        with self.assertRaisesRegex(BackupError, "SHA"):
            _validate_sources(self.root)

    def test_invalid_inspection_admission_does_not_create_a_job(self):
        valid = {"path": self.artifact["path"], "sha256": self.artifact["sha256"]}
        invalid = [[{"path": valid["path"]}], [{**valid, "unexpected": "invented"}],
                   [{**valid, "bytes": len(self.archive.getvalue())}],
                   ["invented"], [{**valid, "sha256": "invalid"}],
                   [{**valid, "path": "sources/other/artifacts/invalid.artifact.md"}]]
        with patch("omm.maintenance._launch"):
            for parts in invalid:
                with self.subTest(parts=parts):
                    with self.assertRaises(OMMError):
                        mt.inspect_archive(self.root, self.scope, parts, self.artifact["sha256"],
                                           len(self.archive.getvalue()), "tar")
                    self.assertFalse(mt._folder(self.root, self.scope).exists())

    def test_rejected_inspection_is_backed_up_without_changing_its_record(self):
        self.initialize_git()
        job_id = self.rejected_inspection()
        folder = mt._folder(self.root, self.scope, job_id)
        before = {name: (folder / name).read_bytes() for name in ("input.json", "state.json")}
        self.assertFalse((folder / "inspection").exists())
        _validate_sources(self.root)
        backup_once(self.root, "origin", "main", True, "", "", "Invented", "test@example.invalid")
        git(self.other, "pull", "--ff-only", "origin", "main")
        restored = validate_maintenance(self.other)
        prefix = folder.relative_to(self.root).as_posix()
        self.assertEqual(restored["jobs"][prefix]["state"]["status"], "failed")
        for name, raw in before.items():
            self.assertEqual((folder / name).read_bytes(), raw)
            self.assertEqual((self.other / prefix / name).read_bytes(), raw)
        self.assertFalse((self.other / prefix / "inspection").exists())

    def test_rejected_inspection_exemption_requires_an_inert_unchanged_job(self):
        job_id = self.rejected_inspection()
        folder = mt._folder(self.root, self.scope, job_id)
        original = mt._state(folder)
        _validate_sources(self.root)
        changes = [{"input_sha256": "0" * 64}, {"operation": "curation"}, {"status": "completed"},
                   {"data_changes_possible": True}, {"transaction_pending": True}, {"mode": "apply"},
                   {"progress": {"event": "archive_verified"}}, {"results": {"invented": {}}},
                   {"inspection": {}}, {"result_available": True}, {"pause_requested": True}]
        for key, value in (("type", "ValueError"), ("message", "different failure"),
                           ("write_outcome", "check_receipts"), ("blockers", ["invented"]),
                           ("blockers_count", 1)):
            changes.append({"error": {**original["error"], key: value}})
        for change in changes:
            with self.subTest(change=change):
                mt._atomic(folder / "state.json", {**original, **change})
                with self.assertRaises(BackupError):
                    _validate_sources(self.root)
        missing = {k: v for k, v in original.items() if k != "transaction_pending"}
        mt._atomic(folder / "state.json", missing)
        with self.assertRaises(BackupError):
            _validate_sources(self.root)
        mt._atomic(folder / "state.json", original)
        request = mt._json(folder / "input.json")
        changed = copy.deepcopy(request)
        changed["parts"][0]["sha256"] = self.artifact["sha256"]
        mt._atomic(folder / "input.json", changed)
        with self.assertRaises(BackupError):
            _validate_sources(self.root)
        mt._atomic(folder / "input.json", request)
        with data_lock(mt._worker_lock(folder)), self.assertRaises(BackupError):
            _validate_sources(self.root)
        (folder / "inspection").mkdir()
        with self.assertRaises(BackupError):
            _validate_sources(self.root)
        (folder / "inspection").rmdir()
        (folder / "unknown.json").write_text("{}")
        with self.assertRaises(BackupError):
            _validate_sources(self.root)
        (folder / "unknown.json").unlink()
        _validate_sources(self.root)

    def test_legacy_bytes_inspection_is_preserved_through_sync_and_recovery(self):
        self.initialize_git()
        part = {"path": self.artifact["path"], "sha256": self.artifact["sha256"],
                "bytes": len(self.archive.getvalue())}
        job_id = self.rejected_inspection(parts=[part])
        folder = mt._folder(self.root, self.scope, job_id)
        before = {name: (folder / name).read_bytes() for name in ("input.json", "state.json")}
        omm = OMM(self.root)
        self.assertTrue(administration.preview_backup(omm)["ok"])
        self.assertTrue(sync_with_backup_report(self.root)["pushed"])
        revision = git(self.root, "rev-parse", "HEAD")
        self.assertEqual(git(self.remote, "rev-parse", "refs/heads/main"), revision)
        git(self.other, "pull", "--ff-only", "origin", "main")
        restored = validate_maintenance(self.other)
        prefix = folder.relative_to(self.root).as_posix()
        self.assertEqual(restored["jobs"][prefix]["state"]["status"], "failed")
        receipt = backup_verify.verify_revision(omm, revision, "legacy-bytes-recovery")
        self.assertEqual(receipt["revision"], revision)
        self.assertTrue(receipt["lexical_index_rebuilt"])
        self.assertFalse(receipt["active_restore_performed"])
        for name, raw in before.items():
            self.assertEqual((folder / name).read_bytes(), raw)
            self.assertEqual((self.other / prefix / name).read_bytes(), raw)
        self.assertFalse((folder / "inspection").exists())
        self.assertFalse((self.other / prefix / "inspection").exists())

    def test_legacy_bytes_metadata_has_strict_types_bounds_and_complete_identity(self):
        valid = {"path": self.artifact["path"], "sha256": self.artifact["sha256"]}
        for value in (1, artifacts.MAX_BYTES):
            with self.subTest(accepted_bytes=value):
                root = self.base / f"legacy-bytes-valid-{value}"
                part = {**valid, "bytes": value, "descriptor_sha256": "0" * 64}
                job_id = self.rejected_inspection(parts=[part], root=root)
                _validate_sources(root)
                # This is preserved historical metadata, not a verified size.
                self.assertEqual(mt.get_job(root, self.scope, job_id)["status"], "failed")
        invalid = [{**valid, "bytes": value} for value in
                   (True, False, None, 0, -1, artifacts.MAX_BYTES + 1, "1", 1.5, {}, [])]
        invalid += [{"path": valid["path"], "bytes": 1}, {"sha256": valid["sha256"], "bytes": 1},
                    {**valid, "bytes": 1, "extra": "invented"},
                    {**valid, "bytes": 1, "path": "sources/other/artifacts/" + "0" * 64 + ".artifact.md"},
                    {**valid, "bytes": 1, "sha256": "invalid"},
                    {**valid, "bytes": 1, "descriptor_sha256": {"token": "invented"}}]
        for index, part in enumerate(invalid):
            with self.subTest(rejected_part=part):
                root = self.base / f"legacy-bytes-invalid-{index}"
                self.rejected_inspection(parts=[part], root=root)
                with self.assertRaises(BackupError):
                    _validate_sources(root)

    def test_legacy_bytes_does_not_exempt_active_or_changed_records(self):
        part = {"path": self.artifact["path"], "sha256": self.artifact["sha256"], "bytes": 1}
        job_id = self.rejected_inspection(parts=[part])
        folder = mt._folder(self.root, self.scope, job_id)
        state = mt._state(folder)
        for change in ({"status": "queued"}, {"status": "completed"}, {"transaction_pending": True},
                       {"data_changes_possible": True}, {"progress": {"event": "invented"}},
                       {"results": {"invented": {}}}, {"input_sha256": "0" * 64}):
            with self.subTest(change=change):
                mt._atomic(folder / "state.json", {**state, **change})
                with self.assertRaises(BackupError):
                    _validate_sources(self.root)
        mt._atomic(folder / "state.json", state)
        with data_lock(mt._worker_lock(folder)), self.assertRaises(BackupError):
            _validate_sources(self.root)
        (folder / "inspection").mkdir()
        with self.assertRaises(BackupError):
            _validate_sources(self.root)

    def test_rejected_inspection_does_not_exempt_credential_like_input(self):
        self.rejected_inspection(parts=[{"path": self.artifact["path"],
                                         "extra": "github_pat_" + "invented" * 5}])
        with self.assertRaises(BackupError):
            _validate_sources(self.root)

    def test_rejected_inspection_does_not_exempt_unknown_or_nested_json_fields(self):
        valid_path = self.artifact["path"]
        cases = [{"path": valid_path, key: "invented_only_for_review"}
                 for key in ("password", "passwd", "token", "secret", "api_key", "access-key")]
        cases += [{"path": valid_path, "metadata": {"password": "invented_only_for_review"}},
                  {"path": valid_path, "metadata": [{"api_key": "invented_only_for_review"}]},
                  {"path": {"secret": "invented_only_for_review"}},
                  {"path": valid_path, "descriptor_sha256": {"token": "invented_only_for_review"}},
                  {"path": valid_path, "extra": "benign but unknown"},
                  {"path": valid_path, "bytes": 123}, {"path": "invalid"},
                  {"sha256": "invalid"}, {"descriptor_sha256": "invalid"}, "invented"]
        for index, part in enumerate(cases):
            with self.subTest(part=part):
                root = self.base / f"rejected-json-{index}"
                self.rejected_inspection(parts=[part], root=root)
                with self.assertRaises(BackupError):
                    _validate_sources(root)

    def test_rejected_inspection_only_admits_missing_recognized_fields(self):
        cases = [{}, {"path": self.artifact["path"]}, {"sha256": self.artifact["sha256"]},
                 {"descriptor_sha256": "0" * 64}]
        for index, part in enumerate(cases):
            with self.subTest(part=part):
                root = self.base / f"incomplete-json-{index}"
                job_id = self.rejected_inspection(parts=[part], root=root)
                folder = mt._folder(root, self.scope, job_id)
                before = {name: (folder / name).read_bytes() for name in ("input.json", "state.json")}
                _validate_sources(root)
                self.assertEqual({name: (folder / name).read_bytes() for name in before}, before)

    def test_unknown_file_link_bad_identity_and_active_job_are_not_exempt(self):
        job_id = self.job()
        folder = mt._folder(self.root, self.scope, job_id)
        original = mt._state(folder)
        for name in ("unknown.json", "hidden.md", "control/extra.md"):
            with self.subTest(name=name):
                path = folder / name
                path.write_text("{}\n")
                with self.assertRaises(BackupError):
                    _validate_sources(self.root)
                path.unlink()
        link = folder / "result.json"
        link.symlink_to(folder / "input.json")
        with self.assertRaises(BackupError):
            _validate_sources(self.root)
        link.unlink()
        for patch_state in ({"input_sha256": "0" * 64}, {"status": "queued"},
                            {"status": "failed", "transaction_pending": True}, {"operation": "run_python"}):
            with self.subTest(patch_state=patch_state):
                mt._atomic(folder / "state.json", {**original, **patch_state})
                with self.assertRaises(BackupError):
                    _validate_sources(self.root)
        mt._atomic(folder / "state.json", {**original, "status": "failed", "data_changes_possible": True, "transaction_pending": False})
        _validate_sources(self.root)

    def test_partial_inspection_and_altered_receipt_block_backup(self):
        inspection = self.inspection()
        folder = mt._folder(self.root, self.scope, inspection) / "inspection"
        (folder / "members.pending").write_bytes(b"partial")
        with self.assertRaisesRegex(BackupError, "pendentes"):
            _validate_sources(self.root)
        (folder / "members.pending").unlink()
        raw = (folder / "members.jsonl").read_bytes()
        (folder / "members.jsonl").write_bytes(raw.replace(b"src/invented.c", b"src/changed.c"))
        with self.assertRaises(BackupError):
            _validate_sources(self.root)
        (folder / "members.jsonl").write_bytes(raw)
        job_id = self.job()
        self.run_job(self.root, job_id, "apply")
        closure = self.root / self.plan["batches"][0]["manifest"]["closure"]["path"]
        closure.write_bytes(closure.read_bytes() + b"changed\n")
        with self.assertRaises(BackupError):
            _validate_sources(self.root)

    def test_incoming_active_job_is_rejected_before_fast_forward(self):
        self.initialize_git()
        job_id = self.job(self.other, ready=False)
        folder = mt._folder(self.other, self.scope, job_id)
        state = mt._state(folder)
        state.update(status="applying", data_changes_possible=True, transaction_pending=True)
        mt._save(folder, state)
        self.push_other()
        self.assert_rejected_unchanged()
        self.assert_startup_rejected_unchanged()
        self.assertFalse(mt._folder(self.root, self.scope, job_id).exists())

    def test_pending_local_job_records_backup_failure_and_allows_retry(self):
        self.initialize_git()
        job_id = self.job()
        folder = mt._folder(self.root, self.scope, job_id)
        state = mt._state(folder)
        state.update(status="applying", data_changes_possible=True, transaction_pending=True)
        mt._save(folder, state)
        before = git(self.root, "rev-parse", "HEAD")
        args = (self.root, "origin", "main", False, "", "", "Invented Test", "test@example.invalid")
        with self.assertRaisesRegex(BackupError, "manutenção aplicada parcialmente"):
            backup_once(*args)
        self.assertEqual(read_backup_state(self.root)["state"], "failed")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), before)

        self.run_job(self.root, job_id, "apply")
        self.assertEqual(mt.get_job(self.root, self.scope, job_id)["status"], "completed")
        backup_once(*args)
        self.assertEqual(read_backup_state(self.root)["state"], "local_only")
        self.assertNotEqual(git(self.root, "rev-parse", "HEAD"), before)

    def test_unrecognized_cache_reports_category_and_fingerprint_without_contents(self):
        omm = OMM(self.root)
        name = ".omm-ledger-repair-0123456789abcdef"
        source, destination = legacy_cache._locations(omm, self.scope, name)
        source.mkdir(parents=True)
        state = source / "state.json"
        raw = b'{"unknown_field":"private-marker-fixture"}'
        state.write_bytes(raw)
        row = legacy_cache.list_residues(omm, self.scope)["items"][0]
        self.assertEqual(row["diagnostic"], "unknown_envelope")
        self.assertEqual(row["status"], "preserve_unknown")
        self.assertFalse(row["eligible"])
        self.assertEqual(row["sha256"], engine.digest(raw))
        self.assertEqual(row["bytes"], len(raw))
        self.assertNotIn("private-marker-fixture", json.dumps(row))
        self.assertEqual(state.read_bytes(), raw)
        self.assertFalse(destination.exists())

        (source / "other").touch()
        row = legacy_cache.list_residues(omm, self.scope)["items"][0]
        self.assertEqual(row["diagnostic"], "unexpected_directory_entries")
        self.assertIsNone(row["sha256"])

    def test_legacy_cache_is_a_real_backup_blocker_and_survives_interrupted_quarantine(self):
        self.initialize_git()
        job_id = self.job()
        self.run_job(self.root, job_id, "apply")
        self.assertEqual(mt.get_job(self.root, self.scope, job_id)["status"], "completed")
        batch = self.plan["batches"][0]
        archive = batch["manifest"]["archives"][0]
        recipe = engine.digest(b"synthetic recipe")
        schema = legacy_cache.SCHEMA
        identity = {"schema": schema, "root": "/data", "policy": "fixture",
                    "bundle_sha256": self.identity, "archives": [
                        {"base_manifest_sha256": batch["manifest_sha256"], "bytes": archive["bytes"],
                         "id": "fixture", "recipe_bytes": 16, "recipe_sha256": recipe,
                         "script": batch["name"], "sha256": archive["sha256"]}]}
        raw = json.dumps({"schema": schema, "identity": identity,
                          "identity_sha256": engine.digest(json.dumps(identity, separators=(",", ":"), sort_keys=True).encode()),
                          "generated_script_sha256": {batch["name"]: batch["script_sha256"]},
                          "records": [{"archive_bytes": archive["bytes"], "archive_sha256": archive["sha256"],
                                       "declared_members_verified": 2, "parts_verified": 1,
                                       "recipe_bytes": 16, "recipe_sha256": recipe,
                                       "new_ledger": ["fixture-ledger"], "producer_extra": "older exporter",
                                       "verified_utc": "2026-12-08T12:00:00Z"}]}).encode()
        omm = OMM(self.root)
        name = ".omm-ledger-repair-0123456789abcdef"
        source, destination = legacy_cache._locations(omm, self.scope, name)
        source.mkdir()
        state_path = source / "state.json"
        state_path.write_bytes(raw)
        digest = engine.digest(raw)
        variants = (
            ({"recipe_sha256": self.identity}, "verification_record_mismatch"),
            ({"archive_bytes": archive["bytes"] + 1}, "verification_record_mismatch"),
            ({"recipe_bytes": "16"}, "verification_record_shape"),
        )
        for fields, reason in variants:
            with self.subTest(reason=reason, fields=fields):
                changed = json.loads(raw)
                changed["records"][0].update(fields)
                state_path.write_text(json.dumps(changed))
                row = legacy_cache.list_residues(omm, self.scope, limit=1)["items"][0]
                self.assertEqual(row["diagnostic"], reason)
                self.assertFalse(row["eligible"])
                with self.assertRaises(ValueError):
                    legacy_cache.quarantine(omm, self.scope, name, job_id)
                self.assertFalse(destination.exists())
        missing = json.loads(raw)
        del missing["records"][0]["recipe_sha256"]
        state_path.write_text(json.dumps(missing))
        with self.assertRaises(ValueError):
            legacy_cache.quarantine(omm, self.scope, name, job_id)
        state_path.write_bytes(raw)

        with self.assertRaisesRegex(BackupError, "formato ainda não aceito"):
            _validate_sources(self.root)
        report = administration.integrity(omm, limit=1)
        self.assertEqual(report["diagnostics"]["items"],
                         [{"kind": "legacy_cache", "path": state_path.relative_to(self.root).as_posix()}])
        preview = administration.preview_backup(omm, limit=1)
        self.assertFalse(preview["ok"])
        self.assertEqual(preview["diagnostics"]["by_kind"], {"legacy_cache": 1})
        self.assertEqual(len(preview["local_changes"]["items"]), 1)
        self.assertIsNotNone(preview["local_changes"]["next_offset"])
        first = legacy_cache.list_residues(omm, self.scope, limit=1)
        second = legacy_cache.list_residues(omm, self.scope, cursor=first["next_cursor"])
        self.assertEqual([row["type"] for row in first["items"] + second["items"]], ["legacy_cache", "native_control"])
        self.assertEqual(first["items"][0]["sha256"], digest)
        with self.assertRaises(ValueError):
            legacy_cache.quarantine(omm, self.scope, "../state.json", job_id)
        with self.assertRaisesRegex(ValueError, "mudou"):
            legacy_cache.quarantine(omm, self.scope, name, job_id, "0" * 64, False, True)
        with self.assertRaisesRegex(ValueError, "explicitamente"):
            legacy_cache.quarantine(omm, self.scope, name, job_id, digest, False)
        worker = mt._worker_lock(mt._folder(self.root, self.scope, job_id))
        with data_lock(worker), self.assertRaisesRegex(ValueError, "ativa"):
            legacy_cache.quarantine(omm, self.scope, name, job_id)
        unexpected = source / "original.bin"
        unexpected.write_bytes(b"an invented unique original")
        with self.assertRaisesRegex(ValueError, "entradas inesperadas"):
            legacy_cache.quarantine(omm, self.scope, name, job_id, digest, False, True)
        self.assertEqual(unexpected.read_bytes(), b"an invented unique original")
        unexpected.unlink()
        state_path.unlink()
        state_path.symlink_to(self.root / "memory/state.json")
        with self.assertRaises((ValueError, OSError)):
            legacy_cache.quarantine(omm, self.scope, name, job_id)
        state_path.unlink()
        state_path.write_bytes(raw)
        simulated = legacy_cache.quarantine(omm, self.scope, name, job_id)
        self.assertEqual(simulated["status"], "eligible")
        self.assertFalse(destination.exists())
        self.assertEqual(state_path.read_bytes(), raw)

        unlink = Path.unlink

        def interrupt(path, *args, **kwargs):
            if path == state_path:
                raise OSError("synthetic interruption before unlink")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaisesRegex(OSError, "synthetic interruption"):
            legacy_cache.quarantine(omm, self.scope, name, job_id, digest, False, True)
        self.assertEqual(state_path.read_bytes(), raw)
        self.assertTrue(destination.exists())
        retired = legacy_cache.quarantine(omm, self.scope, name, job_id, digest, False, True)
        self.assertEqual(retired, legacy_cache.quarantine(omm, self.scope, name, job_id, digest, False, True))
        self.assertFalse(source.exists())
        copy = legacy_cache.read_quarantine(omm, self.scope, name, digest)
        self.assertEqual(base64.b64decode(copy["content_base64"]), raw)
        self.assertEqual(legacy_cache.list_residues(omm, self.scope)["items"][0]["status"], "quarantined")
        self.assertEqual(administration.integrity(omm)["checks"]["sources"], "ok")
        self.assertTrue(administration.preview_backup(omm)["ok"])
        self.assertEqual(mt.get_job(self.root, self.scope, job_id)["status"], "completed")
        self.assertTrue(sync_with_backup_report(self.root)["pushed"])
        revision = git(self.root, "rev-parse", "HEAD")
        self.assertEqual(git(self.remote, "rev-parse", "refs/heads/main"), revision)
        result = backup_verify.verify_revision(omm, revision, "cache-recovery")
        self.assertTrue(result["lexical_index_rebuilt"])

    def test_incoming_ready_and_completed_jobs_pass_fast_forward(self):
        self.initialize_git()
        job_id = self.job(self.other)
        self.push_other()
        self.assertTrue(sync_with_backup_report(self.root)["ok"])
        self.assertEqual(mt.get_job(self.root, self.scope, job_id)["status"], "ready")
        self.run_job(self.other, job_id, "apply")
        self.push_other()
        self.assertTrue(sync_with_backup_report(self.root)["ok"])
        self.assertEqual(mt.get_job(self.root, self.scope, job_id)["status"], "completed")

    def test_fast_forward_cannot_regress_a_saved_job(self):
        job_id = self.job()
        self.initialize_git()
        folder = mt._folder(self.other, self.scope, job_id)
        state = mt._state(folder)
        state.update(status="created", validation=None, revision=state["revision"] + 1)
        mt._atomic(folder / "state.json", state)
        self.push_other()
        self.assert_rejected_unchanged()
        self.assert_startup_rejected_unchanged()

    def test_fast_forward_cannot_delete_a_saved_job(self):
        job_id = self.job()
        self.initialize_git()
        prefix = mt._folder(self.other, self.scope, job_id).relative_to(self.other).as_posix()
        git(self.other, "rm", "-r", "--", prefix)
        git(self.other, "commit", "-m", "invented deleted job")
        git(self.other, "push", "origin", "main")
        self.assert_rejected_unchanged()

    def test_completed_job_cannot_be_reopened_by_a_newer_remote_revision(self):
        job_id = self.job()
        self.run_job(self.root, job_id, "apply")
        self.initialize_git()
        folder = mt._folder(self.other, self.scope, job_id)
        state = mt._state(folder)
        state.update(status="ready", revision=state["revision"] + 100)
        mt._atomic(folder / "state.json", state)
        self.push_other()
        self.assert_rejected_unchanged()

    def test_missing_descriptor_and_blob_of_preserved_core_block_local_and_incoming_backup(self):
        job_id = self.job()
        self.run_job(self.root, job_id, "apply")
        self.initialize_git()
        batch = self.plan["batches"][0]
        manifest = engine.normalize_manifest(batch["manifest"])
        _, _, receipt = engine.parse_completed_receipt((self.root / manifest["closure"]["path"]).read_bytes(), manifest, batch["manifest_sha256"])
        for part in receipt["core_parts"]:
            (self.other / part["path"]).unlink()
            (self.other / part["blob_path"]).unlink()
        with self.assertRaises(BackupError):
            _validate_sources(self.other)
        self.push_other()
        self.assert_rejected_unchanged()
        _validate_sources(self.root)

    def test_incoming_snapshot_cannot_resurrect_files_of_a_finalized_batch(self):
        originals = {item["path"]: (self.root / item["path"]).read_bytes()
                     for item in self.plan["batches"][0]["manifest"]["files"]}
        job_id = self.job()
        self.run_job(self.root, job_id, "apply")
        self.initialize_git()
        for relative, raw in originals.items():
            (self.other / relative).write_bytes(raw)
        self.push_other()
        self.assert_rejected_unchanged()
        self.assertTrue(all(not (self.root / path).exists() for path in originals))

    def test_concurrent_job_updates_are_not_resolved_by_git_or_timestamp(self):
        job_id = self.job()
        self.initialize_git()
        for root, paused in ((self.root, True), (self.other, False)):
            folder = mt._folder(root, self.scope, job_id)
            state = mt._state(folder)
            state.update(pause_requested=paused, progress={"event": root.name})
            mt._save(folder, state)
            self.commit(root, "independent job state")
        git(self.other, "push", "origin", "main")
        self.assert_rejected_unchanged()

    def test_disjoint_jobs_merge_without_losing_their_identity(self):
        self.initialize_git()
        job_id = self.job()
        self.commit(self.root, "local curation plan")
        inspection = self.inspection(self.other)
        self.push_other()
        self.assertTrue(sync_with_backup_report(self.root)["ok"])
        snapshot = validate_maintenance(self.root)
        self.assertEqual({Path(p).name for p in snapshot["jobs"]}, {job_id, inspection})

    def test_copy_retire_stage_is_rejected_even_when_it_only_contains_markdown(self):
        self.initialize_git()
        stage = self.other / f"sources/{self.scope}/artifacts/.omm-copy-retire-invented"
        stage.mkdir()
        (stage / "held.md").write_text("invented transaction\n")
        with self.assertRaises(BackupError):
            _validate_sources(self.other)
        self.push_other()
        self.assert_rejected_unchanged()

    def test_pending_captured_by_git_add_is_not_committed_after_it_disappears(self):
        job_id = self.job()
        self.initialize_git()
        folder = mt._folder(self.root, self.scope, job_id)
        note = self.root / f"sources/{self.scope}/fresh.md"
        note.write_text("Synthetic change that requests a backup.\n")
        before = git(self.root, "rev-parse", "HEAD")
        original_git = backup_worker._git

        def with_captured_temporary(root, *args, **kwargs):
            result = original_git(root, *args, **kwargs)
            if args and args[0] == "add":
                pending = folder / ".state.json.pending"
                pending.write_bytes((folder / "state.json").read_bytes())
                original_git(root, "add", "--", pending.relative_to(root).as_posix())
                pending.unlink()  # The working tree is already clean of the temporary.
            return result

        with patch("omm.backup_worker._git", side_effect=with_captured_temporary), self.assertRaises(BackupError):
            backup_once(self.root, "origin", "main", False, "", "", "Invented", "test@example.invalid")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), "")
        self.assertTrue(note.exists())
        self.assertFalse((folder / ".state.json.pending").exists())


if __name__ == "__main__":
    unittest.main()
