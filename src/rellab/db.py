"""PostgreSQL ACID ledger repository with ordered row locking and idempotent transfers."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

import psycopg2
import psycopg2.extras

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    owner_name TEXT NOT NULL,
    balance_minor BIGINT NOT NULL CHECK (balance_minor >= 0),
    version BIGINT NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS transfers (
    transfer_id BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    from_account TEXT NOT NULL REFERENCES accounts(account_id),
    to_account TEXT NOT NULL REFERENCES accounts(account_id),
    amount_minor BIGINT NOT NULL CHECK (amount_minor > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (from_account <> to_account)
);
"""


class InsufficientFundsError(Exception):
    pass


class AccountNotFoundError(Exception):
    pass


@dataclass(frozen=True)
class AccountRow:
    account_id: str
    owner_name: str
    balance_minor: int
    version: int


@dataclass(frozen=True)
class TransferResult:
    transfer_id: int
    idempotency_key: str
    from_account: str
    to_account: str
    amount_minor: int
    idempotent_replay: bool


class LedgerDB:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    @contextmanager
    def _conn(self) -> Iterator[psycopg2.extensions.connection]:
        conn = psycopg2.connect(self.dsn)
        try:
            yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(SCHEMA_SQL)
            conn.commit()

    def ping(self) -> bool:
        try:
            with self._conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    return cur.fetchone() == (1,)
        except Exception:
            return False

    def create_account(self, account_id: str, owner_name: str, initial_balance_minor: int) -> AccountRow:
        if initial_balance_minor < 0:
            raise ValueError("initial_balance_minor must be >= 0")
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO accounts (account_id, owner_name, balance_minor)
                    VALUES (%s, %s, %s)
                    RETURNING account_id, owner_name, balance_minor, version
                    """,
                    (account_id, owner_name, initial_balance_minor),
                )
                row = cur.fetchone()
            conn.commit()
        assert row is not None
        return AccountRow(row[0], row[1], int(row[2]), int(row[3]))

    def get_account(self, account_id: str) -> AccountRow | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT account_id, owner_name, balance_minor, version FROM accounts WHERE account_id = %s",
                    (account_id,),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return AccountRow(row[0], row[1], int(row[2]), int(row[3]))

    def transfer(
        self,
        idempotency_key: str,
        from_account: str,
        to_account: str,
        amount_minor: int,
    ) -> TransferResult:
        if amount_minor <= 0:
            raise ValueError("amount_minor must be > 0")
        if from_account == to_account:
            raise ValueError("from_account and to_account must differ")

        # Deterministic lock ordering prevents A->B / B->A deadlocks under high concurrency
        first_id, second_id = sorted((from_account, to_account))

        with self._conn() as conn:
            try:
                with conn.cursor() as cur:
                    # 1. Fast idempotency check
                    cur.execute(
                        """
                        SELECT transfer_id, idempotency_key, from_account, to_account, amount_minor
                        FROM transfers WHERE idempotency_key = %s
                        """,
                        (idempotency_key,),
                    )
                    existing = cur.fetchone()
                    if existing is not None:
                        conn.rollback()
                        return TransferResult(int(existing[0]), existing[1], existing[2], existing[3], int(existing[4]), True)

                    # 2. Lock both accounts in deterministic lexicographical order
                    cur.execute(
                        "SELECT account_id, balance_minor FROM accounts WHERE account_id IN (%s, %s) ORDER BY account_id FOR UPDATE",
                        (first_id, second_id),
                    )
                    locked = {r[0]: int(r[1]) for r in cur.fetchall()}
                    if from_account not in locked or to_account not in locked:
                        conn.rollback()
                        raise AccountNotFoundError("Source or destination account not found")

                    # Re-check idempotency inside lock to handle simultaneous duplicate retries
                    cur.execute(
                        """
                        SELECT transfer_id, idempotency_key, from_account, to_account, amount_minor
                        FROM transfers WHERE idempotency_key = %s
                        """,
                        (idempotency_key,),
                    )
                    existing2 = cur.fetchone()
                    if existing2 is not None:
                        conn.rollback()
                        return TransferResult(int(existing2[0]), existing2[1], existing2[2], existing2[3], int(existing2[4]), True)

                    if locked[from_account] < amount_minor:
                        conn.rollback()
                        raise InsufficientFundsError("Insufficient balance")

                    cur.execute(
                        "UPDATE accounts SET balance_minor = balance_minor - %s, version = version + 1 WHERE account_id = %s",
                        (amount_minor, from_account),
                    )
                    cur.execute(
                        "UPDATE accounts SET balance_minor = balance_minor + %s, version = version + 1 WHERE account_id = %s",
                        (amount_minor, to_account),
                    )
                    cur.execute(
                        """
                        INSERT INTO transfers (idempotency_key, from_account, to_account, amount_minor)
                        VALUES (%s, %s, %s, %s)
                        RETURNING transfer_id
                        """,
                        (idempotency_key, from_account, to_account, amount_minor),
                    )
                    tid = int(cur.fetchone()[0])
                conn.commit()
                return TransferResult(tid, idempotency_key, from_account, to_account, amount_minor, False)
            except Exception:
                conn.rollback()
                raise

    def total_balance_minor(self) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COALESCE(SUM(balance_minor), 0) FROM accounts")
                return int(cur.fetchone()[0])
