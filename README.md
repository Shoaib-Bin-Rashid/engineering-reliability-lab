# Engineering Reliability Lab

A reproducible backend reliability, concurrency, failover, and observability testbed built with **FastAPI**, **PostgreSQL**, **Redis**, **Docker Compose**, **Prometheus/Grafana**, **GitHub Actions CI**, and **Terraform (AWS blueprint)**.

## Architecture & Guarantees

```
Client / Load Runner
        |
        v
  FastAPI Service (src/rellab/app.py)
   |-- GET  /healthz   -> 200 ok | 503 degraded (PG up, Redis down) | 503 down
   |-- GET  /metrics   -> Prometheus text/plain v0.0.4 counters & p95 latency gauge
   |-- POST /accounts  -> Creates account + primes Redis cache
   |-- GET  /accounts  -> Cache-aside Redis read with automatic PostgreSQL fail-open
   `-- POST /transfers -> ACID ledger transfer with Idempotency-Key + ordered FOR UPDATE locks
        |                           |
        v                           v
  PostgreSQL (ACID Source)    Redis (Fail-Open Cache)
  - CHECK (balance >= 0)      - Invalidated on transfer
  - UNIQUE (idempotency_key)  - Degrades safely on outage
  - Ordered row locking       - Auto-recovers on restart
```

### Key Reliability Mechanisms
1. **Deadlock-Free ACID Transfers (`src/rellab/db.py`):** Locks source and destination rows in deterministic lexicographical order (`ORDER BY account_id FOR UPDATE`), preventing A->B / B->A deadlocks under concurrent load.
2. **Idempotent Retries:** Enforces `UNIQUE (idempotency_key)` with in-lock double checking so retried transfer requests return the original `transfer_id` (`idempotent_replay: true`) without double debiting.
3. **Fail-Open Cache Resilience (`src/rellab/cache.py`):** If Redis goes down, `/healthz` reports `503 degraded` while account reads fall back to PostgreSQL (`cache: "fallback_error"`) and ACID transfers continue committing cleanly.
4. **Automated Backup & Restore Drill (`scripts/backup_restore_verify.sh`):** Dumps the live ledger with `pg_dump`, restores into a fresh temporary PostgreSQL database with `psql`, and asserts exact parity for account count, transfer count, and `SUM(balance_minor)`.
5. **Observability & CI/CD:** Exposes Prometheus `/metrics`, ships alert rules (`observability/alerts.yml`), Grafana dashboard JSON (`observability/grafana-dashboard.json`), k6 script (`loadtest/k6_transfers.js`), Docker Compose stack, and GitHub Actions CI with PostgreSQL + Redis service containers.

## Verified Results

### End-to-End Reliability & Chaos Suite (GitHub Actions)

[![Reliability Lab CI](https://github.com/Shoaib-Bin-Rashid/engineering-reliability-lab/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Shoaib-Bin-Rashid/engineering-reliability-lab/actions/workflows/ci.yml)

The `Reliability Lab CI` workflow runs `pytest -v tests/test_reliability_e2e.py` on every push to `main` and on every pull request. The CI log reports **`8 passed`** and no failures. The badge shows the latest run on `main`.

CI environment: a PostgreSQL 18 service container with a PostgreSQL 18 `pg_dump`/`psql` client on the runner, and an ephemeral `redis-server` process that the test fixture starts so the chaos test can stop and restart it.

| Test Case | Verified Behavior | CI Status |
|---|---|---|
| `test_01_healthz_up` | `GET /healthz` returns `200 {"status": "ok", "postgres": "up", "redis": "up"}` | PASS |
| `test_02_cache_hit_miss_and_transfer_invalidation` | Cache hit after create, invalidation on transfer, fresh miss then repopulated hit | PASS |
| `test_03_idempotent_replay_prevents_double_debit` | Duplicate `Idempotency-Key` returns original `transfer_id`, balances debited once | PASS |
| `test_04_overdraft_rolls_back_atomically` | Overdraft returns `409 Conflict`, preserves exact balances and ledger sum | PASS |
| `test_05_concurrent_20_thread_transfers_zero_deadlocks_conserve_sum` | 40 bidirectional transfers across 20 concurrent threads; 0 deadlocks, exact sum conserved | PASS |
| `test_06_chaos_redis_outage_failover_and_recovery` | Stopped Redis -> `503 degraded`, reads/writes served via PG -> restarted Redis -> `200 ok` | PASS |
| `test_07_backup_and_restore_drill_verifies_exact_ledger` | `pg_dump` + `psql` restore into fresh DB verified `accounts=2`, `total_balance_minor=200000` | PASS |
| `test_08_prometheus_metrics_exposition` | Valid Prometheus counters (`requests`, `transfers`, `cache_events`) and p95 latency gauge | PASS |

The workflow then runs `scripts/backup_restore_verify.sh` once more as its own step and `scripts/validate_configs.py`.

The backup and restore drill needs `pg_dump` and the PostgreSQL server to be the same major version. The script checks this first and exits with status 4 and a clear message if they differ.

### Local Load Test (`loadtest/run_local_load.py`)

One local run of 2,000 requests on an M1 laptop: 0 errors, p95 84 ms; not production load. Source: [`loadtest/sustained_local_load_report.json`](loadtest/sustained_local_load_report.json).

The repository holds two reports from the same laptop (single node: `uvicorn` + PostgreSQL 18 + Redis, as recorded in each file). Every number below is copied from the named JSON file:

| Run | Report file | Workers | Requests | Throughput | p50 | p95 | p99 | Errors |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Short | [`loadtest/local_load_report.json`](loadtest/local_load_report.json) | 10 | 300 | 546.48 req/s | 14.03 ms | 25.25 ms | 29.35 ms | 0 |
| Sustained | [`loadtest/sustained_local_load_report.json`](loadtest/sustained_local_load_report.json) | 16 | 2,000 | 368.01 req/s | 32.62 ms | 84.04 ms | 115.71 ms | 0 |

Both files record `ledger_conservation_ok: true` (`2,000,000 == 2,000,000`). These are single runs on one machine. They are not a capacity claim.

### Static Config Validation (`scripts/validate_configs.py`)

A text-level check that runs in CI: the Grafana dashboard JSON parses and has `4` panels, the alert rules name the metrics the service emits, the Terraform files have balanced braces and every `var.*` used in `main.tf` is declared, the k6 script has its endpoints and threshold, Docker Compose declares `5` services, and the CI workflow runs the suite and the drill. It does not run `terraform validate` or start the Compose stack.

### Operations

See [docs/INCIDENT_RUNBOOK.md](docs/INCIDENT_RUNBOOK.md) for Redis outage degraded-mode, PostgreSQL restore/rollback, and p95 latency playbooks.

## Quick Start

```bash
# Run full E2E reliability, chaos, and backup/restore suite (uses local PostgreSQL & Redis binaries)
PYTHONPATH=src pytest -v tests/test_reliability_e2e.py

# Run reproducible local load benchmark
python loadtest/run_local_load.py

# Or boot the full container stack with Prometheus and Grafana
docker compose up --build
```

## Scope Disclosure

See [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md). In particular, `infra/terraform/` is an AWS IaC blueprint (ECS + RDS PostgreSQL + ElastiCache Redis) provided as configuration code and has **not** been applied to a live AWS account during local verification.
