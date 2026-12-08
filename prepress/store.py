"""Thread-safe in-memory store for reports and stop alerts.

Invariants
----------
* Report numbers are monotonic: ``latest_seq`` is the maximum seq ever
  ingested and queries never present a smaller "latest" number.  Re-reading
  the same file (initial reconcile + an inotify event) is idempotent by seq.
* Every ``stop`` report creates exactly one :class:`StopAlert` keyed by its
  report number.
* Ack is strictly keyed by report number.  A late ack for seq N only touches
  the alert of seq N; it can never acknowledge a newer alert.
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Any

from .models import AlertStatus, HotfixRecord, Report, StopAlert, now_ns


class AlertNotFound(KeyError):
    """Raised when an ack names a report number that has no stop alert."""

    def __init__(self, report_seq: int, latest_alert_seq: int | None = None):
        super().__init__(f"no_stop_alert_for_report_seq={report_seq}")
        self.report_seq = report_seq
        self.latest_alert_seq = latest_alert_seq


class ReportNotFound(KeyError):
    def __init__(self, seq: int):
        super().__init__(f"report_not_found_seq={seq}")
        self.seq = seq


class ReportStore:
    def __init__(self, audit_capacity: int = 2000):
        self._lock = threading.RLock()
        self._reports: dict[int, Report] = {}
        self._alerts: dict[int, StopAlert] = {}
        self._hotfixes: list[HotfixRecord] = []
        self._audit: deque[dict[str, Any]] = deque(maxlen=audit_capacity)
        self._ingest_total = 0
        self._ingest_new = 0

    # ------------------------------------------------------------------ ingest
    def ingest(self, report: Report, source: str = "watcher") -> tuple[Report, bool]:
        """Ingest a report.

        Returns ``(stored_report, inserted)``.  Duplicate seq (same formal
        file observed through reconcile and event paths) is a no-op.
        """
        with self._lock:
            existing = self._reports.get(report.seq)
            if existing is not None:
                return existing, False
            report.ingested_at_ns = now_ns()
            report.source = source
            self._reports[report.seq] = report
            self._ingest_total += 1
            self._ingest_new += 1
            self._audit.append(
                {
                    "ts_ns": report.ingested_at_ns,
                    "kind": "ingest",
                    "seq": report.seq,
                    "verdict": report.verdict.value,
                    "source": source,
                    "job_id": report.job_id,
                }
            )
            if report.verdict.value == "stop":
                alert = StopAlert.from_report(report)
                self._alerts[report.seq] = alert
                self._audit.append(
                    {
                        "ts_ns": alert.created_at_ns,
                        "kind": "alert_created",
                        "report_seq": report.seq,
                        "job_id": report.job_id,
                    }
                )
            return report, True

    # ------------------------------------------------------------------ query
    @property
    def latest_seq(self) -> int:
        with self._lock:
            return max(self._reports, default=0)

    @property
    def report_count(self) -> int:
        with self._lock:
            return len(self._reports)

    def get_report(self, seq: int) -> Report:
        with self._lock:
            report = self._reports.get(seq)
            if report is None:
                raise ReportNotFound(seq)
            return report

    def find_report(self, seq: int) -> Report | None:
        """Non-raising lookup for polling/wait predicates."""
        with self._lock:
            return self._reports.get(seq)

    @property
    def report_seqs(self) -> list[int]:
        with self._lock:
            return sorted(self._reports)

    def get_latest(self) -> Report | None:
        with self._lock:
            if not self._reports:
                return None
            return self._reports[max(self._reports)]

    def list_reports(
        self,
        verdict: str | None = None,
        limit: int = 500,
        order: str = "asc",
    ) -> list[Report]:
        with self._lock:
            items = list(self._reports.values())
        if verdict:
            verdict_l = verdict.lower()
            items = [r for r in items if r.verdict.value == verdict_l]
        items.sort(key=lambda r: r.seq, reverse=(order == "desc"))
        if limit is not None and limit >= 0:
            items = items[:limit]
        return items

    # ------------------------------------------------------------------ alerts
    def list_alerts(self, status: str | None = None) -> list[StopAlert]:
        with self._lock:
            items = sorted(self._alerts.values(), key=lambda a: a.report_seq)
        if status:
            wanted = status.lower()
            items = [a for a in items if a.status.value == wanted]
        return items

    def get_alert(self, report_seq: int) -> StopAlert:
        with self._lock:
            alert = self._alerts.get(report_seq)
            if alert is None:
                raise AlertNotFound(report_seq, self._latest_alert_seq_locked())
            return alert

    def _latest_alert_seq_locked(self) -> int | None:
        return max(self._alerts, default=None)

    def open_alert_count(self) -> int:
        with self._lock:
            return sum(1 for a in self._alerts.values() if a.status == AlertStatus.OPEN)

    def ack(self, report_seq: int, operator: str = "oncall", note: str | None = None) -> tuple[StopAlert, bool]:
        """Sign off the stop alert identified by ``report_seq``.

        Returns ``(alert, changed)``; ``changed`` is False for an idempotent
        repeat ack.  Raises :class:`AlertNotFound` when that report number has
        no stop alert -- the caller must NOT fall back to the newest alert.
        """
        with self._lock:
            alert = self._alerts.get(report_seq)
            if alert is None:
                raise AlertNotFound(report_seq, self._latest_alert_seq_locked())
            if alert.status == AlertStatus.ACKNOWLEDGED:
                alert.ack_history.append(
                    {
                        "ts_ns": now_ns(),
                        "operator": operator,
                        "note": note,
                        "idempotent": True,
                    }
                )
                return alert, False
            alert.status = AlertStatus.ACKNOWLEDGED
            alert.acked_at_ns = now_ns()
            alert.acked_by = operator or "oncall"
            alert.ack_note = note
            alert.ack_history.append(
                {
                    "ts_ns": alert.acked_at_ns,
                    "operator": alert.acked_by,
                    "note": note,
                    "idempotent": False,
                }
            )
            self._audit.append(
                {
                    "ts_ns": alert.acked_at_ns,
                    "kind": "alert_acked",
                    "report_seq": report_seq,
                    "operator": alert.acked_by,
                }
            )
            return alert, True

    # ----------------------------------------------------------------- hotfix
    def add_hotfix(self, record: HotfixRecord) -> None:
        with self._lock:
            self._hotfixes.append(record)

    def list_hotfixes(self) -> list[HotfixRecord]:
        with self._lock:
            return list(self._hotfixes)

    def latest_hotfix(self) -> HotfixRecord | None:
        with self._lock:
            return self._hotfixes[-1] if self._hotfixes else None

    # ------------------------------------------------------------------ audit
    def audit_tail(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._audit)[-limit:]

    def reset(self) -> None:
        """Demo/test helper: drop all runtime data."""
        with self._lock:
            self._reports.clear()
            self._alerts.clear()
            self._hotfixes.clear()
            self._audit.clear()
            self._ingest_total = 0
            self._ingest_new = 0
