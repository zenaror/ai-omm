"""Durable native jobs, using real engines and invented project contents."""
from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

import test_curation_engine as fixtures
from omm import artifacts, curation_engine as engine, maintenance as jobs
from omm.errors import OMMError
from omm.locking import data_lock
from omm.source_documents import read_source_batch


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CurationEngineTests("test_native_simulation_apply_repeat_and_exact_preservation")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.scope = self.fixture.root, self.fixture.scope
        self.addCleanup(self.join_workers)

    def join_workers(self):
        for path, thread in list(jobs._threads.items()):
            if path.startswith(str(self.root)):
                thread.join(10)
                self.assertFalse(thread.is_alive(), "Fixture worker did not finish")

    def wait(self, job_id):
        folder = jobs._folder(self.root, self.scope, job_id)
        jobs._threads[str(folder)].join(10)
        self.assertFalse(jobs._threads[str(folder)].is_alive())
        return jobs.get_job(self.root, self.scope, job_id)

    def batch(self, manifest, name="archive", engine_name="large-v1", script_sha=None):
        return {"name": name, "engine": engine_name, "manifest": manifest,
                "manifest_sha256": engine.digest(engine.json_bytes(manifest)),
                "script_sha256": script_sha or engine.digest(b"historical identity only")}

    def plan(self, *batches):
        return {"schema": jobs.SCHEMA, "scope": self.scope, "batches": list(batches)}

    def prepare(self, plan):
        raw = gzip.compress(jobs._bytes(plan), mtime=0)
        receipt, _ = self.fixture.upload(raw, "Invented data-only curation plan")
        state = jobs.prepare_curation(self.root, self.scope,
            [{"path": receipt["path"], "sha256": receipt["sha256"]}])
        return self.wait(state["job_id"])

    def apply(self, state):
        jobs.apply_curation(self.root, self.scope, state["job_id"], state["plan_sha256"])
        return self.wait(state["job_id"])

    def inspect(self, manifest):
        archive = manifest["archives"][0]
        card = next(item for item in manifest["files"] if item["kind"] == "descriptor")
        state = jobs.inspect_archive(self.root, self.scope,
            [{"path": card["path"], "sha256": archive["sha256"]}],
            archive["sha256"], archive["bytes"], archive["format"])
        return self.wait(state["job_id"])

    def test_admin_retire_superseded_legacy_stage(self):
        from omm import admin_recovery
        from omm.service import OMM
        old, members = self.fixture.fixture(unknown=True)
        old_sha = engine.digest(engine.json_bytes(old))
        with self.assertRaises(engine.StopCleanup):
            self.fixture.run_large(old)
        stage = engine.stage_path(self.root, old_sha, self.scope)
        new = copy.deepcopy(old)
        extra = members["extra.json"]
        new["archives"][0]["known_extra_members"] = [
            {"path": "extra.json", "bytes": len(extra), "sha256": engine.digest(extra),
             "kind": "file", "mode": 0o644, "disposition": "keep", "keep": True}]
        self.assertEqual(self.fixture.run_large(new)["status"], "completed")
        def parts(manifest):
            raw = gzip.compress(jobs._bytes(self.plan(self.batch(manifest))), mtime=0)
            receipt, _ = self.fixture.upload(raw, "Invented plan")
            return [{"path": receipt["path"], "sha256": receipt["sha256"]}]
        old_parts, new_parts = parts(old), parts(new)
        omm = OMM(self.root)
        def call(sha=None, dry=True):
            return admin_recovery.retire_superseded(omm, self.scope, old_parts, "archive",
                                                    new_parts, "archive", sha, dry)
        preview = call()
        self.assertEqual(preview["status"], "eligible")
        self.assertTrue(stage.exists())
        with self.assertRaises(ValueError):
            call("0"*64, False)
        self.assertTrue(stage.exists())
        self.assertEqual(call(preview["stage_sha256"], False)["status"], "retired")
        self.assertFalse(stage.exists())
        self.assertEqual(call()["status"], "already_absent")
        self.assertEqual(self.fixture.run_large(new)["status"], "already_completed")

    def test_prepare_apply_repeat_preserves_core_and_counts_once(self):
        manifest, _ = self.fixture.fixture()
        ready = self.prepare(self.plan(self.batch(manifest)))
        self.assertEqual(ready["status"], "ready", ready)
        self.fixture.assert_originals_intact(manifest)
        final = self.apply(ready)
        self.assertEqual(final["status"], "completed", final)
        self.assertFalse(final["transaction_pending"])
        self.assertEqual(final["accounting"]["batches_completed_since_validation"], 1)
        self.assertEqual(final["accounting"]["logical_net_reduction"], final["results"]["archive"]["logical_net_reduction"])
        again = self.apply(final)
        self.assertEqual(again["accounting"], final["accounting"])
        self.assertEqual(again["revision"], final["revision"])
        self.assertTrue(all(not (self.root / item["path"]).exists() for item in manifest["files"]))
        jobs.guard_sync(self.root)

    def test_existing_receipt_is_adopted_without_recounting(self):
        manifest, _ = self.fixture.fixture()
        self.fixture.run_large(manifest)
        ready = self.prepare(self.plan(self.batch(manifest)))
        self.assertEqual(ready["validation"]["batches"]["archive"], "already_completed")
        final = self.apply(ready)
        self.assertEqual(final["accounting"]["already_completed_at_validation"], 1)
        self.assertEqual(final["accounting"]["logical_net_reduction"], 0)

    def test_input_identity_and_installed_engine_are_mandatory(self):
        manifest, _ = self.fixture.fixture()
        plan = self.plan(self.batch(manifest))
        for change in ("engine", "code", "hash"):
            candidate = copy.deepcopy(plan)
            if change == "engine":
                candidate["batches"][0]["engine"] = "uploaded-python"
            elif change == "code":
                candidate["batches"][0]["script"] = "raise RuntimeError('never execute')"
            else:
                candidate["batches"][0]["manifest_sha256"] = "0" * 64
            with self.subTest(change=change), self.assertRaises(ValueError):
                jobs.validate_plan(candidate, self.scope)
        ready = self.prepare(plan)
        folder = jobs._folder(self.root, self.scope, ready["job_id"])
        candidate = copy.deepcopy(plan)
        candidate["batches"][0]["name"] = "changed"
        jobs._atomic(folder / "input.json", candidate)
        failed = self.apply(ready)
        self.assertEqual(failed["status"], "failed")
        self.fixture.assert_originals_intact(manifest)

    def test_failure_before_staging_does_not_disable_backup_forever(self):
        manifest, _ = self.fixture.fixture()
        guard = self.root / f"sources/{self.scope}/guard.md"
        guard.write_bytes(b"original")
        manifest["guards"] = [{"path": guard.relative_to(self.root).as_posix(),
                               "sha256": engine.digest(b"original"), "bytes": 8}]
        ready = self.prepare(self.plan(self.batch(manifest)))
        self.assertEqual(ready["status"], "ready", ready)
        guard.write_bytes(b"changed intentionally")
        failed = self.apply(ready)
        self.assertEqual(failed["status"], "failed", failed)
        self.assertEqual(failed["error"]["write_outcome"], "current_batch_unchanged_verified")
        self.assertFalse(failed["transaction_pending"])
        self.fixture.assert_originals_intact(manifest)
        jobs.guard_sync(self.root)

    def test_receipt_result_persistence_gap_recovers_accounting(self):
        manifest, _ = self.fixture.fixture()
        ready = self.prepare(self.plan(self.batch(manifest)))
        update, observed = jobs._update, {}
        def crash(folder, generation, **changes):
            result = changes.get("results", {}).get("archive", {})
            if result.get("status") == "completed" and not observed:
                observed.update(result)
                raise RuntimeError("Injected interruption after engine completion")
            return update(folder, generation, **changes)
        with patch.object(jobs, "_update", crash):
            failed = self.apply(ready)
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["transaction_pending"])
        with self.assertRaises(ValueError):
            jobs.guard_sync(self.root)
        jobs.resume_job(self.root, self.scope, ready["job_id"], ready["input_sha256"])
        final = self.wait(ready["job_id"])
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["accounting"]["logical_net_reduction"], observed["logical_net_reduction"])
        self.assertTrue(final["results"]["archive"]["accounting_recovered_from_verified_receipt"])

    def test_pause_survives_progress_and_stops_before_next_batch(self):
        copy_manifest, api = self.fixture.copy_fixture(apply_large=False)
        name, binding = next(iter(api["dependency_manifests"].items()))
        plan = self.plan(self.batch(binding["manifest"], name, script_sha=binding["script_sha256"]),
                         self.batch(copy_manifest, "copies", "copies-v2"))
        ready = self.prepare(plan)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original_api = engine.native_api
        def api_with_wait(progress=None):
            native = original_api(progress=progress)
            original_event = native.get("event")
            def event(name, detail):
                if original_event:
                    original_event(name, detail)
                if name == "journal_ready":
                    entered.set()
                    if not release.wait(10):
                        raise RuntimeError("Fixture release missing")
            return {**native, "event": event}
        with patch.object(engine, "native_api", api_with_wait):
            jobs.apply_curation(self.root, self.scope, ready["job_id"], ready["plan_sha256"])
            self.assertTrue(entered.wait(10))
            before = jobs.get_job(self.root, self.scope, ready["job_id"])
            folder = jobs._folder(self.root, self.scope, ready["job_id"])
            jobs._update(folder, before["generation"], progress={"event": "synthetic-next-progress"})
            changed = jobs.get_job(self.root, self.scope, ready["job_id"])
            self.assertNotEqual(before["state_sha256"], changed["state_sha256"])
            self.assertEqual(before["control_sha256"], changed["control_sha256"])
            jobs.pause_job(self.root, self.scope, ready["job_id"], before["control_sha256"])
            release.set()
            paused = self.wait(ready["job_id"])
        self.assertEqual(paused["status"], "paused", paused)
        self.assertNotIn("copies", paused["results"])
        self.assertTrue(all((self.root / item["path"]).exists() for item in copy_manifest["items"]))
        jobs.guard_sync(self.root)
        jobs.resume_job(self.root, self.scope, ready["job_id"], ready["input_sha256"])
        final = self.wait(ready["job_id"])
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["accounting"]["batches_completed_since_validation"], 2)
        with self.assertRaises(ValueError):
            jobs.pause_job(self.root, self.scope, ready["job_id"], before["control_sha256"])

    def test_inspection_and_member_results_reject_changed_bytes(self):
        manifest, members = self.fixture.fixture()
        inspected = self.inspect(manifest)
        self.assertEqual(inspected["status"], "completed", inspected)
        page = jobs.get_job(self.root, self.scope, inspected["job_id"], members_limit=1)["members"]
        member = page["items"][0]
        state = jobs.read_archive_member(self.root, self.scope, inspected["job_id"], member["index"], member["sha256"])
        result = self.wait(state["job_id"])
        self.assertEqual(result["status"], "completed", result)
        delivered = jobs.get_job(self.root, self.scope, state["job_id"], include_result=True)["member"]
        self.assertEqual(base64.b64decode(delivered["content_base64"]), members[member["path"]])
        result_path = jobs._folder(self.root, self.scope, state["job_id"]) / "result.json"
        changed = jobs._json(result_path)
        changed["content_base64"] = "Y2hhbmdlZA=="
        jobs._atomic(result_path, changed)
        with self.assertRaisesRegex(ValueError, "mudou"):
            jobs.get_job(self.root, self.scope, state["job_id"], include_result=True)
        inspection_path = jobs._folder(self.root, self.scope, inspected["job_id"]) / "inspection/inspection.json"
        summary = json.loads(inspection_path.read_bytes())
        summary["archive_sha256"] = "0" * 64
        inspection_path.write_bytes(json.dumps(summary, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode() + b"\n")
        with self.assertRaises(OMMError):
            jobs.get_job(self.root, self.scope, inspected["job_id"], members_limit=1)

    def test_source_reader_waits_for_staged_file_to_return(self):
        path = self.root / f"sources/{self.scope}/text.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Original\n")
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        output = []
        self.addCleanup(release.set)
        def transaction():
            with data_lock(self.root):
                held = path.with_suffix(".temporary")
                path.rename(held)
                entered.set()
                release.wait(10)
                held.rename(path)
        def reader():
            try:
                output.append(read_source_batch(self.root, [{"path": path.relative_to(self.root).as_posix()}]))
            finally:
                finished.set()
        writer = threading.Thread(target=transaction)
        writer.start()
        self.assertTrue(entered.wait(10))
        reading = threading.Thread(target=reader)
        reading.start()
        self.assertFalse(finished.wait(0.05))
        release.set()
        writer.join(10)
        reading.join(10)
        self.assertEqual(output[0]["items"][0]["content"], "# Original\n")

    def test_missing_job_reads_and_pause_do_not_create_a_ghost_operation(self):
        folder = jobs._folder(self.root, self.scope, "0" * 64)
        for action in (lambda: jobs.get_job(self.root, self.scope, "0" * 64),
                       lambda: jobs.pause_job(self.root, self.scope, "0" * 64, "1" * 64)):
            with self.assertRaises(FileNotFoundError):
                action()
            self.assertFalse(folder.exists())
        self.assertEqual(jobs.list_jobs(self.root, self.scope)["items"], [])
        jobs.guard_sync(self.root)

    def test_reserved_partial_state_is_recovered_only_by_an_authorized_write(self):
        manifest, _ = self.fixture.fixture()
        ready = self.prepare(self.plan(self.batch(manifest)))
        folder = jobs._folder(self.root, self.scope, ready["job_id"])
        pending = folder / ".state.json.pending"
        pending.write_bytes(b'{"unfinished":')
        snapshot = jobs.get_job(self.root, self.scope, ready["job_id"])
        self.assertEqual(snapshot["state_sha256"], ready["state_sha256"])
        self.assertTrue(pending.exists())
        jobs.pause_job(self.root, self.scope, ready["job_id"], ready["control_sha256"])
        self.assertFalse(pending.exists())
        self.fixture.assert_originals_intact(manifest)
        unknown = folder / ".user-notes"
        unknown.write_bytes(b"Do not remove an unknown file")
        pending.write_bytes(b"another incomplete generated draft")
        original_input = (folder / "input.json").read_bytes()
        (folder / "input.json").write_bytes(b"corrupt")
        current = jobs.get_job(self.root, self.scope, ready["job_id"])
        with self.assertRaises(ValueError):
            jobs.pause_job(self.root, self.scope, ready["job_id"], current["control_sha256"])
        self.assertTrue(pending.exists())
        self.assertEqual(unknown.read_bytes(), b"Do not remove an unknown file")
        (folder / "input.json").write_bytes(original_input)

    def test_partial_initial_input_is_reproducible_by_the_same_plan(self):
        manifest, _ = self.fixture.fixture()
        plan, identity = jobs.validate_plan(self.plan(self.batch(manifest)), self.scope)
        job_id = jobs._sha(jobs._bytes({"operation": "curation", "scope": self.scope, "identity": identity}))
        folder = jobs._folder(self.root, self.scope, job_id)
        folder.mkdir(parents=True)
        (folder / ".input.json.pending").write_bytes(b"part of an interrupted generated input")
        actual = jobs._create(self.root, self.scope, "curation", plan, identity)
        self.assertEqual(actual, job_id)
        self.assertFalse((folder / ".input.json.pending").exists())
        self.assertEqual(jobs._json(folder / "input.json", jobs.MAX_PLAN_BYTES), plan)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "MCP SDK required")
    def test_real_mcp_sdk_can_manage_without_terminal(self):
        from omm.mcp_server import build_server
        manifest, _ = self.fixture.fixture()
        plan = self.plan(self.batch(manifest))
        raw = gzip.compress(jobs._bytes(plan), mtime=0)
        async def run():
            server, _ = build_server(self.root)
            schemas = {tool.name: tool.input_schema for tool in await server.list_tools()}
            expected = {"storage_report", "list_artifacts", "inspect_artifact_archive", "read_archive_member",
                        "verify_archive_members", "admin_list_legacy_residues", "admin_quarantine_legacy_cache",
                        "admin_read_quarantined_cache",
                        "prepare_artifact_curation", "apply_artifact_curation", "get_maintenance_job",
                        "list_maintenance_jobs", "pause_maintenance_job", "resume_maintenance_job"}
            self.assertTrue(expected <= schemas.keys())
            self.assertIn("expected_control_sha256", schemas["pause_maintenance_job"]["required"])
            async def call(name, **arguments):
                response = await server.call_tool(name, arguments)
                return json.loads(response.content[0].text)
            uploaded = await call("upload_artifact", scope=self.scope, content_base64=base64.b64encode(raw).decode(),
                sha256=hashlib.sha256(raw).hexdigest(), title="Invented plan", description="Data only", origin="SDK test")
            prepared = await call("prepare_artifact_curation", scope=self.scope,
                plan_parts=[{"path": uploaded["path"], "sha256": uploaded["sha256"]}])
            ready = await asyncio.to_thread(self.wait, prepared["job_id"])
            self.assertEqual(ready["status"], "ready", ready)
            await call("apply_artifact_curation", scope=self.scope, job_id=ready["job_id"], expected_plan_sha256=ready["plan_sha256"])
            await asyncio.to_thread(self.wait, ready["job_id"])
            final = await call("get_maintenance_job", scope=self.scope, job_id=ready["job_id"])
            self.assertEqual(final["status"], "completed", final)
            listing = await call("list_maintenance_jobs", scope=self.scope)
            self.assertEqual(listing["items"][0]["job_id"], ready["job_id"])
            inventory = await call("list_artifacts", scope=self.scope)
            self.assertTrue(inventory["items"])
            report = await call("storage_report", scope=self.scope)
            self.assertEqual(report["scope"], self.scope)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
