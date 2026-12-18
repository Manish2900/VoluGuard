"""Core domain models for VoluGuard."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class Snapshot:
    """Point-in-time disk and inode usage snapshot for a single host."""

    date: dt.date
    host: str
    used_gb: Decimal
    total_gb: Decimal
    inode_pct: Decimal

    @property
    def disk_util_pct(self) -> Decimal | None:
        if self.total_gb <= 0:
            return None
        return (self.used_gb / self.total_gb) * Decimal(100)


@dataclass(frozen=True)
class Alert:
    """Alert emitted on a rule state transition."""

    date: dt.date
    rule_id: str
    host: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "date": self.date.isoformat(),
            "rule_id": self.rule_id,
            "host": self.host,
            "message": self.message,
        }


@dataclass
class RuleState:
    """Serializable per-(rule_id, host) evaluation state."""

    rule_id: str
    host: str
    rule_hash: str
    last_date: dt.date | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "host": self.host,
            "rule_hash": self.rule_hash,
            "last_date": self.last_date.isoformat() if self.last_date else None,
            "data": self.data,
        }
