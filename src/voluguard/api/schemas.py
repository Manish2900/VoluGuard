"""Pydantic schemas for the VoluGuard FastAPI service."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from voluguard.engine import validate_rule


class SnapshotIn(BaseModel):
    """Single host telemetry snapshot payload."""

    date: dt.date
    host: str = Field(min_length=1, max_length=255)
    used_gb: Decimal = Field(ge=0)
    total_gb: Decimal = Field(ge=0)
    inode_pct: Decimal = Field(ge=0, le=100)

    @field_validator("host")
    @classmethod
    def _strip_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("host must be non-empty")
        return cleaned

    @field_validator("used_gb", "total_gb", "inode_pct")
    @classmethod
    def _must_be_finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("value must be finite")
        return value


class SnapshotBatchIn(BaseModel):
    """Batch snapshot ingestion wrapper."""

    snapshots: list[SnapshotIn] = Field(min_length=1)


class RuleIn(BaseModel):
    """Alert rule creation/update payload validated against engine rules."""

    model_config = ConfigDict(extra="allow")

    id: str = Field(min_length=1)
    host: str = Field(min_length=1)
    type: Literal["utilization_pct", "daily_growth_gb", "days_to_full", "inode_divergence"]
    threshold_pct: Decimal | None = None
    hysteresis_pct: Decimal | None = None
    min_delta_gb: Decimal | None = None
    streak_days: int | None = None
    lookback_days: int | None = None
    max_days_left: Decimal | None = None
    min_gap_pct: Decimal | None = None

    @model_validator(mode="after")
    def _check_rule_semantics(self) -> RuleIn:
        raw = self.model_dump(exclude_none=True, mode="json")
        validate_rule(raw)
        return self

    def to_rule_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True, mode="json")


class SnapshotPointOut(BaseModel):
    date: str
    used_gb: str
    total_gb: str
    utilization_pct: str | None
    inode_pct: str


class HostSummaryOut(BaseModel):
    host: str
    latest_date: str
    used_gb: str
    total_gb: str
    utilization_pct: str | None
    inode_pct: str
    inode_gap_pct: str | None = None
    recent_delta_gb: str | None = None
    days_to_full: str | None
    history: list[SnapshotPointOut]


class AlertOut(BaseModel):
    date: str
    rule_id: str
    host: str
    message: str
