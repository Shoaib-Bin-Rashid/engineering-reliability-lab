#!/usr/bin/env bash
set -euo pipefail

# Reproducible PostgreSQL backup and restore verification drill.
# Dumps RELLAB_DATABASE_DSN using pg_dump, restores into a fresh temporary
# database on the same PostgreSQL cluster, and verifies exact table counts
# and SUM(balance_minor) conservation before dropping the scratch database.

DSN="${RELLAB_DATABASE_DSN:-}"
if [[ -z "$DSN" ]]; then
  echo "ERROR: RELLAB_DATABASE_DSN must be set" >&2
  exit 2
fi

PG_DUMP_BIN="${PG_DUMP_BIN:-pg_dump}"
PSQL_BIN="${PSQL_BIN:-psql}"

TMP_DIR="$(mktemp -d)"
RESTORE_DB="rellab_restore_check_$$"
DUMP_FILE="${TMP_DIR}/ledger_backup.sql"

cleanup() {
  "$PSQL_BIN" "$DSN" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${RESTORE_DB};" >/dev/null 2>&1 || true
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

# A plain-SQL dump carries settings of the pg_dump major version that wrote it
# (pg_dump 17+ emits "SET transaction_timeout", which PostgreSQL 16 rejects), and
# pg_dump refuses to dump a server newer than itself. Require matching majors so
# a mismatch is reported here instead of as a failed restore.
SERVER_MAJOR="$(( $("$PSQL_BIN" "$DSN" -tA -c "SHOW server_version_num;") / 10000 ))"
DUMP_MAJOR="$("$PG_DUMP_BIN" --version | awk '{print $3}' | sed -E 's/[^0-9].*//')"
if [[ "$DUMP_MAJOR" != "$SERVER_MAJOR" ]]; then
  echo "ERROR: pg_dump major version ${DUMP_MAJOR} does not match PostgreSQL server major version ${SERVER_MAJOR}; use a pg_dump from the server's major version" >&2
  exit 4
fi

SRC_SUM="$("$PSQL_BIN" "$DSN" -tA -c "SELECT COALESCE(SUM(balance_minor), 0) FROM accounts;")"
SRC_ACCTS="$("$PSQL_BIN" "$DSN" -tA -c "SELECT COUNT(*) FROM accounts;")"
SRC_XFER="$("$PSQL_BIN" "$DSN" -tA -c "SELECT COUNT(*) FROM transfers;")"

"$PG_DUMP_BIN" --no-owner --no-privileges "$DSN" > "$DUMP_FILE"

"$PSQL_BIN" "$DSN" -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${RESTORE_DB};" >/dev/null

# Replace database name in libpq DSN or URL for restore target
RESTORE_DSN="$(DSN="$DSN" RESTORE_DB="$RESTORE_DB" python3 -c '
import os, re, urllib.parse
dsn = os.environ["DSN"]
target = os.environ["RESTORE_DB"]
if dsn.startswith("postgres://") or dsn.startswith("postgresql://"):
    p = urllib.parse.urlparse(dsn)
    print(urllib.parse.urlunparse(p._replace(path="/" + target)))
else:
    if re.search(r"\bdbname=\S+", dsn):
        print(re.sub(r"\bdbname=\S+", f"dbname={target}", dsn))
    else:
        print(f"{dsn} dbname={target}")
')"

"$PSQL_BIN" "$RESTORE_DSN" -v ON_ERROR_STOP=1 -f "$DUMP_FILE" >/dev/null

DST_SUM="$("$PSQL_BIN" "$RESTORE_DSN" -tA -c "SELECT COALESCE(SUM(balance_minor), 0) FROM accounts;")"
DST_ACCTS="$("$PSQL_BIN" "$RESTORE_DSN" -tA -c "SELECT COUNT(*) FROM accounts;")"
DST_XFER="$("$PSQL_BIN" "$RESTORE_DSN" -tA -c "SELECT COUNT(*) FROM transfers;")"

if [[ "$SRC_SUM" != "$DST_SUM" || "$SRC_ACCTS" != "$DST_ACCTS" || "$SRC_XFER" != "$DST_XFER" ]]; then
  echo "BACKUP_RESTORE_MISMATCH src=($SRC_ACCTS,$SRC_XFER,$SRC_SUM) dst=($DST_ACCTS,$DST_XFER,$DST_SUM)" >&2
  exit 1
fi

echo "BACKUP_RESTORE_OK accounts=${DST_ACCTS} transfers=${DST_XFER} total_balance_minor=${DST_SUM} dump_bytes=$(wc -c < "$DUMP_FILE" | tr -d ' ')"
