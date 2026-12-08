#!/usr/bin/env python3
"""端到端验收：复现漏报 → API 热修 → 热修期两路查询 → 签收语义 → 20×500ms 性能。

两种运行模式
------------
1. 自起栈（默认，本地实测用）：在临时工作目录播种 #1，用当前解释器拉起
   ``uvicorn prepress.api:app``（WATCHER_MODE=legacy），跑完整个场景后关闭。
   需要当前 Python 装有 fastapi/uvicorn（``pip install -r requirements.txt``）。

       python3 scripts/verify_e2e.py
       /tmp/tooling/venv/bin/python scripts/verify_e2e.py   # 本仓库实测所用

2. 对接已启动的 Docker Compose / 本地 API：
       docker compose up -d --build api
       python3 scripts/verify_e2e.py --base-url http://127.0.0.1:8000 \
           --report-file data/reports/current.json

验收硬指标（脚本退出码非 0 即失败）：
* 替换后的停印报告在 legacy 监视器下确实查不到（漏报复现），且有 inode 失效事件；
* 两次热修期间，集合查询与按号点查两路请求零失败；
* 热修切换窗口内落地的报告最终可查；热修对账补回漏报报告；
* 签收严格按报告号：旧号迟到签收不确认新告警；无告警号签收 404；
* 报告号全程单调不回退；
* 修复后每 500ms 一份、共 20 份，逐份可查；发布完成→API 可查的 P95 ≤ 150ms。

产物：``artifacts/e2e/verification-report.json`` 与 ``burst-metrics.jsonl``。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

from prepress.publisher import PrepressPublisher  # noqa: E402

BURST_PATTERN = ["pass", "pass", "stop", "pass", "pass", "pass", "stop", "pass"]


# --------------------------------------------------------------------------- HTTP
class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def request(self, method: str, path: str, body=None, timeout: float = 5.0):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return exc.code, parsed
        except Exception as exc:  # connection refused / reset / timeout
            return 0, {"_transport_error": f"{type(exc).__name__}: {exc}"}

    def wait_health(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, _ = self.request("GET", "/health", timeout=2)
            if st == 200:
                return True
            time.sleep(0.25)
        return False


# --------------------------------------------------------------------------- load
class QuerySoak(threading.Thread):
    """Hammers both query paths (+alerts) at high frequency for a window."""

    PATHS = [
        "/api/reports?limit=200",   # 路径 A：集合查询
        "/api/reports/latest",      # 最新号
        "/api/reports/1",           # 路径 B：按报告号点查（种子 #1 始终存在）
        "/api/alerts",
    ]

    def __init__(self, client: Client, duration_s: float, interval_s: float = 0.012):
        super().__init__(daemon=True, name="query-soak")
        self.client = client
        self.duration_s = duration_s
        self.interval_s = interval_s
        self._stop_event = threading.Event()
        self.requests = 0
        self.status_counts: dict[int, int] = {}
        self.errors: list[dict] = []

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        deadline = time.monotonic() + self.duration_s
        while time.monotonic() < deadline and not self._stop_event.is_set():
            for path in self.PATHS:
                if self._stop_event.is_set():
                    break
                st, data = self.client.request("GET", path, timeout=3)
                self.requests += 1
                self.status_counts[st] = self.status_counts.get(st, 0) + 1
                if st == 0 or st >= 500:
                    self.errors.append({"path": path, "status": st, "body": data})
            time.sleep(self.interval_s)


class MonotonicSampler(threading.Thread):
    """Samples /api/reports/latest and fails on any decreasing report number."""

    def __init__(self, client: Client):
        super().__init__(daemon=True, name="monotonic-sampler")
        self.client = client
        self._stop_event = threading.Event()
        self.samples: list[int] = []
        self.violations: list[dict] = []

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        last = 0
        while not self._stop_event.is_set():
            st, data = self.client.request("GET", "/api/reports/latest", timeout=3)
            if st == 200 and isinstance(data, dict) and "seq" in data:
                seq = int(data["seq"])
                self.samples.append(seq)
                if seq < last:
                    self.violations.append({"previous": last, "current": seq})
                last = max(last, seq)
            time.sleep(0.01)


class PublisherThread(threading.Thread):
    def __init__(self, publisher: PrepressPublisher, verdict: str, delay_s: float = 0.0):
        super().__init__(daemon=True, name="mid-hotfix-publish")
        self.publisher = publisher
        self.verdict = verdict
        self.delay_s = delay_s
        self.report = None
        self.error = None

    def run(self) -> None:
        try:
            if self.delay_s:
                time.sleep(self.delay_s)
            self.report = self.publisher.publish(self.verdict, summary="热修切换窗口内落地的报告")
        except Exception as exc:  # noqa: BLE001
            self.error = repr(exc)


# --------------------------------------------------------------------------- stats
def percentile_linear(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return s[int(k)]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def percentile_nearest_rank(values: list[float], p: float) -> float:
    s = sorted(values)
    idx = math.ceil(p * len(s)) - 1
    return s[max(0, idx)]


def wait_report(client: Client, seq: int, timeout: float = 4.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        st, data = client.request("GET", f"/api/reports/{seq}", timeout=2)
        if st == 200 and data.get("seq") == seq:
            return data
        last = (st, data)
        time.sleep(interval)
    return None if last is None else last


def wait_alert(client: Client, seq: int, timeout: float = 4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st, data = client.request("GET", f"/api/alerts/{seq}", timeout=2)
        if st == 200:
            return data
        time.sleep(0.02)
    return None


# --------------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="印前值班 API 端到端验收")
    parser.add_argument("--base-url", default=None, help="对接已运行的 API（默认自起 uvicorn）")
    parser.add_argument("--report-file", default=str(ROOT / "data" / "reports" / "current.json"))
    parser.add_argument("--port", type=int, default=0, help="自起栈端口（0=随机空闲端口）")
    parser.add_argument("--outdir", default=str(ROOT / "artifacts" / "e2e"))
    parser.add_argument("--burst-count", type=int, default=20)
    parser.add_argument("--burst-interval", type=float, default=0.5)
    args = parser.parse_args(argv)

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    checks: list[dict] = []
    evidence: dict = {"started_at": datetime.now(timezone.utc).isoformat(), "mode": None}

    def check(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    server_proc = None
    server_log_fh = None
    client: Client

    if args.base_url:
        evidence["mode"] = "base-url"
        client = Client(args.base_url)
        report_file = Path(args.report_file)
        publisher = PrepressPublisher(report_file)
        print(f"[setup] 对接已有 API {args.base_url}；正式文件 {report_file}（当前最大号 {publisher.last_seq}）")
        if not client.wait_health(30):
            print("[FATAL] API /health 不可用", file=sys.stderr)
            return 3
    else:
        evidence["mode"] = "spawn"
        workdir = outdir / "work"
        shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True, exist_ok=True)
        report_file = workdir / "current.json"
        publisher = PrepressPublisher(report_file)
        seed = publisher.publish("pass", summary="E2E 种子报告 #1（放行，服务启动前已存在）")
        evidence["seed_seq"] = seed.seq

        port = args.port
        if port == 0:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
        env = os.environ.copy()
        env.update(
            PYTHONPATH=str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
            REPORT_FILE=str(report_file),
            WATCHER_MODE="legacy",
            ALLOW_ADMIN_RESET="1",
            API_PORT=str(port),
            PYTHONIOENCODING="utf-8",
            PYTHONUTF8="1",
        )
        server_log_fh = open(outdir / "server.log", "wb")
        print(f"[setup] 自起 uvicorn 127.0.0.1:{port}（legacy）；工作目录 {workdir}")
        server_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "prepress.api:app",
             "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(ROOT), env=env, stdout=server_log_fh, stderr=subprocess.STDOUT,
        )
        client = Client(f"http://127.0.0.1:{port}")
        if not client.wait_health(30):
            print("[FATAL] 自起 API 未就绪，server.log 末尾：", file=sys.stderr)
            try:
                server_log_fh.flush()
                print((outdir / "server.log").read_text(errors="replace")[-4000:], file=sys.stderr)
            except Exception:
                pass
            try:
                server_proc.terminate()
            except Exception:
                pass
            return 3

    published_seqs: list[int] = []
    monotonic = MonotonicSampler(client)
    monotonic.start()
    try:
        # ---------------------------------------------------------- Phase 0
        st, status = client.request("GET", "/api/admin/status")
        watch_mode = ((status or {}).get("watcher", {}) or {}).get("active", {}).get("mode")
        check("基线监视器为 legacy（可复现缺陷）", st == 200 and watch_mode == "legacy",
              f"status={st} mode={watch_mode}")

        base_seq = publisher.last_seq
        base_report = wait_report(client, base_seq, timeout=6)
        check(f"基线放行报告 #{base_seq} 已被 legacy 首读入库", base_report is not None
              and base_report.get("verdict") == "pass",
              f"result={base_report is not None}")
        if base_report is None:
            raise RuntimeError("基线报告不可查，无法继续场景")
        published_seqs.append(base_seq)

        # ---------------------------------------------------------- Phase 1: reproduce
        incident = publisher.publish("stop", summary="E2E 复现：原子替换同一正式文件后的停印报告")
        published_seqs.append(incident.seq)
        print(f"[phase1] 已发布停印报告 #{incident.seq} 并替换 {report_file}", flush=True)

        appeared = False
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            st, _ = client.request("GET", f"/api/reports/{incident.seq}", timeout=2)
            if st == 200:
                appeared = True
                break
            time.sleep(0.03)
        time.sleep(0.35)  # drain inotify events
        st_miss, miss_body = client.request("GET", f"/api/reports/{incident.seq}")
        st_alert, _ = client.request("GET", f"/api/alerts/{incident.seq}")
        st_status, status = client.request("GET", "/api/admin/status")
        events = (((status or {}).get("watcher", {}) or {}).get("active", {}) or {}).get("last_events", [])
        bug_events = [e for e in events if "BUG" in str(e.get("decision", ""))]
        evidence["reproduction"] = {
            "incident_seq": incident.seq,
            "report_lookup_status_after_wait": st_miss,
            "alert_lookup_status": st_alert,
            "bug_inode_events": bug_events[-3:],
        }
        check(f"复现成功：替换后停印报告 #{incident.seq} 漏报（点查 HTTP 404）",
              (not appeared) and st_miss == 404, f"appeared={appeared}, http={st_miss}")
        check(f"复现成功：#{incident.seq} 未产生停印告警（/api/alerts 404）", st_alert == 404,
              f"http={st_alert}")
        check("文件监视证据：legacy 事件日志记录 inode 失效且未重新 add_watch",
              len(bug_events) >= 1, f"bug_events={len(bug_events)}")

        # ---------------------------------------------------------- Phase 2a: hotfix #1 + soak
        soak1 = QuerySoak(client, duration_s=3.0)
        soak1.start()
        time.sleep(0.2)
        hf_t0 = time.perf_counter()
        st_hf, hf = client.request("POST", "/api/admin/hotfix", body={
            "strategy": "dir-watch", "operator": "e2e-oncall",
            "reason": "E2E：替换正式文件后停印漏报，原进程热修目录监视",
        }, timeout=10)
        hf_elapsed_ms = (time.perf_counter() - hf_t0) * 1000
        soak1.join(timeout=6)
        check("热修 API 返回 200 且策略=dir-watch、新监视器存活",
              st_hf == 200 and (hf or {}).get("ok") is True
              and hf.get("hotfix", {}).get("strategy") == "dir-watch"
              and hf.get("watcher", {}).get("thread_alive") is True,
              f"http={st_hf} elapsed={hf_elapsed_ms:.1f}ms gen={hf.get('hotfix', {}).get('generation') if hf else None}")
        check("热修期间两路查询零失败（集合 + 点查 + latest + alerts）",
              not soak1.errors and soak1.requests >= 50,
              f"requests={soak1.requests} status_counts={soak1.status_counts} errors={len(soak1.errors)}")
        evidence["hotfix_1"] = {"elapsed_ms": round(hf_elapsed_ms, 2),
                                "soak_requests": soak1.requests,
                                "soak_status_counts": soak1.status_counts,
                                "soak_errors": soak1.errors[:5]}

        recovered = wait_report(client, incident.seq, timeout=4)
        check(f"热修启动对账补回漏报报告 #{incident.seq}（现在可查）", recovered is not None,
              f"http_body_seq={recovered.get('seq') if recovered else None}")
        rec_alert = wait_alert(client, incident.seq, timeout=4)
        check(f"补回的 #{incident.seq} 停印告警存在且为 open",
              rec_alert is not None and rec_alert.get("status") == "open",
              f"alert={rec_alert and rec_alert.get('status')}")

        # ---------------------------------------------------------- Phase 2b: race hotfix with a report landing mid-swap
        soak2 = QuerySoak(client, duration_s=3.0)
        soak2.start()
        mid_thread = PublisherThread(publisher, "stop", delay_s=0.03)
        mid_thread.start()
        time.sleep(0.0)  # the publisher thread itself delays 30 ms
        st_hf2, hf2 = client.request("POST", "/api/admin/hotfix", body={
            "strategy": "dir-watch", "operator": "e2e-oncall",
            "reason": "E2E：热修切换窗口写入竞态",
        }, timeout=10)
        mid_thread.join(timeout=5)
        soak2.join(timeout=6)
        mid_seq = mid_thread.report.seq if mid_thread.report else None
        published_seqs.append(mid_seq)
        check("第二次热修（同进程再次热修）成功", st_hf2 == 200 and (hf2 or {}).get("ok") is True,
              f"http={st_hf2} gen={hf2.get('hotfix', {}).get('generation') if hf2 else None}")
        check("热修切换期间两路查询零失败",
              not soak2.errors and soak2.requests >= 50,
              f"requests={soak2.requests} counts={soak2.status_counts} errors={len(soak2.errors)}")
        check("热修窗口内落地的报告未因切换丢失（发布线程无异常）",
              mid_thread.error is None and mid_seq is not None, f"error={mid_thread.error}")
        mid_report = wait_report(client, mid_seq, timeout=5) if mid_seq else None
        check(f"热修时落地的报告 #{mid_seq} 最终可查", mid_report is not None,
              f"seq={mid_seq}")
        mid_alert = wait_alert(client, mid_seq, timeout=4) if mid_seq else None
        check(f"热修时落地的停印报告 #{mid_seq} 产生 open 告警",
              mid_alert is not None and mid_alert.get("status") == "open")
        evidence["hotfix_2_race"] = {"mid_seq": mid_seq,
                                     "soak_requests": soak2.requests,
                                     "soak_status_counts": soak2.status_counts,
                                     "soak_errors": soak2.errors[:5]}

        # ---------------------------------------------------------- Phase 3: ack semantics
        p4 = publisher.publish("pass", summary="签收语义：放行报告")
        s5 = publisher.publish("stop", summary="签收语义：停印 #5")
        s6 = publisher.publish("stop", summary="签收语义：更新的停印 #6")
        for r in (p4, s5, s6):
            published_seqs.append(r.seq)
        check("签收场景三份报告均已可查",
              wait_report(client, p4.seq) is not None
              and wait_alert(client, s5.seq) is not None
              and wait_alert(client, s6.seq) is not None)

        # Late ack for the old (recovered) incident alert #2.
        st_a2, a2 = client.request("POST", f"/api/alerts/{incident.seq}/ack",
                                   body={"operator": "late-clerk", "note": "迟到的签收"})
        check(f"凭报告号签收旧停印 #{incident.seq} 成功",
              st_a2 == 200 and a2.get("alert", {}).get("status") == "acknowledged",
              f"http={st_a2}")

        # Ack #s5 AFTER #s6 exists: must only confirm #s5.
        st_a5, a5 = client.request("POST", f"/api/alerts/{s5.seq}/ack",
                                    body={"operator": "clerk-5"})
        a6_after = wait_alert(client, s6.seq)
        check(f"迟到签收 #{s5.seq} 只确认 #{s5.seq}",
              st_a5 == 200 and a5.get("alert", {}).get("report_seq") == s5.seq
              and a5.get("alert", {}).get("status") == "acknowledged",
              f"http={st_a5}")
        check(f"关键语义：更新的新告警 #{s6.seq} 仍为 open（旧号签收不能确认新告警）",
              a6_after is not None and a6_after.get("status") == "open",
              f"#{s6.seq} status={a6_after and a6_after.get('status')}")

        # Ack a pass report number -> 404, no state change.
        st_ap, ap = client.request("POST", f"/api/alerts/{p4.seq}/ack",
                                   body={"operator": "clerk-pass"})
        a6_still = wait_alert(client, s6.seq)
        a3_still = wait_alert(client, mid_seq)
        check(f"对放行报告号 #{p4.seq} 签收返回 404 且错误码正确",
              st_ap == 404 and ap.get("detail", {}).get("code") == "no_stop_alert_for_report_seq",
              f"http={st_ap}")
        check("404 签收不影响任何其他告警（#%s、#%s 仍 open）" % (s6.seq, mid_seq),
              a6_still and a6_still.get("status") == "open"
              and a3_still and a3_still.get("status") == "open")

        # Ack unknown future-ish number -> 404.
        st_an, an = client.request("POST", "/api/alerts/999999/ack", body={"operator": "ghost"})
        check("对不存在的报告号 #999999 签收返回 404", st_an == 404
              and an.get("detail", {}).get("code") == "no_stop_alert_for_report_seq",
              f"http={st_an}")

        # Idempotent repeat ack for #s5.
        st_a5b, a5b = client.request("POST", f"/api/alerts/{s5.seq}/ack",
                                     body={"operator": "clerk-5"})
        a6_yet = wait_alert(client, s6.seq)
        check("重复签收幂等（idempotent=true）且仍不触碰新告警",
              st_a5b == 200 and a5b.get("idempotent") is True
              and a6_yet and a6_yet.get("status") == "open")

        # Sign the newest alert properly.
        st_a6, a6 = client.request("POST", f"/api/alerts/{s6.seq}/ack",
                                    body={"operator": "clerk-6"})
        check(f"正常签收最新停印 #{s6.seq} 成功",
              st_a6 == 200 and a6.get("alert", {}).get("status") == "acknowledged",
              f"http={st_a6}")

        st_open, open_list = client.request("GET", "/api/alerts?status=open")
        open_seqs = [a["report_seq"] for a in (open_list or {}).get("items", [])]
        check("签收状态机终态正确：此时仅剩热修窗口停印 #%s 未签" % mid_seq,
              st_open == 200 and open_seqs == [mid_seq], f"open_seqs={open_seqs}")

        # ---------------------------------------------------------- Phase 4: 20 x 500ms + P95
        print(f"[phase4] 开始修复后验收负载：{args.burst_count} 份，间隔 {args.burst_interval}s", flush=True)
        burst_metrics = []
        burst_seqs = []
        grid_start = time.perf_counter()
        for i in range(args.burst_count):
            target = grid_start + i * args.burst_interval
            remaining = target - time.perf_counter()
            if remaining > 0:
                time.sleep(remaining)
            pattern_verdict = BURST_PATTERN[i % len(BURST_PATTERN)]
            t_pub0 = time.perf_counter()
            rep = publisher.publish(pattern_verdict, summary=f"验收负载第 {i + 1}/20 份")
            t_pub_done = time.perf_counter()
            published_seqs.append(rep.seq)
            burst_seqs.append(rep.seq)

            latency_ms = None
            attempts = 0
            query_http = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                attempts += 1
                t_q0 = time.perf_counter()
                st_q, data_q = client.request("GET", f"/api/reports/{rep.seq}", timeout=2)
                query_http = st_q
                if st_q == 200 and isinstance(data_q, dict) and data_q.get("seq") == rep.seq:
                    # Measure from publication completion (atomic replace done)
                    # to the first successful query response.
                    latency_ms = (time.perf_counter() - t_pub_done) * 1000
                    query_ms = (time.perf_counter() - t_q0) * 1000
                    break
                time.sleep(0.002)
            burst_metrics.append({
                "index": i + 1,
                "seq": rep.seq,
                "verdict": rep.verdict.value,
                "publish_call_ms": round((t_pub_done - t_pub0) * 1000, 3),
                "query_http": query_http,
                "poll_attempts": attempts,
                "publish_to_queryable_ms": round(latency_ms, 3) if latency_ms is not None else None,
                "last_query_call_ms": round(query_ms, 3) if latency_ms is not None else None,
            })
            print(f"[burst] {i + 1:2d}/{args.burst_count} seq=#{rep.seq:>3} "
                  f"{rep.verdict.cn} 可查延迟={latency_ms if latency_ms is not None else 'TIMEOUT'} ms "
                  f"(polls={attempts})", flush=True)

        with open(outdir / "burst-metrics.jsonl", "w", encoding="utf-8") as fh:
            for m in burst_metrics:
                fh.write(json.dumps(m, ensure_ascii=False) + "\n")

        latencies = [m["publish_to_queryable_ms"] for m in burst_metrics if m["publish_to_queryable_ms"] is not None]
        all_queryable = len(latencies) == args.burst_count
        p50 = percentile_linear(latencies, 0.50)
        p95 = percentile_linear(latencies, 0.95)
        p95_nr = percentile_nearest_rank(latencies, 0.95)
        lat_max = max(latencies) if latencies else None
        evidence["burst"] = {
            "count": args.burst_count,
            "interval_s": args.burst_interval,
            "all_queryable": all_queryable,
            "latency_ms": {
                "min": round(min(latencies), 3) if latencies else None,
                "p50_linear": round(p50, 3),
                "p95_linear": round(p95, 3),
                "p95_nearest_rank": round(p95_nr, 3),
                "max": round(lat_max, 3) if lat_max else None,
            },
            "metrics": burst_metrics,
        }
        check(f"修复后 {args.burst_count} 份报告每份都能查到", all_queryable,
              f"queryable={len(latencies)}/{args.burst_count}")
        check("发布→可查 P95 延迟 ≤ 150 ms（线性插值）", p95 <= 150,
              f"P95={p95:.2f}ms P95(nearest)={p95_nr:.2f}ms P50={p50:.2f}ms max={lat_max:.2f}ms")
        check("发布→可查 P95 延迟 ≤ 150 ms（最近秩法，20 样本）", p95_nr <= 150,
              f"P95 nearest-rank={p95_nr:.2f}ms")

        # ---------------------------------------------------------- Phase 5: final invariants
        monotonic.stop()
        monotonic.join(timeout=2)
        check("全程已显示报告号单调不回退（/api/reports/latest 采样）",
              not monotonic.violations,
              f"samples={len(monotonic.samples)} violations={monotonic.violations[:3]}")

        st_coll, coll = client.request("GET", "/api/reports?limit=10000")
        coll_seqs = {r["seq"] for r in (coll or {}).get("items", [])}
        missing = [s for s in published_seqs if s not in coll_seqs]
        check("本轮所有已发布报告（含热修窗口与 20 份负载）均在集合查询中",
              st_coll == 200 and not missing, f"published={len(published_seqs)} missing={missing}")

        st_h, health = client.request("GET", "/health")
        check("最终 /health 显示 latest_seq 与发布器末号一致（无回退）",
              st_h == 200 and health.get("latest_seq") == publisher.last_seq,
              f"health_latest={health.get('latest_seq')} publisher_last={publisher.last_seq}")

        st_final_status, final_status = client.request("GET", "/api/admin/status")
        evidence["final_status"] = final_status

    except Exception as exc:  # noqa: BLE001
        check("场景执行未抛异常", False, f"{type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
    finally:
        monotonic.stop()
        monotonic.join(timeout=2)
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        evidence["checks"] = checks
        evidence["summary"] = {
            "total": len(checks),
            "passed": sum(1 for c in checks if c["ok"]),
            "failed": sum(1 for c in checks if not c["ok"]),
        }
        report_path = outdir / "verification-report.json"
        report_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n" + "=" * 78)
        print(f"验收检查：{evidence['summary']['passed']}/{evidence['summary']['total']} 通过")
        if evidence.get("burst"):
            lat = evidence["burst"]["latency_ms"]
            print(f"20 份负载延迟(ms)：P50={lat['p50_linear']} P95={lat['p95_linear']} "
                  f"P95(nearest)={lat['p95_nearest_rank']} max={lat['max']}（阈值 150）")
        print(f"完整报告：{report_path}")
        print("=" * 78)
        if server_proc is not None:
            # Best-effort cleanup.  In normal environments terminate() works;
            # some locked-down sandboxes deny kill(2) entirely, in which case
            # the orphaned local server is reaped by the session/CI runner and
            # must not turn a passing verification into a non-zero exit.
            try:
                server_proc.terminate()
                server_proc.wait(timeout=5)
            except Exception as exc:  # noqa: BLE001
                try:
                    server_proc.kill()
                except Exception:
                    print(f"[cleanup] 无法终止自起 API 子进程（{type(exc).__name__}: {exc}）；"
                          f"本地端口 {port} 上的进程将由运行环境回收", flush=True)
            if server_log_fh is not None:
                server_log_fh.close()

    return 0 if all(c["ok"] for c in checks) and checks else 1


if __name__ == "__main__":
    raise SystemExit(main())
