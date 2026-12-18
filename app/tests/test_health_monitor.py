from __future__ import annotations

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import health as health_router
from services.health_monitor import HealthMetricsMiddleware, HealthMonitor


def test_livez_is_database_independent(monkeypatch):
    def unexpected_readiness_check():
        raise AssertionError("liveness must not consult readiness or the database")

    monkeypatch.setattr(
        health_router.health_monitor, "readiness", unexpected_readiness_check
    )
    app = FastAPI()
    app.include_router(health_router.router)

    response = TestClient(app).get("/livez")

    assert response.status_code == 200
    assert response.text == "OK"
    assert response.headers["cache-control"] == "no-store"


def test_readyz_uses_readiness_snapshot(monkeypatch):
    app = FastAPI()
    app.include_router(health_router.router)
    client = TestClient(app)
    payload = {"status": "not_ready", "database": "locked"}
    monkeypatch.setattr(
        health_router.health_monitor,
        "readiness",
        lambda: (False, payload),
    )

    response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == payload


def test_diagnostics_no_store_and_status_page_route():
    app = FastAPI()
    app.include_router(health_router.router)
    client = TestClient(app)

    status_response = client.get("/api/utilities/status")
    page_response = client.get("/status")

    assert status_response.status_code == 200
    assert status_response.headers["cache-control"] == "no-store"
    assert status_response.json()["schema_version"] == 1
    assert page_response.status_code == 200
    assert "System Status" in page_response.text


def test_read_only_database_probe(tmp_path):
    database_path = tmp_path / "health.sqlite"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE sample (id INTEGER)")
    monitor = HealthMonitor(f"sqlite:///{database_path}")

    assert monitor._probe_database() == ("ok", None)
    assert monitor.readiness()[1]["database"] == "checking"


def test_database_metrics_redact_literals_and_report_recent_locks():
    monitor = HealthMonitor("sqlite:///unused.sqlite")
    monitor.record_database_statement(
        "SELECT * FROM images WHERE owner = 'private-user' AND id = 987654",
        0.8,
    )
    monitor.record_database_statement(
        "UPDATE images SET status = 'private-value' WHERE id = 987654",
        1.0,
        sqlite3.OperationalError("database is locked"),
    )

    diagnostics = monitor.diagnostics()
    serialized = str(diagnostics)

    assert "private-user" not in serialized
    assert "private-value" not in serialized
    assert "987654" not in serialized
    assert diagnostics["database"]["lock_errors"] == 1
    assert "database_lock_observed" in diagnostics["reasons"]


def test_metrics_retention_and_group_cardinality_are_bounded():
    monitor = HealthMonitor("sqlite:///unused.sqlite")
    for index in range(650):
        monitor.record_event("test", f"operation-{index}", 1.0)

    diagnostics = monitor.diagnostics()

    assert len(diagnostics["recent_events"]) == 500
    assert len(diagnostics["operations"]) <= 200
    assert "other.overflow" in diagnostics["operations"]


def test_request_metrics_use_route_templates_not_path_values():
    app = FastAPI()

    @app.get("/users/{username}/images/{image_id}")
    async def get_user_image(username: str, image_id: int):
        return {"username": username, "image_id": image_id}

    middleware = HealthMetricsMiddleware(app, routes=app.router.routes)
    scope = {
        "type": "http",
        "path": "/users/private-name/images/987654",
        "method": "GET",
        "root_path": "",
        "headers": [],
    }

    assert middleware._route_template(scope) == "/users/{username}/images/{image_id}"
