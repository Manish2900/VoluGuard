"""Tests for Phase 1 core engine hardening: gaps, corrupt rows, wildcards, and validation."""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from voluguard.engine import (
    estimate_days_to_full,
    evaluate_alerts,
    format_alerts,
    validate_rules,
)
from voluguard.models import Snapshot


def _snap(
    date_str: str,
    host: str,
    used_gb: str | int,
    total_gb: str | int,
    inode_pct: str | int = 10,
) -> Snapshot:
    return Snapshot(
        date=dt.date.fromisoformat(date_str),
        host=host,
        used_gb=Decimal(str(used_gb)),
        total_gb=Decimal(str(total_gb)),
        inode_pct=Decimal(str(inode_pct)),
    )


class TestCalendarDayGaps(unittest.TestCase):
    def test_daily_growth_resets_streak_across_missing_date(self) -> None:
        snaps = {
            "h1": [
                _snap("2026-09-01", "h1", 100, 1000),
                _snap("2026-09-02", "h1", 150, 1000),  # +50 (streak 1)
                # 2026-09-03 missing!
                _snap("2026-09-04", "h1", 250, 1000),  # +100 over 2 days -> gap resets streak to 0
                _snap("2026-09-05", "h1", 300, 1000),  # +50 (streak 1)
                _snap("2026-09-06", "h1", 345, 1000),  # +45 (streak 2) -> fires
            ]
        }
        rules = [
            {
                "id": "1",
                "host": "h1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 2,
            }
        ]
        alerts = format_alerts(evaluate_alerts(snaps, rules))
        self.assertEqual(alerts, ["2026-09-06 1 h1 daily_growth_gb >= 40GB (2d)"])

    def test_days_to_full_clears_lookback_window_across_missing_date(self) -> None:
        snaps = {
            "h1": [
                _snap("2026-09-01", "h1", 800, 1000),
                _snap("2026-09-02", "h1", 850, 1000),  # +50
                # 2026-09-03 missing!
                _snap("2026-09-04", "h1", 950, 1000),  # gap resets lookback window
                _snap("2026-09-05", "h1", 970, 1000),  # 1 consecutive delta (+20) -> <2, no fire
                _snap("2026-09-06", "h1", 985, 1000),  # 2 consecutive deltas (+20, +15) -> fires
            ]
        }
        rules = [
            {
                "id": "2",
                "host": "h1",
                "type": "days_to_full",
                "lookback_days": 2,
                "max_days_left": 3,
            }
        ]
        alerts = format_alerts(evaluate_alerts(snaps, rules))
        self.assertEqual(alerts, ["2026-09-06 2 h1 days_to_full <= 3d (2d)"])

    def test_inode_divergence_does_not_bridge_across_missing_date(self) -> None:
        snaps = {
            "h1": [
                _snap("2026-09-01", "h1", 500, 1000, 60),  # util=50%, gap=10% (<25)
                # 2026-09-02 missing!
                _snap(
                    "2026-09-03", "h1", 500, 1000, 80
                ),  # gap=30% (>=25) -> no prior consecutive day!
                _snap("2026-09-04", "h1", 500, 1000, 70),  # gap=20% (<25)
                _snap("2026-09-05", "h1", 500, 1000, 76),  # gap=26% (>=25) -> fires!
            ]
        }
        rules = [{"id": "3", "host": "h1", "type": "inode_divergence", "min_gap_pct": 25}]
        alerts = format_alerts(evaluate_alerts(snaps, rules))
        self.assertEqual(alerts, ["2026-09-05 3 h1 inode_divergence >= 25%"])

    def test_utilization_preserves_hysteresis_across_missing_date(self) -> None:
        snaps = {
            "h1": [
                _snap("2026-09-01", "h1", 860, 1000),  # fires
                # 2026-09-02 missing!
                _snap("2026-09-03", "h1", 870, 1000),  # still suppressed
                _snap("2026-09-04", "h1", 810, 1000),  # resets (<82%)
                _snap("2026-09-05", "h1", 860, 1000),  # re-fires
            ]
        }
        rules = [
            {
                "id": "4",
                "host": "h1",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            }
        ]
        alerts = format_alerts(evaluate_alerts(snaps, rules))
        self.assertEqual(
            alerts,
            [
                "2026-09-01 4 h1 utilization_pct >= 85%",
                "2026-09-05 4 h1 utilization_pct >= 85%",
            ],
        )


class TestCorruptRowsAndEstimation(unittest.TestCase):
    def test_zero_total_gb_resets_daily_growth_and_days_to_full(self) -> None:
        snaps = {
            "h1": [
                _snap("2026-09-01", "h1", 800, 1000),
                _snap("2026-09-02", "h1", 850, 1000),  # +50 (growth streak 1)
                _snap("2026-09-03", "h1", 0, 0),  # corrupt row resets growth & lookback
                _snap("2026-09-04", "h1", 900, 1000),  # baseline after corrupt row
                _snap("2026-09-05", "h1", 950, 1000),  # +50 (streak 1, 1 delta)
                _snap("2026-09-06", "h1", 990, 1000),  # +40 (streak 2, 2 deltas) -> both fire here
            ]
        }
        rules = [
            {
                "id": "1",
                "host": "h1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 2,
            },
            {
                "id": "2",
                "host": "h1",
                "type": "days_to_full",
                "lookback_days": 2,
                "max_days_left": 5,
            },
        ]
        alerts = format_alerts(evaluate_alerts(snaps, rules))
        self.assertEqual(
            alerts,
            [
                "2026-09-06 1 h1 daily_growth_gb >= 40GB (2d)",
                "2026-09-06 2 h1 days_to_full <= 5d (2d)",
            ],
        )

    def test_estimate_days_to_full_helper(self) -> None:
        snaps = [
            _snap("2026-09-01", "h1", 860, 940),
            _snap("2026-09-02", "h1", 870, 940),
            _snap("2026-09-03", "h1", 880, 940),
            _snap("2026-09-04", "h1", 900, 940),
        ]
        self.assertEqual(estimate_days_to_full(snaps, lookback_days=3), Decimal("3"))
        self.assertIsNone(estimate_days_to_full(snaps[:2], lookback_days=3))


class TestWildcardHostMatchingAndValidation(unittest.TestCase):
    def test_wildcard_host_isolates_state_per_matched_host(self) -> None:
        snaps = {
            "db-prod-01": [
                _snap("2026-09-01", "db-prod-01", 860, 1000),  # fires
                _snap("2026-09-02", "db-prod-01", 870, 1000),  # suppressed
            ],
            "db-prod-02": [
                _snap("2026-09-01", "db-prod-02", 500, 1000),  # quiet
                _snap("2026-09-02", "db-prod-02", 860, 1000),  # fires independently
            ],
            "app-node-01": [
                _snap("2026-09-01", "app-node-01", 950, 1000),  # does not match db-prod-*
            ],
        }
        rules = [
            {
                "id": "10",
                "host": "db-prod-*",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            }
        ]
        alerts = format_alerts(evaluate_alerts(snaps, rules))
        self.assertEqual(
            alerts,
            [
                "2026-09-01 10 db-prod-01 utilization_pct >= 85%",
                "2026-09-02 10 db-prod-02 utilization_pct >= 85%",
            ],
        )

    def test_validate_rules_rejects_invalid_configs(self) -> None:
        valid = [
            {
                "id": "1",
                "host": "db-*",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            },
            {
                "id": "2",
                "host": "app-?",
                "type": "daily_growth_gb",
                "min_delta_gb": 10,
                "streak_days": 2,
            },
        ]
        self.assertEqual(len(validate_rules(valid)), 2)

        bad_cases = [
            "not-a-list",
            [
                {"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 85},
                {"id": "1", "host": "h2", "type": "utilization_pct", "threshold_pct": 90},
            ],  # duplicate id
            [{"id": "", "host": "h1", "type": "utilization_pct", "threshold_pct": 85}],
            [{"id": "1", "host": "", "type": "utilization_pct", "threshold_pct": 85}],
            [
                {
                    "id": "1",
                    "host": "h1",
                    "type": "utilization_pct",
                    "threshold_pct": 85,
                    "hysteresis_pct": -1,
                }
            ],
            [
                {
                    "id": "1",
                    "host": "h1",
                    "type": "daily_growth_gb",
                    "min_delta_gb": 10,
                    "streak_days": 0,
                }
            ],
            [
                {
                    "id": "1",
                    "host": "h1",
                    "type": "days_to_full",
                    "lookback_days": 2.5,
                    "max_days_left": 5,
                }
            ],
            [{"id": "1", "host": "h1", "type": "inode_divergence", "min_gap_pct": "NaN"}],
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError):
                validate_rules(bad)


if __name__ == "__main__":
    unittest.main()
