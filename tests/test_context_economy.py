"""Regression coverage for bounded handoff and deterministic local tools."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from omm.efficient_handoff import patch_handoff, read_handoff_page
from omm.errors import OMMError
from omm.local_tools import compare_jsonl, download, upload, publish_new, PAGE_BYTES
from omm.service import OMM


class HandoffTests(unittest.TestCase):
    def test_paging_condition_and_guarded_update(self):
        with tempfile.TemporaryDirectory() as folder:
            omm = OMM(Path(folder))
            omm.init()
            body = "A🎮 água\n" * 1000
            omm.handoff("in_progress", body, ["bloqueio"], ["pergunta"], ["ação"], "fixture",
                        scope="demo", repository="example/repo", branch="main", git_revision="a" * 40)
            original = omm.get_handoff("demo")
            digest = original["sha256"]
            cursor, parts = 0, []
            while cursor is not None:
                page = read_handoff_page(omm, "demo", start_char=cursor, max_chars=347,
                                         expected_sha256=digest)
                self.assertEqual(page["sha256"], digest)
                self.assertEqual(page["blocker_count"], 1)
                self.assertEqual(page["next_action_count"], 1)
                self.assertLessEqual(len(page["content"]), 347)
                parts.append(page["content"])
                cursor = page["next_start_char"]
            self.assertEqual("".join(parts), body)
            self.assertEqual(json.loads(read_handoff_page(omm, "demo", field="blockers")["content"]), ["bloqueio"])
            self.assertEqual(read_handoff_page(omm, "demo", field="digest")["content"], "")
            unchanged = read_handoff_page(omm, "demo", known_sha256=digest)
            self.assertTrue(unchanged["unchanged"])
            self.assertEqual(unchanged["content"], "")
            self.assertFalse(patch_handoff(omm, "demo", digest, {"status": "in_progress"})["changed"])
            self.assertEqual(omm.get_handoff("demo"), original)
            changed = patch_handoff(omm, "demo", digest, {"next_actions": ["nova ação"]})
            self.assertTrue(changed["changed"])
            current = omm.get_handoff("demo")
            self.assertEqual(current["sha256"], changed["sha256"])
            self.assertEqual(current["state"]["summary"], body)
            self.assertEqual(current["state"]["blockers"], ["bloqueio"])
            self.assertEqual(current["state"]["open_questions"], ["pergunta"])
            self.assertEqual(current["state"]["git_revision"], "a" * 40)
            self.assertEqual(current["state"]["next_actions"], ["nova ação"])
            for fn in (lambda: patch_handoff(omm, "demo", digest, {"status": "completed"}),
                       lambda: read_handoff_page(omm, "demo", expected_sha256=digest)):
                with self.assertRaises(OMMError) as err:
                    fn()
                self.assertEqual(err.exception.code, "VERSION_CONFLICT")
            for changes in ({"scope": "other"}, {"blockers": "text"}, {"summary": None}, {}):
                with self.assertRaises(ValueError):
                    patch_handoff(omm, "demo", current["sha256"], changes)
            self.assertEqual(omm.get_handoff("demo"), current)
            absent = omm.get_handoff("other")
            with self.assertRaises(OMMError):
                patch_handoff(omm, "other", absent["sha256"], {"summary": "new"})
            self.assertFalse(read_handoff_page(omm, "other")["checkpoint_exists"])


class LocalToolsTests(unittest.TestCase):
    def test_comparison_distinguishes_missing_extra_types_and_fields(self):
        left = b'{"id":1,"v":true,"time":1}\n{"id":2,"v":5}\n{"id":3,"v":7}\n'
        right = b'{"id":1,"v":1,"time":2}\n{"id":2,"v":5}\n{"id":4,"v":7}\n'
        receipt, differences = compare_jsonl(left, right, fields=["v"], sample_limit=1)
        self.assertEqual(receipt["counts"], {"equal": 1, "different": 1, "missing": 1, "extra": 1})
        self.assertFalse(receipt["equivalent"])
        self.assertEqual(len(differences), 3)
        self.assertTrue(receipt["sample_truncated"])
        self.assertTrue(compare_jsonl(left, left)[0]["equivalent"])
        close_a = b'{"id":1,"v":0.123456789012345678901}\n'
        close_b = b'{"id":1,"v":0.123456789012345678902}\n'
        self.assertFalse(compare_jsonl(close_a, close_b)[0]["equivalent"])
        self.assertTrue(compare_jsonl(b'{"id":1,"v":1.00}\n', b'{"id":1,"v":1.0}\n')[0]["equivalent"])
        for bad in (b"", b'{"id":1}\n{"id":1}\n', b'{"id":true}\n',
                    b'{"id":1,"id":2}\n', b'{"id":1,"v":NaN}\n'):
            with self.assertRaises(ValueError):
                compare_jsonl(bad, right)
        with self.assertRaises(ValueError):
            compare_jsonl(b'{"id":1}\n', b'{"id":1,"v":null}\n', fields=["v"])

    def test_transfer_checks_chunks_and_never_overwrites(self):
        raw = bytes(range(256)) * (PAGE_BYTES // 256 + 3)
        sha = hashlib.sha256(raw).hexdigest()
        path = "sources/demo/artifacts/example.artifact.md"

        class Session:
            bad = False
            calls = 0

            async def call_tool(self, name, arguments):
                self.calls += 1
                if name == "upload_artifact":
                    assert base64.b64decode(arguments["content_base64"]) == raw
                    assert arguments["sha256"] == sha
                    result = {"status": "imported", "path": path, "sha256": sha, "bytes": len(raw)}
                else:
                    offset = arguments["offset"]
                    chunk = raw[offset:offset + arguments["max_bytes"]]
                    end = offset + len(chunk)
                    result = {"path": path, "sha256": sha, "total_bytes": len(raw),
                              "offset": offset, "next_offset": end if end < len(raw) else None,
                              "chunk_sha256": "0" * 64 if self.bad else hashlib.sha256(chunk).hexdigest(),
                              "content_base64": base64.b64encode(chunk).decode()}
                return SimpleNamespace(is_error=False, structured_content=None,
                                       content=[SimpleNamespace(type="text", text=json.dumps(result))])

        session = Session()
        self.assertEqual(asyncio.run(upload(session, "demo", raw, "Fixture", "Bytes de teste", "Teste"))["sha256"], sha)
        with tempfile.TemporaryDirectory() as folder:
            dst = Path(folder) / "out.bin"
            receipt = asyncio.run(download(session, path, sha, dst))
            self.assertEqual(receipt["bytes"], len(raw))
            self.assertEqual(dst.read_bytes(), raw)
            self.assertEqual(session.calls, 3)
            with self.assertRaises(ValueError):
                asyncio.run(download(session, path, sha, dst))
            with self.assertRaises(FileExistsError):
                publish_new(dst, b"replacement")
            self.assertEqual(dst.read_bytes(), raw)
            session.bad = True
            failed = Path(folder) / "failed.bin"
            with self.assertRaises(ValueError):
                asyncio.run(download(session, path, sha, failed))
            self.assertFalse(failed.exists())


class MCPHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_schema_and_legacy_full_read(self):
        try:
            import httpx2
            import mcp
        except ImportError:
            self.skipTest("Install the optional MCP extra")
        from omm.mcp_server import build_server
        from omm.http_auth import BearerTokenMiddleware

        with tempfile.TemporaryDirectory() as folder:
            server, omm = build_server(Path(folder))
            omm.handoff("active", "dados " * 2000, ["b"], [], ["n"], "fixture", scope="demo")
            app = server.streamable_http_app(stateless_http=True)
            token = "fixture-handoff-reading-token-2026"
            transport = httpx2.ASGITransport(app=BearerTokenMiddleware(app, token))
            headers = {"Accept": "application/json, text/event-stream", "Authorization": "Bearer " + token}
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765", headers=headers) as client:
                    seq = 0

                    async def rpc(method, params=None):
                        nonlocal seq
                        seq += 1
                        response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": seq,
                                                     "method": method, "params": params or {}})
                        self.assertEqual(response.status_code, 200)
                        raw = next((line[6:] for line in response.text.splitlines() if line.startswith("data: ")), response.text)
                        return json.loads(raw)["result"]

                    listed = await rpc("tools/list")
                    schemas = {tool["name"]: tool.get("outputSchema", {}) for tool in listed["tools"]}
                    self.assertIn("content", schemas["get_handoff_page"]["required"])
                    self.assertIn("sha256", schemas["patch_handoff"]["required"])

                    async def call(name, arguments):
                        return await rpc("tools/call", {"name": name, "arguments": arguments})

                    result = await call("get_handoff_page", {"scope": "demo", "max_chars": 200})
                    data = result["structuredContent"]
                    self.assertEqual(data, json.loads(result["content"][0]["text"]))
                    self.assertEqual(len(data["content"]), 200)
                    self.assertEqual(data["blocker_count"], 1)
                    modified = await call("patch_handoff", {"scope": "demo", "expected_sha256": data["sha256"],
                                          "changes": {"next_actions": ["new"]}})
                    self.assertTrue(modified["structuredContent"]["changed"])
                    old = await call("get_handoff", {"scope": "demo"})
                    whole = json.loads(old["content"][0]["text"])
                    self.assertEqual(whole["state"]["summary"], "dados " * 2000)
                    self.assertEqual(whole["state"]["next_actions"], ["new"])
                    stale = await call("patch_handoff", {"scope": "demo", "expected_sha256": data["sha256"],
                                       "changes": {"status": "completed"}})
                    self.assertTrue(stale["isError"])
                    self.assertIn("VERSION_CONFLICT", stale["content"][0]["text"])
