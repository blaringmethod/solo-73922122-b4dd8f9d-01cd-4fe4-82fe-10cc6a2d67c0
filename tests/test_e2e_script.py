"""Runs the shipped end-to-end verification script as a real subprocess.

This exercises the exact acceptance path (spawned uvicorn + real HTTP + real
inotify + the 24x200ms stop-report burst with a mid-burst hot switch and retry,
plus the P95<=120ms gate and the /proc inotify-fd leak check) and keeps the
measured artifact.  Requires fastapi/uvicorn in the interpreter running pytest.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _has_web_stack() -> bool:
    import importlib.util

    return importlib.util.find_spec("fastapi") is not None and importlib.util.find_spec("uvicorn") is not None


pytestmark = pytest.mark.skipif(not _has_web_stack(), reason="fastapi/uvicorn not installed in this interpreter")


def test_verify_e2e_script_passes(tmp_path):
    outdir = tmp_path / "e2e"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_e2e.py"), "--outdir", str(outdir)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, (
        f"verify_e2e exited {proc.returncode}\n--- stdout tail ---\n{proc.stdout[-5000:]}\n"
        f"--- stderr tail ---\n{proc.stderr[-3000:]}"
    )
    report = json.loads((outdir / "verification-report.json").read_text(encoding="utf-8"))
    assert report["summary"]["failed"] == 0, report["checks"]
    burst = report["burst"]
    assert burst["all_queryable"] is True
    assert burst["count"] == 24
    assert burst["interval_s"] == 0.2
    assert burst["latency_ms"]["p95_linear"] <= 120
    assert burst["latency_ms"]["p95_nearest_rank"] <= 120
    # The mid-burst switch degraded (fault injected) and the retry succeeded.
    s1 = report["burst_switches"]["attempt_1"]["response"]
    s2 = report["burst_switches"]["attempt_2_retry"]["response"]
    assert s1["switched"] is False and s1["degraded"] is True and s1["active_mode"] == "poll"
    assert s2["switched"] is True and s2["active_mode"] == "dir-watch"
    # 20 failed API switch attempts leaked zero inotify fds in the server process.
    leak = report["fd_leak_check"]
    assert leak["new_inotify_fds"] == []
    assert leak["generations_seen"] == [leak["generation_before"]]
