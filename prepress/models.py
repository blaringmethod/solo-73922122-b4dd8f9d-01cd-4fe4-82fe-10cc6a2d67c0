"""Domain models for prepress reports and stop-print alerts.

A *report* is the content of the single formal file that the prepress
verification program replaces on every publication.  ``seq`` is the
monotonically increasing report number (报告号); ``verdict`` is either
``pass`` (放行 / release to print) or ``stop`` (停印 / stop the press).

A *stop alert* exists exactly for reports whose verdict is ``stop`` and is
keyed by the report number.  Acknowledgement (签收) is therefore always scoped
to one concrete report number -- a late ack carrying an old number can never
confirm a newer alert.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

SCHEMA = "prepress-report/v1"


class Verdict(str, Enum):
    PASS = "pass"
    STOP = "stop"

    @property
    def cn(self) -> str:
        return "放行" if self is Verdict.PASS else "停印"


class AlertStatus(str, Enum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ns() -> int:
    return time.time_ns()


@dataclass(frozen=True)
class CheckItem:
    code: str
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "name": self.name, "ok": self.ok, "detail": self.detail}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CheckItem":
        return cls(
            code=str(d["code"]),
            name=str(d.get("name", d["code"])),
            ok=bool(d.get("ok", True)),
            detail=str(d.get("detail", "")),
        )


@dataclass
class Report:
    seq: int
    verdict: Verdict
    issued_at: str
    job_id: str
    checks: list[CheckItem] = field(default_factory=list)
    summary: str = ""
    schema: str = SCHEMA
    # Runtime ingestion metadata (not part of the published file).
    ingested_at_ns: int | None = None
    source: str | None = None

    @property
    def conclusion_cn(self) -> str:
        return self.verdict.cn

    def to_file_dict(self) -> dict[str, Any]:
        """Serialize exactly what the prepress program writes to the formal file."""
        return {
            "schema": self.schema,
            "seq": self.seq,
            "job_id": self.job_id,
            "issued_at": self.issued_at,
            "verdict": self.verdict.value,
            "conclusion": self.conclusion_cn,
            "summary": self.summary,
            "checks": [c.to_dict() for c in self.checks],
        }

    def to_api_dict(self) -> dict[str, Any]:
        d = self.to_file_dict()
        d["ingested_at"] = (
            datetime.fromtimestamp(self.ingested_at_ns / 1e9, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
            if self.ingested_at_ns
            else None
        )
        d["source"] = self.source
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Report":
        verdict_raw = str(d.get("verdict", "pass")).lower()
        try:
            verdict = Verdict(verdict_raw)
        except ValueError:
            # Tolerate Chinese conclusion in place of the enum.
            verdict = Verdict.STOP if str(d.get("conclusion", "")).startswith("停") else Verdict.PASS
        checks = [CheckItem.from_dict(c) for c in d.get("checks", [])]
        return cls(
            seq=int(d["seq"]),
            verdict=verdict,
            issued_at=str(d.get("issued_at", utc_now_iso())),
            job_id=str(d.get("job_id", f"JOB-UNKNOWN-{d.get('seq')}")),
            checks=checks,
            summary=str(d.get("summary", "")),
            schema=str(d.get("schema", SCHEMA)),
        )


@dataclass
class StopAlert:
    """Stop-print alert keyed by the report number that produced it."""

    report_seq: int
    job_id: str
    issued_at: str
    created_at_ns: int
    verdict: str = Verdict.STOP.value
    conclusion: str = "停印"
    summary: str = ""
    status: AlertStatus = AlertStatus.OPEN
    acked_at_ns: int | None = None
    acked_by: str | None = None
    ack_note: str | None = None
    ack_history: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_report(cls, report: Report) -> "StopAlert":
        return cls(
            report_seq=report.seq,
            job_id=report.job_id,
            issued_at=report.issued_at,
            created_at_ns=report.ingested_at_ns or now_ns(),
            summary=report.summary,
        )

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "report_seq": self.report_seq,
            "job_id": self.job_id,
            "issued_at": self.issued_at,
            "verdict": self.verdict,
            "conclusion": self.conclusion,
            "summary": self.summary,
            "status": self.status.value,
            "created_at": _iso(self.created_at_ns),
            "acked_at": _iso(self.acked_at_ns) if self.acked_at_ns else None,
            "acked_by": self.acked_by,
            "ack_note": self.ack_note,
            "ack_history": list(self.ack_history),
        }


@dataclass
class HotfixRecord:
    id: str
    generation: int
    applied_at_ns: int
    operator: str
    reason: str
    strategy: str
    previous_mode: str
    watermark_seq: int
    watcher_name: str
    fallback_used: str | None = None
    note: str = ""
    # What the operator asked for (None/"" means same as ``strategy``) and how
    # the attempt ended:
    #   applied        - requested strategy is now the active watcher
    #   kept-previous  - requested watcher failed to start; the previously
    #                    working watcher is still active, generation unchanged
    #   fallback-poll  - requested watcher failed and no previous watcher was
    #                    usable, so the polling watcher was activated instead
    requested_strategy: str | None = None
    outcome: str = "applied"

    @classmethod
    def new(
        cls,
        generation: int,
        strategy: str,
        previous_mode: str,
        watermark_seq: int,
        watcher_name: str,
        operator: str,
        reason: str,
        fallback_used: str | None = None,
        note: str = "",
        requested_strategy: str | None = None,
        outcome: str = "applied",
    ) -> "HotfixRecord":
        return cls(
            id=f"HF-{uuid.uuid4().hex[:12]}",
            generation=generation,
            applied_at_ns=now_ns(),
            operator=operator or "oncall",
            reason=reason or "",
            strategy=strategy,
            previous_mode=previous_mode,
            watermark_seq=watermark_seq,
            watcher_name=watcher_name,
            fallback_used=fallback_used,
            note=note,
            requested_strategy=requested_strategy,
            outcome=outcome,
        )

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "generation": self.generation,
            "applied_at": _iso(self.applied_at_ns),
            "operator": self.operator,
            "reason": self.reason,
            "strategy": self.strategy,
            "requested_strategy": self.requested_strategy or self.strategy,
            "outcome": self.outcome,
            "previous_mode": self.previous_mode,
            "watermark_seq": self.watermark_seq,
            "watcher_name": self.watcher_name,
            "fallback_used": self.fallback_used,
            "note": self.note,
        }


def _iso(ns: int) -> str:
    return (
        datetime.fromtimestamp(ns / 1e9, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
