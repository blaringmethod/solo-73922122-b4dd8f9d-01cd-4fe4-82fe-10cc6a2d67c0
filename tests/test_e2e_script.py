"""Runs the shipped end-to-end verification script as a real subprocess.

This exercises the exact acceptance path (spawned uvicorn + real HTTP + real
inotify + the 20x500ms burst and P95 gate) and keeps the measured artifact.
Requires fastapi/uvicorn in the interpreter running pytest.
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
    assert burst["count"] == 20
    assert burst["latency_ms"]["p95_linear"] <= 150
    assert burst["latency_ms"]["p95_nearest_rank"] <= 150
