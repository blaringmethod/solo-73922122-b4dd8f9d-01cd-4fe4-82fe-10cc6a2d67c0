"""The prepress verification program's publisher.

Every publication writes a *new temporary file in the same directory* and
atomically ``os.replace()``s it onto the one formal file
(``data/reports/current.json`` by default).  The formal path therefore always
contains exactly one report -- the newest one -- whose ``seq`` is strictly
increasing.

The publisher is deliberately stdlib-only so that host-side demo/verification
scripts can run it with a plain system Python while the API runs in Docker.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Iterable

from .models import CheckItem, Report, Verdict, utc_now_iso

# Realistic prepress check catalog.  ``ok=False`` entries are what turn a
# report into 停印 (stop the press).
_PASS_CHECKS: list[tuple[str, str, str]] = [
    ("BLEED", "出血设置", "四边出血 3.0 mm，符合工单要求"),
    ("RESOLUTION", "图像分辨率", "所有位图 ≥ 300 dpi（实测 300–600 dpi）"),
    ("COLOR", "色彩模式", "全部对象已转 CMYK，ICC 配置 ISO Coated v2"),
    ("FONTS", "字体转曲", "全部字体已嵌入/转曲，无缺失字体"),
    ("TRAPPING", "陷印处理", "细线/双色边界陷印 0.10 mm，无漏白"),
    ("INK", "油墨总量", "总油墨覆盖 TAC ≤ 300%"),
    ("PAGEBOX", "页面尺寸", "成品 210×285 mm，裁切框一致"),
    ("BARCODE", "条码校验", "EAN-13 条码等级 B 以上，可识读"),
]

_STOP_CHECKS: list[tuple[str, str, str, bool]] = [
    ("BLEED", "出血设置", "第 3 页封面出血仅 1.2 mm，要求 ≥ 3.0 mm", False),
    ("RESOLUTION", "图像分辨率", "主视觉位图仅 213 dpi，放大后会模糊", False),
    ("COLOR", "色彩模式", "存在 RGB 图片未转 CMYK，印刷色偏风险", False),
    ("FONTS", "字体转曲", "3 处标题字体未转曲且未嵌入", False),
    ("TRAPPING", "陷印处理", "黑底反白文字未做陷印，存在套印露白", False),
    ("INK", "油墨总量", "深色块 TAC 实测 338%，超过 300% 上限", False),
    ("PAGEBOX", "页面尺寸", "第 12 页裁切框偏移 2.0 mm", False),
    ("BARCODE", "条码校验", "条码静区不足，等级 D，生产线扫码失败", False),
]


def build_checks(seq: int, verdict: Verdict) -> list[CheckItem]:
    """Deterministic, seq-stable check list.

    Pass reports carry all-green checks (a couple of seq-dependent measured
    values).  Stop reports fail a rotating subset so demos have concrete
    reasons for 停印.
    """
    if verdict is Verdict.PASS:
        checks: list[CheckItem] = []
        for i, (code, name, detail) in enumerate(_PASS_CHECKS):
            if code == "RESOLUTION":
                detail = f"所有位图 ≥ 300 dpi（本单实测 {300 + (seq * 17 + i * 13) % 300} dpi）"
            if code == "INK":
                detail = f"总油墨覆盖 TAC 实测 {268 + (seq * 7) % 28}%，≤ 300%"
            checks.append(CheckItem(code=code, name=name, ok=True, detail=detail))
        return checks

    # Stop: fail 2-4 rotating checks, keep the rest green.
    fail_count = 2 + (seq % 3)  # 2..4
    start = seq % len(_STOP_CHECKS)
    failed_codes: set[str] = set()
    chosen: list[tuple[str, str, str, bool]] = []
    for k in range(len(_STOP_CHECKS)):
        item = _STOP_CHECKS[(start + k) % len(_STOP_CHECKS)]
        if len(chosen) < fail_count:
            chosen.append(item)
            failed_codes.add(item[0])
    checks = [
        CheckItem(code=c, name=n, ok=(c not in failed_codes),
                  detail=d if c in failed_codes else _green_detail(c, seq))
        for (c, n, d, _ok) in _STOP_CHECKS
    ]
    # Preserve deterministic order but put failed checks first for readability.
    checks.sort(key=lambda c: (c.ok, c.code))
    return checks


def _green_detail(code: str, seq: int) -> str:
    greens = {
        "BLEED": "四边出血 3.0 mm，符合工单要求",
        "RESOLUTION": f"其余位图 ≥ 300 dpi（实测 {300 + (seq * 11) % 200} dpi）",
        "COLOR": "其余对象已转 CMYK，ICC 配置一致",
        "FONTS": "其余字体已嵌入/转曲，无缺失",
        "TRAPPING": "其余边界陷印正常（0.10 mm）",
        "INK": "其余色块 TAC 合格",
        "PAGEBOX": "其余页面裁切框一致",
        "BARCODE": "其余条码可识读",
    }
    return greens.get(code, "校验通过")


def build_report(
    seq: int,
    verdict: Verdict | str,
    *,
    job_id: str | None = None,
    summary: str | None = None,
    issued_at: str | None = None,
) -> Report:
    v = Verdict(verdict) if not isinstance(verdict, Verdict) else verdict
    if job_id is None:
        job_id = f"JOB-{utc_now_iso()[:10].replace('-', '')}-{seq:04d}"
    if summary is None:
        summary = (
            f"第 {seq} 号印前报告：全部校验通过，结论放行，可下版印刷。"
            if v is Verdict.PASS
            else f"第 {seq} 号印前报告：发现未达标项，结论停印，禁止下版，请值班员处理并签收。"
        )
    return Report(
        seq=seq,
        verdict=v,
        issued_at=issued_at or utc_now_iso(),
        job_id=job_id,
        checks=build_checks(seq, v),
        summary=summary,
    )


class PrepressPublisher:
    """Publishes increasing-numbered reports by atomically replacing one file."""

    def __init__(
        self,
        report_file: str | Path,
        *,
        start_seq: int | None = None,
        job_prefix: str = "JOB",
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.path = Path(report_file)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._job_prefix = job_prefix
        self._clock = clock or utc_now_iso
        self._seq = self._resolve_start_seq(start_seq)

    def _resolve_start_seq(self, forced: int | None) -> int:
        """Return the last used seq (so next publish is +1)."""
        if forced is not None:
            return forced
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return max(0, int(data.get("seq", 0)))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return 0

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def next_seq(self) -> int:
        return self._seq + 1

    def publish(
        self,
        verdict: Verdict | str = Verdict.PASS,
        *,
        seq: int | None = None,
        job_id: str | None = None,
        summary: str | None = None,
    ) -> Report:
        """Publish one report.  ``seq`` defaults to counter+1 (monotonic)."""
        if seq is None:
            self._seq += 1
            seq = self._seq
        else:
            if seq <= self._seq:
                raise ValueError(
                    f"report seq must be strictly increasing: requested {seq}, last {self._seq}"
                )
            self._seq = seq
        v = Verdict(verdict) if not isinstance(verdict, Verdict) else verdict
        if job_id is None:
            job_id = f"{self._job_prefix}-{self._clock()[:10].replace('-', '')}-{seq:04d}"
        report = build_report(seq, v, job_id=job_id, summary=summary, issued_at=self._clock())
        self._atomic_replace(report)
        return report

    def publish_pattern(
        self,
        count: int,
        interval_s: float = 0.0,
        pattern: Iterable[str] = ("pass",),
        *,
        cadence: bool = True,
    ) -> list[Report]:
        """Publish ``count`` reports cycling through ``pattern``.

        With ``interval_s > 0`` and ``cadence=True`` publications are scheduled
        on a fixed 500 ms-style grid (each report starts one interval after the
        previous grid point), matching the acceptance workload.
        """
        import time

        pattern_list = list(pattern) or ["pass"]
        published: list[Report] = []
        grid_start = time.perf_counter()
        for i in range(count):
            if interval_s > 0:
                target = grid_start + i * interval_s
                remaining = target - time.perf_counter()
                if remaining > 0:
                    time.sleep(remaining)
            published.append(self.publish(pattern_list[i % len(pattern_list)]))
        return published

    def _atomic_replace(self, report: Report) -> None:
        payload = json.dumps(report.to_file_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".current-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
            # Best-effort directory fsync so the rename is durable.
            try:
                dir_fd = os.open(str(self.path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
