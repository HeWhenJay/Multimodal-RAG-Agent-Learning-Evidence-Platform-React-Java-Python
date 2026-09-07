"""Production liveness and readiness contract tests."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.health import build_readiness_report, parse_managed_workers
from app.main import app


def successful_probe(_endpoint: str, _timeout: float) -> None:
    """Dependency probe test double that completes successfully."""


def test_readiness_checks_configured_dependencies_and_workers() -> None:
    """Configured services and live supervised workers make the API ready."""
    report = build_readiness_report(
        {
            "RAG_DATABASE_URL": "postgresql://secret@example/database",
            "REDIS_URL": "redis://secret@example/0",
            "RAG_KAFKA_ENABLED": "true",
            "RAG_KAFKA_BOOTSTRAP_SERVERS": "secret-kafka:9092",
            "AI_MANAGED_WORKERS": "cron=101,review-task=102",
        },
        database_probe=successful_probe,
        redis_probe=successful_probe,
        kafka_probe=successful_probe,
        process_probe=lambda pid: pid in {101, 102},
    )

    assert report["status"] == "ready"
    assert report["service"] == "ai-python-rag"
    assert set(report["checks"]) == {
        "database",
        "kafka",
        "redis",
        "worker.cron",
        "worker.review-task",
    }
    assert all(check["status"] == "ok" for check in report["checks"].values())


def test_readiness_fails_without_database_configuration() -> None:
    """A process can be live while the production data dependency is unavailable."""
    report = build_readiness_report({})

    assert report == {
        "status": "not_ready",
        "service": "ai-python-rag",
        "checks": {
            "database": {"status": "failed", "reason": "not_configured", "latencyMs": 0},
        },
    }


def test_readiness_sanitizes_dependency_errors_and_dead_workers() -> None:
    """Probe responses expose stable reasons, never connection strings or exceptions."""
    def fail_database(_endpoint: str, _timeout: float) -> None:
        raise RuntimeError("password=do-not-leak host=private.example")

    report = build_readiness_report(
        {
            "RAG_DATABASE_URL": "postgresql://secret@example/database",
            "AI_MANAGED_WORKERS": "review-task=777",
        },
        database_probe=fail_database,
        process_probe=lambda _pid: False,
    )

    assert report["status"] == "not_ready"
    assert report["checks"]["database"]["reason"] == "unavailable"
    assert report["checks"]["worker.review-task"]["reason"] == "unavailable"
    assert "secret" not in str(report)
    assert "password" not in str(report)


def test_managed_worker_parser_rejects_malformed_and_duplicate_entries() -> None:
    """Supervisor state parsing remains bounded to safe names and positive PIDs."""
    assert parse_managed_workers("cron=10,../bad=11,cron=12,kafka=0,agent=13") == [
        ("cron", 10),
        ("agent", 13),
    ]


def test_health_routes_keep_liveness_separate_from_readiness(monkeypatch) -> None:
    """Traffic readiness returns 503 while compatibility and live probes stay 200."""
    monkeypatch.setattr(
        "app.main.build_readiness_report",
        lambda: {
            "status": "not_ready",
            "service": "ai-python-rag",
            "checks": {"database": {"status": "failed", "reason": "unavailable", "latencyMs": 1}},
        },
    )
    client = TestClient(app)

    assert client.get("/health").json() == {"status": "ok", "service": "ai-python-rag"}
    assert client.get("/health/live").status_code == 200
    readiness = client.get("/health/ready")
    assert readiness.status_code == 503
    assert readiness.json()["status"] == "not_ready"
