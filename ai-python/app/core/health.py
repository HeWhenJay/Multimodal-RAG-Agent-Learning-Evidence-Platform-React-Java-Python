"""Production liveness and dependency readiness probes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import os
import re
import time
from typing import Any


SERVICE_NAME = "ai-python-rag"
DEFAULT_TIMEOUT_SECONDS = 5.0
MANAGED_WORKERS_ENV = "AI_MANAGED_WORKERS"
MANAGED_WORKER_PATTERN = re.compile(r"^(?P<name>[a-z0-9-]+)=(?P<pid>[1-9][0-9]*)$")


@dataclass(frozen=True)
class ProbeSpec:
    """One readiness dependency with a non-sensitive public name."""

    name: str
    check: Callable[[], None]


def liveness_report() -> dict[str, str]:
    """Report process liveness without touching external dependencies."""
    return {"status": "ok", "service": SERVICE_NAME}


def build_readiness_report(
    environment: Mapping[str, str] | None = None,
    *,
    database_probe: Callable[[str, float], None] | None = None,
    redis_probe: Callable[[str, float], None] | None = None,
    kafka_probe: Callable[[str, float], None] | None = None,
    process_probe: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Probe required runtime dependencies without exposing endpoints or errors."""
    env = environment or os.environ
    timeout_seconds = readiness_timeout_seconds(env)
    database_check = database_probe or probe_database
    redis_check = redis_probe or probe_redis
    kafka_check = kafka_probe or probe_kafka
    worker_check = process_probe or process_is_alive

    checks: dict[str, dict[str, Any]] = {}
    specs: list[ProbeSpec] = []

    database_url = first_non_blank(
        env.get("RAG_DATABASE_URL"),
        env.get("DATABASE_URL"),
        env.get("AUTH_DATABASE_URL"),
    )
    if database_url:
        specs.append(ProbeSpec("database", lambda: database_check(database_url, timeout_seconds)))
    else:
        checks["database"] = failed_check("not_configured")

    redis_url = first_non_blank(env.get("REDIS_URL"))
    if redis_url:
        specs.append(ProbeSpec("redis", lambda: redis_check(redis_url, timeout_seconds)))

    if read_bool(env.get("RAG_KAFKA_ENABLED")) or read_bool(env.get("AI_KAFKA_WORKER_ENABLED")):
        kafka_servers = first_non_blank(env.get("RAG_KAFKA_BOOTSTRAP_SERVERS"))
        if kafka_servers:
            specs.append(ProbeSpec("kafka", lambda: kafka_check(kafka_servers, timeout_seconds)))
        else:
            checks["kafka"] = failed_check("not_configured")

    for worker_name, worker_pid in parse_managed_workers(env.get(MANAGED_WORKERS_ENV, "")):
        specs.append(
            ProbeSpec(
                f"worker.{worker_name}",
                lambda pid=worker_pid: require_running_process(pid, worker_check),
            )
        )

    if specs:
        with ThreadPoolExecutor(max_workers=len(specs), thread_name_prefix="readiness") as executor:
            futures = {executor.submit(run_probe, spec.check): spec.name for spec in specs}
            for future in as_completed(futures):
                checks[futures[future]] = future.result()

    ordered_checks = {name: checks[name] for name in sorted(checks)}
    ready = all(check.get("status") == "ok" for check in ordered_checks.values())
    return {
        "status": "ready" if ready else "not_ready",
        "service": SERVICE_NAME,
        "checks": ordered_checks,
    }


def run_probe(check: Callable[[], None]) -> dict[str, Any]:
    """Measure a probe and collapse implementation errors to a stable status."""
    started_at = time.monotonic()
    try:
        check()
    except Exception:  # noqa: BLE001 - readiness must never disclose dependency errors.
        return failed_check("unavailable", elapsed_milliseconds(started_at))
    return {"status": "ok", "latencyMs": elapsed_milliseconds(started_at)}


def probe_database(database_url: str, timeout_seconds: float) -> None:
    """Open a short PostgreSQL session and execute a minimal query."""
    import psycopg

    with psycopg.connect(database_url, connect_timeout=max(1, int(timeout_seconds))) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()


def probe_redis(redis_url: str, timeout_seconds: float) -> None:
    """Verify the configured Redis endpoint accepts commands."""
    import redis

    client = redis.Redis.from_url(
        redis_url,
        socket_connect_timeout=timeout_seconds,
        socket_timeout=timeout_seconds,
    )
    try:
        if client.ping() is not True:
            raise RuntimeError("redis ping failed")
    finally:
        client.close()


def probe_kafka(bootstrap_servers: str, timeout_seconds: float) -> None:
    """Fetch Kafka metadata within the readiness timeout."""
    from confluent_kafka.admin import AdminClient

    timeout_milliseconds = max(100, int(timeout_seconds * 1000))
    client = AdminClient(
        {
            "bootstrap.servers": bootstrap_servers,
            "socket.timeout.ms": timeout_milliseconds,
        }
    )
    metadata = client.list_topics(timeout=timeout_seconds)
    if not metadata.brokers:
        raise RuntimeError("kafka metadata returned no brokers")


def parse_managed_workers(value: str) -> list[tuple[str, int]]:
    """Parse the supervisor-published worker list and ignore malformed entries."""
    workers: list[tuple[str, int]] = []
    seen: set[str] = set()
    for raw_entry in value.split(","):
        match = MANAGED_WORKER_PATTERN.fullmatch(raw_entry.strip())
        if match is None:
            continue
        name = match.group("name")
        if name in seen:
            continue
        seen.add(name)
        workers.append((name, int(match.group("pid"))))
    return workers


def require_running_process(pid: int, probe: Callable[[int], bool]) -> None:
    """Turn a missing supervised process into a failed readiness check."""
    if not probe(pid):
        raise RuntimeError("managed worker is not running")


def process_is_alive(pid: int) -> bool:
    """Check process existence without sending a signal."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def readiness_timeout_seconds(environment: Mapping[str, str]) -> float:
    """Read and clamp the per-dependency probe timeout."""
    try:
        value = float(environment.get("HEALTH_READINESS_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    return min(10.0, max(0.1, value))


def failed_check(reason: str, latency_ms: int = 0) -> dict[str, Any]:
    """Build a non-sensitive failed dependency result."""
    return {"status": "failed", "reason": reason, "latencyMs": latency_ms}


def elapsed_milliseconds(started_at: float) -> int:
    """Return a non-negative whole-millisecond duration."""
    return max(0, round((time.monotonic() - started_at) * 1000))


def first_non_blank(*values: str | None) -> str:
    """Return the first configured value without including it in responses."""
    for value in values:
        if value and value.strip():
            return value.strip()
    return ""


def read_bool(value: str | None) -> bool:
    """Interpret common true environment values."""
    return bool(value and value.strip().lower() in {"1", "true", "yes", "y", "on"})
