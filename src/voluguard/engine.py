"""Pure Decimal rule evaluation engine, CSV parser, and rule validator."""

from __future__ import annotations

import csv
import datetime as dt
import fnmatch
import hashlib
import json
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from voluguard.models import Alert, RuleState, Snapshot


def parse_decimal(value: str, field: str, row_num: int) -> Decimal:
    """Parse a finite Decimal from a CSV cell."""
    try:
        d = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"Row {row_num}: invalid decimal for {field!r}: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Row {row_num}: non-finite decimal for {field!r}: {value!r}")
    return d


def _rule_decimal(rule: dict[str, Any], key: str, default: Decimal | None = None) -> Decimal:
    if key not in rule or rule[key] is None:
        if default is not None:
            return default
        raise KeyError(key)
    raw = rule[key]
    if isinstance(raw, bool):
        raise ValueError(f"Rule {rule.get('id')!r}: invalid decimal for {key!r}: {raw!r}")
    try:
        d = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError(f"Rule {rule.get('id')!r}: invalid decimal for {key!r}: {raw!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Rule {rule.get('id')!r}: non-finite decimal for {key!r}: {raw!r}")
    return d


def _rule_positive_int(rule: dict[str, Any], key: str) -> int:
    if key not in rule:
        raise KeyError(key)
    raw = rule[key]
    if isinstance(raw, bool):
        raise ValueError(f"Rule {rule.get('id')!r}: {key} must be a positive integer, got {raw!r}")
    if isinstance(raw, float) and not raw.is_integer():
        raise ValueError(f"Rule {rule.get('id')!r}: {key} must be an integer, got {raw!r}")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Rule {rule.get('id')!r}: {key} must be a positive integer, got {raw!r}"
        ) from exc
    if isinstance(raw, str) and str(val) != raw.strip():
        raise ValueError(f"Rule {rule.get('id')!r}: {key} must be an integer, got {raw!r}")
    if val <= 0:
        raise ValueError(f"Rule {rule.get('id')!r}: {key} must be positive, got {val}")
    return val


def format_num(value: Decimal | int | float) -> str:
    """Format numbers without trailing '.0' for whole integers."""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    if d == d.to_integral_value():
        return str(int(d))
    return format(d, "f").rstrip("0").rstrip(".")


def rule_id_sort_key(rule_id: str) -> tuple[int, int | str, str]:
    """Sort pure ASCII digit IDs numerically before non-numeric IDs."""
    if rule_id.isascii() and rule_id.isdigit():
        return (0, int(rule_id), rule_id)
    return (1, rule_id, rule_id)


def compute_rule_hash(rule: dict[str, Any]) -> str:
    """Compute a deterministic hash of a rule's configuration."""
    canonical = json.dumps(rule, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def match_hosts(host_pattern: str, hosts: Iterable[str]) -> list[str]:
    """Return sorted host names matching a glob pattern (case-sensitive)."""
    pattern = host_pattern.strip()
    return sorted(h for h in hosts if fnmatch.fnmatchcase(h, pattern))


def load_snapshots(csv_path: Path) -> dict[str, list[Snapshot]]:
    """Load CSV snapshots grouped by host and sorted chronologically."""
    per_host: dict[str, dict[dt.date, Snapshot]] = {}

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header: list[str] | None = None
        header_idx: dict[str, int] = {}

        for row_num, raw_row in enumerate(reader, start=1):
            cleaned = [cell.strip() for cell in raw_row]
            if not any(cleaned):
                continue

            if header is None:
                header = cleaned
                required = {"date", "host", "used_gb", "total_gb", "inode_pct"}
                header_idx = {name: idx for idx, name in enumerate(header)}
                missing = required - set(header_idx)
                if missing:
                    raise ValueError(f"CSV missing required columns: {sorted(missing)}")
                continue

            if len(cleaned) < len(header):
                raise ValueError(
                    f"Row {row_num}: expected {len(header)} columns, got {len(cleaned)}"
                )

            date_str = cleaned[header_idx["date"]]
            host = cleaned[header_idx["host"]]
            if not host:
                raise ValueError(f"Row {row_num}: empty host")

            try:
                snap_date = dt.date.fromisoformat(date_str)
            except ValueError as exc:
                raise ValueError(f"Row {row_num}: invalid ISO date {date_str!r}") from exc

            used_gb = parse_decimal(cleaned[header_idx["used_gb"]], "used_gb", row_num)
            total_gb = parse_decimal(cleaned[header_idx["total_gb"]], "total_gb", row_num)
            inode_pct = parse_decimal(cleaned[header_idx["inode_pct"]], "inode_pct", row_num)

            snap = Snapshot(
                date=snap_date,
                host=host,
                used_gb=used_gb,
                total_gb=total_gb,
                inode_pct=inode_pct,
            )
            # Deduplicate (date, host) by keeping the latest row encountered.
            per_host.setdefault(host, {})[snap_date] = snap

    return {
        host: [dates[d] for d in sorted(dates)]
        for host, dates in per_host.items()
    }


def load_rules(rules_path: Path) -> list[dict[str, Any]]:
    """Load and structurally validate rules from a JSON file."""
    with rules_path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError("Rules JSON must be a list of rule objects")
    return data


def validate_rule(rule: Any, index: int = 0) -> dict[str, Any]:
    """Validate a single rule dictionary and return it if valid."""
    if not isinstance(rule, dict):
        raise ValueError(f"Rule at index {index} must be a JSON object")

    raw_id = rule.get("id")
    if raw_id is None or not str(raw_id).strip():
        raise ValueError(f"Rule at index {index}: missing non-empty 'id'")
    rule_id = str(raw_id).strip()

    raw_host = rule.get("host")
    if raw_host is None or not str(raw_host).strip():
        raise ValueError(f"Rule {rule_id!r}: missing non-empty 'host' pattern")

    rule_type = rule.get("type")
    if rule_type not in _RULE_VALIDATORS:
        raise ValueError(f"Rule {rule_id!r}: unknown rule type {rule_type!r}")

    _RULE_VALIDATORS[rule_type](rule, rule_id)
    return rule


def validate_rules(rules: Any) -> list[dict[str, Any]]:
    """Validate a list of rules, enforcing unique rule IDs and schema constraints."""
    if not isinstance(rules, list):
        raise ValueError("Rules JSON must be a list of rule objects")

    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules):
        checked = validate_rule(rule, index=idx)
        rule_id = str(checked["id"]).strip()
        if rule_id in seen_ids:
            raise ValueError(f"Duplicate rule id: {rule_id!r}")
        seen_ids.add(rule_id)
        validated.append(checked)
    return validated


def _validate_utilization(rule: dict[str, Any], rule_id: str) -> None:
    threshold = _rule_decimal(rule, "threshold_pct")
    if threshold < 0:
        raise ValueError(f"Rule {rule_id!r}: threshold_pct must be non-negative, got {threshold}")
    hysteresis = _rule_decimal(rule, "hysteresis_pct", default=Decimal(0))
    if hysteresis < 0:
        raise ValueError(f"Rule {rule_id!r}: hysteresis_pct must be non-negative, got {hysteresis}")


def _validate_daily_growth(rule: dict[str, Any], rule_id: str) -> None:
    _rule_decimal(rule, "min_delta_gb")
    _rule_positive_int(rule, "streak_days")


def _validate_days_to_full(rule: dict[str, Any], rule_id: str) -> None:
    _rule_positive_int(rule, "lookback_days")
    max_days = _rule_decimal(rule, "max_days_left")
    if max_days < 0:
        raise ValueError(f"Rule {rule_id!r}: max_days_left must be non-negative, got {max_days}")


def _validate_inode_divergence(rule: dict[str, Any], rule_id: str) -> None:
    min_gap = _rule_decimal(rule, "min_gap_pct")
    if min_gap < 0:
        raise ValueError(f"Rule {rule_id!r}: min_gap_pct must be non-negative, got {min_gap}")


_RULE_VALIDATORS = {
    "utilization_pct": _validate_utilization,
    "daily_growth_gb": _validate_daily_growth,
    "days_to_full": _validate_days_to_full,
    "inode_divergence": _validate_inode_divergence,
}


def _eval_utilization_incremental(
    rule: dict[str, Any],
    host: str,
    snapshots: list[Snapshot],
    data: dict[str, Any],
) -> tuple[list[Alert], dict[str, Any]]:
    rule_id = str(rule["id"]).strip()
    threshold = _rule_decimal(rule, "threshold_pct")
    hysteresis = _rule_decimal(rule, "hysteresis_pct", default=Decimal(0))
    if hysteresis < 0:
        raise ValueError(f"Rule {rule_id}: hysteresis_pct must be non-negative, got {hysteresis}")
    reset_below = threshold - hysteresis

    suppressed = bool(data.get("suppressed", False))
    alerts: list[Alert] = []
    label = f"utilization_pct >= {format_num(threshold)}%"

    for snap in snapshots:
        if snap.total_gb <= 0:
            continue
        scaled_used = snap.used_gb * Decimal(100)
        if suppressed:
            # Strict '<' check via exact cross-multiplication avoids division rounding drift.
            if scaled_used < reset_below * snap.total_gb:
                suppressed = False
        else:
            if scaled_used >= threshold * snap.total_gb:
                alerts.append(Alert(snap.date, rule_id, host, label))
                suppressed = True

    return alerts, {"suppressed": suppressed}


def _eval_daily_growth_incremental(
    rule: dict[str, Any],
    host: str,
    snapshots: list[Snapshot],
    data: dict[str, Any],
) -> tuple[list[Alert], dict[str, Any]]:
    rule_id = str(rule["id"]).strip()
    min_delta = _rule_decimal(rule, "min_delta_gb")
    streak_days = _rule_positive_int(rule, "streak_days")

    prev_date = dt.date.fromisoformat(data["prev_date"]) if data.get("prev_date") else None
    prev_used = Decimal(data["prev_used_gb"]) if data.get("prev_used_gb") is not None else None
    streak = int(data.get("streak", 0))
    was_active = bool(data.get("was_active", False))

    alerts: list[Alert] = []
    label = f"daily_growth_gb >= {format_num(min_delta)}GB ({streak_days}d)"

    for snap in snapshots:
        if snap.total_gb <= 0:
            prev_date = None
            prev_used = None
            streak = 0
            was_active = False
            continue

        if prev_date is None or prev_used is None or (snap.date - prev_date).days != 1:
            # Missing calendar day or initial baseline breaks consecutive-day growth streaks.
            prev_date = snap.date
            prev_used = snap.used_gb
            streak = 0
            was_active = False
            continue

        delta = snap.used_gb - prev_used
        streak = streak + 1 if delta >= min_delta else 0
        is_active = streak >= streak_days
        if is_active and not was_active:
            alerts.append(Alert(snap.date, rule_id, host, label))
        was_active = is_active
        prev_date = snap.date
        prev_used = snap.used_gb

    new_data = {
        "prev_date": prev_date.isoformat() if prev_date else None,
        "prev_used_gb": str(prev_used) if prev_used is not None else None,
        "streak": streak,
        "was_active": was_active,
    }
    return alerts, new_data


def _eval_days_to_full_incremental(
    rule: dict[str, Any],
    host: str,
    snapshots: list[Snapshot],
    data: dict[str, Any],
) -> tuple[list[Alert], dict[str, Any]]:
    rule_id = str(rule["id"]).strip()
    lookback_days = _rule_positive_int(rule, "lookback_days")
    max_days_left = _rule_decimal(rule, "max_days_left")

    prev_date = dt.date.fromisoformat(data["prev_date"]) if data.get("prev_date") else None
    prev_used = Decimal(data["prev_used_gb"]) if data.get("prev_used_gb") is not None else None
    deltas: list[Decimal] = [Decimal(x) for x in data.get("deltas", [])][-lookback_days:]
    was_active = bool(data.get("was_active", False))

    alerts: list[Alert] = []
    label = f"days_to_full <= {format_num(max_days_left)}d ({lookback_days}d)"

    for snap in snapshots:
        if snap.total_gb <= 0:
            prev_date = None
            prev_used = None
            deltas = []
            was_active = False
            continue

        if prev_date is None or prev_used is None or (snap.date - prev_date).days != 1:
            # Missing calendar day invalidates consecutive daily growth lookback window.
            prev_date = snap.date
            prev_used = snap.used_gb
            deltas = []
            was_active = False
            continue

        deltas.append(snap.used_gb - prev_used)
        if len(deltas) > lookback_days:
            deltas = deltas[-lookback_days:]
        prev_date = snap.date
        prev_used = snap.used_gb

        if len(deltas) < lookback_days:
            continue

        total_growth = sum(deltas, Decimal(0))
        if total_growth > 0:
            remaining = snap.total_gb - snap.used_gb
            # Cross-multiply so repeating-decimal averages (e.g. /3) stay exact at boundaries.
            is_active = (remaining * Decimal(lookback_days)) <= (max_days_left * total_growth)
        else:
            is_active = False

        if is_active and not was_active:
            alerts.append(Alert(snap.date, rule_id, host, label))
        was_active = is_active

    new_data = {
        "prev_date": prev_date.isoformat() if prev_date else None,
        "prev_used_gb": str(prev_used) if prev_used is not None else None,
        "deltas": [str(d) for d in deltas[-lookback_days:]],
        "was_active": was_active,
    }
    return alerts, new_data


def _eval_inode_divergence_incremental(
    rule: dict[str, Any],
    host: str,
    snapshots: list[Snapshot],
    data: dict[str, Any],
) -> tuple[list[Alert], dict[str, Any]]:
    rule_id = str(rule["id"]).strip()
    min_gap = _rule_decimal(rule, "min_gap_pct")

    prev_date = dt.date.fromisoformat(data["prev_date"]) if data.get("prev_date") else None
    prev_below = bool(data.get("prev_below", False))

    alerts: list[Alert] = []
    label = f"inode_divergence >= {format_num(min_gap)}%"

    for snap in snapshots:
        if snap.total_gb <= 0:
            prev_date = None
            prev_below = False
            continue

        # Must be strictly below min_gap_pct on the immediately preceding calendar day.
        effective_prev_below = (
            prev_below if (prev_date is not None and (snap.date - prev_date).days == 1) else False
        )
        is_divergent = (snap.inode_pct - min_gap) * snap.total_gb >= snap.used_gb * Decimal(100)
        if is_divergent and effective_prev_below:
            alerts.append(Alert(snap.date, rule_id, host, label))
        prev_below = not is_divergent
        prev_date = snap.date

    new_data = {
        "prev_date": prev_date.isoformat() if prev_date else None,
        "prev_below": prev_below,
    }
    return alerts, new_data


_EVALUATORS = {
    "utilization_pct": _eval_utilization_incremental,
    "daily_growth_gb": _eval_daily_growth_incremental,
    "days_to_full": _eval_days_to_full_incremental,
    "inode_divergence": _eval_inode_divergence_incremental,
}


def evaluate_rule_incremental(
    rule: dict[str, Any],
    host: str,
    snapshots: list[Snapshot],
    state: RuleState | None = None,
) -> tuple[list[Alert], RuleState]:
    """Evaluate snapshots incrementally for a single (rule, host) pair."""
    rule_type = rule.get("type")
    evaluator = _EVALUATORS.get(rule_type) if isinstance(rule_type, str) else None
    if evaluator is None:
        raise ValueError(f"Unknown rule type: {rule_type!r}")

    rule_id = str(rule["id"]).strip()
    rule_hash = compute_rule_hash(rule)

    if state is None or state.rule_hash != rule_hash:
        current_state = RuleState(rule_id=rule_id, host=host, rule_hash=rule_hash)
    else:
        current_state = RuleState(
            rule_id=rule_id,
            host=host,
            rule_hash=rule_hash,
            last_date=state.last_date,
            data=dict(state.data),
        )

    unseen = (
        [s for s in snapshots if s.date > current_state.last_date]
        if current_state.last_date is not None
        else snapshots
    )
    if not unseen:
        return [], current_state

    alerts, new_data = evaluator(rule, host, unseen, current_state.data)
    current_state.data = new_data
    current_state.last_date = unseen[-1].date
    return alerts, current_state


def evaluate_alerts(
    snapshots_by_host: dict[str, list[Snapshot]],
    rules: Iterable[dict[str, Any]],
) -> list[Alert]:
    """Evaluate all rules across matching hosts and return deterministically sorted alerts."""
    alerts: list[Alert] = []
    all_hosts = list(snapshots_by_host.keys())

    for rule in rules:
        rule_type = rule.get("type")
        if rule_type not in _EVALUATORS:
            raise ValueError(f"Unknown rule type: {rule_type!r}")
        host_pattern = str(rule["host"]).strip()
        matched_hosts = match_hosts(host_pattern, all_hosts)
        for host in matched_hosts:
            host_snapshots = snapshots_by_host.get(host, [])
            if not host_snapshots:
                continue
            host_alerts, _ = evaluate_rule_incremental(rule, host, host_snapshots)
            alerts.extend(host_alerts)

    alerts.sort(key=lambda a: (a.date, rule_id_sort_key(a.rule_id), a.host))
    return alerts


def estimate_days_to_full(
    snapshots: list[Snapshot],
    lookback_days: int = 4,
) -> Decimal | None:
    """Estimate days until disk full from consecutive trailing snapshots."""
    if lookback_days <= 0 or len(snapshots) < 2:
        return None

    deltas: list[Decimal] = []
    prev_date: dt.date | None = None
    prev_used: Decimal | None = None
    last_valid: Snapshot | None = None

    for snap in snapshots:
        if snap.total_gb <= 0:
            prev_date = None
            prev_used = None
            deltas = []
            last_valid = None
            continue
        if prev_date is None or prev_used is None or (snap.date - prev_date).days != 1:
            deltas = []
        else:
            deltas.append(snap.used_gb - prev_used)
            if len(deltas) > lookback_days:
                deltas = deltas[-lookback_days:]
        prev_date = snap.date
        prev_used = snap.used_gb
        last_valid = snap

    if last_valid is None or len(deltas) < lookback_days:
        return None
    total_growth = sum(deltas, Decimal(0))
    if total_growth <= 0:
        return None
    remaining = last_valid.total_gb - last_valid.used_gb
    if remaining <= 0:
        return Decimal(0)
    return (remaining * Decimal(lookback_days)) / total_growth


def format_alerts(alerts: Iterable[Alert]) -> list[str]:
    """Format alerts in the standard single-line CLI output format."""
    return [f"{a.date.isoformat()} {a.rule_id} {a.host} {a.message}" for a in alerts]


def format_alerts_json(alerts: Iterable[Alert]) -> str:
    """Serialize alerts as a formatted JSON array."""
    return json.dumps([a.to_dict() for a in alerts], indent=2)


def run(csv_path: Path, rules_path: Path) -> list[str]:
    """Load CSV snapshots and JSON rules, evaluate alerts, and format text lines."""
    snapshots_by_host = load_snapshots(csv_path)
    rules = load_rules(rules_path)
    alerts = evaluate_alerts(snapshots_by_host, rules)
    return format_alerts(alerts)
