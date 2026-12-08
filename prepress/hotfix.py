"""In-process hot-fix manager.

The on-duty operator calls ``POST /api/admin/hotfix`` on the *running* API
process.  The manager performs a blue/green watcher swap inside that same
process -- no restart, no new process, the FastAPI routes and the shared
:class:`~prepress.store.ReportStore` keep serving throughout::

    1. build and start the replacement watcher FIRST (its setup installs the
       directory watch and runs an immediate reconcile, so the monitoring
       gap is zero);
    2. stop the previous watcher thread;
    3. atomically publish the new active handle and record the hotfix.

Because ingestion is idempotent by report seq and the new watcher reconciles
the current formal file, reports that land while the swap happens are all
queryable afterwards.  If inotify is unavailable the requested strategy
falls back to the polling watcher and the fallback is recorded.
"""
from __future__ import annotations

import threading
from typing import Any

from .config import Settings
from .models import HotfixRecord
from .store import ReportStore
from .watchers import WatcherHandle, build_watcher

HOTFIX_STRATEGIES = ("dir-watch", "poll")


class HotPatchManager:
    def __init__(self, store: ReportStore, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self._swap_lock = threading.RLock()
        self._current: WatcherHandle | None = None
        self._generation = 0

    # ------------------------------------------------------------- lifecycle
    def start_initial(self, mode: str | None = None) -> WatcherHandle:
        """Start the baseline watcher at process boot (default: legacy)."""
        mode = mode or self.settings.watcher_mode
        with self._swap_lock:
            handle = self._spawn(mode)
            self._current = handle
            return handle

    def shutdown(self) -> None:
        with self._swap_lock:
            if self._current is not None:
                self._current.stop(self.settings.watcher_stop_timeout_s)
                self._current = None

    @property
    def current(self) -> WatcherHandle | None:
        return self._current

    @property
    def generation(self) -> int:
        return self._generation

    def status(self) -> dict[str, Any]:
        with self._swap_lock:
            handle = self._current
            return {
                "generation": self._generation,
                "active": handle.status() if handle is not None else None,
                "last_hotfix": (self.store.latest_hotfix().to_api_dict()
                                if self.store.latest_hotfix() else None),
                "hotfix_count": len(self.store.list_hotfixes()),
            }

    # ---------------------------------------------------------------- hotfix
    def apply(
        self,
        strategy: str = "dir-watch",
        *,
        operator: str = "oncall",
        reason: str = "",
    ) -> HotfixRecord:
        strategy = (strategy or "dir-watch").strip().lower()
        if strategy not in HOTFIX_STRATEGIES:
            raise ValueError(
                f"unsupported hotfix strategy {strategy!r}; expected one of {HOTFIX_STRATEGIES}"
            )
        with self._swap_lock:
            previous = self._current
            previous_mode = previous.watcher.mode if previous is not None else "none"
            previous_name = previous.watcher.display_name if previous is not None else "none"

            # Start the fixed watcher first: directory watch + reconcile make
            # the swap gapless.  Fall back to polling if inotify cannot start.
            new_handle = self._spawn(strategy)
            fallback_used: str | None = None
            note = ""
            if new_handle.watcher.setup_error and strategy == "dir-watch":
                note = (
                    f"{strategy} setup failed ({new_handle.watcher.setup_error}); "
                    "falling back to poll watcher"
                )
                new_handle.stop(self.settings.watcher_stop_timeout_s)
                new_handle = self._spawn("poll")
                fallback_used = "poll"

            # Only now retire the old (buggy) watcher.
            if previous is not None:
                previous.stop(self.settings.watcher_stop_timeout_s)

            self._current = new_handle
            self._generation += 1
            record = HotfixRecord.new(
                generation=self._generation,
                strategy=new_handle.watcher.mode,
                previous_mode=previous_mode,
                watermark_seq=self.store.latest_seq,
                watcher_name=new_handle.watcher.display_name,
                operator=operator,
                reason=reason,
                fallback_used=fallback_used,
                note=note or f"in-process swap: {previous_name} -> {new_handle.watcher.display_name}",
            )
            self.store.add_hotfix(record)
            return record

    # -------------------------------------------------------------- internal
    def _spawn(self, mode: str) -> WatcherHandle:
        watcher = build_watcher(
            mode,
            self.settings.report_file,
            self.store,
            poll_interval_ms=self.settings.poll_interval_ms,
        )
        handle = WatcherHandle(watcher).start(ready_timeout_s=10.0)
        return handle
