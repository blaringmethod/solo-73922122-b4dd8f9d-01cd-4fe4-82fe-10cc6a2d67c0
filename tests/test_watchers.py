"""Publisher atomic-replace and watcher behaviour tests (real inotify)."""
import json
import time

import pytest

from prepress.config import Settings
from prepress.hotfix import HotPatchManager
from prepress.publisher import PrepressPublisher
from prepress.store import ReportStore
from prepress.watchers import DirectoryWatchWatcher, PollingWatcher, LegacyInodeWatcher


def wait_until(predicate, timeout: float = 4.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_publisher_seq_monotonic_and_replaces_same_inode_path(tmp_path):
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    r1 = pub.publish("pass")
    ino1 = path.stat().st_ino
    assert r1.seq == 1 and json.loads(path.read_text())["seq"] == 1
    r2 = pub.publish("stop")
    ino2 = path.stat().st_ino
    assert r2.seq == 2 and r2.verdict.value == "stop" and r2.conclusion_cn == "停印"
    # Atomic rename gives a fresh inode at the same path.
    assert ino1 != ino2
    # No temp files left behind.
    leftovers = list(tmp_path.glob(".current-*.tmp"))
    assert leftovers == []
    # A second publisher instance continues numbering from the file.
    pub2 = PrepressPublisher(path)
    assert pub2.next_seq == 3
    r3 = pub2.publish("pass")
    assert r3.seq == 3
    with pytest.raises(ValueError):
        pub.publish("pass", seq=1)


def test_legacy_watcher_misses_stop_after_replace_then_hotfix_recovers(tmp_path):
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")  # #1 exists before watcher start
    store = ReportStore()
    hpm = HotPatchManager(store, Settings(report_file=path, poll_interval_ms=20))
    try:
        hpm.start_initial("legacy")
        assert wait_until(lambda: store.find_report(1) is not None)

        r2 = pub.publish("stop")  # atomic replacement -> legacy misses
        time.sleep(0.8)
        assert store.find_report(2) is None
        assert store.report_seqs == [1]
        bug_events = [e for e in hpm.current.watcher.event_log if "BUG" in str(e.get("decision"))]
        assert bug_events, "legacy event log should record the inode-invalidation bug"

        # In-process hot fix to directory watch: reconcile recovers #2.
        outcome = hpm.apply("dir-watch", operator="test")
        assert outcome.switched and outcome.active_mode == "dir-watch" and not outcome.degraded
        rec = outcome.record
        assert rec is not None and rec.strategy == "dir-watch" and rec.fallback_used is None
        assert rec.outcome == "applied" and rec.generation == 1
        assert wait_until(lambda: store.find_report(2) is not None, timeout=3)
        assert store.get_alert(2).status.value == "open"

        # New reports are caught live.
        r3 = pub.publish("stop")
        assert wait_until(lambda: store.find_report(3) is not None, timeout=3)
    finally:
        hpm.shutdown()


def test_directory_watcher_catches_20_reports_at_500ms_grid(tmp_path):
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    store = ReportStore()
    watcher = DirectoryWatchWatcher(path, store)
    from prepress.watchers import WatcherHandle

    handle = WatcherHandle(watcher).start()
    try:
        reports = pub.publish_pattern(
            20, interval_s=0.05, pattern=["pass", "pass", "stop"], cadence=True
        )
        assert len(reports) == 20
        assert wait_until(lambda: store.report_count == 20, timeout=5)
        assert store.report_seqs == list(range(1, 21))
        stops = [s.report_seq for s in store.list_alerts()]
        assert stops == [3, 6, 9, 12, 15, 18]
    finally:
        handle.stop()


def test_polling_watcher_detects_replacements(tmp_path):
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    store = ReportStore()
    watcher = PollingWatcher(path, store, interval_s=0.01)
    from prepress.watchers import WatcherHandle

    handle = WatcherHandle(watcher).start()
    try:
        for i in range(1, 6):
            pub.publish("stop" if i == 4 else "pass")
            assert wait_until(lambda i=i: store.find_report(i) is not None, timeout=3)
        assert store.get_alert(4).report_seq == 4
    finally:
        handle.stop()


def test_hotfix_swap_with_concurrent_single_report_is_lossless(tmp_path):
    """A report published while the blue/green swap is in flight is queryable."""
    import threading

    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")  # #1
    store = ReportStore()
    hpm = HotPatchManager(store, Settings(report_file=path, poll_interval_ms=10))
    try:
        hpm.start_initial("legacy")
        assert wait_until(lambda: store.find_report(1) is not None)
        pub.publish("stop")  # #2 missed by legacy
        time.sleep(0.5)

        # Race a #3 publication against the hotfix call.
        def publish_late():
            time.sleep(0.02)
            pub.publish("stop")

        t = threading.Thread(target=publish_late)
        t.start()
        outcome = hpm.apply("dir-watch", operator="race-test")
        t.join()
        assert outcome.switched and outcome.active_mode == "dir-watch"
        assert wait_until(lambda: store.find_report(3) is not None, timeout=5)
        # #2 is recovered by the new watcher's reconcile at some point; the
        # hard guarantee under test is the in-flight #3.
        assert store.find_report(3) is not None
    finally:
        hpm.shutdown()
