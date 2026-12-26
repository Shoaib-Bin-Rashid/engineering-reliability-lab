"""End-to-end reliability, concurrency, chaos failover, and backup/restore tests.

Starts ephemeral local PostgreSQL and Redis instances (unless CI env vars are
provided) and tears them down deterministically in fixture teardown so zero
background daemons remain after test execution.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from rellab.app import create_app

PG_FALLBACK_BIN = Path("/opt/homebrew/opt/postgresql@18/bin")
REDIS_FALLBACK_BIN = Path("/opt/homebrew/bin/redis-server")
REPO_ROOT = Path(__file__).resolve().parents[1]


def _find_pg_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidate = PG_FALLBACK_BIN / name
    if candidate.exists():
        return str(candidate)
    raise RuntimeError(f"Required PostgreSQL binary not found: {name}")


def _find_redis_server() -> str:
    found = shutil.which("redis-server")
    if found:
        return found
    if REDIS_FALLBACK_BIN.exists():
        return str(REDIS_FALLBACK_BIN)
    raise RuntimeError("Required redis-server binary not found")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_tcp(port: int, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Port 127.0.0.1:{port} did not become ready within {timeout_s}s")


class EphemeralRedis:
    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.port = _free_port()
        self.bin = _find_redis_server()
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [
                self.bin,
                "--port",
                str(self.port),
                "--bind",
                "127.0.0.1",
                "--save",
                "",
                "--appendonly",
                "no",
                "--dir",
                str(self.tmp_dir),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_tcp(self.port, timeout_s=5.0)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3.0)
        self.proc = None


@pytest.fixture(scope="module")
def pg_dsn() -> Iterator[str]:
    ci_dsn = os.environ.get("RELLAB_CI_POSTGRES_DSN")
    if ci_dsn:
        yield ci_dsn
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="rellab_pg_"))
    data_dir = tmp_dir / "pgdata"
    sock_dir = tmp_dir / "sock"
    sock_dir.mkdir()
    port = _free_port()
    initdb = _find_pg_tool("initdb")
    pg_ctl = _find_pg_tool("pg_ctl")
    psql = _find_pg_tool("psql")
    log_file = tmp_dir / "postgres.log"

    try:
        subprocess.run(
            [initdb, "-D", str(data_dir), "--auth=trust", "-U", "rellab", "--encoding=UTF8", "--no-locale"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                pg_ctl,
                "-D",
                str(data_dir),
                "-l",
                str(log_file),
                "-o",
                f"-p {port} -k {sock_dir} -h 127.0.0.1",
                "start",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        _wait_tcp(port, timeout_s=10.0)
        subprocess.run(
            [psql, f"host=127.0.0.1 port={port} user=rellab dbname=postgres", "-c", "CREATE DATABASE rellab;"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        yield f"host=127.0.0.1 port={port} user=rellab dbname=rellab"
    finally:
        if data_dir.exists():
            subprocess.run(
                [pg_ctl, "-D", str(data_dir), "-m", "immediate", "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def redis_ctl() -> Iterator[EphemeralRedis]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="rellab_redis_"))
    ctl = EphemeralRedis(tmp_dir)
    try:
        ctl.start()
        yield ctl
    finally:
        ctl.stop()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def client(pg_dsn: str, redis_ctl: EphemeralRedis) -> Iterator[TestClient]:
    app = create_app(database_dsn=pg_dsn, redis_url=redis_ctl.url)
    app.state.db.init_schema()
    with TestClient(app) as c:
        yield c


def test_01_healthz_up(client: TestClient) -> None:
    res = client.get("/healthz")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "postgres": "up", "redis": "up"}


def test_02_cache_hit_miss_and_transfer_invalidation(client: TestClient) -> None:
    r1 = client.post(
        "/accounts",
        json={"account_id": "acct-a", "owner_name": "Alice", "initial_balance_minor": 100_000},
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/accounts",
        json={"account_id": "acct-b", "owner_name": "Bob", "initial_balance_minor": 100_000},
    )
    assert r2.status_code == 201

    # Account creation primes Redis cache -> immediate read is a hit
    g1 = client.get("/accounts/acct-a")
    assert g1.status_code == 200
    assert g1.json()["cache"] == "hit"
    assert g1.json()["balance_minor"] == 100_000

    # Transfer invalidates both accounts in Redis
    t1 = client.post(
        "/transfers",
        headers={"Idempotency-Key": "tx-basic-001"},
        json={"from_account": "acct-a", "to_account": "acct-b", "amount_minor": 2_500},
    )
    assert t1.status_code == 200
    assert t1.json()["idempotent_replay"] is False

    # First read after transfer must miss Redis and fetch fresh PostgreSQL state
    g2 = client.get("/accounts/acct-a")
    assert g2.status_code == 200
    assert g2.json()["cache"] == "miss"
    assert g2.json()["balance_minor"] == 97_500

    # Second read hits freshly repopulated Redis cache
    g3 = client.get("/accounts/acct-a")
    assert g3.status_code == 200
    assert g3.json()["cache"] == "hit"
    assert g3.json()["balance_minor"] == 97_500


def test_03_idempotent_replay_prevents_double_debit(client: TestClient) -> None:
    before_a = client.get("/accounts/acct-a").json()["balance_minor"]
    before_b = client.get("/accounts/acct-b").json()["balance_minor"]

    first = client.post(
        "/transfers",
        headers={"Idempotency-Key": "tx-idem-001"},
        json={"from_account": "acct-a", "to_account": "acct-b", "amount_minor": 500},
    )
    assert first.status_code == 200
    assert first.json()["idempotent_replay"] is False

    replay = client.post(
        "/transfers",
        headers={"Idempotency-Key": "tx-idem-001"},
        json={"from_account": "acct-a", "to_account": "acct-b", "amount_minor": 500},
    )
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["transfer_id"] == first.json()["transfer_id"]

    after_a = client.get("/accounts/acct-a").json()["balance_minor"]
    after_b = client.get("/accounts/acct-b").json()["balance_minor"]
    assert after_a == before_a - 500
    assert after_b == before_b + 500


def test_04_overdraft_rolls_back_atomically(client: TestClient) -> None:
    before_total = client.app.state.db.total_balance_minor()
    before_a = client.get("/accounts/acct-a").json()["balance_minor"]

    res = client.post(
        "/transfers",
        headers={"Idempotency-Key": "tx-overdraft-001"},
        json={"from_account": "acct-a", "to_account": "acct-b", "amount_minor": before_a + 1},
    )
    assert res.status_code == 409
    assert client.get("/accounts/acct-a").json()["balance_minor"] == before_a
    assert client.app.state.db.total_balance_minor() == before_total


def test_05_concurrent_20_thread_transfers_zero_deadlocks_conserve_sum(client: TestClient) -> None:
    expected_total = client.app.state.db.total_balance_minor()
    n_workers = 20
    n_ops = 40

    def _run_transfer(i: int) -> int:
        direction = i % 2 == 0
        payload = {
            "from_account": "acct-a" if direction else "acct-b",
            "to_account": "acct-b" if direction else "acct-a",
            "amount_minor": 100,
        }
        r = client.post(
            "/transfers",
            headers={"Idempotency-Key": f"tx-conc-{i:03d}"},
            json=payload,
        )
        return r.status_code

    statuses: list[int] = []
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = [pool.submit(_run_transfer, i) for i in range(n_ops)]
        for fut in as_completed(futures):
            statuses.append(fut.result())

    assert all(code == 200 for code in statuses), f"Non-200 concurrent statuses: {statuses}"
    assert client.app.state.db.total_balance_minor() == expected_total


def test_06_chaos_redis_outage_failover_and_recovery(client: TestClient, redis_ctl: EphemeralRedis) -> None:
    expected_total = client.app.state.db.total_balance_minor()

    # Kill Redis to simulate cache tier failure
    redis_ctl.stop()
    try:
        health = client.get("/healthz")
        assert health.status_code == 503
        assert health.json() == {"status": "degraded", "postgres": "up", "redis": "down"}

        # Reads fail open to PostgreSQL
        read_res = client.get("/accounts/acct-a")
        assert read_res.status_code == 200
        assert read_res.json()["cache"] == "fallback_error"

        # ACID transfers still commit cleanly while Redis is down
        xfer = client.post(
            "/transfers",
            headers={"Idempotency-Key": "tx-chaos-redis-down"},
            json={"from_account": "acct-a", "to_account": "acct-b", "amount_minor": 250},
        )
        assert xfer.status_code == 200
        assert client.app.state.db.total_balance_minor() == expected_total
    finally:
        # Restart Redis and verify automatic recovery
        redis_ctl.start()

    recovered = client.get("/healthz")
    assert recovered.status_code == 200
    assert recovered.json() == {"status": "ok", "postgres": "up", "redis": "up"}


def test_07_backup_and_restore_drill_verifies_exact_ledger(pg_dsn: str) -> None:
    script = REPO_ROOT / "scripts" / "backup_restore_verify.sh"
    env = os.environ.copy()
    env["RELLAB_DATABASE_DSN"] = pg_dsn
    env["PG_DUMP_BIN"] = _find_pg_tool("pg_dump")
    env["PSQL_BIN"] = _find_pg_tool("psql")

    proc = subprocess.run(
        ["bash", str(script)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"backup/restore drill exited {proc.returncode}: {proc.stderr}"
    assert "BACKUP_RESTORE_OK" in proc.stdout
    assert "accounts=2" in proc.stdout
    assert "total_balance_minor=200000" in proc.stdout


def test_08_prometheus_metrics_exposition(client: TestClient) -> None:
    res = client.get("/metrics")
    assert res.status_code == 200
    body = res.text
    assert "# TYPE rellab_requests_total counter" in body
    assert "# TYPE rellab_request_duration_seconds_count counter" in body
    assert "# TYPE rellab_request_duration_p95_seconds gauge" in body
    assert 'rellab_transfers_total{outcome="committed"}' in body
    assert 'rellab_transfers_total{outcome="replay"}' in body
    assert 'rellab_transfers_total{outcome="insufficient_funds"}' in body
    assert 'rellab_cache_events_total{outcome="fallback_error"}' in body
