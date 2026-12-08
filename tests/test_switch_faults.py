"""Hot-switch fault tests (second incident).

Covers both failure modes and the fixed semantics:

* inotify fd >= 1024: select()-based waiting breaks, poll() works; the
  manager health-gate rejects a watcher whose wait path is broken instead of
  reporting success; the fixed watcher really switches under fd pressure.
* directory not listable (chmod 0333, reports still readable by path):
  repeated failed switches leak zero inotify descriptors (verified via
  /proc/self/fd), keep the previous watcher and leave the generation
  unchanged; after the fault clears the retry succeeds.
"""
import os
import time

import pytest

from prepress.config import Settings
from prepress.hotfix import HotPatchManager
from prepress.inotify_ctypes import Inotify
from prepress.publisher import PrepressPublisher
from prepress.store import ReportStore
from prepress.watchers import DirectoryWatchWatcher, WatcherHandle


def wait_until(predicate, timeout: float = 4.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def inotify_fds() -> set[int]:
    out = set()
    for name in os.listdir("/proc/self/fd"):
        try:
            if "inotify" in os.readlink(f"/proc/self/fd/{name}"):
                out.add(int(name))
        except OSError:
            pass
    return out


@pytest.fixture
def fd_pressure():
    """Hold >1024 fds open so a new inotify fd lands above FD_SETSIZE."""
    fds = []
    try:
        while True:
            fd = os.open("/dev/null", os.O_RDONLY)
            fds.append(fd)
            if fd >= 1030:
                break
        yield fds
    finally:
        for fd in fds:
            os.close(fd)


needs_non_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="permission-based fault injection requires a non-root user"
)


# ---------------------------------------------------------------- fd >= 1024
def test_select_wait_fails_above_fd_1024_poll_works(fd_pressure):
    import select as _select

    ino = Inotify()  # fixed wait impl
    try:
        assert ino.fd >= 1024
        with pytest.raises(ValueError):
            _select.select([ino.fd], [], [], 0.0)
        assert ino.wait_readable(0.0) in (True, False)  # poll(): no raise
        ino.self_test()
    finally:
        ino.close()

    legacy = Inotify(wait_impl="select")  # historical wait path
    try:
        with pytest.raises(ValueError):
            legacy.wait_readable(0.0)
    finally:
        legacy.close()


def test_dir_watch_switch_works_with_fd_above_1024(tmp_path, fd_pressure):
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")
    store = ReportStore()
    hpm = HotPatchManager(store, Settings(report_file=path, poll_interval_ms=10))
    try:
        hpm.start_initial("poll")
        outcome = hpm.apply("dir-watch", operator="fd-test")
        assert outcome.switched and outcome.active_mode == "dir-watch" and not outcome.degraded
        ino = getattr(hpm.current.watcher, "_ino")
        assert ino.fd >= 1024, "the test only means something if the fd is really >= 1024"
        r = pub.publish("stop")
        assert wait_until(lambda: store.find_report(r.seq) is not None, timeout=3)
        assert store.find_report(r.seq).source.startswith("dir-inotify")
        assert store.get_alert(r.seq).status.value == "open"
    finally:
        hpm.shutdown()


def test_broken_wait_impl_is_rejected_and_previous_kept(tmp_path, fd_pressure):
    """The incident shape: a watcher that cannot wait must not be committed."""
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")
    store = ReportStore()
    settings = Settings(report_file=path, poll_interval_ms=10, inotify_wait_impl="select")
    hpm = HotPatchManager(store, settings)
    try:
        hpm.start_initial("poll")
        gen0 = hpm.generation
        outcome = hpm.apply("dir-watch", operator="fd-test")
        assert not outcome.switched and outcome.degraded
        assert outcome.active_mode == "poll"
        assert "out of range" in outcome.reason
        assert outcome.generation == gen0  # generation unchanged on failure
        assert outcome.record is not None and outcome.record.outcome == "kept-previous"
        assert hpm.current.alive
        # The kept poll watcher keeps receiving.
        r = pub.publish("stop")
        assert wait_until(lambda: store.find_report(r.seq) is not None, timeout=3)
    finally:
        hpm.shutdown()


# ------------------------------------------------------- unlistable directory
@needs_non_root
def test_failed_setup_releases_inotify_fd(tmp_path):
    path = tmp_path / "current.json"
    PrepressPublisher(path).publish("pass")
    store = ReportStore()
    os.chmod(tmp_path, 0o333)
    try:
        before = inotify_fds()
        handle = WatcherHandle(DirectoryWatchWatcher(path, store)).start()
        handle.stop()
        assert handle.watcher.setup_error is not None
        assert "Permission denied" in handle.watcher.setup_error
        assert inotify_fds() == before  # zero leaked descriptors
    finally:
        os.chmod(tmp_path, 0o755)


@needs_non_root
def test_20_failed_switch_attempts_no_leak_generation_unchanged_then_retry(tmp_path):
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")
    store = ReportStore()
    hpm = HotPatchManager(store, Settings(report_file=path, poll_interval_ms=10))
    try:
        hpm.start_initial("poll")
        assert wait_until(lambda: store.find_report(1) is not None)
        gen0 = hpm.generation

        os.chmod(tmp_path, 0o333)  # not listable; reports still readable by path
        try:
            fds_before = inotify_fds()
            outcomes = [hpm.apply("dir-watch", operator="retry-test") for _ in range(20)]
            assert all(
                (not oc.switched) and oc.degraded and oc.active_mode == "poll"
                and oc.generation == gen0 and "Permission denied" in oc.reason
                for oc in outcomes
            )
            assert hpm.generation == gen0  # switch generation unchanged
            assert inotify_fds() == fds_before  # /proc: zero new inotify fds
            assert hpm.current.alive
            # Service continuity during the fault: poll still receives.
            r = pub.publish("stop")
            assert wait_until(lambda: store.find_report(r.seq) is not None, timeout=3)
        finally:
            os.chmod(tmp_path, 0o755)

        # Fault cleared: the retry switches to dir-watch.
        outcome = hpm.apply("dir-watch", operator="retry-test")
        assert outcome.switched and outcome.active_mode == "dir-watch"
        assert outcome.generation == gen0 + 1
        r2 = pub.publish("stop")
        assert wait_until(lambda: store.find_report(r2.seq) is not None, timeout=3)
        assert store.find_report(r2.seq).source.startswith("dir-inotify")
    finally:
        hpm.shutdown()


@needs_non_root
def test_fallback_to_poll_when_no_previous_watcher(tmp_path):
    """apply() before any watcher is running: requested strategy fails and
    there is no previous watcher to keep -> degraded poll fallback."""
    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")
    store = ReportStore()
    hpm = HotPatchManager(store, Settings(report_file=path, poll_interval_ms=10))
    try:
        os.chmod(tmp_path, 0o333)
        try:
            outcome = hpm.apply("dir-watch", operator="fallback-test")
            assert not outcome.switched and outcome.degraded
            assert outcome.active_mode == "poll"
            assert outcome.record is not None and outcome.record.outcome == "fallback-poll"
            assert outcome.record.fallback_used == "poll"
            assert outcome.generation == 1  # a real swap happened (none -> poll)
            r = pub.publish("stop")
            assert wait_until(lambda: store.find_report(r.seq) is not None, timeout=3)
        finally:
            os.chmod(tmp_path, 0o755)
        # And once the fault clears, dir-watch can still be reached.
        outcome2 = hpm.apply("dir-watch", operator="fallback-test")
        assert outcome2.switched and outcome2.active_mode == "dir-watch"
    finally:
        hpm.shutdown()


@needs_non_root
def test_hotfix_api_reports_actual_mode_and_degradation(tmp_path):
    """End-to-end through the FastAPI app: degraded response shape."""
    from fastapi.testclient import TestClient

    from prepress.api import create_app

    path = tmp_path / "current.json"
    pub = PrepressPublisher(path)
    pub.publish("pass")
    settings = Settings(report_file=path, watcher_mode="poll", poll_interval_ms=10)
    app = create_app(settings)
    with TestClient(app) as client:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get("/api/reports/1").status_code == 200:
                break
            time.sleep(0.02)
        gen0 = client.get("/health").json()["hotfix_generation"]

        os.chmod(tmp_path, 0o333)
        try:
            resp = client.post("/api/admin/hotfix", json={
                "strategy": "dir-watch", "operator": "api-test", "reason": "dir not listable"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True
            assert body["switched"] is False
            assert body["degraded"] is True
            assert body["requested_strategy"] == "dir-watch"
            assert body["active_mode"] == "poll"  # actual mode that keeps receiving
            assert "Permission denied" in body["degraded_reason"]
            assert body["generation"] == gen0  # generation unchanged
            assert body["hotfix"]["outcome"] == "kept-previous"
            assert body["watcher"]["mode"] == "poll"
            assert client.get("/health").json()["hotfix_generation"] == gen0
        finally:
            os.chmod(tmp_path, 0o755)

        resp2 = client.post("/api/admin/hotfix", json={
            "strategy": "dir-watch", "operator": "api-test", "reason": "fault cleared"})
        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["switched"] is True and body2["degraded"] is False
        assert body2["active_mode"] == "dir-watch"
        assert body2["generation"] == gen0 + 1
        assert body2["hotfix"]["outcome"] == "applied"

        r = pub.publish("stop")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get(f"/api/alerts/{r.seq}").status_code == 200:
                break
            time.sleep(0.02)
        assert client.get(f"/api/reports/{r.seq}").status_code == 200
        assert client.get(f"/api/alerts/{r.seq}").json()["status"] == "open"
