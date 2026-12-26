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

## Empirically Verified Results (Local macOS arm64 M1 8GB)

### End-to-End Reliability & Chaos Suite (`pytest -v tests/test_reliability_e2e.py`)
Verified against real ephemeral **PostgreSQL 18** and **Redis** instances (`8/8 passed in 2.10s`):

| Test Case | Verified Behavior | Status |
|---|---|---|
| `test_01_healthz_up` | `GET /healthz` returns `200 {"status": "ok", "postgres": "up", "redis": "up"}` | PASS |
| `test_02_cache_hit_miss_and_transfer_invalidation` | Cache hit after create, invalidation on transfer, fresh miss then repopulated hit | PASS |
| `test_03_idempotent_replay_prevents_double_debit` | Duplicate `Idempotency-Key` returns original `transfer_id`, balances debited once | PASS |
| `test_04_overdraft_rolls_back_atomically` | Overdraft returns `409 Conflict`, preserves exact balances and ledger sum | PASS |
| `test_05_concurrent_20_thread_transfers_zero_deadlocks_conserve_sum` | 40 bidirectional transfers across 20 concurrent threads; 0 deadlocks, exact sum conserved | PASS |
| `test_06_chaos_redis_outage_failover_and_recovery` | Stopped Redis -> `503 degraded`, reads/writes served via PG -> restarted Redis -> `200 ok` | PASS |
| `test_07_backup_and_restore_drill_verifies_exact_ledger` | `pg_dump` + `psql` restore into fresh DB verified `accounts=2`, `total_balance_minor=200000` | PASS |
| `test_08_prometheus_metrics_exposition` | Valid Prometheus counters (`requests`, `transfers`, `cache_events`) and p95 latency gauge | PASS |

### Local Concurrent Load Benchmarks (`loadtest/run_local_load.py`)
Measured against live local `uvicorn` + PostgreSQL 18 + Redis on Apple M1 8GB (explicitly a **single-node local concurrency benchmark**, not cloud production capacity):

| Run | Report file | Workers | Requests | Throughput | p95 | Errors |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| Short | `loadtest/local_load_report.json` | 10 | 300 | 546.48 req/s | 25.25 ms | 0 |
| Sustained (the one quoted elsewhere) | `loadtest/sustained_local_load_report.json` | 16 | 2,000 | 368.01 req/s | 84.04 ms | 0 |

- **Sustained run in detail:** `16` concurrent workers, `2,000` HTTP requests (`1,000` ACID transfers + `1,000` reads), `5.435s` wall time -> **`368.01 req/s`**, **`0 / 2,000` errors (`0.0%`)**, **`p50 = 32.62 ms`**, **`p95 = 84.04 ms`**, **`p99 = 115.71 ms`**, `ledger_conservation_ok: true` (`2,000,000 == 2,000,000`).
- **Config & IaC Static Validation (`scripts/validate_configs.py`):** Verifies Grafana dashboard JSON (`4` panels), Prometheus scrape/alert metric names, Terraform HCL brace balance & declared variables (`8` vars, `0` missing), k6 script endpoints/thresholds, Docker Compose (`5` services), and CI workflow.
- **Operations:** See [docs/INCIDENT_RUNBOOK.md](docs/INCIDENT_RUNBOOK.md) for Redis outage degraded-mode, PostgreSQL restore/rollback, and p95 latency playbooks.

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
