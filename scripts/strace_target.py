#!/usr/bin/env python3
"""Deterministic syscall driver for scripts/strace_watch.sh.

It runs the REAL watcher classes and the REAL atomic publisher, emitting
``STAGE`` markers on stdout so an strace log can be correlated with the
application timeline:

    STAGE seed-1-pass
    STAGE legacy-add-watch
    STAGE replace-2-stop           <- temp file + rename() onto current.json
    RESULT legacy-captured-2=...
    STAGE hotfix-dir-watch         (only in mode=fixed/both)
    STAGE replace-3-stop-after-fix

Under strace you should see, for the legacy run:
  inotify_add_watch(fd, ".../current.json", IN_MODIFY|...)   # pinned inode
  openat(... ".current-*.tmp" ...), renameat2(...) / rename(...)
  read(inotify_fd, ...) with IN_DELETE_SELF|IN_IGNORED on the old wd
and for the fixed run:
  inotify_add_watch(fd, ".../work-fixed", IN_CREATE|IN_MOVED_TO|...)  # directory
  read(...) with IN_MOVED_TO name="current.json"

Usage:
    python3 scripts/strace_target.py --mode legacy --workdir /tmp/strace-work/legacy
    python3 scripts/strace_target.py --mode fixed  --workdir /tmp/strace-work/fixed
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

from prepress.config import Settings  # noqa: E402
from prepress.hotfix import HotPatchManager  # noqa: E402
from prepress.publisher import PrepressPublisher  # noqa: E402
from prepress.store import ReportStore  # noqa: E402


def wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["legacy", "fixed", "both"], default="both")
    parser.add_argument("--workdir", required=True)
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    report_file = workdir / "current.json"

    def stage(msg: str) -> None:
        print(f"STAGE {msg} t={time.time():.6f}", flush=True)

    publisher = PrepressPublisher(report_file)
    store = ReportStore()
    settings = Settings(report_file=report_file, watcher_mode="legacy", poll_interval_ms=20)
    hpm = HotPatchManager(store, settings)

    try:
        stage("seed-1-pass")
        r1 = publisher.publish("pass", summary="strace 目标 #1 放行")
        print(f"SEED seq={r1.seq} file={report_file} inode={report_file.stat().st_ino}", flush=True)

        stage("legacy-start-add-watch")
        hpm.start_initial("legacy")
        wait_for(lambda: store.find_report(r1.seq) is not None)
        legacy = hpm.current
        print("LEGACY_WATCH_STATUS " + json.dumps(legacy.status(), ensure_ascii=False, default=str), flush=True)
        time.sleep(0.3)

        stage("replace-2-stop")
        r2 = publisher.publish("stop", summary="strace 目标 #2 停印（原子替换同一正式文件）")
        print(f"REPLACE seq={r2.seq} new_inode={report_file.stat().st_ino}", flush=True)
        wait_for(lambda: store.find_report(r2.seq) is not None, 1.2)
        time.sleep(0.6)
        captured_2 = store.find_report(r2.seq) is not None
        print(f"RESULT legacy-captured-2={captured_2}", flush=True)
        print("LEGACY_EVENT_LOG " + json.dumps(list(legacy.watcher.event_log), ensure_ascii=False), flush=True)

        if args.mode in ("fixed", "both"):
            stage("hotfix-apply-dir-watch")
            outcome = hpm.apply("dir-watch", operator="strace-demo", reason="strace 观察热修")
            rec = outcome.record
            print(f"HOTFIX generation={rec.generation} strategy={outcome.active_mode} "
                  f"watermark={rec.watermark_seq}", flush=True)
            wait_for(lambda: store.find_report(r2.seq) is not None, 3.0)
            print(f"RESULT reconcile-recovered-2={store.find_report(r2.seq) is not None}", flush=True)
            time.sleep(0.2)

            stage("replace-3-stop-after-fix")
            r3 = publisher.publish("stop", summary="strace 目标 #3 停印（修复后）")
            wait_for(lambda: store.find_report(r3.seq) is not None, 3.0)
            fixed = hpm.current
            print(f"RESULT fixed-captured-3={store.find_report(r3.seq) is not None}", flush=True)
            print("FIXED_EVENT_LOG " + json.dumps(list(fixed.watcher.event_log)[-25:], ensure_ascii=False), flush=True)

        stage("done")
        # In pure legacy mode the miss is the expected outcome; the driver's
        # success means the scenario ran, not that the bug is absent.
        return 0
    finally:
        hpm.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
