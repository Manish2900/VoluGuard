"""Unified CLI for VoluGuard capacity monitor."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from voluguard.collector import append_snapshot_csv, collect_snapshot
from voluguard.engine import (
    evaluate_alerts,
    evaluate_rule_incremental,
    format_alerts,
    format_alerts_json,
    load_rules,
    load_snapshots,
    match_hosts,
    rule_id_sort_key,
    validate_rules,
)
from voluguard.models import Alert
from voluguard.storage import VoluGuardStore
from voluguard.webhooks import send_webhook

_SUBCOMMANDS = {"evaluate", "collect", "check", "validate", "serve"}


def _emit_alerts(alerts: list[Alert], fmt: str) -> None:
    if fmt == "json":
        print(format_alerts_json(alerts))
    elif alerts:
        print("\n".join(format_alerts(alerts)))


def _deliver_webhook(
    alerts: list[Alert],
    webhook_url: str | None,
    webhook_type: str,
) -> None:
    resolved_url = webhook_url or os.environ.get("VOLUGUARD_WEBHOOK_URL")
    if resolved_url and alerts:
        send_webhook(resolved_url, alerts, webhook_type=webhook_type)


def _cmd_evaluate(args: argparse.Namespace) -> int:
    snapshots_by_host = load_snapshots(args.usage_csv)
    rules = validate_rules(load_rules(args.rules_json))
    alerts = evaluate_alerts(snapshots_by_host, rules)
    _emit_alerts(alerts, args.format)
    _deliver_webhook(alerts, args.webhook_url, args.webhook_type)
    return 0


def _cmd_collect(args: argparse.Namespace) -> int:
    snap_date = dt.date.fromisoformat(args.date) if args.date else None
    inode_override: Decimal | None = None
    if args.inode_pct is not None:
        try:
            inode_override = Decimal(args.inode_pct)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid --inode-pct value: {args.inode_pct!r}") from exc
        if not inode_override.is_finite():
            raise ValueError(f"Non-finite --inode-pct value: {args.inode_pct!r}")

    snap = collect_snapshot(
        path=args.path,
        host=args.host,
        snap_date=snap_date,
        inode_pct_override=inode_override,
    )

    if args.db:
        with VoluGuardStore(args.db) as store:
            store.upsert_snapshots([snap])
    if args.csv:
        append_snapshot_csv(args.csv, snap)

    if args.format == "json":
        print(
            json.dumps(
                {
                    "date": snap.date.isoformat(),
                    "host": snap.host,
                    "used_gb": str(snap.used_gb),
                    "total_gb": str(snap.total_gb),
                    "inode_pct": str(snap.inode_pct),
                },
                indent=2,
            )
        )
    else:
        print(
            f"{snap.date.isoformat()} {snap.host} "
            f"used={snap.used_gb}GB total={snap.total_gb}GB inode={snap.inode_pct}%"
        )
    return 0


def run_incremental_check(
    store: VoluGuardStore,
    rules: list[dict[str, Any]],
) -> list[Alert]:
    """Evaluate unseen snapshots in SQLite incrementally and persist state + alerts."""
    snapshots_by_host = store.get_snapshots()
    all_hosts = list(snapshots_by_host.keys())
    new_alerts: list[Alert] = []

    for rule in rules:
        rule_id = str(rule["id"]).strip()
        matched_hosts = match_hosts(str(rule["host"]).strip(), all_hosts)
        for host in matched_hosts:
            host_snaps = snapshots_by_host.get(host, [])
            if not host_snaps:
                continue
            prev_state = store.get_rule_state(rule_id, host)
            alerts, next_state = evaluate_rule_incremental(rule, host, host_snaps, prev_state)
            store.save_rule_state(next_state)
            new_alerts.extend(alerts)

    new_alerts.sort(key=lambda a: (a.date, rule_id_sort_key(a.rule_id), a.host))
    return store.save_alerts(new_alerts)


def _cmd_check(args: argparse.Namespace) -> int:
    rules = validate_rules(load_rules(args.rules))
    with VoluGuardStore(args.db) as store:
        store.upsert_rules(rules)
        if args.csv:
            csv_snaps = load_snapshots(args.csv)
            flat = [snap for host_snaps in csv_snaps.values() for snap in host_snaps]
            store.upsert_snapshots(flat)
        alerts = run_incremental_check(store, rules)

    _emit_alerts(alerts, args.format)
    _deliver_webhook(alerts, args.webhook_url, args.webhook_type)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    rules = validate_rules(load_rules(args.rules_json))
    if args.format == "json":
        print(json.dumps({"valid": True, "count": len(rules)}, indent=2))
    else:
        print(f"Valid: {len(rules)} rule(s)")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from voluguard.api.app import create_app
    except ImportError as exc:
        raise RuntimeError(
            "FastAPI/Uvicorn dependencies are required for 'serve'. "
            "Install with: pip install 'voluguard[api]'"
        ) from exc

    app = create_app(
        db_path=args.db,
        rules_path=args.rules,
        collect_interval_seconds=args.collect_interval,
        collect_path=args.collect_path,
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="voluguard",
        description="Stateful disk and inode capacity monitoring CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_eval = sub.add_parser("evaluate", help="Evaluate a CSV file against a rules JSON file.")
    p_eval.add_argument("usage_csv", type=Path, help="Path to daily disk usage CSV file")
    p_eval.add_argument("rules_json", type=Path, help="Path to alert rules JSON file")
    p_eval.add_argument("--format", choices=["text", "json"], default="text")
    p_eval.add_argument(
        "--webhook-url", default=None, help="Optional Slack/Discord/JSON webhook URL"
    )
    p_eval.add_argument(
        "--webhook-type", choices=["auto", "slack", "discord", "json"], default="auto"
    )
    p_eval.set_defaults(func=_cmd_evaluate)

    p_collect = sub.add_parser("collect", help="Collect live disk & inode snapshot from this host.")
    p_collect.add_argument("--path", default=".", help="Filesystem path to inspect (default: .)")
    p_collect.add_argument(
        "--host", default=None, help="Override hostname (default: system hostname)"
    )
    p_collect.add_argument("--date", default=None, help="Override ISO date YYYY-MM-DD")
    p_collect.add_argument(
        "--inode-pct", default=None, help="Override inode percentage (useful on Windows)"
    )
    p_collect.add_argument(
        "--db", default="voluguard.db", help="SQLite DB path (empty string to skip)"
    )
    p_collect.add_argument(
        "--csv", type=Path, default=None, help="Optional CSV file to append snapshot"
    )
    p_collect.add_argument("--format", choices=["text", "json"], default="text")
    p_collect.set_defaults(func=_cmd_collect)

    p_check = sub.add_parser(
        "check", help="Evaluate unseen snapshots incrementally using SQLite state."
    )
    p_check.add_argument("--rules", type=Path, required=True, help="Path to alert rules JSON file")
    p_check.add_argument("--db", default="voluguard.db", help="SQLite DB path")
    p_check.add_argument(
        "--csv", type=Path, default=None, help="Optional CSV to ingest before checking"
    )
    p_check.add_argument("--format", choices=["text", "json"], default="text")
    p_check.add_argument(
        "--webhook-url", default=None, help="Optional Slack/Discord/JSON webhook URL"
    )
    p_check.add_argument(
        "--webhook-type", choices=["auto", "slack", "discord", "json"], default="auto"
    )
    p_check.set_defaults(func=_cmd_check)

    p_val = sub.add_parser("validate", help="Validate rules JSON schema and host patterns.")
    p_val.add_argument("rules_json", type=Path, help="Path to alert rules JSON file")
    p_val.add_argument("--format", choices=["text", "json"], default="text")
    p_val.set_defaults(func=_cmd_validate)

    p_serve = sub.add_parser("serve", help="Run the FastAPI service and dashboard UI.")
    p_serve.add_argument("--db", default="voluguard.db", help="SQLite DB path")
    p_serve.add_argument("--rules", type=Path, default=None, help="Optional rules JSON to seed DB")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")
    p_serve.add_argument(
        "--collect-interval",
        type=int,
        default=0,
        help="Auto-collect host telemetry every N seconds (0 disables)",
    )
    p_serve.add_argument(
        "--collect-path",
        default=".",
        help="Filesystem path to sample when auto-collecting (default: .)",
    )
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Backwards-compatible invocation: `voluguard usage.csv rules.json` -> `evaluate`
    if raw_argv and raw_argv[0] not in _SUBCOMMANDS and not raw_argv[0].startswith("-"):
        raw_argv = ["evaluate", *raw_argv]

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    try:
        return int(args.func(args))
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        json.JSONDecodeError,
        urllib.error.URLError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
