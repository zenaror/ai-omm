import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from omm.http_auth import BearerTokenMiddleware, request_role
from omm.usage import UsageRecorder
from omm.usage_context import (declared_usage, declaration, from_headers, mechanical_headers,
                               request_usage_context, REQUEST_USAGE_KEY, usage_request_middleware)
from omm.usage_local import delivery_receipt, load_receipt, main, save_new
from omm import usage_views as views


class UsageViewsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = patch.dict(os.environ, {"OMM_USAGE_ENABLED": "true", "OMM_USAGE_RETENTION_DAYS": "30",
                                      "OMM_SEMANTIC_ENABLED": "false"})
        env.start()
        self.addCleanup(env.stop)
        self.now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        clock = patch("omm.usage.datetime", wraps=datetime)
        self.clock = clock.start()
        self.clock.now.side_effect = lambda tz=None: self.now
        self.addCleanup(clock.stop)
        clock2 = patch("omm.usage_views._now", side_effect=lambda: self.now)
        clock2.start()
        self.addCleanup(clock2.stop)
        self.usage = UsageRecorder(self.root)

    def record(self, tool="context", scope="demo", failure=False, inputs=10, outputs=20):
        self.usage._record(tool, scope, inputs, outputs, 5, failure, "TIMEOUT" if failure else None)

    def capture(self, **kwargs):
        return self.usage.report(mode="snapshot", days=1, **kwargs)["snapshot_id"]

    def delta(self, baseline, **kwargs):
        return self.usage.report(mode="delta", baseline_id=baseline, **kwargs)

    def test_default_contract_and_selective_compact_preserve_totals(self):
        for index in range(60):
            self.record(tool=f"tool_{index}", failure=index == 0)
        with declared_usage(origin="agent", purpose="research", delivery="model"):
            self.record()
        old = self.usage.report(top=3)
        self.assertNotIn("schema", old)
        self.assertNotIn("origin_summary", old)
        self.assertEqual(old["origin_attribution"], "unknown")
        compact = self.usage.report(mode="compact", top=3, groups=["tools", "errors", "origins"])
        self.assertEqual(compact["totals"], old["totals"])
        self.assertEqual(set(compact["groups"]), {"tools", "errors", "origins"})
        self.assertTrue(compact["truncated"]["tools"])
        self.assertEqual(compact["coverage"]["unknown_origin_calls"], 60)
        self.assertEqual(compact["coverage"]["classified_failures"], 1)
        self.assertEqual(self.usage.report(mode="compact")["groups"], {})
        self.assertNotIn("runtime_phases", compact)

    def test_response_bound_preserves_totals_and_reconciles_latency_coverage(self):
        for index in range(100):
            self.record(tool="tool_" + str(index) + "t" * 70, scope="project_" + str(index) + "p" * 100)
        result = self.usage.report(mode="compact", top=100, groups=["tools", "projects", "daily", "latency"])
        self.assertLessEqual(len(views._json(result).encode("utf-8")), views.MAX_RESPONSE_BYTES)
        self.assertTrue(result["response_truncated"])
        self.assertEqual(result["totals"]["calls"], 100)
        self.assertEqual(result["coverage"]["returned_latency_calls"],
                         sum(row["observed_calls"] for row in result["groups"]["latency"]))

    def test_declarations_are_optional_minimized_and_never_inferred(self):
        task = str(uuid.uuid4())
        self.record(tool="automation_model_agent", scope="automation")
        with declared_usage(origin="local_client", purpose="transport", delivery="mechanical", task=task):
            self.record()
            self.record()
        with declared_usage(delivery="model"):
            self.record()
        report = self.usage.report(mode="compact", groups=["origins"])
        self.assertEqual(report["coverage"]["unknown_origin_calls"], 2)
        self.assertEqual(report["coverage"]["unknown_delivery_calls"], 1)
        mechanical = next(row for row in report["groups"]["origins"] if row["delivery"] == "mechanical")
        self.assertEqual(mechanical["calls"], 2)
        self.assertRegex(mechanical["task_key"], r"^[0-9a-f]{64}$")
        self.assertEqual(mechanical["confidence"], "client_declared")
        with sqlite3.connect(self.usage.path) as db:
            dumped = "\n".join(db.iterdump())
        self.assertNotIn(task, dumped)
        for data in ({"origin": "person@example.invalid"}, {"purpose": "private prompt"},
                     {"task": "/private/file"}, {"session_id": "personal"}):
            with self.assertRaises(ValueError) as failure:
                declaration(data)
            self.assertNotIn(next(iter(data.values())), str(failure.exception))
        self.assertIsNone(from_headers({b"x-omm-usage-origin": b"secret-value"}))
        self.assertIsNone(request_usage_context.get())
        headers = mechanical_headers()
        self.assertEqual(headers["X-OMM-Usage-Delivery"], "mechanical")
        self.assertNotEqual(headers["X-OMM-Usage-Task"], mechanical_headers()["X-OMM-Usage-Task"])

    def test_http_context_only_after_auth_and_reset_after_failure(self):
        received = []
        async def app(scope, receive, send):
            received.append((request_role.get(), scope[REQUEST_USAGE_KEY]))
            raise RuntimeError("app failed")
        async def send(value):
            received.append(value)
        async def run():
            middleware = BearerTokenMiddleware(app, "test-token")
            scope = {"type": "http", "path": "/mcp", "headers": [
                (b"authorization", b"Bearer test-token"), (b"x-omm-usage-origin", b"automation"),
                (b"x-omm-usage-delivery", b"mechanical")]}
            with self.assertRaises(RuntimeError):
                await middleware(scope, None, send)
            self.assertIsNone(request_usage_context.get())
            self.assertIsNone(request_role.get())
            await middleware({**scope, "headers": scope["headers"][1:]}, None, send)
        asyncio.run(run())
        self.assertEqual(received[0][1]["origin"], "automation")
        self.assertEqual(received[1]["status"], 401)

    def test_current_http_request_overrides_inherited_context_and_local_context_survives(self):
        async def read(context):
            await asyncio.sleep(0)
            return request_usage_context.get()
        async def run():
            declared = SimpleNamespace(request=SimpleNamespace(scope={REQUEST_USAGE_KEY: declaration({"origin": "automation"})}))
            empty = SimpleNamespace(request=SimpleNamespace(scope={}))
            local = SimpleNamespace(request=None)
            with declared_usage(origin="agent"):
                results = await asyncio.gather(usage_request_middleware(declared, read),
                                               usage_request_middleware(empty, read))
                self.assertEqual(results[0]["origin"], "automation")
                self.assertIsNone(results[1])
                self.assertEqual((await usage_request_middleware(local, read))["origin"], "agent")
            self.assertIsNone(request_usage_context.get())
        asyncio.run(run())

    def test_idle_collection_stable_identity_and_observation_time(self):
        baseline = self.capture()
        self.now += timedelta(seconds=10)
        first = self.delta(baseline)
        self.now += timedelta(seconds=10)
        second = self.delta(baseline, seen_change_id=first["change_id"])
        self.assertEqual(first["next_baseline_id"], baseline)
        self.assertEqual(first["change_id"], second["change_id"])
        self.assertTrue(second["already_seen"])
        self.assertTrue(second["no_material_change"])
        self.assertFalse(second["should_analyze"])
        self.assertEqual(second["totals"]["calls"], 0)
        self.assertNotEqual(second["interval"]["end"], second["state_first_observed_at"])

    def test_new_failures_dedupe_cursor_and_equal_sized_new_evidence(self):
        baseline = self.capture()
        self.record(failure=True)
        first = self.delta(baseline, groups=["tools", "errors"])
        replay = self.delta(baseline, groups=["errors"], top=1, seen_change_id=first["change_id"])
        self.assertTrue(first["should_analyze"])
        self.assertFalse(first["no_material_change"])
        self.assertFalse(replay["should_analyze"])
        self.assertEqual(first["change_id"], replay["change_id"])
        advanced = self.delta(first["next_baseline_id"])
        self.assertEqual(advanced["totals"]["calls"], 0)
        self.record(failure=True)
        newer = self.delta(first["next_baseline_id"], seen_change_id=first["change_id"])
        self.assertEqual(newer["totals"], first["totals"])
        self.assertNotEqual(newer["change_id"], first["change_id"])
        self.assertTrue(newer["should_analyze"])

    def test_restart_and_utc_rollover_do_not_realert_same_evidence(self):
        baseline = self.capture()
        self.record(failure=True)
        first = self.delta(baseline)
        self.now += timedelta(days=1)
        self.usage = UsageRecorder(self.root)
        same_process = self.delta(baseline)
        self.assertFalse(same_process["coverage"]["observer_process_changed"])
        self.usage.process_id = "0" * 32  # Simulate a different process using the persisted database.
        restart = self.delta(baseline, seen_change_id=first["change_id"])
        self.assertTrue(restart["compatible"])
        self.assertTrue(restart["coverage"]["observer_process_changed"])
        self.assertEqual(first["change_id"], restart["change_id"])
        self.assertFalse(restart["should_analyze"])
        self.record(tool="next_day")
        newest = self.delta(first["next_baseline_id"], groups=["daily"])
        self.assertEqual(newest["totals"]["calls"], 1)
        self.assertEqual(newest["groups"]["daily"][0]["day"], "2026-12-12")

    def test_compatible_delta_uses_all_groups_not_only_top(self):
        baseline = self.capture(scope="demo")
        for index in range(75):
            self.record(tool=f"tool_{index}")
        self.record(scope="other")
        delta = self.delta(baseline, top=1, groups=["tools", "projects", "errors", "latency"])
        self.assertTrue(delta["compatible"])
        self.assertEqual(delta["totals"]["calls"], 75)
        self.assertEqual(len(delta["groups"]["tools"]), 1)
        self.assertTrue(delta["truncated"]["tools"])
        self.assertEqual(delta["coverage"]["unknown_origin_calls"], 75)
        self.assertFalse(delta["coverage"]["latency_delta_available"])
        self.assertTrue(delta["no_material_change"])
        material = self.delta(baseline, material_thresholds={"calls": 70})
        self.assertTrue(material["should_analyze"])

    def test_reset_missing_corrupted_baselines_and_disabled_collection(self):
        baseline = self.usage.report(mode="snapshot")["snapshot_id"]
        for payload in ("[]", "null", "{broken", '{"schema":"omm-usage-snapshot-v1"}'):
            with sqlite3.connect(self.usage.path) as db:
                db.execute("UPDATE usage_snapshots SET payload=? WHERE id=?", (payload, baseline))
            result = self.delta(baseline)
            self.assertEqual(result["reason"], "baseline_missing")
            self.assertIsNone(result["totals"])
        self.usage.path.unlink()
        reset = self.delta(baseline)
        self.assertEqual(reset["reason"], "dataset_reset")
        self.assertNotIn("percent", views._json(reset))
        self.usage.enabled = False
        disabled = self.delta(baseline)
        self.assertEqual(disabled["reason"], "collection_disabled")
        self.assertFalse(disabled["should_analyze"])

    def test_retention_change_expiry_and_closed_old_window(self):
        baseline = self.capture()
        self.usage.retention_days = 1
        changed = self.delta(baseline)
        self.assertEqual(changed["reason"], "retention_changed")
        self.assertIsNone(changed["totals"])
        self.usage.retention_days = 30
        closed = self.capture(start_day="2026-12-11", end_day="2026-12-11")
        self.now += timedelta(days=31)
        expired = self.delta(closed)
        self.assertEqual(expired["reason"], "retention_expired")
        self.assertIsNone(expired["totals"])
        self.assertIsNotNone(expired["next_baseline_id"])

    def test_missing_groups_regression_selection_and_bounded_storage(self):
        self.record()
        baseline = self.capture()
        with sqlite3.connect(self.usage.path) as db:
            db.execute("UPDATE usage_daily SET calls=0")
        self.assertEqual(self.delta(baseline)["reason"], "counter_regression")
        with sqlite3.connect(self.usage.path) as db:
            db.execute("DELETE FROM usage_daily")
        self.assertEqual(self.delta(baseline)["reason"], "missing_counter_groups")
        self.assertEqual(self.delta(baseline, scope="other")["reason"], "selection_changed")
        for index in range(views.MAX_SNAPSHOTS + 3):
            self.now += timedelta(seconds=1)
            self.record(tool=f"extra_{index}")
            current = self.capture()
        with sqlite3.connect(self.usage.path) as db:
            self.assertLessEqual(db.execute("SELECT COUNT(*) FROM usage_snapshots").fetchone()[0], views.MAX_SNAPSHOTS)
            self.assertIsNotNone(db.execute("SELECT 1 FROM usage_snapshots WHERE id=?", (current,)).fetchone())
        self.assertEqual(self.delta(baseline)["reason"], "baseline_missing")

    def test_incomplete_capture_never_returns_partial_delta_or_false_zero(self):
        self.record()
        baseline = self.capture()
        self.record(tool="new")
        with patch.object(views, "MAX_ROWS", 1):
            result = self.delta(baseline)
        self.assertEqual(result["reason"], "incomplete_snapshot")
        self.assertFalse(result["coverage"]["complete"])
        self.assertIsNone(result["totals"])
        self.assertFalse(result["no_material_change"])
        with patch.object(views, "MAX_SNAPSHOT_BYTES", 1024):
            for index in range(8):
                self.record(tool="long_tool_" + str(index) + "x" * 60)
            result = self.delta(baseline)
        self.assertFalse(result["compatible"])

    def test_unknown_history_and_new_origins_delta_are_explicit(self):
        self.record(failure=True)
        with sqlite3.connect(self.usage.path) as db:
            db.execute("DROP TABLE usage_origins_daily")
            db.execute("DELETE FROM usage_errors_daily")
        baseline = self.capture()
        with declared_usage(origin="automation", purpose="validation", delivery="mechanical"):
            self.record()
        self.record(failure=True)
        result = self.delta(baseline, groups=["origins", "errors"])
        self.assertEqual(result["coverage"]["declared_calls"], 1)
        self.assertEqual(result["coverage"]["unknown_origin_calls"], 1)
        self.assertEqual(result["groups"]["origins"][0]["delivery"], "mechanical")
        self.assertEqual(self.usage.report(mode="compact")["coverage"]["unclassified_failures"], 1)

    def test_invalid_options_fail_without_echoing_private_input(self):
        for options in ({"mode": "private"}, {"mode": "compact", "groups": ["secret"]},
                        {"mode": "snapshot", "groups": ["tools"]},
                        {"mode": "delta", "baseline_id": "token-secret"},
                        {"mode": "compact", "tool_names": "context"},
                        {"mode": "full", "groups": []}):
            with self.assertRaises(ValueError):
                self.usage.report(**options)


class DeliveryReceiptTests(unittest.TestCase):
    def pair(self):
        def item(day, count):
            return {"schema": "omm-local-usage-v1", "kind": "snapshot", "scope": "private-project",
                    "selection": "private-selection", "captured_at": f"2026-12-{day}T12:00:00+00:00",
                    "sessions": {"a" * 64: {"timestamp": f"2026-12-{day}T11:00:00+00:00", "counters": {
                        "input_tokens": count, "output_tokens": count // 2, "cached_input_tokens": 0,
                        "reasoning_output_tokens": 0}}}, "coverage": {"files": 1, "prompt": "PRIVATE TEXT"},
                    "conflicting_sessions": 0, "quota": None}
        return item("10", 100), item("11", 160)

    def test_receipt_whitelists_aggregates_and_preserves_unavailable_transport(self):
        before, after = self.pair()
        transport = {"schema": "omm-usage-delta-v1", "compatible": False, "reason": "dataset_reset",
                     "groups": {"raw": "PRIVATE TEXT"}, "totals": {"calls": 999}}
        result = delivery_receipt(before, after, 2, transport)
        encoded = json.dumps(result)
        for private in ("PRIVATE TEXT", "private-project", "private-selection", "a" * 64):
            self.assertNotIn(private, encoded)
        self.assertEqual(result["local_observations"]["matched_observed_tokens_per_deliverable"], 45)
        self.assertIsNone(result["transport"]["totals"])
        self.assertFalse(result["account_quota"]["attributable_to_delivery"])
        self.assertEqual(result["receipt_id"], delivery_receipt(before, after, 2, transport)["receipt_id"])

    def test_compatible_transport_receipt_removes_task_keys_and_commands_save_private(self):
        before, after = self.pair()
        transport = {"schema": "omm-usage-delta-v1", "compatible": True, "reason": None,
                     "totals": {"calls": 1, "failures": 0, "input_chars": 10, "output_chars": 20},
                     "interval": {"start": before["captured_at"], "end": after["captured_at"]},
                     "coverage": {"declared_calls": 1}, "groups": {"origins": [{
                         "origin": "local_client", "purpose": "transport", "delivery": "mechanical",
                         "task_key": "PRIVATE TASK", "calls": 1, "failures": 0, "input_chars": 10, "output_chars": 20}]}}
        result = delivery_receipt(before, after, 1, transport)
        self.assertNotIn("PRIVATE TASK", json.dumps(result))
        self.assertEqual(result["transport"]["declarations"][0]["confidence"], "client_declared")
        for malformed in ({"groups": []}, {"interval": []}, {"groups": {"origins": ["PRIVATE TEXT"]}},
                          {"reason": "dataset_reset"}):
            with self.assertRaises(ValueError):
                delivery_receipt(before, after, 1, transport | malformed)
        with TemporaryDirectory() as folder:
            a, b, t, out = [Path(folder) / name for name in ("before.json", "after.json", "transport.json", "receipt.json")]
            save_new(a, before)
            save_new(b, after)
            save_new(t, transport)
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(main(["delivery", str(a), str(b), "--accepted", "1", "--transport", str(t), "--save", str(out)]), 0)
            self.assertEqual(json.loads(out.read_text()), result)
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)


def has_current_mcp():
    try:
        return importlib.util.find_spec("mcp.server.mcpserver") is not None
    except (ImportError, AttributeError):
        return False


@unittest.skipUnless(has_current_mcp(), "The current optional MCP SDK is required.")
class UsageViewsMCPTests(unittest.TestCase):
    def test_stateful_http_origin_belongs_to_each_request(self):
        import httpx2
        from omm.mcp_server import build_server
        async def run(root):
            server, _ = build_server(root)
            app = server.streamable_http_app(stateless_http=False, json_response=True)
            token = "usage-tests-only-token"
            transport = httpx2.ASGITransport(app=BearerTokenMiddleware(app, token))
            headers = {"Accept": "application/json, text/event-stream", "Authorization": "Bearer " + token}
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765", headers=headers) as client:
                    response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                   "clientInfo": {"name": "usage-tests", "version": "1"}}})
                    self.assertEqual(response.status_code, 200)
                    initialized = response.json()["result"]
                    client.headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
                    client.headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
                    response = await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
                    self.assertEqual(response.status_code, 202)
                    async def call(name, arguments, extra=None):
                        response = await client.post("/mcp", headers=extra or {}, json={"jsonrpc": "2.0", "id": 2,
                            "method": "tools/call", "params": {"name": name, "arguments": arguments}})
                        self.assertEqual(response.status_code, 200)
                        result = response.json()["result"]
                        self.assertFalse(result.get("isError", False))
                        return json.loads(result["content"][0]["text"])
                    await call("list_workstreams", {}, mechanical_headers())
                    await call("list_workstreams", {})
                    await call("list_workstreams", {}, {"X-OMM-Usage-Origin": "PRIVATE-INVALID-VALUE"})
                    await call("list_workstreams", {}, {"X-OMM-Usage-Origin": "agent", "X-OMM-Usage-Delivery": "model"})
                    report = await call("usage_report", {"mode": "compact", "groups": ["origins"]})
                    self.assertEqual(report["totals"]["calls"], 4)
                    self.assertEqual(report["coverage"]["unknown_origin_calls"], 2)
                    self.assertEqual({row["origin"]: row["calls"] for row in report["groups"]["origins"]},
                                     {"local_client": 1, "agent": 1})
            with sqlite3.connect(root / ".omm" / "usage.sqlite3") as db:
                self.assertNotIn("PRIVATE-INVALID-VALUE", "\n".join(db.iterdump()))
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"OMM_SEMANTIC_ENABLED": "false", "OMM_USAGE_ENABLED": "true"}):
            asyncio.run(run(Path(folder)))

    def test_new_parameters_and_observation_does_not_count_itself(self):
        from omm.mcp_server import build_server
        async def run(root):
            server, _ = build_server(root)
            schemas = {tool.name: tool.input_schema for tool in await server.list_tools()}
            self.assertIn("mode", schemas["usage_report"]["properties"])
            async def call(args):
                response = await server.call_tool("usage_report", args)
                self.assertFalse(response.is_error)
                return json.loads(response.content[0].text)
            baseline = await call({"mode": "snapshot", "days": 1})
            first = await call({"mode": "delta", "baseline_id": baseline["snapshot_id"]})
            second = await call({"mode": "delta", "baseline_id": baseline["snapshot_id"], "seen_change_id": first["change_id"]})
            self.assertEqual(second["totals"]["calls"], 0)
            self.assertTrue(second["already_seen"])
            self.assertTrue(second["no_material_change"])
            self.assertFalse(second["should_analyze"])
            self.assertNotIn("runtime_phases", second)
            self.assertIn("runtime_phases", await call({}))
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"OMM_SEMANTIC_ENABLED": "false"}):
            asyncio.run(run(Path(folder)))


if __name__ == "__main__":
    unittest.main()
