"""Reproduce synthetic UTF-8 response sizes without a model, network or live data.

Run from the repository: python3 -m tests.measure_usage_views
"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from omm.usage import UsageRecorder


def measure():
    with TemporaryDirectory() as folder, patch.dict(os.environ, {
            "OMM_USAGE_ENABLED": "true", "OMM_USAGE_RETENTION_DAYS": "30"}):
        usage = UsageRecorder(Path(folder))
        for index in range(120):
            usage._record(f"tool_{index:03}", f"project_{index % 4}", 100 + index, 1000 + index,
                          5 + index, index % 10 == 0, "TIMEOUT" if index % 10 == 0 else None)
        def capture(**kwargs):
            response = usage.report(days=1, **kwargs)
            size = len(json.dumps(response, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8"))
            return response, {"utf8_json_bytes": size, "report_calls": 1}
        full, full_size = capture()
        compact, compact_size = capture(mode="compact")
        _, tools_size = capture(mode="compact", groups=["tools", "errors"], top=5)
        baseline, baseline_size = capture(mode="snapshot")
        idle, idle_size = capture(mode="delta", baseline_id=baseline["snapshot_id"])
        usage._record("context", "project_0", 10, 20, 5, True, "TIMEOUT")
        changed, changed_size = capture(mode="delta", baseline_id=baseline["snapshot_id"], groups=["tools", "errors"])
        replay, _ = capture(mode="delta", baseline_id=baseline["snapshot_id"], seen_change_id=changed["change_id"])
        return {"fixture": {"groups": 120, "calls": full["totals"]["calls"], "projects": 4},
                "full": full_size, "compact_totals": compact_size, "compact_tools_errors_top5": tools_size,
                "snapshot_setup": baseline_size, "delta_idle": idle_size, "delta_new_failure": changed_size,
                "compact_byte_reduction_percent": round(100 * (1 - compact_size["utf8_json_bytes"] / full_size["utf8_json_bytes"]), 2),
                "report_call_reduction_per_poll": 0, "model_calls": 0, "network_calls": 0,
                "totals_preserved": compact["totals"] == full["totals"],
                "idle_should_analyze": idle["should_analyze"], "new_failure_should_analyze": changed["should_analyze"],
                "replay_should_analyze": replay["should_analyze"],
                "measurement": "Synthetic compact UTF-8 JSON body, excluding SDK/envelope/network overhead. Local report function calls; no billing claim."}


if __name__ == "__main__":
    print(json.dumps(measure(), ensure_ascii=False, indent=2))
