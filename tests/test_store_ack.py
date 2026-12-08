"""Unit tests for the store's monotonicity and report-number-keyed ack."""
import pytest

from prepress.models import Report, Verdict, CheckItem
from prepress.store import AlertNotFound, ReportStore


def _report(seq: int, verdict: Verdict = Verdict.PASS) -> Report:
    return Report(
        seq=seq,
        verdict=verdict,
        issued_at="2026-12-08T20:00:00.000Z",
        job_id=f"JOB-{seq}",
        checks=[CheckItem("X", "x", True)],
    )


def test_ingest_is_idempotent_and_latest_is_monotonic_max():
    store = ReportStore()
    r1, ins1 = store.ingest(_report(1))
    r1_again, ins1_again = store.ingest(_report(1))
    assert ins1 is True
    assert ins1_again is False
    assert r1_again is r1  # same stored object
    store.ingest(_report(3, Verdict.STOP))
    store.ingest(_report(2))
    assert store.latest_seq == 3
    assert store.report_seqs == [1, 2, 3]


def test_stop_report_creates_alert_keyed_by_seq():
    store = ReportStore()
    store.ingest(_report(1, Verdict.PASS))
    store.ingest(_report(2, Verdict.STOP))
    assert store.get_alert(2).report_seq == 2
    assert store.open_alert_count() == 1
    with pytest.raises(AlertNotFound) as ei:
        store.get_alert(1)
    assert ei.value.report_seq == 1
    assert ei.value.latest_alert_seq == 2


def test_ack_is_strictly_keyed_and_late_ack_does_not_confirm_new_alert():
    store = ReportStore()
    store.ingest(_report(5, Verdict.STOP))
    store.ingest(_report(6, Verdict.STOP))

    # Late ack for the OLD report #5 after #6 already exists.
    alert5, changed = store.ack(5, operator="late-clerk")
    assert changed is True
    assert alert5.status.value == "acknowledged"
    assert alert5.acked_by == "late-clerk"

    # The newer alert #6 must remain open.
    assert store.get_alert(6).status.value == "open"

    # Ack for a pass report number or unknown number is an error and changes nothing.
    store.ingest(_report(4, Verdict.PASS))
    for bad in (4, 999):
        with pytest.raises(AlertNotFound):
            store.ack(bad, operator="ghost")
    assert store.get_alert(6).status.value == "open"

    # Repeat ack is idempotent.
    alert5b, changed2 = store.ack(5, operator="late-clerk")
    assert changed2 is False
    assert alert5b is alert5
    assert len(alert5.ack_history) == 2

    # Ack the new alert explicitly.
    alert6, changed6 = store.ack(6, operator="duty")
    assert changed6 is True and alert6.status.value == "acknowledged"
    assert store.open_alert_count() == 0


def test_reset_clears_runtime_state():
    store = ReportStore()
    store.ingest(_report(1, Verdict.STOP))
    store.ack(1)
    store.reset()
    assert store.report_count == 0
    assert store.open_alert_count() == 0
    assert store.latest_seq == 0
