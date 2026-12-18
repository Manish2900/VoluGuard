"""Adversarial test suite for Server Disk Capacity Monitor (alerts.py)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import alerts


REPO_DIR = Path(__file__).resolve().parent


def _run_from_strings(csv_text: str, rules: list[dict]) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        csv_file = tmp_path / "usage.csv"
        rules_file = tmp_path / "rules.json"
        csv_file.write_text(csv_text, encoding="utf-8")
        rules_file.write_text(json.dumps(rules), encoding="utf-8")
        return alerts.run(csv_file, rules_file)


class TestEndToEndSampleAndCLI(unittest.TestCase):
    def test_sample_files_match_brief_output(self) -> None:
        output = alerts.run(REPO_DIR / "disk_usage.csv", REPO_DIR / "rules.json")
        self.assertEqual(
            output,
            [
                "2026-09-03 1 db-prod-01 utilization_pct >= 85%",
                "2026-09-05 2 app-node-02 daily_growth_gb >= 40GB (2d)",
                "2026-09-06 3 db-prod-01 days_to_full <= 5d (4d)",
                "2026-09-08 4 app-node-02 inode_divergence >= 25%",
            ],
        )

    def test_cli_zero_alerts_prints_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_file = tmp_path / "usage.csv"
            rules_file = tmp_path / "rules.json"
            csv_file.write_text(
                "date,host,used_gb,total_gb,inode_pct\n"
                "2026-09-01,srv-1,100,1000,10.0\n",
                encoding="utf-8",
            )
            rules_file.write_text(
                json.dumps([{"id": "1", "host": "srv-1", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(REPO_DIR / "alerts.py"), str(csv_file), str(rules_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(proc.stderr, "")


class TestUtilizationPctRule(unittest.TestCase):
    def test_hysteresis_requires_strict_drop_below_reset_threshold(self) -> None:
        """Hitting threshold - hysteresis exactly (82%) must NOT reset suppression."""
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,850,1000,10",  # 85.0% -> fires
            "2026-09-02,h1,880,1000,10",  # 88.0% -> suppressed
            "2026-09-03,h1,820,1000,10",  # 82.0% == (85 - 3): NOT strictly below -> still suppressed
            "2026-09-04,h1,860,1000,10",  # 86.0% -> must NOT re-fire
            "2026-09-05,h1,819,1000,10",  # 81.9% < 82.0 -> resets
            "2026-09-06,h1,850,1000,10",  # 85.0% -> re-fires
        ])
        rules = [{"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-01 1 h1 utilization_pct >= 85%",
                "2026-09-06 1 h1 utilization_pct >= 85%",
            ],
        )

    def test_decimal_precision_avoids_binary_float_boundary_bugs(self) -> None:
        """57 / 100 * 100 is 56.99999999999999 in IEEE 754 float, breaking exact thresholds."""
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,60,100,10",  # 60% -> fires
            "2026-09-02,h1,57,100,10",  # 57% == (60 - 3): must NOT reset via float rounding error
            "2026-09-03,h1,61,100,10",  # 61% -> must NOT re-fire
        ])
        rules = [{"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 60, "hysteresis_pct": 3}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            ["2026-09-01 1 h1 utilization_pct >= 60%"],
        )

    def test_zero_hysteresis_suppresses_until_strictly_below_threshold(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,850,1000,10",  # 85% -> fires
            "2026-09-02,h1,850,1000,10",  # 85% -> not < 85, suppressed
            "2026-09-03,h1,849,1000,10",  # 84.9% < 85 -> resets
            "2026-09-04,h1,850,1000,10",  # 85% -> re-fires
        ])
        rules = [{"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 85}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-01 1 h1 utilization_pct >= 85%",
                "2026-09-04 1 h1 utilization_pct >= 85%",
            ],
        )


class TestDailyGrowthGbRule(unittest.TestCase):
    def test_fires_only_on_streak_entry_and_after_reset(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,100,1000,10",
            "2026-09-02,h1,140,1000,10",  # +40 (streak 1)
            "2026-09-03,h1,185,1000,10",  # +45 (streak 2) -> fires
            "2026-09-04,h1,235,1000,10",  # +50 (streak 3) -> still active, no re-fire
            "2026-09-05,h1,274,1000,10",  # +39 (< 40) -> streak resets
            "2026-09-06,h1,320,1000,10",  # +46 (streak 1)
            "2026-09-07,h1,360,1000,10",  # +40 (streak 2) -> re-fires
        ])
        rules = [{"id": "2", "host": "h1", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 2}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-03 2 h1 daily_growth_gb >= 40GB (2d)",
                "2026-09-07 2 h1 daily_growth_gb >= 40GB (2d)",
            ],
        )

    def test_streak_days_one_fires_on_transition_only(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,100,1000,10",
            "2026-09-02,h1,150,1000,10",  # +50 -> fires
            "2026-09-03,h1,200,1000,10",  # +50 -> no re-fire
            "2026-09-04,h1,190,1000,10",  # -10 -> resets
            "2026-09-05,h1,230,1000,10",  # +40 -> re-fires
        ])
        rules = [{"id": "2", "host": "h1", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 1}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-02 2 h1 daily_growth_gb >= 40GB (1d)",
                "2026-09-05 2 h1 daily_growth_gb >= 40GB (1d)",
            ],
        )


class TestDaysToFullRule(unittest.TestCase):
    def test_requires_full_lookback_window_and_fires_first_day_only(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,740,1000,10",
            "2026-09-02,h1,790,1000,10",  # 1 transition (+50, 210/50=4.2d) -> <3 transitions, must NOT fire
            "2026-09-03,h1,865,1000,10",  # 2 transitions (+75) -> <3 transitions, must NOT fire
            "2026-09-04,h1,880,1000,10",  # 3 transitions [50,75,15], avg=140/3, rem=120, 120/(140/3)=2.57<=5 -> fires
            "2026-09-05,h1,920,1000,10",  # still <=5d -> must NOT re-fire
        ])
        rules = [{"id": "3", "host": "h1", "type": "days_to_full", "lookback_days": 3, "max_days_left": 5}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            ["2026-09-04 3 h1 days_to_full <= 5d (3d)"],
        )

    def test_zero_and_negative_avg_growth_are_safe_and_reset_state(self) -> None:
        """Flat (avg=0) or shrinking (avg<0) usage must not divide by zero, fire, or keep old active state."""
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,800,1000,10",
            "2026-09-02,h1,850,1000,10",  # +50
            "2026-09-03,h1,900,1000,10",  # +50, avg=50, rem=100, 100/50=2 <= 3 -> fires
            "2026-09-04,h1,850,1000,10",  # -50, avg=0 -> safe False, resets active state
            "2026-09-05,h1,800,1000,10",  # -50, avg=-50 -> safe False
            "2026-09-06,h1,880,1000,10",  # +80, avg=15, rem=120, 120/15=8 > 3 -> False
            "2026-09-07,h1,920,1000,10",  # +40, avg=60, rem=80, 80/60=1.33 <= 3 -> re-fires
        ])
        rules = [{"id": "3", "host": "h1", "type": "days_to_full", "lookback_days": 2, "max_days_left": 3}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-03 3 h1 days_to_full <= 3d (2d)",
                "2026-09-07 3 h1 days_to_full <= 3d (2d)",
            ],
        )

    def test_exact_boundary_with_repeating_decimal_average_growth(self) -> None:
        """40 / (40/3) == 3 exactly; naive Decimal division yields 3.000...001 and misses <= 3d."""
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,860,940,10",
            "2026-09-02,h1,870,940,10",  # +10
            "2026-09-03,h1,880,940,10",  # +10
            "2026-09-04,h1,900,940,10",  # +20 -> sum=40, avg=40/3, rem=40 -> 3.0d <= 3d -> fires
            "2026-09-05,h1,910,940,10",  # +10 -> sum=40, avg=40/3, rem=30 -> 2.25d <= 3d -> no re-fire
        ])
        rules = [{"id": "3", "host": "h1", "type": "days_to_full", "lookback_days": 3, "max_days_left": 3.0}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            ["2026-09-04 3 h1 days_to_full <= 3d (3d)"],
        )


class TestInodeDivergenceRule(unittest.TestCase):
    def test_day_one_already_divergent_does_not_fire_without_prior_day(self) -> None:
        """Explicitly verify spec: must be below min_gap_pct the *previous day* to fire.

        If Day 1 already has (inode_pct - disk_util_pct) >= min_gap_pct, there is no
        previous day below min_gap_pct, so Day 1 (and consecutive Day 2 above threshold)
        must NOT fire. It only fires after dropping strictly below min_gap_pct and
        then crossing back >= min_gap_pct.
        """
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,200,1000,50.0",  # util=20%, gap=30% >= 25% on Day 1 -> no prior day, no fire
            "2026-09-02,h1,200,1000,55.0",  # util=20%, gap=35% >= 25% -> prev day wasn't <25%, no fire
            "2026-09-03,h1,200,1000,44.9",  # util=20%, gap=24.9% < 25% -> below threshold
            "2026-09-04,h1,101,1000,35.1",  # util=10.1%, gap=25.0% (float trap: 35.1-10.1=24.999999999999996) -> fires!
            "2026-09-05,h1,101,1000,40.0",  # gap=29.9% -> consecutive day >=25%, no re-fire
        ])
        rules = [{"id": "4", "host": "h1", "type": "inode_divergence", "min_gap_pct": 25}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            ["2026-09-04 4 h1 inode_divergence >= 25%"],
        )

    def test_refires_after_reset_and_does_not_bridge_across_corrupt_zero_total(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,500,1000,60.0",  # util=50%, gap=10% (<25)
            "2026-09-02,h1,500,0,80.0",     # corrupt total_gb=0 resets prior state
            "2026-09-03,h1,500,1000,80.0",  # util=50%, gap=30% (>=25) -> must NOT bridge across corrupt row
            "2026-09-04,h1,500,1000,70.0",  # util=50%, gap=20% (<25)
            "2026-09-05,h1,500,1000,75.0",  # util=50%, gap=25% (>=25) -> fires
            "2026-09-06,h1,500,1000,65.0",  # util=50%, gap=15% (<25) -> drops below
            "2026-09-07,h1,500,1000,80.0",  # util=50%, gap=30% (>=25) -> re-fires
        ])
        rules = [{"id": "4", "host": "h1", "type": "inode_divergence", "min_gap_pct": 25.0}]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-05 4 h1 inode_divergence >= 25%",
                "2026-09-07 4 h1 inode_divergence >= 25%",
            ],
        )


class TestIsolationSortingAndDirtyCSV(unittest.TestCase):
    def test_per_rule_state_isolation_same_type_same_host(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,820,1000,10",  # 82%: rule 1 (>=80) fires; rule 2 (<90) quiet
            "2026-09-02,h1,910,1000,10",  # 91%: rule 1 suppressed; rule 2 (>=90) fires
            "2026-09-03,h1,870,1000,10",  # 87%: rule 1 still suppressed (>=75); rule 2 resets (<88)
            "2026-09-04,h1,920,1000,10",  # 92%: rule 1 STILL suppressed; rule 2 re-fires
        ])
        rules = [
            {"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 80, "hysteresis_pct": 5},
            {"id": "2", "host": "h1", "type": "utilization_pct", "threshold_pct": 90, "hysteresis_pct": 2},
        ]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-01 1 h1 utilization_pct >= 80%",
                "2026-09-02 2 h1 utilization_pct >= 90%",
                "2026-09-04 2 h1 utilization_pct >= 90%",
            ],
        )

    def test_numeric_rule_id_sorting_and_number_formatting(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,900,1000,10",
            "2026-09-02,h1,960,1000,10",
        ])
        rules = [
            {"id": "10", "host": "h1", "type": "utilization_pct", "threshold_pct": 85.0, "hysteresis_pct": 3.0},
            {"id": "2", "host": "h1", "type": "utilization_pct", "threshold_pct": 85.5, "hysteresis_pct": 2.5},
            {"id": "1", "host": "h1", "type": "daily_growth_gb", "min_delta_gb": 50.0, "streak_days": 1},
        ]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-01 2 h1 utilization_pct >= 85.5%",
                "2026-09-01 10 h1 utilization_pct >= 85%",
                "2026-09-02 1 h1 daily_growth_gb >= 50GB (1d)",
            ],
        )

    def test_reordered_columns_and_non_finite_csv_value_rejected(self) -> None:
        reordered_csv = "\n".join([
            "host,inode_pct,total_gb,date,used_gb",
            "h1,10,1000,2026-09-01,900",
        ])
        rules = [{"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 85.0, "hysteresis_pct": 3.0}]
        self.assertEqual(
            _run_from_strings(reordered_csv, rules),
            ["2026-09-01 1 h1 utilization_pct >= 85%"],
        )

        nan_csv = "date,host,used_gb,total_gb,inode_pct\n2026-09-01,h1,NaN,1000,10\n"
        with self.assertRaises(ValueError):
            _run_from_strings(nan_csv, rules)

    def test_numeric_vs_underscore_rule_id_sorting(self) -> None:
        csv_text = "\n".join([
            "date,host,used_gb,total_gb,inode_pct",
            "2026-09-01,h1,900,1000,10",
        ])
        rules = [
            {"id": "1_0", "host": "h1", "type": "utilization_pct", "threshold_pct": 85.0, "hysteresis_pct": 3.0},
            {"id": "20", "host": "h1", "type": "utilization_pct", "threshold_pct": 85.0, "hysteresis_pct": 3.0},
            {"id": "2", "host": "h1", "type": "utilization_pct", "threshold_pct": 85.0, "hysteresis_pct": 3.0},
        ]
        self.assertEqual(
            _run_from_strings(csv_text, rules),
            [
                "2026-09-01 2 h1 utilization_pct >= 85%",
                "2026-09-01 20 h1 utilization_pct >= 85%",
                "2026-09-01 1_0 h1 utilization_pct >= 85%",
            ],
        )

    def test_dirty_csv_resilience_bom_spaces_blank_lines_duplicates_and_zero_total(self) -> None:
        dirty_csv = (
            "\ufeff date , host , used_gb , total_gb , inode_pct \r\n"
            "\r\n"
            " 2026-09-03 , h1 , 860 , 1000 , 50 \r\n"
            "   \r\n"
            " 2026-09-01 , h1 , 700 , 1000 , 50 \r\n"
            " 2026-09-01 , h1 , 740 , 1000 , 50 \r\n"  # duplicate (date, host): latest row (740) wins
            " 2026-09-02 , h1 , 0 , 0 , 10 \r\n"       # zero total_gb must not crash with ZeroDivisionError
        )
        rules = [
            {"id": "1", "host": "h1", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
            {"id": "2", "host": "missing-host", "type": "utilization_pct", "threshold_pct": 80, "hysteresis_pct": 2},
        ]
        self.assertEqual(
            _run_from_strings(dirty_csv, rules),
            ["2026-09-03 1 h1 utilization_pct >= 85%"],
        )

    def test_unknown_rule_type_raises_value_error(self) -> None:
        csv_text = "date,host,used_gb,total_gb,inode_pct\n2026-09-01,h1,100,1000,10\n"
        rules = [{"id": "1", "host": "h1", "type": "bogus_rule"}]
        with self.assertRaises(ValueError):
            _run_from_strings(csv_text, rules)


if __name__ == "__main__":
    unittest.main()
