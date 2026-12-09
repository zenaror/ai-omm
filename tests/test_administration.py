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
