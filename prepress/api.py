"""FastAPI duty API for the prepress verification service.

Query paths (both must stay available throughout a hot-fix):

* path A (collection):  ``GET /api/reports``
* path B (point lookups): ``GET /api/reports/{seq}`` (plus ``/api/reports/latest``)

Alert sign-off is strictly keyed by report number:
``POST /api/alerts/{report_seq}/ack``.  An ack for a number that has no stop
alert returns 404 and never touches any other alert -- a late/old ack can
therefore never confirm a newer stop alert.

Hot-fix: ``POST /api/admin/hotfix`` swaps the file monitor inside the running
process via :class:`~prepress.hotfix.HotPatchManager`.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from . import __version__
from .config import Settings
from .hotfix import HOTFIX_STRATEGIES, HotPatchManager
from .store import AlertNotFound, ReportNotFound, ReportStore


class AckRequest(BaseModel):
    operator: str = Field(default="oncall", max_length=64, description="签收值班员")
    note: str | None = Field(default=None, max_length=500)


class HotfixRequest(BaseModel):
    strategy: Literal["dir-watch", "poll"] = Field(
        default="dir-watch", description="热修后启用的监视策略"
    )
    operator: str = Field(default="oncall", max_length=64)
    reason: str = Field(default="", max_length=1000)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = ReportStore()
    hotfix = HotPatchManager(store, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.store = store
        app.state.hotfix = hotfix
        hotfix.start_initial(settings.watcher_mode)
        yield
        hotfix.shutdown()

    app = FastAPI(
        title="印前校验值班 API / Prepress Duty API",
        version=__version__,
        description=(
            "监控同一正式报告文件的原子替换，提供报告查询、停印告警签收与"
            "原进程热修能力。报告号递增、单调不回退；签收严格按报告号。"
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.hotfix = hotfix

    # ------------------------------------------------------------------ meta
    @app.get("/", tags=["meta"])
    def root() -> dict[str, Any]:
        return {
            "service": "prepress-duty-api",
            "version": __version__,
            "endpoints": {
                "health": "GET /health",
                "reports_collection": "GET /api/reports",
                "report_latest": "GET /api/reports/latest",
                "report_by_seq": "GET /api/reports/{seq}",
                "alerts": "GET /api/alerts",
                "alert_by_seq": "GET /api/alerts/{seq}",
                "ack_alert": "POST /api/alerts/{seq}/ack",
                "admin_status": "GET /api/admin/status",
                "admin_hotfix": "POST /api/admin/hotfix",
                "admin_audit": "GET /api/admin/audit",
                "docs": "/docs",
            },
            "report_file": str(settings.report_file),
            "initial_watcher_mode": settings.watcher_mode,
        }

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        status = hotfix.status()
        active = status.get("active") or {}
        return {
            "status": "ok",
            "service": "prepress-duty-api",
            "version": __version__,
            "watcher_mode": active.get("mode") if active else None,
            "watcher_alive": bool(active.get("thread_alive")),
            "reports": store.report_count,
            "latest_seq": store.latest_seq,
            "alerts_open": store.open_alert_count(),
            "hotfix_generation": status.get("generation"),
        }

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # --------------------------------------------------------------- reports
    @app.get("/api/reports", tags=["reports"])
    def list_reports(
        verdict: str | None = Query(default=None, pattern="^(pass|stop)$"),
        limit: int = Query(default=500, ge=1, le=10000),
        order: Literal["asc", "desc"] = "asc",
    ) -> dict[str, Any]:
        """Query path A: collection query over all ingested reports."""
        reports = store.list_reports(verdict=verdict, limit=limit, order=order)
        return {
            "items": [r.to_api_dict() for r in reports],
            "count": len(reports),
            "latest_seq": store.latest_seq,
            "verdict_filter": verdict,
        }

    @app.get("/api/reports/latest", tags=["reports"])
    def latest_report() -> dict[str, Any]:
        report = store.get_latest()
        if report is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "report_not_found", "message": "尚无已入库报告"},
            )
        return report.to_api_dict()

    @app.get("/api/reports/{seq}", tags=["reports"])
    def get_report(seq: int) -> dict[str, Any]:
        """Query path B: point lookup by increasing report number."""
        try:
            report = store.get_report(seq)
        except ReportNotFound:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "report_not_found",
                    "report_seq": seq,
                    "latest_seq": store.latest_seq,
                    "message": f"报告号 {seq} 暂不可查（可能正处于漏报/监视切换窗口）",
                },
            ) from None
        return report.to_api_dict()

    # ---------------------------------------------------------------- alerts
    @app.get("/api/alerts", tags=["alerts"])
    def list_alerts(
        status_filter: str | None = Query(default=None, alias="status", pattern="^(open|acknowledged)$"),
    ) -> dict[str, Any]:
        alerts = store.list_alerts(status=status_filter)
        return {
            "items": [a.to_api_dict() for a in alerts],
            "count": len(alerts),
            "open_count": store.open_alert_count(),
        }

    @app.get("/api/alerts/{seq}", tags=["alerts"])
    def get_alert(seq: int) -> dict[str, Any]:
        try:
            alert = store.get_alert(seq)
        except AlertNotFound as exc:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "no_stop_alert_for_report_seq",
                    "report_seq": seq,
                    "latest_alert_seq": exc.latest_alert_seq,
                    "message": f"报告号 {seq} 没有停印告警（放行报告或未入库报告不产生告警）",
                },
            ) from None
        return alert.to_api_dict()

    @app.post("/api/alerts/{seq}/ack", tags=["alerts"])
    def ack_alert(seq: int, body: AckRequest | None = None) -> dict[str, Any]:
        """Sign off the stop alert for exactly report number ``seq``.

        A late acknowledgement carrying an old report number only signs that
        old alert; it can never confirm a newer alert.  Repeating the same
        ack is idempotent.
        """
        req = body or AckRequest()
        try:
            alert, changed = store.ack(seq, operator=req.operator, note=req.note)
        except AlertNotFound as exc:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "no_stop_alert_for_report_seq",
                    "report_seq": seq,
                    "latest_alert_seq": exc.latest_alert_seq,
                    "message": (
                        f"报告号 {seq} 无停印告警，签收未生效；"
                        "不会据此确认任何其他（含更新的）告警"
                    ),
                },
            ) from None
        return {
            "ok": True,
            "changed": changed,
            "idempotent": not changed,
            "alert": alert.to_api_dict(),
        }

    # ----------------------------------------------------------------- admin
    @app.get("/api/admin/status", tags=["admin"])
    def admin_status() -> dict[str, Any]:
        return {
            "settings": {
                "report_file": str(settings.report_file),
                "watcher_mode": settings.watcher_mode,
                "poll_interval_ms": settings.poll_interval_ms,
                "allow_admin_reset": settings.allow_admin_reset,
                "inotify_wait_impl": settings.inotify_wait_impl,
            },
            "store": {
                "reports": store.report_count,
                "latest_seq": store.latest_seq,
                "alerts_total": len(store.list_alerts()),
                "alerts_open": store.open_alert_count(),
            },
            "watcher": hotfix.status(),
        }

    @app.post("/api/admin/hotfix", tags=["admin"])
    def admin_hotfix(body: HotfixRequest) -> dict[str, Any]:
        """Hot-switch the file monitor in the original running process.

        The response always reports the mode that ACTUALLY keeps receiving
        reports (``active_mode``).  When the requested strategy cannot start,
        the previously working watcher is kept, the switch generation is left
        unchanged, and ``degraded``/``degraded_reason`` explain why.
        """
        try:
            outcome = hotfix.apply(
                body.strategy,
                operator=body.operator,
                reason=body.reason,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "bad_strategy", "message": str(exc)}) from None
        if not outcome.ok:
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "hotfix_failed",
                    "requested_strategy": outcome.requested_strategy,
                    "active_mode": outcome.active_mode,
                    "message": outcome.reason,
                },
            )
        if outcome.switched:
            message = (
                f"已在原进程完成热切换：监视策略 {outcome.record.previous_mode} -> "
                f"{outcome.active_mode}（代次 {outcome.generation}），"
                f"新监视器可继续收报；热修水位报告号 {outcome.record.watermark_seq}"
            )
        elif outcome.record is not None and outcome.record.outcome == "fallback-poll":
            message = (
                f"切换未生效：{outcome.requested_strategy} 暂不可用（{outcome.reason}）；"
                f"无可用旧监视，已降级启用 poll 兜底继续收报（代次 {outcome.generation}）。"
                f"故障解除后可重试。"
            )
        else:
            message = (
                f"切换未生效：{outcome.requested_strategy} 暂不可用（{outcome.reason}）；"
                f"已保留原 {outcome.active_mode} 监视继续收报，切换代次不变 "
                f"（{outcome.generation}）。故障解除后可重试。"
            )
        return {
            **outcome.to_api_dict(),
            "message": message,
            "hotfix": outcome.record.to_api_dict() if outcome.record else None,
            "watcher": hotfix.status()["active"],
            "supported_strategies": list(HOTFIX_STRATEGIES),
        }

    @app.get("/api/admin/audit", tags=["admin"])
    def admin_audit(limit: int = Query(default=100, ge=1, le=2000)) -> dict[str, Any]:
        return {"items": store.audit_tail(limit), "count": len(store.audit_tail(limit))}

    @app.post("/api/admin/reset", tags=["admin"])
    def admin_reset() -> dict[str, Any]:
        if not settings.allow_admin_reset:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "reset_disabled",
                    "message": "重置接口未启用；设置 ALLOW_ADMIN_RESET=1 后可用（仅演示/测试）",
                },
            )
        store.reset()
        return {"ok": True, "message": "运行时报告/告警/热修记录已清空（文件与监视器不变）"}

    return app


app = create_app()
