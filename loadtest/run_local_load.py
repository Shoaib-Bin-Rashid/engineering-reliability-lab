"""Reproducible local HTTP load test against live uvicorn + PostgreSQL + Redis.

Starts ephemeral local PostgreSQL, Redis, and uvicorn processes, executes a
concurrent mixed transfer/read workload using httpx, verifies exact ledger
conservation, writes JSON metrics, and shuts down all processes cleanly.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

PG_FALLBACK_BIN = Path("/opt/homebrew/opt/postgresql@18/bin")
REDIS_FALLBACK_BIN = Path("/opt/homebrew/bin/redis-server")
REPO_ROOT = Path(__file__).resolve().parents[1]


def _find_pg_tool(name: str) -> str:
    return shutil.which(name) or str(PG_FALLBACK_BIN / name)


def _find_redis_server() -> str:
    return shutil.which("redis-server") or str(REDIS_FALLBACK_BIN)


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
    raise TimeoutError(f"127.0.0.1:{port} did not open within {timeout_s}s")


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return round(sorted_vals[idx], 2)


def main() -> int:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "loadtest" / "local_load_report.json"
    concurrency = int(os.environ.get("RELLAB_LOAD_CONCURRENCY", "10"))
    total_pairs = int(os.environ.get("RELLAB_LOAD_PAIRS", "150"))

    tmp_dir = Path(tempfile.mkdtemp(prefix="rellab_load_"))
    data_dir = tmp_dir / "pgdata"
    sock_dir = tmp_dir / "sock"
    sock_dir.mkdir()
    pg_port = _free_port()
    redis_port = _free_port()
    api_port = _free_port()

    initdb = _find_pg_tool("initdb")
    pg_ctl = _find_pg_tool("pg_ctl")
    psql = _find_pg_tool("psql")
    redis_bin = _find_redis_server()

    redis_proc: subprocess.Popen[bytes] | None = None
    api_proc: subprocess.Popen[bytes] | None = None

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
                str(tmp_dir / "pg.log"),
                "-o",
                f"-p {pg_port} -k {sock_dir} -h 127.0.0.1",
                "start",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        _wait_tcp(pg_port)
        subprocess.run(
            [psql, f"host=127.0.0.1 port={pg_port} user=rellab dbname=postgres", "-c", "CREATE DATABASE rellab;"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        redis_proc = subprocess.Popen(
            [redis_bin, "--port", str(redis_port), "--bind", "127.0.0.1", "--save", "", "--appendonly", "no", "--dir", str(tmp_dir)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_tcp(redis_port)

        dsn = f"host=127.0.0.1 port={pg_port} user=rellab dbname=rellab"
        redis_url = f"redis://127.0.0.1:{redis_port}/0"

        # Init schema
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from rellab.db import LedgerDB

        db = LedgerDB(dsn)
        db.init_schema()

        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        env["RELLAB_DATABASE_DSN"] = dsn
        env["RELLAB_REDIS_URL"] = redis_url

        api_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "rellab.asgi:app", "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _wait_tcp(api_port)

        base = f"http://127.0.0.1:{api_port}"
        with httpx.Client(base_url=base, timeout=5.0) as setup_client:
            assert setup_client.get("/healthz").status_code == 200
            assert setup_client.post("/accounts", json={"account_id": "acct-alpha", "owner_name": "Alpha", "initial_balance_minor": 1_000_000}).status_code == 201
            assert setup_client.post("/accounts", json={"account_id": "acct-beta", "owner_name": "Beta", "initial_balance_minor": 1_000_000}).status_code == 201

        expected_sum = db.total_balance_minor()

        def _worker(idx: int) -> list[tuple[int, float]]:
            out: list[tuple[int, float]] = []
            direction = idx % 2 == 0
            payload = {
                "from_account": "acct-alpha" if direction else "acct-beta",
                "to_account": "acct-beta" if direction else "acct-alpha",
                "amount_minor": 10,
            }
            with httpx.Client(base_url=base, timeout=5.0) as c:
                t0 = time.perf_counter()
                r1 = c.post("/transfers", headers={"Idempotency-Key": f"load-{idx:05d}"}, json=payload)
                out.append((r1.status_code, (time.perf_counter() - t0) * 1000.0))

                t1 = time.perf_counter()
                r2 = c.get("/accounts/acct-alpha")
                out.append((r2.status_code, (time.perf_counter() - t1) * 1000.0))
            return out

        t_start = time.perf_counter()
        latencies: list[float] = []
        statuses: list[int] = []
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = [pool.submit(_worker, i) for i in range(total_pairs)]
            for f in as_completed(futs):
                for code, ms in f.result():
                    statuses.append(code)
                    latencies.append(ms)
        wall_s = time.perf_counter() - t_start

        latencies.sort()
        final_sum = db.total_balance_minor()
        errors = sum(1 for c in statuses if c != 200)
        report = {
            "environment": "local_macos_arm64_m1_8gb",
            "stack": "FastAPI + uvicorn + PostgreSQL 18 + Redis",
            "concurrency": concurrency,
            "total_requests": len(statuses),
            "transfer_requests": total_pairs,
            "read_requests": total_pairs,
            "error_count": errors,
            "error_rate": round(errors / max(1, len(statuses)), 6),
            "wall_seconds": round(wall_s, 3),
            "throughput_rps": round(len(statuses) / max(wall_s, 0.001), 2),
            "latency_ms": {
                "p50": _percentile(latencies, 50),
                "p95": _percentile(latencies, 95),
                "p99": _percentile(latencies, 99),
                "max": round(latencies[-1], 2) if latencies else 0.0,
            },
            "ledger_conservation_ok": final_sum == expected_sum,
            "expected_total_balance_minor": expected_sum,
            "final_total_balance_minor": final_sum,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report))
        return 0 if (errors == 0 and final_sum == expected_sum) else 1
    finally:
        for proc in (api_proc, redis_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
        if data_dir.exists():
            subprocess.run(
                [pg_ctl, "-D", str(data_dir), "-m", "immediate", "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
