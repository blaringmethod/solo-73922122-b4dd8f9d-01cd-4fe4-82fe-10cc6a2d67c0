#!/usr/bin/env python3
"""本地样例：复现“原子替换正式文件后，停印报告漏报”，并在同一进程内热修。

这个脚本不依赖 Docker / FastAPI / 网络，只使用仓库里真实的
``PrepressPublisher``（临时文件 + os.replace 替换同一个正式文件）和真实的
监视器代码（``LegacyInodeWatcher`` / ``DirectoryWatchWatcher`` + inotify）。

时间线
------
1. 发布 #1 放行报告，随后启动“旧版文件 inode 监视器”，首读入库 #1；
2. 发布 #2 停印报告，原子替换同一个 ``current.json`` —— 旧监视器盯着旧
   inode，收到 IN_DELETE_SELF/IN_IGNORED 后不重新 add_watch，#2 漏报；
3. 值班动作：在**原进程**通过 HotPatchManager 热修到目录监视（与 API 的
   ``POST /api/admin/hotfix`` 走同一套代码）；新监视器启动即对账，补回 #2；
4. 热修后再发布 #3 停印，验证新监视路径即时捕获。

退出码 0 表示“漏报已复现且热修后恢复/捕获”全部符合预期。

用法：
    python3 scripts/reproduce_bug.py
    python3 scripts/reproduce_bug.py --workdir /tmp/my-repro
"""
from __future__ import annotations

import json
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
from prepress.publisher import PrepressPublisher  # noqa: E402
from prepress.store import ReportStore  # noqa: E402


def wait_for(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="复现替换正式文件后的停印漏报并演示进程内热修")
    parser.add_argument("--workdir", default=str(ROOT / "artifacts" / "repro" / "work"))
    parser.add_argument("--no-clean", action="store_true", help="保留已有工作目录（默认每次清空）")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    if workdir.exists() and not args.no_clean:
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    report_file = workdir / "current.json"

    print("=" * 78)
    print("印前校验 · 替换正式文件后停印漏报 · 本地复现样例")
    print(f"工作目录 : {workdir}")
    print(f"正式文件 : {report_file}（每次发布都原子替换这同一个路径）")
    print("=" * 78, flush=True)

    publisher = PrepressPublisher(report_file)
    store = ReportStore()
    settings = Settings(report_file=report_file, watcher_mode="legacy", poll_interval_ms=20)
    hpm = HotPatchManager(store, settings)
    timeline: list[dict] = []

    def record(stage: str, message: str, **extra) -> None:
        entry = {"stage": stage, "message": message, "ts": time.time(), **extra}
        timeline.append(entry)
        print(f"[{stage}] {message}", flush=True)

    try:
        # 1) Initial pass report exists before the legacy monitor starts.
        r1 = publisher.publish("pass", summary="样例初始报告：全部校验通过，放行。")
        record("1-seed", f"发布初始报告 #{r1.seq}（放行），已原子写入正式文件")

        hpm.start_initial("legacy")
        if not wait_for(lambda: store.find_report(r1.seq) is not None, 3.0):
            record("FAIL", f"旧监视器首读未捕获 #{r1.seq}")
            return 2
        legacy = hpm.current
        record("2-watch", f"旧版 LegacyInodeWatcher 已启动并首读入库 #{r1.seq}；"
                          f"watch 模式={legacy.watcher.mode}")
        time.sleep(0.25)

        # 2) The incident: a stop report replaces the same formal file.
        r2 = publisher.publish("stop", summary="复现报告：出血不足/分辨率不达标，结论停印。")
        record("3-replace", f"发布停印报告 #{r2.seq}（停印）：临时文件 + os.replace 替换同一正式文件")
        wait_for(lambda: store.find_report(r2.seq) is not None, 1.2)
        time.sleep(0.35)  # drain inotify events

        r2_missed = store.find_report(r2.seq) is None
        alert2 = store.list_alerts()
        legacy_events = legacy.watcher.event_log if legacy else []
        bug_events = [e for e in legacy_events if "BUG" in str(e.get("decision", ""))]
        record(
            "4-miss",
            f"旧监视器入库报告号={store.report_seqs}；停印告警数={len(alert2)}；"
            f"#{r2.seq} {'未被捕获（漏报复现）' if r2_missed else '被捕获（与预期不符）'}",
            missed=r2_missed,
            bug_event_count=len(bug_events),
        )
        print("-" * 78)
        print("旧监视器关键事件（inotify 层面的真实决策记录）：")
        for ev in list(legacy_events)[-8:]:
            print(f"  · mask={ev.get('mask')} {','.join(ev.get('names', []))} "
                  f"name={ev.get('name')!r} => {ev.get('decision')}")
        print("-" * 78)

        if not r2_missed or not bug_events:
            record("FAIL", "未能复现漏报或未观察到 inode 失效事件，环境可能与预期不同")
            return 2

        # 3) Hot-fix in the SAME process (the API endpoint calls the same manager).
        outcome = hpm.apply(
            "dir-watch",
            operator="local-sample-oncall",
            reason="本地样例：替换后停印漏报，热修目录监视",
        )
        rec = outcome.record
        assert rec is not None and outcome.switched, f"热切换未生效: {outcome.to_api_dict()}"
        record("5-hotfix", f"已在原进程热修：generation={rec.generation} 策略={outcome.active_mode}；"
                          f"{rec.note}")
        recovered = wait_for(lambda: store.find_report(r2.seq) is not None, 3.0)
        record("6-reconcile",
               f"新监视器启动即对账当前正式文件，补回漏报的 #{r2.seq} 停印报告: {recovered}")

        # 4) New reports after the fix are caught by the directory watch.
        r3 = publisher.publish("stop", summary="热修后报告：另有一项色差超标，停印。")
        fixed_caught = wait_for(lambda: store.find_report(r3.seq) is not None, 3.0)
        record("7-after-fix", f"热修后发布的 #{r3.seq}（停印）被目录监视实时捕获: {fixed_caught}")

        alerts = [a.to_api_dict() for a in store.list_alerts()]
        result = {
            "reproduced_missed_stop": r2_missed,
            "bug_inode_events": len(bug_events),
            "missed_seq": r2.seq,
            "hotfix": rec.to_api_dict(),
            "recovered_missed_seq_after_hotfix": recovered,
            "post_fix_seq_captured": r3.seq if fixed_caught else None,
            "stored_seqs": store.report_seqs,
            "alerts": alerts,
            "timeline": timeline,
        }
        out = workdir / "repro-result.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        print("=" * 78)
        if recovered and fixed_caught:
            print("✅ 结论：已复现“替换后停印漏报”（#%d）；原进程热修后漏报补回，"
                  "新报告 #%d 实时可查。" % (r2.seq, r3.seq))
            print(f"   证据文件：{out}")
            print("   用 strace 查看同一监视过程：./scripts/strace_watch.sh")
            return 0
        print("❌ 热修后恢复/捕获失败，请查看时间线与工作目录")
        return 1
    finally:
        hpm.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
