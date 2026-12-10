"""Exercise the memory-read contract on the actual authenticated MCP transport."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from omm.models import MemoryRecord


class MCPMemoryContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_contract_supports_structured_and_text_clients(self):
        try:
            import httpx2
            import mcp
        except ImportError:
            self.skipTest("Install the optional MCP extra")
        from omm.http_auth import BearerTokenMiddleware
        from omm.mcp_server import build_server

        with tempfile.TemporaryDirectory() as folder:
            server, omm = build_server(Path(folder))
            note = MemoryRecord(kind="fact", title="Consulta fictícia", content="A🎮 e\u0301 água\n終",
                                source="Synthetic", scope="demo", evidence=["fixture"], tags=["test"])
            omm.remember(note)
            digest = hashlib.sha256(note.content.encode()).hexdigest()
            app = server.streamable_http_app(stateless_http=True)
            token = "fixture-memory-reading-token-2026"
            transport = httpx2.ASGITransport(app=BearerTokenMiddleware(app, token))
            headers = {"Accept": "application/json, text/event-stream"}
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765", headers=headers) as client:
                    sequence = 0

                    async def rpc(method, params=None, authorized=True):
                        nonlocal sequence
                        sequence += 1
                        response = await client.post("/mcp", headers={"Authorization": "Bearer " + token} if authorized else {},
                                                     json={"jsonrpc": "2.0", "id": sequence, "method": method, "params": params or {}})
                        if not authorized:
                            self.assertEqual(response.status_code, 401)
                            self.assertNotIn(note.id, response.text)
                            return None
                        self.assertEqual(response.status_code, 200)
                        raw = next((line[6:] for line in response.text.splitlines() if line.startswith("data: ")), response.text)
                        return json.loads(raw)["result"]

                    listed = await rpc("tools/list")
                    tool = next(tool for tool in listed["tools"] if tool["name"] == "get_memory")
                    schema = tool["outputSchema"]
                    self.assertEqual(schema["type"], "object")
                    self.assertIn("content", schema["required"])
                    self.assertIn("next_start_char", schema["properties"])
                    self.assertNotIn("next_start_char", schema["required"])

                    async def read(**arguments):
                        return await rpc("tools/call", {"name": "get_memory", "arguments": arguments})

                    whole = await read(record_id=note.id)
                    self.assertEqual(whole["structuredContent"], json.loads(whole["content"][0]["text"]))
                    self.assertEqual(whole["structuredContent"]["content"], note.content)
                    self.assertNotIn("start_char", whole["structuredContent"])

                    cursor, parts = 0, []
                    while cursor is not None:
                        page = await read(record_id=note.id, start_char=cursor, max_chars=3)
                        data = page["structuredContent"]
                        self.assertEqual(data, json.loads(page["content"][0]["text"]))
                        self.assertEqual(data["id"], note.id)
                        self.assertEqual(data["scope"], "demo")
                        self.assertEqual(data["evidence"], ["fixture"])
                        self.assertEqual(data["start_char"], cursor)
                        self.assertEqual(data["end_char"], min(cursor + 3, len(note.content)))
                        self.assertEqual(data["total_chars"], len(note.content))
                        self.assertEqual(data["content_sha256"], digest)
                        self.assertLessEqual(len(data["content"]), 3)
                        parts.append(data["content"])
                        cursor = data["next_start_char"]
                    self.assertEqual(hashlib.sha256("".join(parts).encode()).hexdigest(), digest)
                    last = (await read(record_id=note.id, start_char=len(note.content), max_chars=3))["structuredContent"]
                    self.assertEqual(last["content"], "")
                    self.assertIsNone(last["next_start_char"])

                    for args, code in (
                        ({"record_id": str(uuid.uuid4())}, "NOT_FOUND"),
                        ({"record_id": note.id, "max_chars": 0}, "INVALID_ARGUMENT"),
                        ({"record_id": note.id, "start_char": len(note.content) + 1}, "INVALID_ARGUMENT"),
                    ):
                        with self.subTest(code=code, args=args):
                            error = await read(**args)
                            self.assertTrue(error["isError"])
                            self.assertIn(code, error["content"][0]["text"])
                            self.assertNotIn("structuredContent", error)
                    await rpc("tools/call", {"name": "get_memory", "arguments": {"record_id": note.id}}, authorized=False)
