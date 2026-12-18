"""Tests for Phase 2: collector, SQLite incremental state, CLI subcommands, and webhooks."""

from __future__ import annotations

import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from voluguard import cli
from voluguard.collector import append_snapshot_csv, collect_snapshot
from voluguard.models import Alert, Snapshot
from voluguard.storage import VoluGuardStore
from voluguard.webhooks import build_webhook_payload, detect_webhook_type, send_webhook


class TestCollector(unittest.TestCase):
    def test_collect_snapshot_with_mocked_usage_and_statvfs(self) -> None:
        gib = 1024**3
        snap = collect_snapshot(
            path="/",
            host="web-01",
            snap_date=dt.date(2026, 9, 10),
            disk_usage_fn=lambda _: SimpleNamespace(total=100 * gib, used=42 * gib, free=58 * gib),
            statvfs_fn=lambda _: SimpleNamespace(f_files=1000, f_ffree=250),
        )
        self.assertEqual(snap.host, "web-01")
        self.assertEqual(snap.date, dt.date(2026, 9, 10))
        self.assertEqual(snap.total_gb, Decimal("100.00"))
        self.assertEqual(snap.used_gb, Decimal("42.00"))
        self.assertEqual(snap.inode_pct, Decimal("75.00"))

    def test_append_snapshot_csv_writes_header_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "metrics.csv"
            s1 = Snapshot(
                dt.date(2026, 9, 1), "h1", Decimal("10.00"), Decimal("100.00"), Decimal("5.00")
            )
            s2 = Snapshot(
                dt.date(2026, 9, 2), "h1", Decimal("12.00"), Decimal("100.00"), Decimal("6.00")
            )
            append_snapshot_csv(csv_path, s1)
            append_snapshot_csv(csv_path, s2)
            lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0], "date,host,used_gb,total_gb,inode_pct")


class TestSQLiteStorageAndIncrementalCheck(unittest.TestCase):
    def test_incremental_check_does_not_duplicate_alerts_across_runs(self) -> None:
        rules = [
            {
                "id": "1",
                "host": "db-*",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            rules_path = Path(tmp) / "rules.json"
            rules_path.write_text(json.dumps(rules), encoding="utf-8")

            with VoluGuardStore(db_path) as store:
                store.upsert_snapshots(
                    [
                        Snapshot(
                            dt.date(2026, 9, 1),
                            "db-01",
                            Decimal("860"),
                            Decimal("1000"),
                            Decimal("20"),
                        ),
                        Snapshot(
                            dt.date(2026, 9, 2),
                            "db-01",
                            Decimal("880"),
                            Decimal("1000"),
                            Decimal("21"),
                        ),
                    ]
                )
                first_alerts = cli.run_incremental_check(store, rules)
                self.assertEqual(len(first_alerts), 1)
                self.assertEqual(first_alerts[0].date, dt.date(2026, 9, 1))

                # Second run with no new snapshots must return zero new alerts.
                second_alerts = cli.run_incremental_check(store, rules)
                self.assertEqual(second_alerts, [])

                # Drop below reset (<82%) then climb back >=85% -> fires once more!
                store.upsert_snapshots(
                    [
                        Snapshot(
                            dt.date(2026, 9, 3),
                            "db-01",
                            Decimal("800"),
                            Decimal("1000"),
                            Decimal("20"),
                        ),
                        Snapshot(
                            dt.date(2026, 9, 4),
                            "db-01",
                            Decimal("860"),
                            Decimal("1000"),
                            Decimal("22"),
                        ),
                    ]
                )
                third_alerts = cli.run_incremental_check(store, rules)
                self.assertEqual(len(third_alerts), 1)
                self.assertEqual(third_alerts[0].date, dt.date(2026, 9, 4))

                history = store.get_alerts(host="db-01")
                self.assertEqual(len(history), 2)


class TestCLISubcommandsAndWebhooks(unittest.TestCase):
    def test_validate_and_evaluate_json_format(self) -> None:
        repo_dir = Path(__file__).resolve().parents[1]
        buf = io.StringIO()
        old_stdout = sys.stdout
        try:
            sys.stdout = buf
            rc = cli.main(["validate", str(repo_dir / "rules.json"), "--format", "json"])
        finally:
            sys.stdout = old_stdout
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue()), {"valid": True, "count": 4})

        buf2 = io.StringIO()
        try:
            sys.stdout = buf2
            rc2 = cli.main(
                [
                    "evaluate",
                    str(repo_dir / "disk_usage.csv"),
                    str(repo_dir / "rules.json"),
                    "--format",
                    "json",
                ]
            )
        finally:
            sys.stdout = old_stdout
        self.assertEqual(rc2, 0)
        parsed = json.loads(buf2.getvalue())
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0]["rule_id"], "1")

    def test_check_and_collect_cli_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "dw.db"
            csv_path = tmp_path / "snap.csv"
            rules_path = tmp_path / "rules.json"
            rules_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "1",
                            "host": "test-host",
                            "type": "utilization_pct",
                            "threshold_pct": 1,
                        }
                    ]
                ),
                encoding="utf-8",
            )

            buf = io.StringIO()
            old_stdout = sys.stdout
            try:
                sys.stdout = buf
                rc1 = cli.main(
                    [
                        "collect",
                        "--host",
                        "test-host",
                        "--date",
                        "2026-09-01",
                        "--inode-pct",
                        "12.5",
                        "--db",
                        str(db_path),
                        "--csv",
                        str(csv_path),
                        "--format",
                        "json",
                    ]
                )
                rc2 = cli.main(
                    [
                        "check",
                        "--rules",
                        str(rules_path),
                        "--db",
                        str(db_path),
                        "--format",
                        "json",
                    ]
                )
            finally:
                sys.stdout = old_stdout

            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertTrue(csv_path.exists())

    def test_webhook_formats_and_validation(self) -> None:
        alert = Alert(dt.date(2026, 9, 1), "1", "db-01", "utilization_pct >= 85%")
        self.assertEqual(detect_webhook_type("https://hooks.slack.com/services/T/B/X"), "slack")
        self.assertEqual(detect_webhook_type("https://discord.com/api/webhooks/1/abc"), "discord")
        self.assertEqual(detect_webhook_type("https://example.com/hook"), "json")

        self.assertIn("text", build_webhook_payload([alert], "slack"))
        self.assertIn("content", build_webhook_payload([alert], "discord"))
        self.assertEqual(build_webhook_payload([alert], "json")["count"], 1)

        with self.assertRaises(ValueError):
            send_webhook("file:///etc/passwd", [alert])

        captured: list[bytes] = []

        class _FakeResp:
            status = 204

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        def _fake_open(req: object, timeout: float = 10.0) -> _FakeResp:
            captured.append(req.data)  # type: ignore[attr-defined]
            return _FakeResp()

        status = send_webhook(
            "https://hooks.slack.com/services/T/B/X",
            [alert],
            opener=_fake_open,
        )
        self.assertEqual(status, 204)
        self.assertIn("db-01", json.loads(captured[0].decode("utf-8"))["text"])


if __name__ == "__main__":
    unittest.main()
