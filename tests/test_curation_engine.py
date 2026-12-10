"""Native curation transactions use invented fixtures and installed code only."""
from __future__ import annotations

import ast
import base64
import copy
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from omm import artifacts, image_evidence, curation_copies as copies, curation_engine as engine
from omm.service import OMM


class CurationEngineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "data"
        env = patch.dict(os.environ, {"OMM_SEMANTIC_ENABLED": "false", "OMM_ARTIFACT_SCOPE_QUOTA_MIB": "0"})
        env.start()
        self.addCleanup(env.stop)
        OMM(self.root).init()
        self.scope = "example-project"
        self.api = engine.native_api()

    def upload(self, raw, title="Synthetic input"):
        result = artifacts.upload_artifact(
            self.root, self.scope, base64.b64encode(raw).decode(), engine.digest(raw),
            title, "Invented test data", "unit test")
        card_path = result["path"]
        blob_path = f"sources/{self.scope}/artifacts/{result['sha256']}.blob"
        card = (self.root / card_path).read_bytes()
        return result, [
            {"path": card_path, "sha256": engine.digest(card), "bytes": len(card), "kind": "descriptor"},
            {"path": blob_path, "sha256": result["sha256"], "bytes": len(raw), "kind": "payload"},
        ]

    def fixture(self, unknown=False, extra_members=None, closure_name="example.md"):
        members = {"src/program.c": b"int value(void) { return 7; } // " + self.scope.encode() + b"\n",
                   "saves/example.dat": b"unique-user-save\x00\x01" + self.scope.encode(),
                   "build/obsolete.bin": self.scope.encode() + b"generated-legacy-binary" * 100}
        members.update(extra_members or {})
        if unknown:
            members["extra.json"] = b'{"invented":true}\n'
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, raw in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(raw))
        raw = stream.getvalue()
        _, files = self.upload(raw)
        closure = f"sources/{self.scope}/curation/{closure_name}"
        body = b"# Historical case\nKeep exact source and save; retire the old generated program.\n"
        (self.root / closure).parent.mkdir(parents=True, exist_ok=True)
        (self.root / closure).write_bytes(body)
        declared = [
            {"path": name, "bytes": len(content), "sha256": engine.digest(content),
             "kind": "file", "mode": 0o644,
             "disposition": "retire" if name.startswith("build/") else "keep"}
            for name, content in members.items() if not (unknown and name == "extra.json")
        ]
        manifest = {"schema": "omm-large-retirement-v1", "scope": self.scope,
                    "batch_id": "invented-case", "files": files,
                    "closure": {"path": closure, "bytes": len(body), "sha256": engine.digest(body)},
                    "archives": [{"sha256": engine.digest(raw), "bytes": len(raw), "format": "tar",
                                  "parts": [{k: files[1][k] for k in ("path", "bytes", "sha256")}],
                                  "members": declared,
                                  "keep_members": [x for x in declared if x["disposition"] == "keep"]}]}
        return manifest, members

    def run_large(self, manifest, apply=True, api=None):
        return engine.run_cleanup(self.root, manifest, engine.digest(engine.json_bytes(manifest)), api or self.api, apply)

    def assert_originals_intact(self, manifest):
        for item in manifest["files"]:
            self.assertEqual(engine.digest((self.root / item["path"]).read_bytes()), item["sha256"])
        self.assertEqual(engine.digest((self.root / manifest["closure"]["path"]).read_bytes()),
                         manifest["closure"]["sha256"])

    def test_native_simulation_apply_repeat_and_exact_preservation(self):
        manifest, members = self.fixture()
        self.assertEqual(self.run_large(manifest, False)["status"], "simulation_ok")
        self.assert_originals_intact(manifest)
        result = self.run_large(manifest)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["scope"], self.scope)
        self.assertEqual(self.run_large(manifest)["status"], "already_completed")
        normalized = engine.normalize_manifest(manifest)
        sha = engine.digest(engine.json_bytes(manifest))
        raw = (self.root / manifest["closure"]["path"]).read_bytes()
        _, _, receipt = engine.parse_completed_receipt(raw, normalized, sha)
        core = engine.verify_published_core(self.root, receipt["core"], receipt["core_parts"], self.api)
        self.assertEqual({x["sha256"] for x in core["objects"]},
                         {engine.digest(v) for k, v in members.items() if not k.startswith("build/")})
        self.assertFalse(engine.stage_path(self.root, sha, self.scope).exists())
        self.assertTrue(all(not (self.root / x["path"]).exists() for x in manifest["files"]))

    def test_manifest_identity_dispositions_and_unaccounted_blob_are_required(self):
        manifest, _ = self.fixture()
        with self.assertRaises(engine.StopCleanup):
            engine.run_cleanup(self.root, manifest, "0" * 64, self.api, True)
        for change in ("missing", "inconsistent", "extra_blob"):
            candidate = copy.deepcopy(manifest)
            if change == "missing":
                del candidate["archives"][0]["members"][0]["disposition"]
            elif change == "inconsistent":
                candidate["archives"][0]["members"][0]["disposition"] = "retire"
            else:
                _, files = self.upload(b"unaccounted-original", "Unrelated original")
                candidate["files"].extend(files)
            with self.subTest(change=change), self.assertRaises(engine.StopCleanup):
                self.run_large(candidate)
            self.assert_originals_intact(manifest)

    def test_unknown_member_blocks_and_successor_preserves_old_journal(self):
        manifest, members = self.fixture(unknown=True)
        old_sha = engine.digest(engine.json_bytes(manifest))
        with self.assertRaisesRegex(engine.StopCleanup, "Membro TAR inesperado"):
            self.run_large(manifest)
        old_stage = engine.stage_path(self.root, old_sha, self.scope)
        previous = {str(p.relative_to(old_stage)): p.read_bytes() for p in old_stage.rglob("*") if p.is_file()}
        self.assert_originals_intact(manifest)
        extra = members["extra.json"]
        manifest["archives"][0]["known_extra_members"] = [
            {"path": "extra.json", "bytes": len(extra), "sha256": engine.digest(extra),
             "kind": "file", "mode": 0o644, "disposition": "keep", "keep": True}]
        self.assertEqual(self.run_large(manifest)["status"], "completed")
        self.assertEqual(previous, {str(p.relative_to(old_stage)): p.read_bytes()
                                   for p in old_stage.rglob("*") if p.is_file()})

    def test_scope_escape_and_server_configuration_are_rejected(self):
        manifest, _ = self.fixture()
        for path in (".git/config", "sources/other/artifacts/" + "a" * 64 + ".blob",
                     f"sources/{self.scope}/artifacts/../../secret"):
            candidate = copy.deepcopy(manifest)
            candidate["files"][1]["path"] = path
            with self.subTest(path=path), self.assertRaises(engine.StopCleanup):
                self.run_large(candidate)
        for scope in ("../other", "x/y", ".", "", None):
            candidate = copy.deepcopy(manifest)
            candidate["scope"] = scope
            with self.subTest(scope=scope), self.assertRaises(engine.StopCleanup):
                engine.prepare_manifest(candidate)
        manifest["guards"] = [{"path": ".git/config", "bytes": 0, "sha256": "0" * 64}]
        with self.assertRaises(engine.StopCleanup):
            self.run_large(manifest)

    def test_shared_consumer_requires_exact_current_identity(self):
        manifest, _ = self.fixture()
        path = "sources/shared/consumer.md"
        text = ("Historical reference: " + manifest["archives"][0]["sha256"]).encode()
        (self.root / path).parent.mkdir(parents=True)
        (self.root / path).write_bytes(text)
        with self.assertRaises(engine.StopCleanup) as stopped:
            self.run_large(manifest)
        self.assertEqual(stopped.exception.blockers[0]["path"], path)
        self.assert_originals_intact(manifest)
        manifest["allow_sources"] = {path: {"sha256": engine.digest(text), "bytes": len(text)}}
        def change_after_review(name, _detail):
            if name == "core_verified":
                (self.root / path).write_bytes(text + b" changed")
        with self.assertRaises(engine.StopCleanup):
            self.run_large(manifest, api={**self.api, "event": change_after_review})
        self.assert_originals_intact(manifest)

    def test_shared_native_blob_cannot_be_allowed_away(self):
        manifest, _ = self.fixture()
        raw = (self.root / manifest["files"][1]["path"]).read_bytes()
        shared, _ = self.upload(raw, "Another consumer")
        manifest["allow_sources"] = {shared["path"]: {
            "sha256": engine.digest((self.root / shared["path"]).read_bytes()),
            "bytes": (self.root / shared["path"]).stat().st_size}}
        with self.assertRaises(engine.StopCleanup) as stopped:
            self.run_large(manifest)
        self.assertTrue(any(x["reason"] == "shared_blob_outside_batch" for x in stopped.exception.blockers))
        self.assert_originals_intact(manifest)

    def test_changed_current_state_prevents_retirement(self):
        manifest, _ = self.fixture()
        state = {"scope": self.scope, "summary": "Original active work"}
        path = self.root / "memory/state.json"
        path.write_bytes(engine.json_bytes(state))
        manifest["state_guards"] = [{"kind": "state", "id": "state", "sha256": engine.digest(engine.json_bytes(state))}]
        def change_state(name, _detail):
            if name == "core_verified":
                path.write_bytes(engine.json_bytes({**state, "summary": "New active work"}))
        with self.assertRaisesRegex(engine.StopCleanup, "estado vigente"):
            self.run_large(manifest, api={**self.api, "event": change_state})
        self.assert_originals_intact(manifest)

    def test_resume_after_committed_receipt_and_partial_purge(self):
        for trigger in ("after_commit_write", "after_unlink"):
            with self.subTest(trigger=trigger):
                # Each scope is independent; no test fixture or receipt is reused.
                self.scope = "resume-" + trigger.replace("_", "-")
                manifest, _ = self.fixture()
                fired = False
                def interrupt(name, detail):
                    nonlocal fired
                    if name == trigger and not fired:
                        fired = True
                        raise RuntimeError("injected process interruption")
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    self.run_large(manifest, api={**self.api, "event": interrupt})
                self.assertTrue(fired)
                self.assertEqual(self.run_large(manifest)["status"], "completed")
                self.assertEqual(self.run_large(manifest)["status"], "already_completed")

    def test_corrupt_published_core_prevents_purge(self):
        manifest, _ = self.fixture()
        def corrupt(name, _detail):
            if name == "core_verified":
                sha = engine.digest(engine.json_bytes(manifest))
                journal = json.loads((engine.stage_path(self.root, sha, self.scope) / "journal.json").read_bytes())
                path = self.root / journal["core_receipts"][0]["blob_path"]
                path.write_bytes(b"broken")
        with self.assertRaises(Exception):
            self.run_large(manifest, api={**self.api, "event": corrupt})
        self.assert_originals_intact(manifest)

    def copy_fixture(self, apply_large=True, text=False, image=False, large_closure_name="example.md"):
        additions = {}
        if image:
            from PIL import Image
            buffer = io.BytesIO()
            Image.new("RGB", (3, 2), (18, 42, 73)).save(buffer, format="PNG")
            additions["capture/example.png"] = buffer.getvalue()
        manifest, members = self.fixture(extra_members=additions, closure_name=large_closure_name)
        if apply_large:
            self.run_large(manifest)
        body = b"# Consolidated copies\nExact recovery is held in the verified core.\n"
        closure = f"sources/{self.scope}/curation/copies.md"
        (self.root / closure).write_bytes(body)
        original = members["capture/example.png" if image else "src/program.c"]
        spec = {"name": "historical-batch.py", "sha256": engine.digest(b"legacy identity only")}
        binding = {spec["name"]: {"script_sha256": spec["sha256"], "manifest": manifest,
                                "manifest_sha256": engine.digest(engine.json_bytes(manifest))}}
        plan = {"schema": "omm-text-core-retirement-v2", "scope": self.scope,
                "batch_kind": "text_transport" if text else "native_exact_duplicates",
                "closure_path": closure, "closure_bytes": len(body), "closure_sha256": engine.digest(body),
                "replacement_markdown": body.decode(), "nucleus_script": spec, "other_batch_scripts": [],
                "required_objects": [{"sha256": engine.digest(original), "bytes": len(original)}],
                "guards": [], "state_guards": [], "original_archive_hashes": [],
                "allow_sources": {}, "allow_records": {}, "reference_tokens": []}
        if text:
            path = f"sources/{self.scope}/recovery/case/part-001.md"
            raw = b"# Transport\n" + base64.b64encode(original) + b"\n"
            (self.root / path).parent.mkdir(parents=True)
            (self.root / path).write_bytes(raw)
            plan["items"] = [{"path": path, "sha256": engine.digest(raw), "bytes": len(raw)}]
        else:
            if image:
                uploaded = image_evidence.import_image(self.root, self.scope, original,
                    {"title": "Synthetic image", "description": "Invented pixels", "origin": "unit test"})
                files = [{"path": path, "sha256": engine.digest((self.root / path).read_bytes()),
                          "bytes": (self.root / path).stat().st_size}
                         for path in (uploaded["path"], uploaded["original_path"])]
            else:
                _, files = self.upload(original, "Exact preserved copy")
            descriptor, payload = files
            plan["items"] = [{k: x[k] for k in ("path", "sha256", "bytes")} for x in files]
            plan["native_pairs"] = [{"kind": "image" if image else "artifact", "descriptor": descriptor["path"],
                                      "payload": payload["path"], "card_sha256": descriptor["sha256"],
                                      "card_bytes": descriptor["bytes"], "payload_sha256": payload["sha256"],
                                      "payload_bytes": payload["bytes"]}]
            plan["preserved_groups"] = [{"object_sha256": engine.digest(original), "bytes": len(original),
                                           "parts": [{"offset": 0, **{k: payload[k] for k in ("path", "sha256", "bytes")}}]}]
        return plan, copies.native_api(dependency_manifests=binding)

    def run_copy(self, manifest, api, apply=True):
        return copies.run_cleanup(self.root, manifest, engine.digest(engine.json_bytes(manifest)), api, apply)

    def test_native_copies_verify_data_dependencies_and_repeat(self):
        plan, api = self.copy_fixture()
        # A file that looks like executable input is deliberately ignored.
        (self.root / plan["nucleus_script"]["name"]).write_text("raise RuntimeError('must never execute')\n")
        self.assertEqual(self.run_copy(plan, api, False)["status"], "simulation_ok")
        self.assertEqual(self.run_copy(plan, api)["status"], "completed")
        self.assertEqual(self.run_copy(plan, api)["status"], "already_completed")
        self.assertTrue(all(not (self.root / item["path"]).exists() for item in plan["items"]))

    def test_native_image_copy_preserves_exact_original_in_core(self):
        plan, api = self.copy_fixture(image=True)
        self.assertEqual(self.run_copy(plan, api)["status"], "completed")
        self.assertEqual(self.run_copy(plan, api)["status"], "already_completed")
        self.assertTrue(all(not (self.root / item["path"]).exists() for item in plan["items"]))

    def test_generic_text_staging_matches_the_legacy_common_parent(self):
        common = f"sources/{self.scope}/recovery/invented-batch"
        minimal = {"scope": self.scope, "batch_kind": "text_transport",
                   "closure_path": common + "/first/MANIFEST.md",
                   "items": [{"path": common + "/" + case + "/part-001.md"}
                             for case in ("first", "second", "third")]}
        self.assertEqual(copies.stage_path(self.root, minimal, "a" * 64),
                         self.root / common / (".omm-copy-retire-" + "a" * 24))

    def test_text_copy_paths_remain_inside_scope(self):
        plan, api = self.copy_fixture(text=True)
        self.assertEqual(self.run_copy(plan, api)["status"], "completed")
        self.assertEqual(self.run_copy(plan, api)["status"], "already_completed")
        for path in (".git/config", "sources/another/part-001.md", f"sources/{self.scope}/.config.md"):
            changed = copy.deepcopy(plan)
            changed["items"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(engine.StopCleanup):
                copies.prepare_manifest(changed)

    def test_text_transport_rejects_general_markdown_and_ambiguous_directories(self):
        plan, api = self.copy_fixture(text=True)
        original = self.root / plan["items"][0]["path"]
        for suffix in ("case/source.md", "case space/part-001.md", "case%20space/part-001.md",
                       "case(unsafe)/part-001.md"):
            changed = copy.deepcopy(plan)
            relative = f"sources/{self.scope}/recovery/{suffix}"
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            original.rename(destination)
            changed["items"][0]["path"] = relative
            try:
                for apply in (False, True):
                    with self.subTest(suffix=suffix, apply=apply), self.assertRaises(engine.StopCleanup):
                        self.run_copy(changed, api, apply)
                    self.assertTrue(destination.is_file())
            finally:
                destination.rename(original)

    def test_relative_transport_links_resolve_the_selected_case(self):
        plan, api = self.copy_fixture(text=True)
        path = self.root / f"sources/{self.scope}/nested/consumer.md"
        path.parent.mkdir(parents=True)
        path.write_text("[Different case](../recovery/other/part-001.md)\n")
        self.assertEqual(self.run_copy(plan, api, False)["status"], "simulation_ok")
        for target in ("../recovery/case/part-001.md", "../recovery/case/part%2D001.md",
                       "../recovery%2Fcase/part-001.md", "../recovery/case/part\\-001.md",
                       "../recovery/case/part&#45;001.md"):
            path.write_text(f"[Current source]({target})\n")
            for apply in (False, True):
                with self.subTest(target=target, apply=apply), self.assertRaises(engine.StopCleanup) as stopped:
                    self.run_copy(plan, api, apply)
                self.assertTrue(any(b["reason"] == "new_or_changed_source_reference"
                                    for b in stopped.exception.blockers))
                self.assertTrue((self.root / plan["items"][0]["path"]).is_file())

    def test_copy_cannot_remove_dependency_closure_even_with_supported_basename(self):
        plan, api = self.copy_fixture(text=True, large_closure_name="part-999.md")
        binding = api["dependency_manifests"][plan["nucleus_script"]["name"]]
        closure = binding["manifest"]["closure"]["path"]
        raw = (self.root / closure).read_bytes()
        plan["items"].append({"path": closure, "sha256": engine.digest(raw), "bytes": len(raw)})
        # The path is in the supported transport naming domain. Its role as a
        # preservation closure must nevertheless block before any movement.
        copies.prepare_manifest(plan)
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaises(engine.StopCleanup) as stopped:
                self.run_copy(plan, api, apply)
            self.assertEqual(stopped.exception.blockers,
                             [{"reason": "preservation_closure_selected", "path": closure}])
            self.assertEqual((self.root / closure).read_bytes(), raw)
            self.assertTrue(all((self.root / item["path"]).is_file() for item in plan["items"]))

    def test_copy_protects_unreferenced_supplied_dependency_closures(self):
        plan, api = self.copy_fixture(text=True)
        second, _members = self.fixture(closure_name="part-998.md")
        second["batch_id"] = "second-preserved-case"
        # This extra binding is not in nucleus_script/other_batch_scripts.
        api["dependency_manifests"]["other-preserved.py"] = {
            "script_sha256": engine.digest(b"other identity"),
            "manifest_sha256": engine.digest(engine.json_bytes(second)), "manifest": second}
        closure = second["closure"]["path"]
        raw = (self.root / closure).read_bytes()
        plan["items"].append({"path": closure, "sha256": engine.digest(raw), "bytes": len(raw)})
        with self.assertRaises(engine.StopCleanup) as stopped:
            self.run_copy(plan, api)
        self.assertEqual(stopped.exception.blockers,
                         [{"reason": "preservation_closure_selected", "path": closure}])
        self.assertEqual((self.root / closure).read_bytes(), raw)

    def test_copy_dependency_missing_changed_or_incomplete_blocks(self):
        plan, api = self.copy_fixture(apply_large=False)
        self.assertEqual(self.run_copy(plan, api, False)["status"], "dependency_pending")
        with self.assertRaises(engine.StopCleanup):
            self.run_copy(plan, api)
        for mutation in ("missing", "identity", "manifest", "scope"):
            altered = {**api, "dependency_manifests": copy.deepcopy(api["dependency_manifests"])}
            binding = altered["dependency_manifests"][plan["nucleus_script"]["name"]]
            if mutation == "missing":
                altered.pop("dependency_manifests")
            elif mutation == "identity":
                binding["script_sha256"] = "0" * 64
            elif mutation == "manifest":
                binding["manifest"]["batch_id"] = "changed"
            else:
                binding["manifest"]["scope"] = "other-project"
            with self.subTest(mutation=mutation), self.assertRaises(engine.StopCleanup):
                self.run_copy(plan, altered)
        self.assertTrue(all((self.root / item["path"]).exists() for item in plan["items"]))

    def test_copy_resume_after_commit(self):
        plan, api = self.copy_fixture()
        def interrupt(name, _detail):
            if name == "after_commit":
                raise RuntimeError("injected interruption")
        with self.assertRaises(RuntimeError):
            self.run_copy(plan, {**api, "event": interrupt})
        self.assertEqual(self.run_copy(plan, api)["status"], "completed_after_resume")
        self.assertEqual(self.run_copy(plan, api)["status"], "already_completed")

    def test_installed_modules_have_no_dynamic_code_execution(self):
        forbidden = {"eval", "exec", "compile", "__import__"}
        for module in (engine, copies):
            tree = ast.parse(Path(module.__file__).read_text())
            calls = [node.func.id for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
            self.assertFalse(forbidden.intersection(calls))


if __name__ == "__main__":
    unittest.main()
