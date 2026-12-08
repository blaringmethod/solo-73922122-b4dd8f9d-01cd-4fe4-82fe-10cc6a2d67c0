"""File monitors for the formal report file.

The incident baseline is :class:`LegacyInodeWatcher`: it adds an inotify watch
**directly on the formal path** once at startup.  The prepress program publishes
by writing a temp file and ``rename()``-ing it over the formal path.  After
that atomic replacement the path points at a brand-new inode; the watch
descriptor still refers to the old inode, which receives
``IN_DELETE_SELF``/``IN_IGNORED`` and is removed by the kernel.  The legacy
loop only handles ``IN_MODIFY`` and never re-adds the watch, so every report
published afterwards -- including the 停印 report -- is missed (替换后停印漏报).

The hot fix replaces the live watcher with :class:`DirectoryWatchWatcher`,
which watches the **parent directory** for ``IN_MOVED_TO`` of the target name
and performs an immediate reconcile on start (closing the swap gap).
:class:`PollingWatcher` is a dependency-free fallback.

Hot-switch hardening (second incident)
--------------------------------------
* ``Inotify.wait_readable`` uses ``select.poll()``: the historical
  ``select.select()`` raises ``ValueError`` for fds >= 1024, which killed the
  freshly swapped-in watcher loop *after* the switch API had already reported
  success (next 停印 report missed).  ``DirectoryWatchWatcher.setup`` also
  self-tests the wait path so any residual wait failure fails the switch
  synchronously instead.
* :meth:`BaseWatcher.run` calls ``teardown()`` on every exit path; a failed
  ``setup()`` (e.g. directory not listable -> ``inotify_add_watch`` EACCES)
  no longer leaks the inotify descriptor.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .inotify_ctypes import (
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_DELETE,
    IN_DELETE_SELF,
    IN_IGNORED,
    IN_MODIFY,
    IN_MOVE_SELF,
    IN_MOVED_FROM,
    IN_MOVED_TO,
    Inotify,
    mask_names,
)
from .models import Report
from .store import ReportStore
from .models import _iso  # reuse timestamp formatting


class BaseWatcher:
    mode = "base"
    display_name = "base-watcher"

    def __init__(self, report_file: str | Path, store: ReportStore) -> None:
        self.path = Path(report_file)
        self.store = store
        self.stats: dict[str, Any] = {
            "events": 0,
            "reads": 0,
            "ingested_new": 0,
            "duplicates": 0,
            "errors": 0,
            "missing_file": 0,
            "last_error": None,
            "last_ingested_seq": None,
            "last_ingested_at_ns": None,
        }
        self.event_log: deque[dict[str, Any]] = deque(maxlen=120)
        self.setup_error: str | None = None
        self._started_ns = time.time_ns()

    # ------------------------------------------------------------- helpers
    def log_event(self, **entry: Any) -> None:
        entry.setdefault("ts", _iso(time.time_ns()))
        self.event_log.append(entry)

    def _read_current(self) -> Report:
        """Read and parse the formal file, retrying transient partial reads."""
        last_exc: Exception | None = None
        for _ in range(3):
            try:
                raw = self.path.read_bytes()
                return Report.from_dict(json.loads(raw.decode("utf-8")))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:  # partial write
                last_exc = exc
                time.sleep(0.005)
        assert last_exc is not None
        raise last_exc

    def ingest_current(self, source: str) -> Report | None:
        try:
            report = self._read_current()
        except FileNotFoundError:
            self.stats["missing_file"] += 1
            return None
        except Exception as exc:  # noqa: BLE001 - watcher must never die on a bad file
            self.stats["errors"] += 1
            self.stats["last_error"] = f"{type(exc).__name__}: {exc}"
            self.log_event(decision=f"read/parse failed: {self.stats['last_error']}")
            return None
        self.stats["reads"] += 1
        _, inserted = self.store.ingest(report, source=source)
        if inserted:
            self.stats["ingested_new"] += 1
        else:
            self.stats["duplicates"] += 1
        self.stats["last_ingested_seq"] = report.seq
        self.stats["last_ingested_at_ns"] = time.time_ns()
        return report

    def signature(self) -> tuple[int, int, int, int] | None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    # ------------------------------------------------------- lifecycle API
    def setup(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def loop(self, stop: threading.Event) -> None:  # pragma: no cover
        raise NotImplementedError

    def teardown(self) -> None:
        return None

    def run(self, stop: threading.Event, ready: threading.Event) -> None:
        # ``teardown()`` runs on EVERY exit path.  The pre-fix lifecycle
        # returned early on a failed setup() without releasing the inotify
        # descriptor, so each failed hot-switch attempt leaked one inotify fd
        # (visible in /proc/<pid>/fd).
        try:
            try:
                self.setup()
            except Exception as exc:  # noqa: BLE001 - reported via handle.status
                self.setup_error = f"{type(exc).__name__}: {exc}"
                self.stats["errors"] += 1
                self.stats["last_error"] = self.setup_error
                self.log_event(decision=f"setup failed: {self.setup_error}")
                ready.set()
                return
            ready.set()
            try:
                self.loop(stop)
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                self.stats["last_error"] = f"{type(exc).__name__}: {exc}"
                self.log_event(decision=f"loop exited: {self.stats['last_error']}")
        finally:
            self.teardown()

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "name": self.display_name,
            "setup_error": self.setup_error,
            "started_at": _iso(self._started_ns),
            "stats": dict(self.stats),
            "last_events": list(self.event_log)[-25:],
        }


class LegacyInodeWatcher(BaseWatcher):
    """BUGGY baseline monitor shipped with the original prepress duty service."""

    mode = "legacy"
    display_name = "legacy-inode-watch (BUG: pinned to first inode, no re-watch)"

    def __init__(self, report_file: str | Path, store: ReportStore, wait_impl: str = "poll") -> None:
        super().__init__(report_file, store)
        self._wait_impl = wait_impl
        self._ino: Inotify | None = None
        self._wd_file: int | None = None

    def setup(self) -> None:
        self._ino = Inotify(wait_impl=self._wait_impl)
        try:
            # Watch the formal PATH.  inotify resolves it to the inode that
            # exists right now; atomic replacement later changes the directory
            # entry but not this watch.
            mask = IN_MODIFY | IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED
            self._wd_file = self._ino.add_watch(self.path, mask)
        except BaseException:
            # Release the descriptor immediately if the watch cannot be
            # installed (run()'s finally-teardown is the second safety net).
            self._ino.close()
            self._ino = None
            raise
        self.log_event(
            decision=(
                f"inotify_add_watch(path={self.path!s}, wd={self._wd_file}, "
                f"mask={mask:#x} {mask_names(mask)}) on current inode"
            )
        )
        # Initial load of the report already present at process start.
        self.ingest_current("legacy-initial-load")

    def loop(self, stop: threading.Event) -> None:
        assert self._ino is not None
        while not stop.is_set():
            if not self._ino.wait_readable(0.05):
                continue
            try:
                events = self._ino.read_events()
            except OSError as exc:
                self.stats["last_error"] = f"read_events: {exc}"
                continue
            for ev in events:
                self.stats["events"] += 1
                names = mask_names(ev.mask)
                if ev.wd == self._wd_file and (ev.mask & IN_MODIFY):
                    self.log_event(
                        wd=ev.wd, mask=hex(ev.mask), names=names, name=ev.name,
                        decision="IN_MODIFY on watched inode -> read formal file",
                    )
                    self.ingest_current("legacy-inotify-IN_MODIFY")
                elif ev.mask & (IN_DELETE_SELF | IN_IGNORED | IN_MOVE_SELF):
                    # THE BUG: the watched inode was replaced/unlinked.  The
                    # kernel has dropped the watch; the legacy code ignores
                    # these events and never calls inotify_add_watch again,
                    # so the new formal file (and its 停印 report) is invisible.
                    self.log_event(
                        wd=ev.wd, mask=hex(ev.mask), names=names, name=ev.name,
                        decision=(
                            "BUG: watched inode invalidated by atomic replace "
                            "(DELETE_SELF/IGNORED); no re-add_watch -> "
                            "subsequent reports missed"
                        ),
                    )
                else:
                    self.log_event(
                        wd=ev.wd, mask=hex(ev.mask), names=names, name=ev.name,
                        decision="unhandled event -> ignored by legacy monitor",
                    )

    def teardown(self) -> None:
        if self._ino is not None:
            self._ino.close()
            self._ino = None


class DirectoryWatchWatcher(BaseWatcher):
    """Fixed monitor: watch the directory and follow the formal file name."""

    mode = "dir-watch"
    display_name = "dir-watch-replace-safe (watch parent for MOVED_TO + reconcile)"

    def __init__(self, report_file: str | Path, store: ReportStore, wait_impl: str = "poll") -> None:
        super().__init__(report_file, store)
        self._wait_impl = wait_impl
        self._ino: Inotify | None = None
        self._wd_dir: int | None = None
        self._dir = self.path.parent
        self._target = self.path.name
        self._last_signature: tuple[int, int, int, int] | None = None
        self._last_periodic = 0.0

    def setup(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._ino = Inotify(wait_impl=self._wait_impl)
        mask = (
            IN_CREATE | IN_MOVED_TO | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_DELETE
        )
        try:
            self._wd_dir = self._ino.add_watch(self._dir, mask)
            # Fail the switch synchronously if this fd cannot be waited on
            # (e.g. select()-based wait with fd >= 1024).  Without this the
            # loop died one iteration AFTER the API had reported success.
            self._ino.self_test()
        except BaseException:
            # Never leak the inotify descriptor on a failed setup.
            self._ino.close()
            self._ino = None
            raise
        self.log_event(
            decision=(
                f"inotify_add_watch(dir={self._dir!s}, wd={self._wd_dir}, "
                f"mask={mask:#x} {mask_names(mask)}); following target "
                f"name={self._target!r}; wait_impl={self._wait_impl} fd={self._ino.fd}"
            )
        )
        # Reconcile AFTER the directory watch is installed: any replacement
        # that landed before this point is read here; any replacement after
        # the watch is installed is delivered as an event (possibly queued).
        self.ingest_current("dir-watch-initial-reconcile")
        self._last_signature = self.signature()
        self._last_periodic = time.monotonic()

    def loop(self, stop: threading.Event) -> None:
        assert self._ino is not None
        while not stop.is_set():
            if self._ino.wait_readable(0.05):
                try:
                    events = self._ino.read_events()
                except OSError as exc:
                    self.stats["last_error"] = f"read_events: {exc}"
                    events = []
                for ev in events:
                    self._handle_event(ev)
            # Safety net: a lost/overflowed event is still corrected within
            # 0.5 s by comparing the file signature.
            now = time.monotonic()
            if now - self._last_periodic >= 0.5:
                self._last_periodic = now
                sig = self.signature()
                if sig is not None and sig != self._last_signature:
                    self.log_event(
                        decision=f"periodic signature change {self._last_signature} -> {sig}; reconcile",
                    )
                    self.ingest_current("dir-watch-periodic-reconcile")
                    self._last_signature = self.signature() or sig

    def _handle_event(self, ev: Any) -> None:
        self.stats["events"] += 1
        names = mask_names(ev.mask)
        is_target = ev.wd == self._wd_dir and ev.name == self._target
        if is_target and (ev.mask & (IN_MOVED_TO | IN_CREATE | IN_CLOSE_WRITE)):
            self.log_event(
                wd=ev.wd, mask=hex(ev.mask), names=names, name=ev.name,
                decision=f"target formal file event {','.join(names)} -> read & ingest",
            )
            self.ingest_current(f"dir-inotify:{'+'.join(names)}")
            self._last_signature = self.signature()
        else:
            self.log_event(
                wd=ev.wd, mask=hex(ev.mask), names=names, name=ev.name,
                decision="event for temp/other name or non-ingest mask -> ignore",
            )

    def teardown(self) -> None:
        if self._ino is not None:
            self._ino.close()
            self._ino = None


class PollingWatcher(BaseWatcher):
    """Replacement-safe polling monitor (no inotify dependency)."""

    mode = "poll"
    display_name = "poll-inode-signature (stat dev/ino/mtime/size)"

    def __init__(self, report_file: str | Path, store: ReportStore, interval_s: float = 0.025) -> None:
        super().__init__(report_file, store)
        self.interval_s = max(0.005, float(interval_s))
        self._signature: tuple[int, int, int, int] | None = None

    def setup(self) -> None:
        self.ingest_current("poll-initial")
        self._signature = self.signature()
        self.log_event(decision=f"polling every {self.interval_s * 1000:.0f} ms; signature={self._signature}")

    def loop(self, stop: threading.Event) -> None:
        while not stop.wait(self.interval_s):
            sig = self.signature()
            if sig is None:
                continue
            if sig != self._signature:
                self.log_event(
                    decision=f"signature changed {self._signature} -> {sig}; read & ingest",
                )
                self.ingest_current("poll-stat-change")
                self._signature = self.signature() or sig

    def teardown(self) -> None:
        return None


def build_watcher(
    mode: str,
    report_file: str | Path,
    store: ReportStore,
    poll_interval_ms: int = 25,
    wait_impl: str = "poll",
) -> BaseWatcher:
    if mode == "legacy":
        return LegacyInodeWatcher(report_file, store, wait_impl=wait_impl)
    if mode == "dir-watch":
        return DirectoryWatchWatcher(report_file, store, wait_impl=wait_impl)
    if mode == "poll":
        return PollingWatcher(report_file, store, poll_interval_ms / 1000.0)
    raise ValueError(f"unknown watcher mode: {mode!r} (expected legacy|dir-watch|poll)")


class WatcherHandle:
    """Owns the daemon thread running one watcher and its stop/ready events."""

    def __init__(self, watcher: BaseWatcher) -> None:
        self.watcher = watcher
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.thread = threading.Thread(
            target=self._target,
            name=f"watcher-{watcher.mode}-{id(self) % 10000}",
            daemon=True,
        )
        self.started_at_ns = time.time_ns()
        self.fatal: BaseException | None = None

    def start(self, ready_timeout_s: float = 10.0) -> "WatcherHandle":
        self.thread.start()
        self.ready.wait(timeout=ready_timeout_s)
        return self

    def _target(self) -> None:
        try:
            self.watcher.run(self.stop_event, self.ready)
        except BaseException as exc:  # noqa: BLE001 - surface via status
            self.fatal = exc
            self.ready.set()

    def stop(self, timeout_s: float = 2.0) -> None:
        self.stop_event.set()
        self.thread.join(timeout_s)

    @property
    def alive(self) -> bool:
        return self.thread.is_alive()

    def status(self) -> dict[str, Any]:
        data = self.watcher.status()
        data["thread_alive"] = self.thread.is_alive()
        data["started_at"] = _iso(self.started_at_ns)
        if self.fatal is not None:
            data["fatal"] = f"{type(self.fatal).__name__}: {self.fatal}"
        return data
