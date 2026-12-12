"""Exercise source notices through the authenticated MCP transport."""
import json
from pathlib import Path
import tempfile
import unittest


class MCPSourceEditorialTests(unittest.IsolatedAsyncioTestCase):
    async def test_notices_and_original_excerpts_follow_advertised_transport(self):
        try:
            import httpx2
            from mcp.server.mcpserver import MCPServer  # noqa: F401
        except ImportError:
            self.skipTest("Install the compatible optional MCP extra")
        from omm.http_auth import BearerTokenMiddleware
        from omm.mcp_server import build_server

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            server, omm = build_server(root)
            source = "sources/demo/history.md"
            target = root / "sources/global/closed.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# Fechamento\n\nResultado preservado.\n", encoding="utf-8")
            original = ('<!-- omm-source\n{"status":"historical",'
                        '"reference":{"path":"sources/global/closed.md"}}\n-->\n'
                        '# Estudo\n\n' + ('Observação antiga.\n' * 100)
                        + '\n## Pendências\n\nagendarZZ — teste pendente.\n')
            path = root / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(original, encoding="utf-8")
            omm.rebuild()
            line = next(i for i, value in enumerate(original.splitlines(), 1) if "agendarZZ" in value)
            app = server.streamable_http_app(stateless_http=True)
            token = "fixture-source-reading-token-2026"
            transport = httpx2.ASGITransport(app=BearerTokenMiddleware(app, token))
            headers = {"Accept": "application/json, text/event-stream"}
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765", headers=headers) as client:
                    sequence = 0

                    async def rpc(method, params, authorized=True):
                        nonlocal sequence
                        sequence += 1
                        response = await client.post("/mcp", headers={"Authorization": "Bearer " + token} if authorized else {},
                            json={"jsonrpc": "2.0", "id": sequence, "method": method, "params": params})
                        if not authorized:
                            self.assertEqual(response.status_code, 401)
                            self.assertNotIn("agendarZZ", response.text)
                            return None
                        self.assertEqual(response.status_code, 200)
                        raw = next((row[6:] for row in response.text.splitlines() if row.startswith("data: ")), response.text)
                        result = json.loads(raw)["result"]
                        self.assertFalse(result.get("isError", False), result)
                        return result

                    listed = await rpc("tools/list", {})
                    schemas = {tool["name"]: tool for tool in listed["tools"]}

                    async def call(name, arguments, authorized=True):
                        result = await rpc("tools/call", {"name": name, "arguments": arguments}, authorized)
                        if not authorized:
                            return None
                        text = [json.loads(block["text"]) for block in result["content"] if block["type"] == "text"]
                        self.assertTrue(text, result)
                        text_data = text[0] if len(text) == 1 else text
                        if isinstance(text_data, dict):
                            text_data = text_data.get("result", text_data)
                        # List tools can emit one JSON block per item.
                        if name == "search_sources":
                            if not isinstance(text_data, list):
                                text_data = [text_data]
                            self.assertIsInstance(text_data, list)
                        else:
                            self.assertIsInstance(text_data, dict)
                        # Bare dict tools use JSON text. An advertised output
                        # schema additionally promises structured content.
                        if schemas[name].get("outputSchema") is not None:
                            self.assertIn("structuredContent", result)
                        if "structuredContent" in result:
                            structured = result["structuredContent"]
                            self.assertIsInstance(structured, dict)
                            self.assertEqual(structured.get("result", structured), text_data)
                        return text_data

                    searches = await call("search_sources", {"query": "agendarZZ", "scope": "demo", "include_global": False})
                    lines = await call("read_source", {"path": source, "start_line": line, "end_line": line})
                    windows = await call("read_source_batch", {"requests": [
                        {"path": source, "start_char": original.index("agendarZZ"), "max_chars": 40}]})
                    for item in (searches[0], lines, windows["items"][0]):
                        self.assertIn("agendarZZ — teste pendente.", item["content"])
                        self.assertEqual(item["editorial"]["status"], "historical")
                        self.assertEqual(item["editorial"]["authority"], "documentary")
                        self.assertEqual(item["editorial"]["reference_check"], "outside_scope")
                        self.assertNotIn("reference", item["editorial"])
                    allowed = await call("search_sources", {"query": "agendarZZ", "scope": "demo", "include_global": True})
                    self.assertEqual(allowed[0]["editorial"]["reference_check"], "unpinned")
                    self.assertEqual(path.read_text(encoding="utf-8"), original)
                    await call("search_sources", {"query": "agendarZZ", "scope": "demo"}, authorized=False)


if __name__ == "__main__":
    unittest.main()
