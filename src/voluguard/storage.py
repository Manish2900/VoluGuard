"""SQLite persistence layer for snapshots, incremental rule states, alerts, and rules."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any

from voluguard.models import Alert, RuleState, Snapshot

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    host TEXT NOT NULL,
    date TEXT NOT NULL,
    used_gb TEXT NOT NULL,
    total_gb TEXT NOT NULL,
    inode_pct TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (host, date)
);

CREATE TABLE IF NOT EXISTS rule_states (
    rule_id TEXT NOT NULL,
    host TEXT NOT NULL,
    rule_hash TEXT NOT NULL,
    last_date TEXT,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (rule_id, host)
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    host TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (date, rule_id, host, message)
);

CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    type TEXT NOT NULL,
    config_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_date ON snapshots (date);
CREATE INDEX IF NOT EXISTS idx_alerts_date_host ON alerts (date, host);
"""


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class VoluGuardStore:
    """SQLite store for VoluGuard telemetry, rule state, and alert history."""

    def __init__(self, db_path: str | Path = "voluguard.db") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> VoluGuardStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def upsert_snapshots(self, snapshots: Iterable[Snapshot]) -> int:
        """Insert or update snapshots keyed by (host, date). Returns rows written."""
        now = _utc_now_iso()
        rows = [
            (
                s.host,
                s.date.isoformat(),
                str(s.used_gb),
                str(s.total_gb),
                str(s.inode_pct),
                now,
            )
            for s in snapshots
        ]
        if not rows:
            return 0
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO snapshots (host, date, used_gb, total_gb, inode_pct, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(host, date) DO UPDATE SET
                    used_gb = excluded.used_gb,
                    total_gb = excluded.total_gb,
                    inode_pct = excluded.inode_pct,
                    created_at = excluded.created_at
                """,
                rows,
            )
        return len(rows)

    def get_snapshots(self, host: str | None = None) -> dict[str, list[Snapshot]]:
        """Load snapshots grouped by host in ascending chronological order."""
        if host is not None:
            cursor = self._conn.execute(
                "SELECT date, host, used_gb, total_gb, inode_pct FROM snapshots "
                "WHERE host = ? ORDER BY date ASC",
                (host,),
            )
        else:
            cursor = self._conn.execute(
                "SELECT date, host, used_gb, total_gb, inode_pct FROM snapshots "
                "ORDER BY host ASC, date ASC"
            )

        grouped: dict[str, list[Snapshot]] = {}
        for row in cursor:
            snap = Snapshot(
                date=dt.date.fromisoformat(row["date"]),
                host=row["host"],
                used_gb=Decimal(row["used_gb"]),
                total_gb=Decimal(row["total_gb"]),
                inode_pct=Decimal(row["inode_pct"]),
            )
            grouped.setdefault(snap.host, []).append(snap)
        return grouped

    def list_hosts(self) -> list[str]:
        """Return sorted list of known host names."""
        cursor = self._conn.execute("SELECT DISTINCT host FROM snapshots ORDER BY host ASC")
        return [str(row["host"]) for row in cursor]

    def get_rule_state(self, rule_id: str, host: str) -> RuleState | None:
        """Fetch saved incremental RuleState for (rule_id, host), if any."""
        row = self._conn.execute(
            "SELECT rule_id, host, rule_hash, last_date, state_json "
            "FROM rule_states WHERE rule_id = ? AND host = ?",
            (rule_id, host),
        ).fetchone()
        if row is None:
            return None
        return RuleState(
            rule_id=row["rule_id"],
            host=row["host"],
            rule_hash=row["rule_hash"],
            last_date=dt.date.fromisoformat(row["last_date"]) if row["last_date"] else None,
            data=json.loads(row["state_json"]),
        )

    def save_rule_state(self, state: RuleState) -> None:
        """Persist incremental RuleState for (rule_id, host)."""
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO rule_states (
                    rule_id, host, rule_hash, last_date, state_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id, host) DO UPDATE SET
                    rule_hash = excluded.rule_hash,
                    last_date = excluded.last_date,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (
                    state.rule_id,
                    state.host,
                    state.rule_hash,
                    state.last_date.isoformat() if state.last_date else None,
                    json.dumps(state.data, sort_keys=True),
                    now,
                ),
            )

    def save_alerts(self, alerts: Iterable[Alert]) -> list[Alert]:
        """Persist new alerts and return only those newly inserted."""
        now = _utc_now_iso()
        inserted: list[Alert] = []
        with self._conn:
            for alert in alerts:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO alerts (date, rule_id, host, message, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        alert.date.isoformat(),
                        alert.rule_id,
                        alert.host,
                        alert.message,
                        now,
                    ),
                )
                if cur.rowcount > 0:
                    inserted.append(alert)
        return inserted

    def get_alerts(
        self,
        host: str | None = None,
        rule_id: str | None = None,
        since: dt.date | None = None,
        until: dt.date | None = None,
    ) -> list[Alert]:
        """Query stored alert history with optional filters."""
        clauses: list[str] = []
        params: list[str] = []
        if host is not None:
            clauses.append("host = ?")
            params.append(host)
        if rule_id is not None:
            clauses.append("rule_id = ?")
            params.append(rule_id)
        if since is not None:
            clauses.append("date >= ?")
            params.append(since.isoformat())
        if until is not None:
            clauses.append("date <= ?")
            params.append(until.isoformat())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self._conn.execute(
            f"SELECT date, rule_id, host, message FROM alerts {where_sql} "
            "ORDER BY date ASC, rule_id ASC, host ASC",
            params,
        )
        return [
            Alert(
                date=dt.date.fromisoformat(row["date"]),
                rule_id=row["rule_id"],
                host=row["host"],
                message=row["message"],
            )
            for row in cursor
        ]

    def upsert_rules(self, rules: Iterable[dict[str, Any]]) -> int:
        """Persist rule configurations keyed by rule id."""
        now = _utc_now_iso()
        rows = [
            (
                str(r["id"]).strip(),
                str(r["host"]).strip(),
                str(r["type"]).strip(),
                json.dumps(r, sort_keys=True),
                now,
            )
            for r in rules
        ]
        if not rows:
            return 0
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO rules (id, host, type, config_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    host = excluded.host,
                    type = excluded.type,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def get_rules(self) -> list[dict[str, Any]]:
        """Load stored alerting rules."""
        cursor = self._conn.execute("SELECT config_json FROM rules ORDER BY id ASC")
        return [json.loads(row["config_json"]) for row in cursor]

    def delete_rule(self, rule_id: str) -> bool:
        """Delete a rule and its saved per-host states."""
        with self._conn:
            cur = self._conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
            self._conn.execute("DELETE FROM rule_states WHERE rule_id = ?", (rule_id,))
        return cur.rowcount > 0
