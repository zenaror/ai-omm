import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from omm import artifacts
from omm.artifact_inventory import list_artifacts, storage_report
from omm.package_tools import publish_package, recover_package
from omm.service import OMM
from omm.source_documents import read_source_batch
from omm.store import CanonicalStore
from omm.usage import UsageRecorder


class ReadTests(unittest.TestCase):
    def test_handoff_snapshot_updates_and_validates_replacements(self):
        with tempfile.TemporaryDirectory() as folder:
            one, two = (CanonicalStore(Path(folder)) for _ in range(2))
            one.initialize()
            old = {"scope": "demo", "workstream_id": "work", "summary": "A", "blockers": []}
            one.append_handoff(old)
            initial = one.read_state("work", "demo")
            initial["blockers"].append("mutation")
            with patch("omm.store.json.loads", side_effect=AssertionError("reparsed archive")):
                self.assertEqual(one.read_state(scope="demo"), old)
                current = {**old, "summary": "B"}
                one.append_handoff(current)
                self.assertEqual(one.read_state("work"), current)
            two.append_handoff({**old, "summary": "C"})
            self.assertEqual(one.read_state(scope="demo")["summary"], "C")

            data = (json.dumps({**old, "summary": "D"}) + "\n").encode()
            path = one.handoffs_path
            times = path.stat()
            temp = path.with_suffix(".tmp")
            temp.write_bytes(data)
            os.utime(temp, ns=(times.st_atime_ns, times.st_mtime_ns))
            temp.replace(path)
            self.assertEqual(one.read_state(scope="demo")["summary"], "D")
            with path.open("r+b") as stream:
                stream.write(data.replace(b'"D"', b'"E"'))
            os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
            self.assertEqual(one.read_state(scope="demo")["summary"], "E")
            path.write_bytes(b"{\n")
            with self.assertRaises(ValueError):
                one.read_state(scope="demo")
            path.write_bytes(b"")
            self.assertEqual(one.read_state(scope="demo")["status"], "not_started")
            classes = {item["class"]: item for item in storage_report(one.root)["memory_classes"]}
            self.assertEqual(classes["handoffs"]["files"], 1)

    def test_selective_source_reads_and_usage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            omm = OMM(root)
            omm.init()
            receipt = omm.import_source("demo", "example.md", "# Teste\n🎮 café\n")
            source = {"path": receipt["source"]}
            full = read_source_batch(root, [source])["items"][0]
            conditional, metadata, changed = read_source_batch(root, [
                {**source, "known_sha256": full["sha256"]},
                {**source, "metadata_only": True},
                {**source, "known_sha256": "0" * 64, "start_char": 8, "max_chars": 1},
            ])["items"]
            self.assertTrue(conditional["not_modified"])
            self.assertNotIn("content", conditional)
            self.assertNotIn("content", metadata)
            self.assertEqual(changed["content"], full["content"][8:9])

            usage = UsageRecorder(root)
            usage.wrap(lambda scope: 1)("demo")
            today = datetime.now(timezone.utc).date().isoformat()
            report = usage.report(scope="demo", start_day=today, end_day=today,
                                  tool_names=["other"], top=1)
            self.assertEqual(report["totals"]["calls"], 0)
            self.assertEqual(usage.report(scope="demo")["totals"]["calls"], 1)
            self.assertEqual(report["origin_attribution"], "unknown")


class PackageTests(unittest.TestCase):
    def test_incremental_package_recovers_after_interruption_and_keeps_scope(self):
        with tempfile.TemporaryDirectory() as folder, patch("omm.package_tools.PART_BYTES", 16):
            root = Path(folder)
            omm = OMM(root)
            omm.init()

            class Session:
                fail_manifest = False

                async def call_tool(self, name, arguments):
                    if name == "import_source" and self.fail_manifest:
                        raise OSError("interrupted before publishing manifest")
                    operations = {"preflight_artifacts": lambda **a: artifacts.preflight_artifacts(root, **a),
                                  "link_artifact": omm.link_artifact, "upload_artifact": omm.import_artifact,
                                  "import_source": omm.import_source, "read_artifact": lambda **a: artifacts.read_artifact(root, **a),
                                  "read_source_batch": lambda **a: read_source_batch(root, **a)}
                    result = operations[name](**arguments)
                    return SimpleNamespace(is_error=False, content=[SimpleNamespace(type="text", text=json.dumps(result))])

            shared = root / "shared.dat"
            shared.write_bytes(b"a" * 33)
            changing = root / "changing.dat"
            changing.write_bytes(b"old")
            session = Session()
            one = asyncio.run(publish_package(session, "demo", "v1", [shared, changing]))
            self.assertEqual(one["payload_bytes_sent"], 20)
            changing.write_bytes(b"new")
            session.fail_manifest = True
            with self.assertRaises(OSError):
                asyncio.run(publish_package(session, "demo", "v2", [changing, shared]))
            session.fail_manifest = False
            two = asyncio.run(publish_package(session, "demo", "v2", [shared, changing]))
            self.assertEqual(two["payload_bytes_sent"], 0)
            self.assertEqual(two["distinct_bytes_reused"], 20)
            changing.write_bytes(b"later")
            three = asyncio.run(publish_package(session, "demo", "v3", [shared, changing]))
            self.assertEqual(three["payload_bytes_sent"], 5)
            self.assertEqual(three["distinct_bytes_reused"], 17)
            output = root / "output"
            for _ in range(2):
                result = asyncio.run(recover_package(session, "demo", two["sha256"], output))
                self.assertEqual(result["logical_member_bytes"], 36)
            self.assertEqual((output / changing.name).read_bytes(), b"new")
            self.assertEqual((output / shared.name).read_bytes(), shared.read_bytes())
            check = {"sha256": hashlib.sha256(b"new").hexdigest(), "bytes": 3}
            self.assertEqual(artifacts.preflight_artifacts(root, "other", [check])["items"][0]["status"], "absent")
            self.assertEqual(artifacts.preflight_artifacts(root, "demo", [check], False)["items"][0]["status"], "present_unverified")
            full = list_artifacts(root, "demo")
            compact = list_artifacts(root, "demo", compact=True)
            self.assertEqual([r["path"] for r in compact["items"]], [r["path"] for r in full["items"]])
            self.assertNotIn("metadata", compact["items"][0])
            blob = root / "sources" / "demo" / "artifacts" / (check["sha256"] + ".blob")
            changing.write_bytes(b"new")
            blob.write_bytes(b"bad")
            self.assertEqual(artifacts.preflight_artifacts(root, "demo", [check])["items"][0]["status"], "invalid")
            with self.assertRaises(ValueError):
                asyncio.run(publish_package(session, "demo", "v2", [shared, changing]))
            with self.assertRaises(ValueError):
                asyncio.run(recover_package(session, "demo", two["sha256"], root / "fresh"))


class SelectiveMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_document_http_contract_invalidates_inherited_content(self):
        try:
            import httpx2
            import mcp
        except ImportError:
            self.skipTest("Install the optional MCP extra")
        from omm.http_auth import BearerTokenMiddleware
        from omm.mcp_server import build_server

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            server, _ = build_server(root)
            parent = root / "skills" / "parent" / "SKILL.md"
            child = root / "skills" / "child" / "SKILL.md"
            for path in (parent, child):
                path.parent.mkdir(parents=True, exist_ok=True)
            parent.write_text("# Base\nTexto original.", encoding="utf-8")
            child.write_text("---\nname: child\nmetadata:\n  inherits: [parent]\n---\n# Filho", encoding="utf-8")
            app = server.streamable_http_app(stateless_http=True)
            token = "selective-tests-only-token"
            transport = httpx2.ASGITransport(app=BearerTokenMiddleware(app, token))
            headers = {"Accept": "application/json, text/event-stream", "Authorization": "Bearer " + token}
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765",
                                              headers=headers) as client:
                    async def rpc(method, **params):
                        response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1,
                                                     "method": method, "params": params})
                        self.assertEqual(response.status_code, 200)
                        raw = next((line[6:] for line in response.text.splitlines()
                                    if line.startswith("data: ")), response.text)
                        return json.loads(raw)["result"]

                    def decoded(result):
                        data = result["structuredContent"]
                        self.assertEqual(data, json.loads(result["content"][0]["text"]))
                        return data["items"][0]

                    listing = await rpc("tools/list")
                    tools = {tool["name"]: tool for tool in listing["tools"]}
                    self.assertIn("items", tools["read_agent_documents"]["outputSchema"]["required"])
                    self.assertIn("items", tools["preflight_artifacts"]["outputSchema"]["required"])
                    request = {"kind": "skill", "name": "child"}
                    result = await rpc("tools/call", name="read_agent_documents", arguments={"requests": [request]})
                    whole = decoded(result)
                    self.assertIn("Texto original", whole["content"])
                    request["known_sha256"] = whole["sha256"]
                    result = await rpc("tools/call", name="read_agent_documents", arguments={"requests": [request]})
                    same = decoded(result)
                    self.assertTrue(same["not_modified"])
                    self.assertNotIn("content", same)
                    parent.write_text("# Base\nTexto novo.", encoding="utf-8")
                    result = await rpc("tools/call", name="read_agent_documents", arguments={"requests": [request]})
                    changed = decoded(result)
                    self.assertFalse(changed["not_modified"])
                    self.assertIn("Texto novo", changed["content"])
                    request["expected_sha256"] = whole["sha256"]
                    result = await rpc("tools/call", name="read_agent_documents", arguments={"requests": [request]})
                    self.assertTrue(result["isError"])
                    self.assertIn("VERSION_CONFLICT", result["content"][0]["text"])
