import base64
import gzip
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
import warnings
import zipfile
from unittest.mock import patch

from omm import artifacts, artifact_inventory as inventory
from omm.errors import OMMError


class ArtifactInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "data"
        self.root.mkdir()
        self.counter = 0

    def upload(self, raw, scope="demo", title="Fixture"):
        return artifacts.upload_artifact(self.root, scope, base64.b64encode(raw).decode(),
                                         hashlib.sha256(raw).hexdigest(), title,
                                         "Synthetic fixture for archive management.", "unittest")

    def archive(self, format="tar.gz", payload=b"first payload", rich=True):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
            directory = tarfile.TarInfo("folder")
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            for name, data in (("/old/location.bin", payload), ("../duplicate.txt", b"first"),
                               ("../duplicate.txt", b"second")):
                member = tarfile.TarInfo(name)
                member.mode, member.size = 0o640, len(data)
                archive.addfile(member, io.BytesIO(data))
            if rich:
                link = tarfile.TarInfo("never-follow")
                link.type, link.linkname = tarfile.SYMTYPE, "/outside/private"
                archive.addfile(link)
                long = tarfile.TarInfo("long/" + "á" * 200)
                long.size = 4
                archive.addfile(long, io.BytesIO(b"long"))
        raw = stream.getvalue()
        return gzip.compress(raw, mtime=0) if format == "tar.gz" else lzma.compress(raw) if format == "tar.xz" else raw

    def request(self, raw, format="tar.gz", scope="demo", part_size=97):
        parts = []
        for index, position in enumerate(range(0, len(raw), part_size)):
            item = self.upload(raw[position:position + part_size], scope, f"Part {self.counter}-{index}")
            parts.append({"path": item["path"], "sha256": item["sha256"],
                          "descriptor_sha256": hashlib.sha256((self.root / item["path"]).read_bytes()).hexdigest()})
        self.counter += 1
        return {"scope": scope, "parts": parts, "archive_sha256": hashlib.sha256(raw).hexdigest(),
                "archive_bytes": len(raw), "format": format}

    def output(self, name="job"):
        return self.root / "sources/demo/artifacts/.omm-maintenance" / name / "inspection"

    def inspect(self, request, name="job", **kwargs):
        return inventory.inspect_archive(self.root, **request, output_dir=self.output(name), **kwargs)

    def blob(self, part):
        return (self.root / part["path"]).parent / (part["sha256"] + ".blob")

    @staticmethod
    def zip_archive(items, method=zipfile.ZIP_DEFLATED):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=method) as archive:
            for name, content in items:
                archive.writestr(name, content)
        return stream.getvalue()

    def test_zip_verified_pagination_member_read_and_batch_comparison(self):
        raw = self.zip_archive([("folder/", b""), ("folder/name.txt", b"hello"), ("other", b"abc")])
        request = self.request(raw, "zip")
        result = self.inspect(request)
        digest = hashlib.sha256(b"hello").hexdigest()
        page = inventory.read_inspection_members(self.output(), 1, 1)
        self.assertEqual(page["items"][0]["sha256"], digest)
        self.assertEqual(page["next_offset"], 2)
        got = inventory.read_archive_member(self.root, **request, member_index=1, expected_member_sha256=digest,
                                            offset=1, max_bytes=2)
        self.assertEqual(base64.b64decode(got["content_base64"]), b"el")
        results = inventory.verify_inspection_members(self.root, "demo", self.output(), result["inspection_sha256"],
            [{"index": 1, "sha256": digest}, {"index": 2, "sha256": digest},
             {"index": 0, "sha256": digest}, {"index": 3, "sha256": digest}])
        self.assertEqual([row["status"] for row in results["items"]], ["matched", "mismatch", "not_regular", "not_found"])
        self.assertFalse(results["archive_reread"])

    def test_zip_rejects_paths_duplicates_integrity_errors_and_unsupported_features(self):
        stored = self.zip_archive([("member", b"original")], zipfile.ZIP_STORED)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate = self.zip_archive([("x", b"a"), ("x", b"b")])
        fake_zip64 = bytearray(stored)
        end = fake_zip64.rindex(b"PK\x05\x06")
        fake_zip64[end + 8:end + 12] = b"\xff" * 4
        for i, (raw, code, limits) in enumerate((
                (self.zip_archive([("../x", b"a")]), "UNSAFE_PATH", None),
                (duplicate, "INVALID_ARCHIVE", None),
                (stored.replace(b"original", b"modified"), "INVALID_ARCHIVE", None),
                (bytes(fake_zip64), "UNSUPPORTED_ARCHIVE", None),
                (stored, "RESOURCE_LIMIT", {"decompressed_bytes": 3}))):
            with self.subTest(code=code), self.assertRaises(OMMError) as error:
                self.inspect(self.request(raw, "zip"), str(i), limits=limits)
            self.assertEqual(error.exception.code, code)

    def test_artifact_filter_keeps_same_blob_descriptions_and_binds_cursor(self):
        first = self.upload(b"matching", title="Original")
        self.upload(b"matching", title="Identical copy")
        self.upload(b"another object", title="Other")
        page = inventory.list_artifacts(self.root, "demo", limit=1, sha256=first["sha256"], min_bytes=8, max_bytes=8)
        following = inventory.list_artifacts(self.root, "demo", page["next_cursor"], 1,
                                             sha256=first["sha256"], min_bytes=8, max_bytes=8)
        self.assertNotEqual(page["items"][0]["path"], following["items"][0]["path"])
        self.assertIsNone(following["next_cursor"])
        with self.assertRaises(OMMError):
            inventory.list_artifacts(self.root, "demo", page["next_cursor"], sha256=first["sha256"])

    def test_storage_reports_canonical_files_and_no_git_or_followed_links(self):
        for area, value in (("memory", b"memory"), ("skills", b"skill"), ("sources/demo", b"source")):
            folder = self.root / area
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "a").write_bytes(value)
        (self.root / "sources/loose.txt").write_bytes(b"loose")
        hidden = self.root / "sources/demo/.git"
        hidden.mkdir()
        (hidden / "never-read").write_bytes(b"x" * 10000)
        os.link(self.root / "memory/a", self.root / "memory/alias")
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "large").write_bytes(b"x" * 10000)
        (self.root / "sources/demo/link").symlink_to(outside, target_is_directory=True)
        result = inventory.storage_report(self.root)
        self.assertEqual(result["totals"]["logical_bytes"], 6 + 6 + 5 + 6 + 5)
        self.assertEqual(result["totals"]["files"], 5)
        self.assertEqual(result["totals"]["hardlink_aliases"], 1)
        self.assertEqual(result["totals"]["symlinks_skipped"], 1)
        self.assertFalse(result["physical_space_freed_measured"])
        self.assertFalse(result["git_history_inspected"])
        scoped = inventory.storage_report(self.root, "demo")
        self.assertEqual(scoped["totals"]["logical_bytes"], 6)
        self.assertEqual([a["area"] for a in scoped["areas"]], ["sources"])

    def test_listing_is_paginated_and_does_not_hash_or_open_payloads(self):
        one, two = self.upload(b"first"), self.upload(b"second", title="Another")
        self.blob(one).write_bytes(b"wrong")  # Same size; listing must not claim verification.
        original = inventory._open_regular
        def metadata_only(path, *args):
            self.assertTrue(str(path).endswith(".artifact.md"))
            return original(path, *args)
        with patch.object(inventory, "_open_regular", side_effect=metadata_only):
            first = inventory.list_artifacts(self.root, "demo", limit=1)
            second = inventory.list_artifacts(self.root, "demo", first["next_cursor"], limit=1)
        items = first["items"] + second["items"]
        self.assertEqual({x["path"] for x in items}, {one["path"], two["path"]})
        self.assertTrue(all(x["blob_status"] == "present_unverified" for x in items))
        self.assertTrue(all(not x["blob_hash_verified"] for x in items))
        with self.assertRaises(OMMError):
            inventory.list_artifacts(self.root, "different", first["next_cursor"])
        self.blob(one).unlink()
        self.assertIn("missing", {x["blob_status"] for x in inventory.list_artifacts(self.root, "demo")["items"]})
        self.blob(one).symlink_to(self.blob(two))
        linked = next(x for x in inventory.list_artifacts(self.root, "demo")["items"] if x["path"] == one["path"])
        self.assertEqual(linked["descriptor_status"], "valid")
        self.assertEqual(linked["blob_status"], "unsafe_type_or_link")

    def test_invalid_descriptor_is_visible_in_listing(self):
        folder = self.root / "sources/demo/artifacts"
        folder.mkdir(parents=True)
        (folder / "bad.artifact.md").write_text("invalid")
        result = inventory.list_artifacts(self.root, "demo")
        self.assertEqual(result["items"][0]["descriptor_status"], "unavailable_or_invalid")

    def test_all_three_formats_keep_names_as_metadata_and_hash_every_file(self):
        for format in ("tar", "tar.gz", "tar.xz"):
            with self.subTest(format=format):
                request = self.request(self.archive(format), format)
                events = []
                summary = self.inspect(request, format, progress=lambda event, detail: events.append((event, detail)))
                self.assertTrue(summary["archive_verified"])
                self.assertEqual(summary["members"], 6)
                self.assertEqual(summary["parts_verified"], len(request["parts"]))
                page = inventory.read_inspection_members(self.output(format), 0, 200,
                                                         expected_inspection_sha256=summary["inspection_sha256"])
                rows = page["items"]
                self.assertEqual(rows[1]["path"], "/old/location.bin")
                self.assertEqual(rows[1]["sha256"], hashlib.sha256(b"first payload").hexdigest())
                self.assertEqual(rows[1]["mode"], 0o640)
                self.assertEqual(rows[2]["path"], rows[3]["path"])
                self.assertNotEqual(rows[2]["sha256"], rows[3]["sha256"])
                self.assertEqual(rows[4]["kind"], "symlink")
                self.assertIsNone(rows[4]["sha256"])
                self.assertTrue(rows[5]["pax_headers"])
                self.assertFalse((self.root / "old").exists())
                self.assertTrue(events)

    def test_member_read_binds_ordinal_hash_and_returns_a_bounded_window(self):
        request = self.request(self.archive())
        self.inspect(request)
        result = inventory.read_member(self.root, "demo", request, self.output(), 3,
                                       hashlib.sha256(b"second").hexdigest(), offset=1, max_bytes=3)
        self.assertEqual(base64.b64decode(result["content_base64"]), b"eco")
        self.assertEqual(result["next_offset"], 4)
        self.assertEqual(result["chunk_sha256"], hashlib.sha256(b"eco").hexdigest())
        with self.assertRaises(OMMError):
            inventory.read_member(self.root, "demo", request, self.output(), 4, "0" * 64)
        with self.assertRaises(OMMError):
            inventory.read_member(self.root, "demo", request, self.output(), 3, hashlib.sha256(b"first").hexdigest())
        changed = {**request, "archive_sha256": "0" * 64}
        with self.assertRaises(OMMError):
            inventory.read_member(self.root, "demo", changed, self.output(), 3, hashlib.sha256(b"second").hexdigest())

    def test_parts_and_whole_archive_hash_are_both_verified(self):
        request = self.request(self.archive())
        blob = self.blob(request["parts"][0])
        raw = blob.read_bytes()
        blob.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        with self.assertRaises(OMMError):
            self.inspect(request)
        self.assertFalse((self.output() / "inspection.json").exists())
        blob.write_bytes(raw)
        bad = {**request, "archive_sha256": "0" * 64}
        with self.assertRaises(OMMError):
            self.inspect(bad, "wrong-whole")
        # The whole-archive hash is deliberately updated, but the immutable
        # part identity is not. A whole-hash-only reader would miss this.
        raw_tar = self.archive("tar")
        plain = self.request(raw_tar, "tar", part_size=len(raw_tar))
        altered = raw_tar.replace(b"first payload", b"other payload", 1)
        self.assertEqual(len(altered), len(raw_tar))
        self.blob(plain["parts"][0]).write_bytes(altered)
        plain["archive_sha256"] = hashlib.sha256(altered).hexdigest()
        with self.assertRaises(OMMError) as caught:
            self.inspect(plain, "part-identity")
        self.assertEqual(caught.exception.code, "INTEGRITY_ERROR")

    def test_truncated_compression_and_nonzero_tar_tail_are_rejected(self):
        for format in ("tar.gz", "tar.xz"):
            with self.subTest(format=format):
                request = self.request(self.archive(format)[:-5], format)
                with self.assertRaises(OMMError):
                    self.inspect(request, format)
        request = self.request(self.archive("tar") + b"hidden" + b"\0" * 506, "tar")
        with self.assertRaises(OMMError):
            self.inspect(request, "tail")

    def test_resource_limits_precede_any_complete_result(self):
        for name, limits in (("expanded", {"decompressed_bytes": 1024}),
                             ("members", {"members": 2}),
                             ("pax", {"tar_metadata_bytes": 32}),
                             ("manifest", {"manifest_bytes": 100})):
            request = self.request(self.archive())
            with self.subTest(name=name), self.assertRaises(OMMError) as caught:
                self.inspect(request, name, limits=limits)
            self.assertEqual(caught.exception.code, "RESOURCE_LIMIT")
            self.assertFalse((self.output(name) / "inspection.json").exists())
        request = self.request(self.archive("tar.xz"), "tar.xz")
        with self.assertRaises(OMMError) as caught:
            self.inspect(request, "xz-memory", limits={"xz_memory_bytes": 1024})
        self.assertEqual(caught.exception.code, "RESOURCE_LIMIT")

    def test_wrong_descriptor_scope_and_links_are_rejected(self):
        request = self.request(self.archive())
        cases = [dict(request, scope="other"),
                 dict(request, parts=[{**request["parts"][0], "descriptor_sha256": "0" * 64}, *request["parts"][1:]])]
        for i, case in enumerate(cases):
            with self.subTest(i=i), self.assertRaises(OMMError):
                self.inspect(case, f"wrong{i}")
        blob = self.blob(request["parts"][0])
        outside = self.root.parent / "outside-blob"
        blob.rename(outside)
        blob.symlink_to(outside)
        with self.assertRaises(OMMError):
            self.inspect(request, "symlink")
        blob.unlink()
        os.link(outside, blob)
        with self.assertRaises(OMMError):
            self.inspect(request, "hardlink")

    def test_completed_inspection_reuses_exact_result_without_source_payloads(self):
        request = self.request(self.archive())
        first = self.inspect(request)
        for part in request["parts"]:
            self.blob(part).unlink(missing_ok=True)
        second = self.inspect(request)
        self.assertEqual(first["inspection_sha256"], second["inspection_sha256"])
        self.assertTrue(second["reused_verified_result"])
        self.assertFalse(second["verification_performed_this_invocation"])
        with self.assertRaises(OMMError):
            self.inspect({**request, "archive_sha256": "0" * 64})

    def test_recovery_between_publication_renames_preserves_verified_output(self):
        request = self.request(self.archive())
        replace = os.replace
        def interrupted(source, target):
            if Path(target).name == "inspection.json":
                raise RuntimeError("fixture interruption")
            return replace(source, target)
        with patch.object(inventory.os, "replace", side_effect=interrupted), self.assertRaises(RuntimeError):
            self.inspect(request)
        self.assertTrue((self.output() / "members.jsonl").is_file())
        self.assertTrue((self.output() / "inspection.pending").is_file())
        for part in request["parts"]:
            self.blob(part).unlink(missing_ok=True)
        result = self.inspect(request)
        self.assertTrue(result["reused_verified_result"])
        self.assertTrue((self.output() / "inspection.json").is_file())

    def test_incomplete_owned_output_can_restart_but_unknown_files_block(self):
        request = self.request(self.archive())
        def interrupted(*args, **kwargs):
            raise RuntimeError("fixture interruption")
        with patch.object(inventory, "_walk_archive", side_effect=interrupted), self.assertRaises(RuntimeError):
            self.inspect(request)
        (self.output() / "members.pending").write_bytes(b"partial")
        result = self.inspect(request)
        self.assertTrue(result["verification_performed_this_invocation"])
        unknown = self.output() / "operator-notes"
        unknown.write_text("preserve")
        with self.assertRaises(OMMError):
            self.inspect(request)
        self.assertEqual(unknown.read_text(), "preserve")

    def test_result_pagination_checks_full_inventory_identity(self):
        request = self.request(self.archive())
        summary = self.inspect(request)
        first = inventory.read_inspection_members(self.output(), 0, 2)
        second = inventory.read_inspection_members(self.output(), first["next_offset"], 2)
        self.assertEqual([x["index"] for x in first["items"] + second["items"]], [0, 1, 2, 3])
        path = self.output() / "members.jsonl"
        path.write_bytes(path.read_bytes() + b"{}\n")
        with self.assertRaises(OMMError):
            inventory.read_inspection_members(self.output(), 0, 1, expected_inspection_sha256=summary["inspection_sha256"])

    def test_output_cannot_escape_managed_job_tree(self):
        request = self.request(self.archive())
        for target in (self.root / "random", self.root.parent / "outside"):
            with self.subTest(target=target), self.assertRaises(OMMError):
                inventory.inspect_archive(self.root, **request, output_dir=target)
        managed = self.root / "sources/demo/artifacts/.omm-maintenance"
        managed.mkdir()
        (managed / "job").symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(OMMError):
            self.inspect(request)


if __name__ == "__main__":
    unittest.main()
