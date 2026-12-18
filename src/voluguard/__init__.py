"""VoluGuard: Stateful disk and inode capacity monitoring engine."""

from voluguard.engine import (
    evaluate_alerts,
    evaluate_rule_incremental,
    format_alerts,
    format_alerts_json,
    load_rules,
    load_snapshots,
    match_hosts,
    run,
    validate_rules,
)
from voluguard.models import Alert, RuleState, Snapshot

__all__ = [
    "Alert",
    "RuleState",
    "Snapshot",
    "evaluate_alerts",
    "evaluate_rule_incremental",
    "format_alerts",
    "format_alerts_json",
    "load_rules",
    "load_snapshots",
    "match_hosts",
    "run",
    "validate_rules",
]
__version__ = "0.2.0"
