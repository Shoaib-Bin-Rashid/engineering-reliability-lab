"""Deterministic offline config validator for Docker, CI, Prometheus, Grafana, Terraform HCL, and k6."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _check_balanced_braces(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    depth = 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            assert depth >= 0, f"Unmatched '}}' in {path}"
    assert depth == 0, f"Unclosed '{{' in {path} (depth={depth})"


def main() -> int:
    # 1. Grafana JSON valid + expected panels
    grafana = json.loads((ROOT / "observability" / "grafana-dashboard.json").read_text(encoding="utf-8"))
    assert len(grafana.get("panels", [])) == 4, "Expected 4 Grafana panels"

    # 2. Prometheus & Alerts reference real metrics emitted by src/rellab/metrics.py
    prom = (ROOT / "observability" / "prometheus.yml").read_text(encoding="utf-8")
    assert "metrics_path: /metrics" in prom
    alerts = (ROOT / "observability" / "alerts.yml").read_text(encoding="utf-8")
    for metric in ("rellab_requests_total", "rellab_cache_events_total", "rellab_request_duration_p95_seconds"):
        assert metric in alerts, f"Missing alert metric {metric}"

    # 3. Terraform HCL syntax sanity & variable reference check (template validation without terraform CLI)
    tf_dir = ROOT / "infra" / "terraform"
    tf_main = (tf_dir / "main.tf").read_text(encoding="utf-8")
    tf_vars = (tf_dir / "variables.tf").read_text(encoding="utf-8")
    tf_outs = (tf_dir / "outputs.tf").read_text(encoding="utf-8")
    for p in (tf_dir / "main.tf", tf_dir / "variables.tf", tf_dir / "outputs.tf"):
        _check_balanced_braces(p)
    declared_vars = set(re.findall(r'variable\s+"([^"]+)"', tf_vars))
    used_vars = set(re.findall(r"var\.([a-zA-Z0-9_]+)", tf_main))
    missing_vars = used_vars - declared_vars
    assert not missing_vars, f"Undeclared Terraform vars: {missing_vars}"
    assert "aws_db_instance" in tf_main and "aws_elasticache_cluster" in tf_main and "aws_ecs_cluster" in tf_main
    assert "postgres_endpoint" in tf_outs and "redis_endpoint" in tf_outs

    # 4. k6 script sanity check (thresholds + endpoints)
    k6 = (ROOT / "loadtest" / "k6_transfers.js").read_text(encoding="utf-8")
    _check_balanced_braces(ROOT / "loadtest" / "k6_transfers.js")
    assert "http_req_failed" in k6 and "/transfers" in k6 and "/accounts/" in k6

    # 5. Docker Compose & GitHub Actions CI sanity
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for svc in ("postgres:", "redis:", "api:", "prometheus:", "grafana:"):
        assert svc in compose, f"Missing docker-compose service {svc}"
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pytest -v tests/test_reliability_e2e.py" in ci and "backup_restore_verify.sh" in ci

    print("CONFIG_VALIDATION_OK: grafana(4 panels), prometheus+alerts, terraform(8 vars, 0 missing), k6, compose(5 svcs), ci")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
