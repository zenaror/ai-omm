import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from omm.usage_local import (compare, counters, load_receipt, main, quota_observation,
                             save_new, snapshot, summarize, utc)


def event(t, inp, out, cache=0, reasoning=0):
    return {"timestamp": t, "type": "event_msg", "payload": {
        "type": "token_count", "info": {
            "total_token_usage": {"input_tokens": inp, "cached_input_tokens": cache,
                                  "output_tokens": out, "reasoning_output_tokens": reasoning},
            "last_token_usage": {"input_tokens": 999999}},
        "rate_limits": {"primary": {"used_percent": 80}}}}


class LocalUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.project = self.home / "project"
        self.project.mkdir()
        (self.home / "sessions").mkdir()
        (self.home / "archived_sessions").mkdir()

    def write(self, folder, name, identity, events, project=None):
        path = self.home / folder / name
        meta = {"type": "session_meta", "payload": {"id": identity,
                "cwd": str(project or self.project), "secret": "not-exported"}}
        path.write_text("".join(json.dumps(x) + "\n" for x in [meta, *events]),
                        encoding="utf-8")
        return path

    def snap(self, day, quota=None):
        return snapshot(self.home, "project", self.project, quota,
                        utc(f"2026-12-{day:02d}T00:00:00Z"))

    def test_cumulative_not_sum_and_duplicate_copy(self):
        events = [event("2026-12-01T01:00:00Z", 100, 20, 30, 10),
                  event("2026-12-01T02:00:00Z", 200, 40, 70, 20)]
        self.write("sessions", "a.jsonl", "one", events + [events[-1]])
        self.write("archived_sessions", "copy.jsonl", "one", events)
        result = self.snap(2)
        summary = summarize(result)
        self.assertEqual(summary["observed_sessions"], 1)
        self.assertEqual(summary["observed_input_plus_output"], 240)
        self.assertEqual(summary["coverage"]["duplicate_files"], 1)
        self.assertNotIn("not-exported", json.dumps(result))
        self.assertNotIn(str(self.project), json.dumps(result))

    def test_interval_separates_new_and_missing_and_quota(self):
        t1, t2 = "2026-12-01T01:00:00Z", "2026-12-02T01:00:00Z"
        self.write("sessions", "a.jsonl", "one", [event(t1, 100, 20)])
        lost = self.write("sessions", "b.jsonl", "two", [event(t1, 30, 5)])
        reset = "2026-12-09T00:00:00Z"
        before = self.snap(2, quota_observation("weekly", 10, reset))
        lost.unlink()
        self.write("sessions", "a.jsonl", "one", [event(t1, 100, 20), event(t2, 160, 30)])
        self.write("sessions", "c.jsonl", "three", [event(t2, 500, 50)])
        after = self.snap(3, quota_observation("weekly", 15, reset))
        result = compare(before, after, 2)
        self.assertEqual(result["matched_input_plus_output"], 70)
        self.assertEqual(result["new_sessions_input_plus_output"], 550)
        self.assertEqual(result["missing_sessions"], 1)
        self.assertEqual(result["matched_observed_tokens_per_deliverable"], 35)
        self.assertEqual(result["account_quota_delta_percentage_points"], 5)
        after["quota"] = quota_observation("weekly", 18, "2026-12-10T00:00:00Z")
        self.assertIsNone(compare(before, after)["account_quota_delta_percentage_points"])

    def test_counter_regression_and_conflicting_duplicate(self):
        t1, t2 = "2026-12-01T01:00:00Z", "2026-12-01T02:00:00Z"
        self.write("sessions", "a.jsonl", "one", [event(t1, 100, 20), event(t2, 99, 20)])
        self.write("sessions", "b.jsonl", "two", [event(t1, 100, 20)])
        self.write("archived_sessions", "copy.jsonl", "two", [event(t1, 101, 20)])
        result = self.snap(2)
        self.assertEqual(result["conflicting_sessions"], 2)
        self.assertEqual(result["sessions"], {})

    def test_scope_and_unsupported_and_partial(self):
        t = "2026-12-01T01:00:00Z"
        other = self.home / "other"
        other.mkdir()
        self.write("sessions", "a.jsonl", "one", [event(t, 100, 20)], other)
        bad = event(t, 10, 5)
        bad["payload"]["info"]["total_token_usage"]["cached_input_tokens"] = 11
        self.write("sessions", "b.jsonl", "two", [bad])
        p = self.write("sessions", "c.jsonl", "three", [event(t, 40, 5)])
        with p.open("a", encoding="utf-8") as stream:
            stream.write('{"type": "event_msg", "payload": {"type": "token_count"')
        result = self.snap(2)
        self.assertEqual(summarize(result)["observed_input_plus_output"], 45)
        self.assertEqual(result["coverage"]["unsupported_usage_events"], 1)
        self.assertEqual(result["coverage"]["partial_lines"], 1)
        with self.assertRaises(ValueError):
            counters({"input_tokens": 1})

    def test_receipt_no_overwrite_and_scope_validation(self):
        self.write("sessions", "a.jsonl", "one", [event("2026-12-01T01:00:00Z", 1, 2)])
        before = self.snap(2)
        path = self.home / "receipt.json"
        save_new(path, before)
        self.assertEqual(load_receipt(path), before)
        with self.assertRaises(FileExistsError):
            save_new(path, before)
        after = self.snap(3)
        after["scope"] = "other"
        with self.assertRaises(ValueError):
            compare(before, after)

    def test_future_events_and_rate_limit_only(self):
        t1, t2 = "2026-12-01T01:00:00Z", "2026-12-03T00:00:00Z"
        self.write("sessions", "a.jsonl", "one", [
            event(t1, 10, 4), {"type": "event_msg", "timestamp": t1,
            "payload": {"type": "token_count", "info": None}}, event(t2, 50, 5)])
        self.assertEqual(summarize(self.snap(2))["observed_input_plus_output"], 14)

    def test_main_returns_error_without_overwrite(self):
        path = self.home / "exists.json"
        path.write_text("unchanged", encoding="utf-8")
        self.assertEqual(main(["snapshot", "--codex-home", str(self.home),
                         "--scope", "project", "--save", str(path)]), 2)
        self.assertEqual(path.read_text(), "unchanged")


if __name__ == "__main__":
    unittest.main()
