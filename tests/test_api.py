"""FastAPI route tests using the in-process TestClient and the real watchers."""
import time

import pytest
from fastapi.testclient import TestClient

from prepress.api import create_app
from prepress.config import Settings
from prepress.publisher import PrepressPublisher


def wait_status(client: TestClient, path: str, expected: int = 200, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    response = None
    while time.monotonic() < deadline:
        response = client.get(path)
        if response.status_code == expected:
            return response
        time.sleep(0.02)
    return response


@pytest.fixture
def client(tmp_path):
    report_file = tmp_path / "current.json"
    publisher = PrepressPublisher(report_file)
    publisher.publish("pass")  # #1 seed present before the legacy watcher starts
    settings = Settings(
        report_file=report_file,
        watcher_mode="legacy",
        poll_interval_ms=10,
        allow_admin_reset=True,
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        test_client.publisher = publisher  # type: ignore[attr-defined]
        response = wait_status(test_client, "/api/reports/1")
        assert response is not None and response.status_code == 200
        yield test_client


def test_health_root_and_admin_status(client: TestClient):
    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["watcher_mode"] == "legacy"
    assert health["latest_seq"] == 1

    status = client.get("/api/admin/status").json()
    assert status["settings"]["watcher_mode"] == "legacy"
    assert status["watcher"]["active"]["mode"] == "legacy"
    assert client.get("/").status_code == 200
    assert client.get("/docs").status_code == 200


def test_missed_stop_hotfix_and_report_number_keyed_ack(client: TestClient):
    pub: PrepressPublisher = client.publisher  # type: ignore[attr-defined]

    # --- Reproduce the post-replacement missed stop through the HTTP API.
    incident = pub.publish("stop")  # #2
    assert incident.seq == 2
    time.sleep(0.7)
    missed = client.get("/api/reports/2")
    assert missed.status_code == 404
    assert missed.json()["detail"]["code"] == "report_not_found"
    assert client.get("/api/alerts/2").status_code == 404

    # --- Hot-fix in the same process.
    hf = client.post("/api/admin/hotfix", json={
        "strategy": "dir-watch", "operator": "tester", "reason": "pytest hotfix"})
    assert hf.status_code == 200, hf.text
    body = hf.json()
    assert body["ok"] is True
    assert body["hotfix"]["strategy"] == "dir-watch"
    assert body["watcher"]["mode"] == "dir-watch"
    assert body["watcher"]["thread_alive"] is True

    recovered = wait_status(client, "/api/reports/2", 200)
    assert recovered.json()["verdict"] == "stop"
    alert2 = wait_status(client, "/api/alerts/2", 200).json()
    assert alert2["status"] == "open"

    # --- More reports after the fix.
    p3 = pub.publish("stop")  # #3
    p4 = pub.publish("stop")  # #4
    assert wait_status(client, "/api/alerts/3", 200).json()["status"] == "open"
    assert wait_status(client, "/api/alerts/4", 200).json()["status"] == "open"

    # --- Ack old #2 (late sign-off of the incident report).
    ack2 = client.post("/api/alerts/2/ack", json={"operator": "late-clerk"})
    assert ack2.status_code == 200
    assert ack2.json()["alert"]["status"] == "acknowledged"
    assert ack2.json()["changed"] is True

    # --- Ack #3 AFTER #4 exists: only #3 is signed, #4 stays open.
    ack3 = client.post("/api/alerts/3/ack", json={"operator": "clerk-3"})
    assert ack3.status_code == 200
    assert ack3.json()["alert"]["report_seq"] == 3
    assert client.get("/api/alerts/4").json()["status"] == "open"

    # --- Ack a pass report (#1) -> 404, and #4 unaffected.
    ack_pass = client.post("/api/alerts/1/ack", json={"operator": "x"})
    assert ack_pass.status_code == 404
    assert ack_pass.json()["detail"]["code"] == "no_stop_alert_for_report_seq"
    assert client.get("/api/alerts/4").json()["status"] == "open"

    # --- Ack an unknown number -> 404.
    ack_ghost = client.post("/api/alerts/999999/ack", json={"operator": "x"})
    assert ack_ghost.status_code == 404

    # --- Idempotent repeat ack of #3.
    ack3_repeat = client.post("/api/alerts/3/ack", json={"operator": "clerk-3"})
    assert ack3_repeat.status_code == 200
    assert ack3_repeat.json()["idempotent"] is True
    assert client.get("/api/alerts/4").json()["status"] == "open"

    # --- Sign the newest alert #4.
    ack4 = client.post("/api/alerts/4/ack", json={"operator": "duty"})
    assert ack4.status_code == 200
    assert ack4.json()["alert"]["status"] == "acknowledged"

    # --- Both query paths.
    collection = client.get("/api/reports?limit=100")
    assert collection.status_code == 200
    seqs = {item["seq"] for item in collection.json()["items"]}
    assert {1, 2, 3, 4} <= seqs
    point = client.get("/api/reports/4")
    assert point.status_code == 200 and point.json()["seq"] == 4
    latest = client.get("/api/reports/latest").json()
    assert latest["seq"] == 4  # no regression

    open_alerts = client.get("/api/alerts?status=open").json()
    assert open_alerts["count"] == 0


def test_hotfix_rejects_unknown_strategy(client: TestClient):
    r = client.post("/api/admin/hotfix", json={"strategy": "teleport"})
    assert r.status_code == 422  # pydantic Literal validation


def test_reset_endpoint_respects_flag(tmp_path):
    report_file = tmp_path / "current.json"
    PrepressPublisher(report_file).publish("pass")
    settings = Settings(report_file=report_file, watcher_mode="legacy", allow_admin_reset=False)
    app = create_app(settings)
    with TestClient(app) as test_client:
        wait_status(test_client, "/api/reports/1")
        r = test_client.post("/api/admin/reset")
        assert r.status_code == 403
        assert test_client.get("/api/reports/1").status_code == 200
