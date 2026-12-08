#!/usr/bin/env python3
"""本地样例（Linux）：复现热切换的两种故障，并验证原进程修复。

故障 A：poll -> dir-watch 切换时，新 inotify 描述符编号 >= 1024
    旧实现用 ``select.select()`` 等待事件，fd >= FD_SETSIZE(1024) 时抛出
    ``ValueError: filedescriptor out of range in select()``，监视线程在切换
    接口返回成功*之后*死亡 —— 下一份停印报告与告警查不到。
    修复：``Inotify.wait_readable`` 改用 ``select.poll()``（无 1024 上限），
    且 dir-watch setup 自检等待路径；管理器在提交前做健康检查，不健康的
    新监视器不会被提交（接口不再谎报成功）。

故障 B：目录禁止列出（去掉 r 位，保留 wx，仍可按路径读报告）时，
    ``inotify_add_watch`` 失败（EACCES）。旧生命周期在 setup 失败路径上
    不调用 teardown()，每次失败的切换泄漏一个 inotify 描述符。
    修复：setup 失败即释放描述符 + run() 任何路径都走 teardown()；
    管理器保留原可用监视、切换代次不变；故障解除后可重试成功。

本脚本时间线
------------
A0. 打开 >=1024 个文件描述符，展示 select() 抛错而 poll() 正常（根因）；
A1. 用修复前的代码路径（脚本内原样保留）复现“接口报成功、停印漏报”；
A2. 修复后的管理器 + 强制 select 等待：切换被拒绝（降级保留 poll，代次不变）；
A3. 修复后的管理器 + poll 等待：fd>=1024 下 poll->dir-watch 切换成功并实时捕获；
B0. chmod 0333 使目录不可列出；用修复前生命周期演示 inotify 描述符泄漏；
B1. 修复后连试 --attempts 次（默认 20）切换：全部降级保留 poll、代次不变，
    用 /proc/self/fd 核对新增 inotify 描述符为 0；故障中 poll 持续收报；
B2. chmod 0755 解除故障后重试：成功切到 dir-watch 并实时捕获停印报告。

退出码 0 表示两种故障均已复现且修复行为全部符合预期。

用法：
    python3 scripts/reproduce_switch_faults.py
    python3 scripts/reproduce_switch_faults.py --workdir /tmp/sw --attempts 20
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

# Allow running straight from a checkout without installing the package.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

from prepress.config import Settings  # noqa: E402
from prepress.hotfix import HotPatchManager  # noqa: E402
from prepress.inotify_ctypes import (  # noqa: E402
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_DELETE,
    IN_MOVED_FROM,
    IN_MOVED_TO,
    Inotify,
)
from prepress.publisher import PrepressPublisher  # noqa: E402
from prepress.store import ReportStore  # noqa: E402
from prepress.watchers import DirectoryWatchWatcher, WatcherHandle  # noqa: E402

DIR_MASK = IN_CREATE | IN_MOVED_TO | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_DELETE


# ---------------------------------------------------------------------------
# 修复前代码路径（原样保留，仅用于复现故障；产品代码已修复）
# ---------------------------------------------------------------------------
class HistoricalSelectDirWatcher(DirectoryWatchWatcher):
    """修复前的 dir-watch：select() 等待 + 启动时不自检。

    setup 能成功（于是旧管理器提交切换、接口报成功），但循环第一次
    wait_readable() 就因 fd>=1024 抛 ValueError 死亡 —— 故障 A 原貌。
    """

    def setup(self) -> None:  # historical: no self_test, select() wait
        self._dir.mkdir(parents=True, exist_ok=True)
        self._ino = Inotify(wait_impl="select")
        self._wd_dir = self._ino.add_watch(self._dir, DIR_MASK)
        self.ingest_current("dir-watch-initial-reconcile")
        self._last_signature = self.signature()
        self._last_periodic = time.monotonic()


class HistoricalLeakyWatcher(DirectoryWatchWatcher):
    """修复前的生命周期：setup 失败不释放 inotify 描述符。

    原样复刻两处旧缺陷：setup() 里 add_watch 失败后 fd 无人关闭；
    run() 在 setup 失败路径上直接 return，从不调用 teardown()。
    """

    def setup(self) -> None:  # historical: no cleanup on add_watch failure
        self._dir.mkdir(parents=True, exist_ok=True)
        self._ino = Inotify()
        self._wd_dir = self._ino.add_watch(self._dir, DIR_MASK)  # EACCES -> fd 遗留
        self.ingest_current("dir-watch-initial-reconcile")

    def run(self, stop, ready):  # historical: no teardown on setup failure
        try:
            self.setup()
        except Exception as exc:  # noqa: BLE001
            self.setup_error = f"{type(exc).__name__}: {exc}"
            ready.set()
            return  # 泄漏：self._ino 的 fd 从此无人关闭
        ready.set()
        try:
            self.loop(stop)
        finally:
            self.teardown()


# ---------------------------------------------------------------------------
def inotify_fds(pid: str = "self") -> dict[int, str]:
    """Map fd -> symlink target for all inotify descriptors of ``pid``."""
    base = Path(f"/proc/{pid}/fd")
    out: dict[int, str] = {}
    for name in os.listdir(base):
        try:
            target = os.readlink(base / name)
        except OSError:
            continue
        if "inotify" in target:
            out[int(name)] = target
    return out


def wait_for(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复现热切换两种故障（fd>=1024 / 目录不可列出）并验证修复")
    parser.add_argument("--workdir", default=str(ROOT / "artifacts" / "switch-faults" / "work"))
    parser.add_argument("--attempts", type=int, default=20, help="目录不可列出时连续切换尝试次数（默认 20）")
    parser.add_argument("--no-clean", action="store_true")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    if workdir.exists() and not args.no_clean:
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    report_file = workdir / "current.json"
    result_path = workdir.parent / "switch-faults-result.json"

    checks: list[dict] = []
    evidence: dict[str, object] = {"workdir": str(workdir), "pid": os.getpid()}

    def check(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(ok)

    print("=" * 78)
    print("热切换故障本地复现样例（Linux）")
    print(f"工作目录 : {workdir}")
    print(f"正式文件 : {report_file}")
    print("=" * 78, flush=True)

    publisher = PrepressPublisher(report_file)
    r1 = publisher.publish("pass", summary="样例初始报告：放行。")
    print(f"[seed] 已发布 #{r1.seq}（放行）", flush=True)

    pressure_fds: list[int] = []
    try:
        # ---------------------------------------------------------- A0 根因
        print("\n---- A0. 根因：fd >= 1024 时 select() 失败、poll() 正常 ----", flush=True)
        while True:
            fd = os.open("/dev/null", os.O_RDONLY)
            pressure_fds.append(fd)
            if fd >= 1030:
                break
        probe = Inotify()  # fixed wait impl (poll)
        evidence["fd_pressure"] = {"dummy_fds": len(pressure_fds), "inotify_fd": probe.fd}
        select_raised = None
        import select as _select

        try:
            _select.select([probe.fd], [], [], 0.0)
        except ValueError as exc:
            select_raised = str(exc)
        poll_ok = probe.wait_readable(0.0) in (True, False)  # must not raise
        probe.close()
        check("根因复现：select() 在 fd>=1024 上抛 ValueError",
              select_raised is not None and "out of range" in (select_raised or ""),
              f"fd={evidence['fd_pressure']['inotify_fd']} error={select_raised!r}")
        check("修复点：同一 fd 上 poll() 等待正常", poll_ok)

        # --------------------------------------------- A1 故障 A 历史症状
        print("\n---- A1. 故障 A 历史症状：接口报成功，停印报告漏报 ----", flush=True)
        store_a = ReportStore()
        hist = HistoricalSelectDirWatcher(report_file, store_a)
        handle_a = WatcherHandle(hist).start()
        hist_setup_ok = hist.setup_error is None
        r2 = publisher.publish("stop", summary="故障 A 复现：fd>=1024 下的停印报告。")
        time.sleep(0.6)  # 让监视循环跑到第一次 wait_readable
        missed_a = store_a.find_report(r2.seq) is None
        loop_events = [e for e in hist.event_log if "loop exited" in str(e.get("decision", ""))]
        handle_a.stop()
        evidence["fault_A"] = {
            "inotify_fd": evidence["fd_pressure"]["inotify_fd"],
            "setup_ok_so_api_would_say_success": hist_setup_ok,
            "thread_alive_after_first_wait": handle_a.alive,
            "missed_seq": r2.seq if missed_a else None,
            "loop_events": loop_events[-2:],
        }
        check("历史症状：setup 成功（旧接口据此报成功）但循环随即死亡",
              hist_setup_ok and not handle_a.alive,
              f"setup_ok={hist_setup_ok} alive={handle_a.alive}")
        check("历史症状：停印报告 #%d 漏报（旧监视线程已死）" % r2.seq, missed_a)
        check("历史证据：事件日志含 select() 越界导致的循环退出",
              any("out of range" in str(e.get("decision", "")) for e in loop_events),
              f"events={loop_events[-1:]}")

        # ----------------- A2 修复层 1：坏等待路径被自检+健康检查拦下
        print("\n---- A2. 修复层 1：强制 select 等待时，切换被拒绝且保留 poll ----", flush=True)
        store_b = ReportStore()
        settings_select = Settings(report_file=report_file, watcher_mode="poll",
                                   poll_interval_ms=20, inotify_wait_impl="select")
        hpm_b = HotPatchManager(store_b, settings_select)
        hpm_b.start_initial("poll")
        wait_for(lambda: store_b.find_report(r2.seq) is not None, 3.0)
        gen0 = hpm_b.generation
        outcome_a2 = hpm_b.apply("dir-watch", operator="sample", reason="A2: 强制 select 等待")
        r3 = publisher.publish("stop", summary="A2：切换被拒后 poll 继续收报。")
        captured_a2 = wait_for(lambda: store_b.find_report(r3.seq) is not None, 3.0)
        evidence["fix_A_detection"] = outcome_a2.to_api_dict()
        check("坏等待路径的切换被拦截：switched=False 且降级说明原因",
              (not outcome_a2.switched) and outcome_a2.degraded and "out of range" in outcome_a2.reason,
              f"reason={outcome_a2.reason!r}")
        check("切换失败保留原 poll 监视、代次不变",
              outcome_a2.active_mode == "poll" and outcome_a2.generation == gen0
              and hpm_b.current is not None and hpm_b.current.alive,
              f"active={outcome_a2.active_mode} gen={outcome_a2.generation}")
        check("保留的 poll 监视继续收报（#%d 可查）" % r3.seq, captured_a2)
        hpm_b.shutdown()

        # ----------------- A3 修复层 2：poll 等待下 fd>=1024 切换成功
        print("\n---- A3. 修复层 2：fd>=1024 下 poll->dir-watch 真正切换成功 ----", flush=True)
        settings_fixed = Settings(report_file=report_file, watcher_mode="poll",
                                  poll_interval_ms=20, inotify_wait_impl="poll")
        hpm = HotPatchManager(store_b, settings_fixed)
        hpm.start_initial("poll")
        wait_for(lambda: store_b.find_report(r3.seq) is not None, 3.0)
        outcome_a3 = hpm.apply("dir-watch", operator="sample", reason="A3: 修复后切换")
        active_ino = getattr(hpm.current.watcher, "_ino", None) if hpm.current else None
        active_fd = active_ino.fd if active_ino is not None else -1
        r4 = publisher.publish("stop", summary="A3：fd>=1024 切换成功后的停印报告。")
        captured_a3 = wait_for(lambda: store_b.find_report(r4.seq) is not None, 3.0)
        src_a3 = (store_b.find_report(r4.seq).source or "") if captured_a3 else ""
        evidence["fix_A_switch"] = {**outcome_a3.to_api_dict(), "dir_watch_inotify_fd": active_fd,
                                    "captured_seq": r4.seq if captured_a3 else None, "source": src_a3}
        check("fd>=1024 下切换成功：active_mode=dir-watch 且 inotify fd>=1024",
              outcome_a3.switched and outcome_a3.active_mode == "dir-watch" and active_fd >= 1024,
              f"fd={active_fd} gen={outcome_a3.generation}")
        check("切换后停印报告 #%d 被目录监视实时捕获" % r4.seq,
              captured_a3 and src_a3.startswith("dir-inotify"), f"source={src_a3!r}")
        check("对应停印告警已生成且为 open",
              any(a.report_seq == r4.seq for a in store_b.list_alerts()))
        for fd in pressure_fds:
            os.close(fd)
        pressure_fds.clear()

        # --------------------------------------------- B0 故障 B 历史泄漏
        print("\n---- B0. 故障 B 历史症状：目录不可列出，失败切换泄漏 inotify fd ----", flush=True)
        os.chmod(workdir, 0o333)  # 禁止列出（wx），仍可按路径读报告
        leak_base = inotify_fds()
        store_hist = ReportStore()
        for _ in range(3):
            h = WatcherHandle(HistoricalLeakyWatcher(report_file, store_hist)).start()
            h.stop()
        leak_after = inotify_fds()
        leaked = sorted(set(leak_after) - set(leak_base))
        evidence["fault_B"] = {"historical_attempts": 3, "leaked_fds": leaked,
                               "inotify_before": sorted(leak_base), "inotify_after": sorted(leak_after)}
        check("历史症状：3 次失败切换泄漏 3 个 inotify 描述符（/proc 实测）",
              len(leaked) == 3, f"leaked={leaked}")
        # 演示进程卫生：手动关掉历史路径泄漏的 fd，避免影响后续计数基线。
        for fd in leaked:
            try:
                os.close(fd)
            except OSError:
                pass

        # ----------------- B1 修复：连试 20 次，零泄漏、代次不变、收报不断
        print(f"\n---- B1. 修复：目录不可列出时连试 {args.attempts} 次切换 ----", flush=True)
        outcome_to_poll = hpm.apply("poll", operator="sample", reason="B1: 回到 poll 起点")
        assert outcome_to_poll.switched, "预置 poll 失败"
        gen_before = hpm.generation
        fds_before = inotify_fds()
        degraded_results = []
        mid_fault_seq = None
        for i in range(args.attempts):
            oc = hpm.apply("dir-watch", operator="sample", reason=f"B1: 第 {i + 1} 次尝试")
            degraded_results.append(oc)
            if i == args.attempts // 2:
                mid = publisher.publish("stop", summary="B1：目录不可列出期间落地的停印报告。")
                mid_fault_seq = mid.seq
        fds_after = inotify_fds()
        gen_after = hpm.generation
        new_inotify = sorted(set(fds_after) - set(fds_before))
        all_kept = all(
            (not oc.switched) and oc.degraded and oc.active_mode == "poll"
            and oc.generation == gen_before and "Permission denied" in oc.reason
            for oc in degraded_results
        )
        mid_captured = mid_fault_seq is not None and wait_for(
            lambda: store_b.find_report(mid_fault_seq) is not None, 3.0)
        evidence["fix_B"] = {
            "attempts": args.attempts,
            "generation_before": gen_before,
            "generation_after": gen_after,
            "inotify_fds_before": sorted(fds_before),
            "inotify_fds_after": sorted(fds_after),
            "new_inotify_fds": new_inotify,
            "sample_degraded_response": degraded_results[0].to_api_dict() if degraded_results else None,
            "mid_fault_stop_seq": mid_fault_seq,
            "mid_fault_captured_by_poll": bool(mid_captured),
        }
        check(f"{args.attempts} 次切换全部降级：保留 poll、说明 EACCES 原因、代次不变",
              all_kept and gen_after == gen_before,
              f"gen {gen_before} -> {gen_after}")
        check("/proc 核对：进程内新增 inotify 描述符为 0 个",
              len(new_inotify) == 0, f"new={new_inotify}")
        check("故障期间 poll 仍按路径收报（#%s 可查）" % mid_fault_seq, bool(mid_captured))

        # ----------------- B2 故障解除后重试成功
        print("\n---- B2. 故障解除（chmod 0755）后重试：成功切到 dir-watch ----", flush=True)
        os.chmod(workdir, 0o755)
        outcome_b2 = hpm.apply("dir-watch", operator="sample", reason="B2: 故障解除后重试")
        r_end = publisher.publish("stop", summary="B2：恢复 dir-watch 后的停印报告。")
        captured_b2 = wait_for(lambda: store_b.find_report(r_end.seq) is not None, 3.0)
        src_b2 = (store_b.find_report(r_end.seq).source or "") if captured_b2 else ""
        alert_ok = any(a.report_seq == r_end.seq for a in store_b.list_alerts())
        evidence["fix_B_retry"] = {**outcome_b2.to_api_dict(),
                                   "captured_seq": r_end.seq if captured_b2 else None,
                                   "source": src_b2}
        check("故障解除后重试成功：active_mode=dir-watch，代次 +1",
              outcome_b2.switched and outcome_b2.active_mode == "dir-watch"
              and outcome_b2.generation == gen_before + 1,
              f"gen={outcome_b2.generation}")
        check("恢复后停印报告 #%d 经目录监视捕获且告警生成" % r_end.seq,
              captured_b2 and src_b2.startswith("dir-inotify") and alert_ok,
              f"source={src_b2!r}")
        hpm.shutdown()
    finally:
        for fd in pressure_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.chmod(workdir, 0o755)
        except OSError:
            pass

    evidence["checks"] = checks
    evidence["summary"] = {
        "total": len(checks),
        "passed": sum(1 for c in checks if c["ok"]),
        "failed": sum(1 for c in checks if not c["ok"]),
    }
    result_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n" + "=" * 78)
    print(f"检查：{evidence['summary']['passed']}/{evidence['summary']['total']} 通过")
    print(f"证据文件：{result_path}")
    print("=" * 78)
    return 0 if all(c["ok"] for c in checks) and checks else 1


if __name__ == "__main__":
    raise SystemExit(main())
