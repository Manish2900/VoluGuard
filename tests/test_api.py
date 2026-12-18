"""Tests for Phase 3 FastAPI service and dashboard UI."""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from voluguard.api.app import create_app


def test_api_end_to_end_rules_snapshots_hosts_alerts_and_dashboard() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "api.db"
        app = create_app(db_path=db_path)

        with TestClient(app) as client:
            assert client.get("/health").json() == {"status": "ok"}

            dash = client.get("/")
            assert dash.status_code == 200
            assert "VoluGuard" in dash.text
            assert "/api/v1/hosts" in dash.text
            assert "Fleet Overview" in dash.text
            assert "Configured Alert Rules" in dash.text
            assert "#030407" in dash.text
            assert "#1559c9" in dash.text
            assert "#d4ff24" in dash.text
            assert "host-gauge" in dash.text

            # Create wildcard + forecast rules
            r_res = client.post(
                "/api/v1/rules",
                json=[
                    {
                        "id": "1",
                        "host": "db-*",
                        "type": "utilization_pct",
                        "threshold_pct": 85,
                        "hysteresis_pct": 3,
                    },
                    {
                        "id": "2",
                        "host": "db-*",
                        "type": "days_to_full",
                        "lookback_days": 4,
                        "max_days_left": 5,
                    },
                ],
            )
            assert r_res.status_code == 201
            assert r_res.json()["saved"] == 2
            assert len(client.get("/api/v1/rules").json()) == 2

            # Ingest 5 consecutive daily snapshots triggering both rules
            batch_res = client.post(
                "/api/v1/snapshots",
                json={
                    "snapshots": [
                        {
                            "date": "2026-09-01",
                            "host": "db-01",
                            "used_gb": 740,
                            "total_gb": 1000,
                            "inode_pct": 40,
                        },
                        {
                            "date": "2026-09-02",
                            "host": "db-01",
                            "used_gb": 790,
                            "total_gb": 1000,
                            "inode_pct": 42,
                        },
                        {
                            "date": "2026-09-03",
                            "host": "db-01",
                            "used_gb": 865,
                            "total_gb": 1000,
                            "inode_pct": 45,
                        },
                        {
                            "date": "2026-09-04",
                            "host": "db-01",
                            "used_gb": 880,
                            "total_gb": 1000,
                            "inode_pct": 46,
                        },
                        {
                            "date": "2026-09-05",
                            "host": "db-01",
                            "used_gb": 920,
                            "total_gb": 1000,
                            "inode_pct": 48,
                        },
                    ]
                },
            )
            assert batch_res.status_code == 201
            body = batch_res.json()
            assert body["ingested"] == 5
            assert len(body["alerts_triggered"]) == 2

            # Single snapshot ingest (no new alert since suppressed & already active)
            single_res = client.post(
                "/api/v1/snapshots",
                json={
                    "date": "2026-09-06",
                    "host": "db-01",
                    "used_gb": 930,
                    "total_gb": 1000,
                    "inode_pct": 49,
                },
            )
            assert single_res.status_code == 201
            assert single_res.json()["alerts_triggered"] == []

            # Hosts endpoint shows current utilization, delta, inode gap, & days_to_full
            hosts = client.get("/api/v1/hosts").json()
            assert len(hosts) == 1
            assert hosts[0]["host"] == "db-01"
            assert hosts[0]["utilization_pct"] == "93.00"
            assert hosts[0]["recent_delta_gb"] == "10.00"
            assert hosts[0]["inode_gap_pct"] == "-44.00"
            assert hosts[0]["days_to_full"] is not None

            # Manual engine trigger endpoint
            check_res = client.post("/api/v1/check")
            assert check_res.status_code == 200
            assert check_res.json()["checked_rules"] == 2
            assert check_res.json()["alerts_triggered"] == []

            # Alert filtering
            all_alerts = client.get("/api/v1/alerts").json()
            assert len(all_alerts) == 2
            rule1_alerts = client.get(
                "/api/v1/alerts?rule_id=1&since=2026-09-01&until=2026-09-03"
            ).json()
            assert len(rule1_alerts) == 1
            assert rule1_alerts[0]["date"] == "2026-09-03"

            # Delete rule
            del_res = client.delete("/api/v1/rules/2")
            assert del_res.status_code == 200
            assert client.delete("/api/v1/rules/missing").status_code == 404


def test_api_validation_rejects_invalid_rule_and_snapshot() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(db_path=Path(tmp) / "val.db")
        with TestClient(app) as client:
            bad_rule = client.post(
                "/api/v1/rules",
                json={"id": "1", "host": "db-*", "type": "utilization_pct", "threshold_pct": -5},
            )
            assert bad_rule.status_code == 422

            bad_snap = client.post(
                "/api/v1/snapshots",
                json={
                    "date": "2026-09-01",
                    "host": "   ",
                    "used_gb": 10,
                    "total_gb": 100,
                    "inode_pct": 10,
                },
            )
            assert bad_snap.status_code == 422


def test_api_collect_endpoint_and_startup_auto_collection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(db_path=Path(tmp) / "auto.db", collect_interval_seconds=3600)
        with TestClient(app) as client:
            # Startup auto-collection populates at least one host immediately.
            hosts = client.get("/api/v1/hosts").json()
            assert len(hosts) == 1

            # Explicit POST /api/v1/collect with host override adds a host snapshot.
            res = client.post("/api/v1/collect?host=local-test")
            assert res.status_code == 201
            assert res.json()["snapshot"]["host"] == "local-test"
            hosts_after = client.get("/api/v1/hosts").json()
            assert any(h["host"] == "local-test" for h in hosts_after)
