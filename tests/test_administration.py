import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from omm import administration as admin, admin_content
from omm.http_auth import BearerTokenMiddleware, request_role
from omm.models import MemoryRecord
from omm.service import OMM


class AdminTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.omm = OMM(self.root)
        self.omm.init()

    def test_catalog_cas(self):
        value = {"schema_version": 1, "projects": {"demo": {"display_name": "Demo"}}, "aliases": {}}
        current = admin.read_catalog(self.omm, "projects")
        preview = admin.write_catalog(self.omm, "projects", value, current["sha256"], True)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(admin.read_catalog(self.omm, "projects"), current)
        final = admin.write_catalog(self.omm, "projects", value, current["sha256"], False)
        self.assertEqual(admin.read_catalog(self.omm, "projects")["sha256"], final["sha256"])
        with self.assertRaises(ValueError):
            admin.write_catalog(self.omm, "projects", value, current["sha256"], False)
        value["aliases"] = {"a": "a"}
        with self.assertRaises(ValueError):
            admin.write_catalog(self.omm, "projects", value, final["sha256"], False)

    def test_memory_guard(self):
        r = MemoryRecord(kind="fact", title="demo", content="demo", source="demo", scope="demo")
        self.omm.remember(r)
        item = admin.list_memories(self.omm, "demo", None, None, 10)["items"][0]
        with self.assertRaises(ValueError):
            admin.delete_memory(self.omm, r.id, item["sha256"])
        self.omm.set_record_status(r.id, "retracted")
        with self.assertRaises(ValueError):
            admin.delete_memory(self.omm, r.id, item["sha256"])
        item = admin.list_memories(self.omm, "demo", "retracted", None, 10)["items"][0]
        self.assertTrue(admin.delete_memory(self.omm, r.id, item["sha256"])["deleted"])

    def test_source_restore_and_copy(self):
        self.omm.import_source("demo", "a.md", "# Original")
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args]).decode().strip()
        git("init")
        git("add", "sources")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "original")
        rev = git("rev-parse", "HEAD")
        path = "sources/demo/a.md"
        old = admin_content.restore_source(self.omm, path, rev, None, None, True)
        self.omm.replace_source(path, "# Changed", old["version_sha256"])
        preview = admin_content.restore_source(self.omm, path, rev, None, None, True)
        with self.assertRaises(ValueError):
            admin_content.restore_source(self.omm, path, rev, old["version_sha256"], old["version_sha256"], False)
        result = admin_content.restore_source(self.omm, path, rev, preview["before_sha256"],
                                              preview["version_sha256"], False)
        self.assertTrue(result["restored"])
        self.assertEqual((self.root / path).read_text(), "# Original")
        admin_content.copy_source(self.omm, path, "sources/demo/b.md", old["version_sha256"], False)
        self.assertTrue((self.root / path).is_file())
        self.assertTrue((self.root / "sources/demo/b.md").is_file())
        self.assertEqual(admin_content.list_source_versions(self.omm, path, 10)["items"][0]["revision"], rev)

    def test_guarded_source_move(self):
        import hashlib
        old = "sources/demo/unique-case.md"
        new = "sources/demo/archive/unique-case-renamed.md"
        content = "# Unique case"
        sha = hashlib.sha256(content.encode()).hexdigest()
        self.omm.import_source("demo", "unique-case.md", content)
        self.omm.import_source("demo", "consumer.md", "See unique-case.md")
        refs = admin_content.source_references(self.omm, old, sha)
        self.assertEqual(refs["reference_count"], 1)
        blocked = admin_content.move_source(self.omm, old, new, sha, True, False)
        self.assertFalse(blocked["moved"])
        self.assertFalse((self.root / new).exists())
        self.omm.delete_source("sources/demo/consumer.md",
                               hashlib.sha256(b"See unique-case.md").hexdigest())
        preview = admin_content.move_source(self.omm, old, new, sha, True, True)
        self.assertTrue(preview["eligible"])
        self.assertTrue((self.root / old).exists())
        self.assertFalse((self.root / new).exists())
        admin_content.copy_source(self.omm, old, new, sha, False)
        result = admin_content.move_source(self.omm, old, new, sha, True, False)
        self.assertTrue(result["moved"])
        self.assertFalse((self.root / old).exists())
        self.assertEqual((self.root / new).read_text(), content)

    def test_backup_rehearsal_keeps_live_data(self):
        from omm import backup_verify
        self.omm.import_source("demo", "original.md", "# Old")
        self.omm.remember(MemoryRecord(kind="fact", title="old", content="old", source="old"))
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args]).decode().strip()
        git("init")
        git("add", "memory", "sources")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "backup")
        revision = backup_verify.list_versions(self.omm, 1)["items"][0]["revision"]
        self.omm.import_source("demo", "new.md", "# New")
        admin.start_operation(self.omm, "verify_backup", "backup-check", True, None, revision)
        admin._threads[str(admin._job_path(self.omm, "backup-check"))].join(20)
        state = admin.operation_status(self.omm, "backup-check")
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["result"]["records"], 1)
        self.assertTrue(state["result"]["lexical_index_rebuilt"])
        self.assertTrue((self.root / "sources/demo/new.md").exists())
        self.assertFalse(backup_verify._stage(self.omm, "backup-check").exists())
        self.assertEqual(git("rev-parse", "HEAD"), revision)

    def test_receipt_and_replay(self):
        with self.assertRaises(ValueError):
            admin.start_operation(self.omm, "rebuild_lexical", "r1", False, None)
        admin.start_operation(self.omm, "rebuild_lexical", "r1", True, None)
        path = admin._job_path(self.omm, "r1")
        admin._threads[str(path)].join(10)
        state = admin.operation_status(self.omm, "r1")
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(admin.start_operation(self.omm, "rebuild_lexical", "r1", True, None), state)
        with self.assertRaises(ValueError):
            admin.start_operation(self.omm, "compact_index", "r1", True, None)

    def test_native_history_replay(self):
        bundle = {"format": "omm-history-v1", "platform": "example", "session_id": "test",
                  "source_ref": "example", "records": [{"kind": "fact", "title": "Example",
                  "content": "Example", "scope": "demo"}]}
        stage = admin_content.stage_import(self.omm, bundle, "r1")
        self.assertEqual(admin_content.stage_import(self.omm, bundle, "r1"), stage)
        self.assertEqual(self.omm.records(), [])
        result = admin_content.review_import(self.omm, stage["id"], stage["sha256"], True, "reviewer")
        self.assertEqual(result["records"], 1)
        self.assertEqual(len(self.omm.records()), 1)
        with self.assertRaises(ValueError):
            admin_content.review_import(self.omm, stage["id"], stage["sha256"], True, "reviewer")

    def test_legacy_history_review_and_collision(self):
        import json
        from omm.history import stage_history
        bundle = {"format": "omm-history-v1", "platform": "example", "session_id": "legacy",
                  "source_ref": "legacy-source", "records": [{"kind": "fact", "title": "Example",
                  "content": "Example", "scope": "demo"}]}
        staged = stage_history(self.root, json.dumps(bundle).encode())
        current = admin_content.read_import(self.omm, staged["id"], 0, 10)
        result = admin_content.review_import(self.omm, staged["id"], current["sha256"], True, "reviewer")
        self.assertEqual(result["records"], 1)
        self.assertEqual(len(self.omm.records()), 1)
        duplicate = stage_history(self.root, json.dumps(bundle).encode())
        current = admin_content.read_import(self.omm, duplicate["id"], 0, 10)
        with self.assertRaisesRegex(ValueError, "mesma sessão"):
            admin_content.review_import(self.omm, duplicate["id"], current["sha256"], True, "reviewer")
        self.assertEqual(len(self.omm.records()), 1)
        self.assertEqual(admin_content.read_import(self.omm, duplicate["id"], 0, 10)["status"], "pending_review")

    def test_registry_refuses_references(self):
        card = self.omm.save_role("demo/tester", "# Test role")
        path = self.root / "memory/roles/demo/tester.md"
        self.omm.import_source("demo", "ref.md", "See memory/roles/demo/tester.md")
        checked = admin_content.registry_retire(self.omm, "role", "demo/tester", card["sha256"], False)
        self.assertFalse(checked["deleted"])
        self.assertTrue(path.exists())

    def test_stage_list_is_read_only(self):
        from omm import admin_recovery
        stage = self.root / "sources/demo/artifacts/.omm-large-curation-0123456789abcdef"
        (stage / "held").mkdir(parents=True)
        (stage / "core.pending").write_bytes(b"example")
        result = admin_recovery.list_stages(self.omm, "demo")
        self.assertEqual(result["items"][0]["held_entries"], 0)
        self.assertTrue((stage / "core.pending").exists())

    def test_real_mcp_admin_boundary(self):
        try:
            from mcp.server.mcpserver import MCPServer
        except ImportError:
            self.skipTest("SDK MCP opcional")
        from omm.mcp_server import build_server
        import json
        async def run():
            server, _ = build_server(self.root)
            async def app(scope, receive, send):
                from mcp.server.mcpserver.exceptions import ToolError
                try:
                    result = await server.call_tool("admin_capabilities", {})
                except ToolError as exc:
                    results.append(("denied", str(exc)))
                else:
                    results.append(("allowed", json.loads(result.content[0].text)))
            async def send(message):
                pass
            middleware = BearerTokenMiddleware(app, "b"*32, "a"*32)
            for token in ("b"*32, "a"*32):
                await middleware({"type": "http", "path": "/mcp",
                                  "headers": [(b"authorization", ("Bearer "+token).encode())]}, None, send)
        results = []
        with patch.dict(os.environ, {"OMM_MCP_ADMIN_TOKEN": "a"*32}):
            asyncio.run(run())
        self.assertEqual(results[0][0], "denied")
        self.assertIn("PERMISSION_DENIED", results[0][1])
        self.assertEqual(results[1][0], "allowed")
        self.assertEqual(results[1][1]["authorization"], "separate_admin_token")

    def test_access(self):
        with patch.dict(os.environ, {"OMM_MCP_ADMIN_TOKEN": "a"*32}):
            with self.assertRaises(ValueError):
                admin.require_admin(None)
            with self.assertRaises(ValueError):
                admin.require_admin("agent")
            admin.require_admin("admin")
        roles = []
        async def app(scope, receive, send):
            roles.append(request_role.get())
        async def run():
            middleware = BearerTokenMiddleware(app, "b"*32, "a"*32)
            async def send(message):
                pass
            for token in ("b"*32, "a"*32):
                await middleware({"type": "http", "path": "/mcp",
                                  "headers": [(b"authorization", ("Bearer "+token).encode())]}, None, send)
                self.assertIsNone(request_role.get())
        asyncio.run(run())
        self.assertEqual(roles, ["agent", "admin"])


if __name__ == "__main__":
    unittest.main()
