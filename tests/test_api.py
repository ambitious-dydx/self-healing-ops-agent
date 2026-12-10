from __future__ import annotations

from fastapi.testclient import TestClient
from pydantic import SecretStr

from self_healing_agent.api import create_app
from self_healing_agent.config import Settings


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_path": ":memory:",
        "dry_run": False,
        "auto_execute": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_api_smoke_ingest_analyze_health() -> None:
    with TestClient(create_app(_settings(dry_run=True))) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["services"] == 6

        trace = {
            "trace_id": "trace-1",
            "span_id": "span-1",
            "parent_span_id": None,
            "service": "api-gateway",
            "operation": "GET /api",
            "start_time": "2026-12-07T00:00:00Z",
            "duration_ms": 25.5,
            "status": "ok",
            "error": None,
        }
        response = client.post("/ingest/traces", json={"spans": [trace]})
        assert response.status_code == 200
        assert response.json()["accepted"] == 1

        metric = {
            "service": "api-gateway",
            "name": "cpu_utilization",
            "value": 0.25,
            "timestamp": "2026-12-07T00:00:00Z",
            "labels": {"env": "test"},
        }
        response = client.post("/ingest/metrics", json=[metric])
        assert response.status_code == 200
        assert response.json()["accepted"] == 1

        analysis = client.post("/agent/analyze")
        assert analysis.status_code == 200
        assert analysis.json()["services_analyzed"] == 1


def test_blank_api_key_disables_auth() -> None:
    with TestClient(create_app(_settings(api_key=""))) as client:
        assert client.get("/approvals").status_code == 200


def test_api_key_is_required_when_configured() -> None:
    with TestClient(create_app(_settings(api_key=SecretStr("s3cret")))) as client:
        assert client.get("/approvals").status_code == 401
        assert (
            client.get("/approvals", headers={"X-API-Key": "wrong"}).status_code == 401
        )
        assert (
            client.get("/approvals", headers={"X-API-Key": "s3cret"}).status_code
            == 200
        )
        assert client.get("/dashboard").status_code == 200


def test_ingest_rejects_oversized_batch() -> None:
    span = {
        "trace_id": "trace-1",
        "span_id": "span-1",
        "parent_span_id": None,
        "service": "api-gateway",
        "operation": "GET /api",
        "start_time": "2026-12-07T00:00:00Z",
        "duration_ms": 25.5,
        "status": "ok",
        "error": None,
    }
    with TestClient(create_app(_settings(dry_run=True))) as client:
        response = client.post("/ingest/traces", json={"spans": [span] * 1001})
        assert response.status_code == 422
        bare_list = client.post("/ingest/traces", json=[span] * 1001)
        assert bare_list.status_code == 422


def test_rate_limit_returns_429() -> None:
    with TestClient(create_app(_settings(), rate_limit_per_minute=2)) as client:
        assert client.get("/approvals").status_code == 200
        assert client.get("/approvals").status_code == 200
        limited = client.get("/approvals")
        assert limited.status_code == 429
        assert "retry-after" in limited.headers


def test_body_limit_returns_413() -> None:
    with TestClient(create_app(_settings(), max_body_bytes=10)) as client:
        response = client.post(
            "/ingest/traces",
            json={
                "spans": [
                    {
                        "trace_id": "trace-1",
                        "span_id": "span-1",
                        "service": "api-gateway",
                        "operation": "GET /api",
                        "start_time": "2026-12-07T00:00:00Z",
                        "duration_ms": 25.5,
                    }
                ]
            },
        )
        assert response.status_code == 413


def test_api_full_approval_execution_and_rollback_flow() -> None:
    with TestClient(create_app(_settings())) as client:
        fault = client.post(
            "/demo/fault",
            json={"scenario": "bad_deploy", "reset_telemetry": True},
        )
        assert fault.status_code == 200
        assert fault.json()["service"] == "notification-service"

        cycle = client.post("/agent/cycle")
        assert cycle.status_code == 200
        cycle_body = cycle.json()
        assert cycle_body["action"]["risk"] == "high"
        assert cycle_body["action"]["status"] == "awaiting_approval"
        approval_id = cycle_body["approval"]["id"]

        approvals = client.get("/approvals", params={"status": "pending"})
        assert approvals.status_code == 200
        assert [item["id"] for item in approvals.json()] == [approval_id]

        approved = client.post(
            f"/approvals/{approval_id}/approve",
            json={"decided_by": "api-test", "note": "verified"},
        )
        assert approved.status_code == 200
        approved_body = approved.json()
        assert approved_body["approval"]["status"] == "approved"
        assert approved_body["action"]["status"] == "executed"
        action_id = approved_body["action"]["id"]

        executed = client.get("/actions", params={"status": "executed"})
        assert executed.status_code == 200
        assert any(item["id"] == action_id for item in executed.json())

        rolled_back = client.post(
            f"/actions/{action_id}/rollback",
            json={"actor": "api-test", "note": "restore snapshot"},
        )
        assert rolled_back.status_code == 200
        assert rolled_back.json()["status"] == "rolled_back"

        audit = client.get("/audit")
        assert audit.status_code == 200
        event_types = {record["event_type"] for record in audit.json()}
        assert {
            "action_proposed",
            "approval_requested",
            "approval_approved",
            "action_executed",
            "action_rolled_back",
        } <= event_types

        services = client.get("/demo/services")
        assert services.status_code == 200
        assert len(services.json()) == 6


def test_api_reject_prevents_execution() -> None:
    with TestClient(create_app(_settings())) as client:
        client.post(
            "/demo/fault",
            json={"scenario": "cpu_saturation", "reset_telemetry": True},
        )
        cycle = client.post("/agent/cycle").json()
        approval_id = cycle["approval"]["id"]

        rejected = client.post(
            f"/approvals/{approval_id}/reject",
            json={"decided_by": "api-test", "note": "change window"},
        )

        assert rejected.status_code == 200
        assert rejected.json()["approval"]["status"] == "rejected"
        assert rejected.json()["action"]["status"] == "rejected"


def test_api_unknown_approval_returns_404() -> None:
    with TestClient(create_app(_settings())) as client:
        response = client.post("/approvals/apr-missing/approve", json={})
        assert response.status_code == 404
