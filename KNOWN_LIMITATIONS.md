# Known Limitations & Scope Boundaries

1. **Local Execution vs. Live Cloud Provisioning:**
   - The PostgreSQL ACID ledger, Redis cache failover, Prometheus `/metrics` exposition, and `pg_dump`/`psql` backup-restore verification are verified by the end-to-end suite in GitHub Actions against PostgreSQL 18. The load tests were run locally on an M1 laptop; their reports are committed under `loadtest/`.
   - `infra/terraform/` is an AWS IaC blueprint authored for ECS + RDS PostgreSQL + ElastiCache Redis; it has **not** been applied to a live AWS account (`terraform` CLI is not installed in the local M1 8GB verification environment, and zero paid cloud spend was incurred).
   - `loadtest/k6_transfers.js` is provided for standard k6 pipelines; because `k6` is not installed locally, empirical local load measurements are collected using `loadtest/run_local_load.py` against a live local `uvicorn` + PostgreSQL 18 + Redis stack.

2. **Connection Pooling:**
   - `LedgerDB` opens per-request `psycopg2` connections for simplicity and clean transaction isolation in single-node tests. High-throughput production deployments should front PostgreSQL with PgBouncer or `psycopg_pool`.

3. **Authentication & Transport Security:**
   - The HTTP API omits JWT/OAuth middleware so concurrency, idempotency, cache failover, and observability behavior remain focused and self-contained. Production deployments must place this service behind TLS termination and authenticated API gateways.

4. **Single-Region Ledger Scope:**
   - Ordered row-level locking (`SELECT ... FOR UPDATE`) guarantees linearizable conservation of balances on a single PostgreSQL primary. Multi-region active-active writes are out of scope.

5. **Backup Drill Version Matching:**
   - `scripts/backup_restore_verify.sh` requires `pg_dump` and the PostgreSQL server to share a major version and exits with status 4 otherwise. CI verifies the drill with PostgreSQL 18 on both sides.
   - `docker-compose.yml` pins `postgres:16-alpine`, while the `api` image installs the base image's default `postgresql-client` without a version pin. Running the drill from inside the `api` container is not verified.
