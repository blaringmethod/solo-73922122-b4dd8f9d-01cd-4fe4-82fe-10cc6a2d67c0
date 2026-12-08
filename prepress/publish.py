"""Command-line front end for the prepress publisher.

Examples
--------
# Publish one pass report to the default formal file (seq continues from file):
python -m prepress.publish --count 1 --verdict pass

# Reproduce the incident: one stop report replacing the same formal file:
python -m prepress.publish --count 1 --verdict stop

# Acceptance workload: 20 reports, one every 500 ms, mixed verdicts:
python -m prepress.publish --count 20 --interval 0.5 \
    --pattern pass,pass,stop,pass,pass,pass,stop \
    --metrics-out artifacts/e2e/burst-publish.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .config import Settings
from .publisher import PrepressPublisher


def parse_pattern(text: str) -> list[str]:
    return [p.strip().lower() for p in text.split(",") if p.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="印前校验报告发布器（原子替换同一个正式文件）")
    parser.add_argument("--file", default=None, help="正式报告文件路径（默认取 REPORT_FILE 或 data/reports/current.json）")
    parser.add_argument("--count", type=int, default=1, help="发布份数（默认 1）")
    parser.add_argument("--interval", type=float, default=0.0, help="每份间隔秒数（验收用 0.5）")
    parser.add_argument(
        "--verdict",
        choices=["pass", "stop"],
        default="pass",
        help="单份结论；与 --pattern 同时给出时 pattern 优先",
    )
    parser.add_argument(
        "--pattern",
        default=None,
        help="逗号分隔的结论循环，例如 pass,pass,stop；覆盖 --verdict",
    )
    parser.add_argument("--start-seq", type=int, default=None, help="强制起始编号（默认从现有文件编号 +1）")
    parser.add_argument("--job-prefix", default="JOB")
    parser.add_argument("--summary", default=None, help="自定义报告摘要（默认按结论自动生成）")
    parser.add_argument("--metrics-out", default=None, help="把每次发布的计时指标写成 JSONL")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    report_file = Path(args.file) if args.file else settings.report_file
    publisher = PrepressPublisher(report_file, start_seq=args.start_seq, job_prefix=args.job_prefix)
    pattern = parse_pattern(args.pattern) if args.pattern else [args.verdict]

    metrics_fh = open(args.metrics_out, "w", encoding="utf-8") if args.metrics_out else None
    grid_start = time.perf_counter()
    try:
        for i in range(args.count):
            if args.interval > 0:
                target = grid_start + i * args.interval
                remaining = target - time.perf_counter()
                if remaining > 0:
                    time.sleep(remaining)
            t0 = time.perf_counter()
            report = publisher.publish(pattern[i % len(pattern)], summary=args.summary)
            t1 = time.perf_counter()
            line = {
                "index": i + 1,
                "seq": report.seq,
                "verdict": report.verdict.value,
                "job_id": report.job_id,
                "publish_call_ms": round((t1 - t0) * 1000, 3),
                "published_at_unix": time.time(),
                "file": str(report_file),
            }
            print(
                f"[publish] #{report.seq} {report.verdict.cn} "
                f"({report.verdict.value}) -> {report_file} "
                f"[{line['publish_call_ms']} ms]",
                flush=True,
            )
            if metrics_fh is not None:
                metrics_fh.write(json.dumps(line, ensure_ascii=False) + "\n")
                metrics_fh.flush()
    finally:
        if metrics_fh is not None:
            metrics_fh.close()
    print(f"[publish] done: {args.count} report(s), last seq={publisher.last_seq}, file={report_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
