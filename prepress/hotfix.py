"""In-process hot-switch manager (热切换 / 热修).

The on-duty operator calls ``POST /api/admin/hotfix`` on the *running* API
process.  The manager performs a blue/green watcher swap inside that same
process -- no restart, no new process, the FastAPI routes and the shared
:class:`~prepress.store.ReportStore` keep serving throughout.

Switch semantics (second-incident hardening)
--------------------------------------------
1. The replacement watcher is built and started FIRST and is **health-checked
   before anything is committed** (setup error, thread death, broken wait
   path).  Its setup installs the directory watch, self-tests the wait
   mechanism and runs an immediate reconcile, so a successful swap is gapless.
2. **Failure keeps the previous watcher.**  If the new watcher is not healthy
   (e.g. directory not listable -> ``inotify_add_watch`` EACCES, or an fd >=
   1024 that the wait path cannot handle), the failed handle is stopped and
   its inotify descriptor is released, the previously working watcher stays
   active, and the switch **generation is left unchanged**.  The returned
   :class:`SwitchOutcome` reports the *actual* mode that keeps receiving
   reports plus the degradation reason.
3. Only when there is no usable previous watcher does the manager fall back
   to the polling watcher (degraded), so the service always keeps receiving.
4. Because ingestion is idempotent by report seq and every new watcher
   reconciles the current formal file, reports landing mid-swap stay
   queryable.  Once the fault clears (permissions restored), the next
   ``apply("dir-watch")`` succeeds normally.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .models import HotfixRecord
from .store import ReportStore
from .watchers import WatcherHandle, build_watcher

HOTFIX_STRATEGIES = ("dir-watch", "poll")


@dataclass
class SwitchOutcome:
    """Result of one hot-switch attempt.

    ``ok``            -- the service has a live watcher that keeps receiving
                         reports after the call (operator-visible success).
    ``switched``      -- the requested strategy is now the active watcher.
    ``degraded``      -- the active mode differs from the requested strategy.
    ``active_mode``   -- the mode that ACTUALLY keeps receiving reports now.
    ``reason``        -- degradation/failure explanation ("" when clean).
    ``generation``    -- switch generation after the call (unchanged when the
                         switch failed and the previous watcher was kept).
    """

    ok: bool
    switched: bool
    degraded: bool
    requested_strategy: str
    active_mode: str
    reason: str
    generation: int
    record: HotfixRecord | None

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "switched": self.switched,
            "degraded": self.degraded,
            "requested_strategy": self.requested_strategy,
            "active_mode": self.active_mode,
            "degraded_reason": self.reason or None,
            "generation": self.generation,
        }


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
    ) -> SwitchOutcome:
        strategy = (strategy or "dir-watch").strip().lower()
        if strategy not in HOTFIX_STRATEGIES:
            raise ValueError(
                f"unsupported hotfix strategy {strategy!r}; expected one of {HOTFIX_STRATEGIES}"
            )
        with self._swap_lock:
            previous = self._current
            previous_mode = previous.watcher.mode if previous is not None else "none"
            previous_name = previous.watcher.display_name if previous is not None else "none"

            # Start the requested watcher first and health-check it BEFORE
            # committing anything: its setup installs the watch, self-tests
            # the wait path and reconciles, so a committed swap is gapless.
            new_handle = self._spawn(strategy)
            unhealthy = self._unhealthy_reason(new_handle)
            if unhealthy is None:
                # Healthy: retire the old watcher and commit the swap.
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
                    requested_strategy=strategy,
                    outcome="applied",
                    note=f"in-process swap: {previous_name} -> {new_handle.watcher.display_name}",
                )
                self.store.add_hotfix(record)
                return SwitchOutcome(
                    ok=True,
                    switched=True,
                    degraded=False,
                    requested_strategy=strategy,
                    active_mode=new_handle.watcher.mode,
                    reason="",
                    generation=self._generation,
                    record=record,
                )

            # --- The requested watcher cannot receive reports.  Release its
            # resources (failed setup no longer leaks the inotify fd) ...
            new_handle.stop(self.settings.watcher_stop_timeout_s)
            fail_note = f"{strategy} setup failed: {unhealthy}"

            # ... and keep the previously working watcher when there is one.
            if previous is not None and previous.alive:
                record = HotfixRecord.new(
                    generation=self._generation,  # unchanged on a failed switch
                    strategy=previous.watcher.mode,
                    previous_mode=previous_mode,
                    watermark_seq=self.store.latest_seq,
                    watcher_name=previous.watcher.display_name,
                    operator=operator,
                    reason=reason,
                    requested_strategy=strategy,
                    outcome="kept-previous",
                    note=(
                        f"{fail_note}; kept previous {previous.watcher.mode} "
                        f"watcher; generation unchanged"
                    ),
                )
                self.store.add_hotfix(record)
                return SwitchOutcome(
                    ok=True,
                    switched=False,
                    degraded=True,
                    requested_strategy=strategy,
                    active_mode=previous.watcher.mode,
                    reason=fail_note,
                    generation=self._generation,
                    record=record,
                )

            # No usable previous watcher: fall back to polling so the service
            # keeps receiving reports (degraded).
            poll_handle = self._spawn("poll")
            poll_unhealthy = self._unhealthy_reason(poll_handle)
            if poll_unhealthy is None:
                if previous is not None:
                    previous.stop(self.settings.watcher_stop_timeout_s)
                self._current = poll_handle
                self._generation += 1
                record = HotfixRecord.new(
                    generation=self._generation,
                    strategy="poll",
                    previous_mode=previous_mode,
                    watermark_seq=self.store.latest_seq,
                    watcher_name=poll_handle.watcher.display_name,
                    operator=operator,
                    reason=reason,
                    fallback_used="poll",
                    requested_strategy=strategy,
                    outcome="fallback-poll",
                    note=f"{fail_note}; no previous watcher to keep, activated poll fallback",
                )
                self.store.add_hotfix(record)
                return SwitchOutcome(
                    ok=True,
                    switched=False,
                    degraded=True,
                    requested_strategy=strategy,
                    active_mode="poll",
                    reason=fail_note,
                    generation=self._generation,
                    record=record,
                )

            poll_handle.stop(self.settings.watcher_stop_timeout_s)
            combined = f"{fail_note}; poll fallback also failed: {poll_unhealthy}"
            return SwitchOutcome(
                ok=False,
                switched=False,
                degraded=True,
                requested_strategy=strategy,
                active_mode=previous_mode,
                reason=combined,
                generation=self._generation,
                record=None,
            )

    # -------------------------------------------------------------- internal
    @staticmethod
    def _unhealthy_reason(handle: WatcherHandle) -> str | None:
        """Synchronous health gate for a freshly spawned watcher.

        Returns None when the watcher is fit to receive reports, otherwise a
        human-readable reason.  This is what stops the API from reporting
        success for a watcher whose loop would die immediately (the fd >=
        1024 / select() incident).
        """
        if handle.watcher.setup_error:
            return handle.watcher.setup_error
        if handle.fatal is not None:
            return f"{type(handle.fatal).__name__}: {handle.fatal}"
        if not handle.alive:
            return "watcher thread exited during startup"
        return None

    def _spawn(self, mode: str) -> WatcherHandle:
        watcher = build_watcher(
            mode,
            self.settings.report_file,
            self.store,
            poll_interval_ms=self.settings.poll_interval_ms,
            wait_impl=self.settings.inotify_wait_impl,
        )
        handle = WatcherHandle(watcher).start(ready_timeout_s=10.0)
        return handle
