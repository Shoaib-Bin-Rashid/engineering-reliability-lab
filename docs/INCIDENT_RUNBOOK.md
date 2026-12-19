# Incident & Operational Runbook — Engineering Reliability Lab

## 1. Service Health States (`GET /healthz`)
| HTTP Status | `status` | `postgres` | `redis` | Operational Meaning | Immediate Action |
| :---: | :--- | :---: | :---: | :--- | :--- |
| `200` | `ok` | `up` | `up` | Healthy normal operation | None |
| `503` | `degraded` | `up` | `down` | Fail-open mode: reads bypass cache to PostgreSQL; ACID transfers continue | Execute Playbook A (Redis Recovery) |
| `503` | `down` | `down` | `up/down` | Primary ledger unreachable; writes rejected | Execute Playbook B (PostgreSQL Recovery) |

---

## 2. Playbook A — Redis Cache Outage (`RellabCacheErrorBurst` Alert)
1. **Verify Degraded Continuity:** Confirm `GET /healthz` shows `postgres: up` and `rellab_transfers_total{outcome="committed"}` continues incrementing.
2. **Inspect Cache Metrics:** Check `rellab_cache_events_total{outcome="fallback_error"}` and PostgreSQL CPU/connections to ensure DB-direct traffic stays within pool limits.
3. **Restore Redis:** Restart Redis container/node (`docker compose restart redis` or ElastiCache primary failover).
4. **Verify Recovery:** Confirm `GET /healthz` returns `200 {"status": "ok"}`, `rellab_cache_events_total{outcome="hit"}` resumes, and no stale balances exist (transfers invalidate affected account keys).

---

## 3. Playbook B — PostgreSQL Outage, Corruption, or Bad Deployment Rollback
1. **Halt Bad Rollout:** Roll back API task definition / container tag to previous verified SHA (`docker compose up -d --no-deps api` or ECS previous task revision).
2. **Verify Backup Integrity Before Restore:** Run the automated drill script against a scratch database:
   ```bash
   RELLAB_DATABASE_DSN="<dsn>" bash scripts/backup_restore_verify.sh
   ```
   Confirm `BACKUP_RESTORE_OK` with exact parity on `accounts`, `transfers`, and `SUM(balance_minor)`.
3. **Restore Production Snapshot:** Restore verified `pg_dump` / RDS automated snapshot (`backup_retention_period = 7` in `infra/terraform/main.tf`).
4. **Post-Restore Ledger Invariant Check:**
   ```sql
   SELECT COUNT(*) AS accounts, COALESCE(SUM(balance_minor), 0) AS total_minor FROM accounts;
   SELECT COUNT(*) AS negative_balances FROM accounts WHERE balance_minor < 0;
   ```
   Confirm `negative_balances = 0` and `total_minor` equals expected conservation sum.

---

## 4. Playbook C — High Latency (`RellabHighTransferLatencyP95 > 100 ms`)
1. Check `rellab_request_duration_p95_seconds` and PostgreSQL lock waits (`pg_stat_activity` where `wait_event_type = 'Lock'`).
2. Confirm hot-account contention (ordered `SELECT ... FOR UPDATE` prevents deadlocks but serializes writes on identical account pairs).
3. Introduce connection pooling (PgBouncer) and verify Redis hit ratio (`hit / (hit + miss)`).
