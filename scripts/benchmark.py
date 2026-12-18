"""Synthetic load benchmark for the VoluGuard evaluation engine."""

from __future__ import annotations

import argparse
import datetime as dt
import time
import tracemalloc
from decimal import Decimal

from voluguard.engine import evaluate_alerts
from voluguard.models import Snapshot


def generate_telemetry(
    num_hosts: int = 500,
    days_per_host: int = 200,
) -> tuple[dict[str, list[Snapshot]], list[dict[str, object]]]:
    """Generate synthetic disk/inode snapshots across a fleet of hosts."""
    start = dt.date(2026, 1, 1)
    snapshots_by_host: dict[str, list[Snapshot]] = {}
    total_gb = Decimal("1000")

    for h_idx in range(num_hosts):
        prefix = "db-prod" if h_idx % 2 == 0 else "app-node"
        host = f"{prefix}-{h_idx:03d}"
        series: list[Snapshot] = []
        for d_idx in range(days_per_host):
            # Vary growth and inode divergence deterministically to trigger rule transitions.
            used = Decimal(400 + ((d_idx * 3 + h_idx) % 580))
            inode = Decimal(35 + ((d_idx * 4 + h_idx) % 60))
            series.append(
                Snapshot(
                    date=start + dt.timedelta(days=d_idx),
                    host=host,
                    used_gb=used,
                    total_gb=total_gb,
                    inode_pct=inode,
                )
            )
        snapshots_by_host[host] = series

    rules: list[dict[str, object]] = [
        {
            "id": "1",
            "host": "db-prod-*",
            "type": "utilization_pct",
            "threshold_pct": 85,
            "hysteresis_pct": 3,
        },
        {
            "id": "2",
            "host": "app-node-*",
            "type": "daily_growth_gb",
            "min_delta_gb": 3,
            "streak_days": 3,
        },
        {
            "id": "3",
            "host": "*",
            "type": "days_to_full",
            "lookback_days": 4,
            "max_days_left": 10,
        },
        {
            "id": "4",
            "host": "*",
            "type": "inode_divergence",
            "min_gap_pct": 25,
        },
    ]
    return snapshots_by_host, rules


def run_benchmark(num_hosts: int = 500, days_per_host: int = 200) -> dict[str, float | int]:
    """Run the benchmark and return measured timing and memory metrics."""
    snapshots_by_host, rules = generate_telemetry(num_hosts=num_hosts, days_per_host=days_per_host)
    total_rows = num_hosts * days_per_host

    tracemalloc.start()
    t0 = time.perf_counter()
    alerts = evaluate_alerts(snapshots_by_host, rules)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        "hosts": num_hosts,
        "days_per_host": days_per_host,
        "rows": total_rows,
        "rules": len(rules),
        "alerts": len(alerts),
        "elapsed_ms": round(elapsed_ms, 2),
        "peak_memory_mb": round(peak_bytes / (1024 * 1024), 2),
        "throughput_rows_per_sec": round(total_rows / (elapsed_ms / 1000.0), 0),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark VoluGuard rule evaluation throughput.")
    parser.add_argument("--hosts", type=int, default=500)
    parser.add_argument("--days", type=int, default=200)
    args = parser.parse_args()

    stats = run_benchmark(num_hosts=args.hosts, days_per_host=args.days)
    print(
        f"Evaluated {stats['rows']:,} rows across {stats['hosts']} hosts "
        f"({stats['rules']} glob rules, {stats['alerts']:,} alerts) "
        f"in {stats['elapsed_ms']:.2f} ms "
        f"({stats['throughput_rows_per_sec']:,.0f} rows/s, "
        f"peak traced memory {stats['peak_memory_mb']:.2f} MB)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
