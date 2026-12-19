"""FastAPI application wiring PostgreSQL ACID ledger, resilient Redis cache, and Prometheus metrics."""

from __future__ import annotations

import os
import time
from dataclasses import asdict

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from rellab.cache import ResilientRedisCache
from rellab.db import AccountNotFoundError, InsufficientFundsError, LedgerDB
from rellab.metrics import MetricsRegistry


class CreateAccountRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    owner_name: str = Field(min_length=1, max_length=128)
    initial_balance_minor: int = Field(ge=0)


class TransferRequest(BaseModel):
    from_account: str = Field(min_length=1, max_length=64)
    to_account: str = Field(min_length=1, max_length=64)
    amount_minor: int = Field(gt=0)


def create_app(
    database_dsn: str | None = None,
    redis_url: str | None = None,
) -> FastAPI:
    dsn = database_dsn or os.environ.get("RELLAB_DATABASE_DSN", "dbname=postgres")
    r_url = redis_url or os.environ.get("RELLAB_REDIS_URL", "redis://127.0.0.1:6379/0")

    db = LedgerDB(dsn)
    cache = ResilientRedisCache(r_url)
    metrics = MetricsRegistry()

    app = FastAPI(title="Engineering Reliability Lab", version="0.1.0")
    app.state.db = db
    app.state.cache = cache
    app.state.metrics = metrics

    @app.middleware("http")
    async def observe_requests(request: Request, call_next):
        t0 = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        metrics.observe_latency_ms(elapsed_ms)
        metrics.inc(
            "rellab_requests_total",
            method=request.method,
            path=request.url.path,
            status=str(response.status_code),
        )
        return response

    @app.get("/healthz")
    def healthz():
        pg_ok = db.ping()
        rd_ok = cache.ping()
        body = {
            "status": "ok" if (pg_ok and rd_ok) else ("degraded" if pg_ok else "down"),
            "postgres": "up" if pg_ok else "down",
            "redis": "up" if rd_ok else "down",
        }
        code = 200 if (pg_ok and rd_ok) else 503
        return JSONResponse(status_code=code, content=body)

    @app.get("/metrics", response_class=PlainTextResponse)
    def prom_metrics():
        return PlainTextResponse(
            content=metrics.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.post("/accounts", status_code=201)
    def create_account(req: CreateAccountRequest):
        try:
            row = db.create_account(req.account_id, req.owner_name, req.initial_balance_minor)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        data = asdict(row)
        cache.set_json(f"acct:{row.account_id}", data)
        return data

    @app.get("/accounts/{account_id}")
    def get_account(account_id: str):
        cache_key = f"acct:{account_id}"
        cached, status = cache.get_json(cache_key)
        metrics.inc("rellab_cache_events_total", outcome=status)
        if cached is not None:
            return {**cached, "cache": "hit"}
        row = db.get_account(account_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Account not found")
        data = asdict(row)
        cache.set_json(cache_key, data)
        return {**data, "cache": status}

    @app.post("/transfers")
    def post_transfer(
        req: TransferRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1),
    ):
        try:
            res = db.transfer(idempotency_key, req.from_account, req.to_account, req.amount_minor)
        except AccountNotFoundError as exc:
            metrics.inc("rellab_transfers_total", outcome="not_found")
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InsufficientFundsError as exc:
            metrics.inc("rellab_transfers_total", outcome="insufficient_funds")
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            metrics.inc("rellab_transfers_total", outcome="bad_request")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cache.invalidate(f"acct:{req.from_account}", f"acct:{req.to_account}")
        metrics.inc("rellab_transfers_total", outcome="replay" if res.idempotent_replay else "committed")
        return asdict(res)

    return app
