"""FastAPI application factory and REST endpoints for VoluGuard."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse

from voluguard.api.schemas import (
    AlertOut,
    HostSummaryOut,
    RuleIn,
    SnapshotBatchIn,
    SnapshotIn,
    SnapshotPointOut,
)
from voluguard.cli import run_incremental_check
from voluguard.collector import collect_snapshot
from voluguard.engine import estimate_days_to_full, load_rules, validate_rules
from voluguard.models import Snapshot
from voluguard.storage import VoluGuardStore

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "dashboard.html"
_QUANT = Decimal("0.01")


def _fmt_pct(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return str(value.quantize(_QUANT, rounding=ROUND_HALF_UP))


def _fmt_days(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return str(value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _collect_and_check(
    store: VoluGuardStore,
    path: str = ".",
    host: str | None = None,
) -> tuple[Snapshot, list[dict[str, str]]]:
    snap = collect_snapshot(path=path, host=host)
    store.upsert_snapshots([snap])
    rules = store.get_rules()
    triggered = run_incremental_check(store, rules) if rules else []
    return snap, [a.to_dict() for a in triggered]


def create_app(
    db_path: str | Path = "voluguard.db",
    rules_path: str | Path | None = None,
    collect_interval_seconds: int = 0,
    collect_path: str = ".",
) -> FastAPI:
    """Create a configured VoluGuard FastAPI application."""
    store = VoluGuardStore(db_path)

    if rules_path is not None:
        rpath = Path(rules_path)
        if rpath.exists():
            loaded = validate_rules(load_rules(rpath))
            store.upsert_rules(loaded)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if collect_interval_seconds > 0:
            _collect_and_check(store, path=collect_path)

            async def _collector_loop() -> None:
                while True:
                    await asyncio.sleep(collect_interval_seconds)
                    _collect_and_check(store, path=collect_path)

            task = asyncio.create_task(_collector_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            store.close()

    app = FastAPI(
        title="VoluGuard API",
        version="0.2.0",
        description="Stateful disk and inode capacity monitoring service.",
        lifespan=lifespan,
    )
    app.state.store = store

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> HTMLResponse:
        html = _TEMPLATE_PATH.read_text(encoding="utf-8")
        return HTMLResponse(content=html)

    @app.post("/api/v1/collect", status_code=status.HTTP_201_CREATED, tags=["telemetry"])
    def collect_local_snapshot(
        request: Request,
        path: str | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        db: VoluGuardStore = request.app.state.store
        snap, alerts_triggered = _collect_and_check(
            db, path=path or collect_path, host=host
        )
        return {
            "snapshot": {
                "date": snap.date.isoformat(),
                "host": snap.host,
                "used_gb": str(snap.used_gb),
                "total_gb": str(snap.total_gb),
                "inode_pct": str(snap.inode_pct),
            },
            "alerts_triggered": alerts_triggered,
        }

    @app.post("/api/v1/snapshots", status_code=status.HTTP_201_CREATED, tags=["telemetry"])
    def ingest_snapshots(
        payload: SnapshotIn | list[SnapshotIn] | SnapshotBatchIn,
        request: Request,
    ) -> dict[str, Any]:
        db: VoluGuardStore = request.app.state.store
        if isinstance(payload, SnapshotBatchIn):
            items = payload.snapshots
        elif isinstance(payload, list):
            items = payload
        else:
            items = [payload]

        if not items:
            raise HTTPException(status_code=422, detail="At least one snapshot is required")

        snaps = [
            Snapshot(
                date=item.date,
                host=item.host,
                used_gb=item.used_gb,
                total_gb=item.total_gb,
                inode_pct=item.inode_pct,
            )
            for item in items
        ]
        ingested = db.upsert_snapshots(snaps)
        rules = db.get_rules()
        triggered = run_incremental_check(db, rules) if rules else []
        return {
            "ingested": ingested,
            "alerts_triggered": [a.to_dict() for a in triggered],
        }

    @app.post("/api/v1/check", tags=["alerts"])
    def run_capacity_engine(request: Request) -> dict[str, Any]:
        db: VoluGuardStore = request.app.state.store
        rules = db.get_rules()
        triggered = run_incremental_check(db, rules) if rules else []
        return {
            "checked_rules": len(rules),
            "alerts_triggered": [a.to_dict() for a in triggered],
        }

    @app.get("/api/v1/hosts", response_model=list[HostSummaryOut], tags=["telemetry"])
    def list_hosts(request: Request) -> list[HostSummaryOut]:
        db: VoluGuardStore = request.app.state.store
        by_host = db.get_snapshots()
        summaries: list[HostSummaryOut] = []

        for host, snaps in by_host.items():
            if not snaps:
                continue
            latest = snaps[-1]
            dtf = estimate_days_to_full(snaps, lookback_days=4)
            latest_util = latest.disk_util_pct
            inode_gap = (
                latest.inode_pct - latest_util if latest_util is not None else None
            )
            recent_delta: Decimal | None = None
            if len(snaps) >= 2 and (latest.date - snaps[-2].date).days == 1:
                recent_delta = latest.used_gb - snaps[-2].used_gb
            history = [
                SnapshotPointOut(
                    date=s.date.isoformat(),
                    used_gb=str(s.used_gb),
                    total_gb=str(s.total_gb),
                    utilization_pct=_fmt_pct(s.disk_util_pct),
                    inode_pct=str(s.inode_pct),
                )
                for s in snaps[-30:]
            ]
            summaries.append(
                HostSummaryOut(
                    host=host,
                    latest_date=latest.date.isoformat(),
                    used_gb=str(latest.used_gb),
                    total_gb=str(latest.total_gb),
                    utilization_pct=_fmt_pct(latest_util),
                    inode_pct=str(latest.inode_pct),
                    inode_gap_pct=_fmt_pct(inode_gap),
                    recent_delta_gb=_fmt_pct(recent_delta),
                    days_to_full=_fmt_days(dtf),
                    history=history,
                )
            )
        return summaries

    @app.get("/api/v1/alerts", response_model=list[AlertOut], tags=["alerts"])
    def list_alerts(
        request: Request,
        host: str | None = None,
        rule_id: str | None = None,
        since: dt.date | None = None,
        until: dt.date | None = None,
    ) -> list[AlertOut]:
        db: VoluGuardStore = request.app.state.store
        alerts = db.get_alerts(host=host, rule_id=rule_id, since=since, until=until)
        return [
            AlertOut(
                date=a.date.isoformat(),
                rule_id=a.rule_id,
                host=a.host,
                message=a.message,
            )
            for a in alerts
        ]

    @app.get("/api/v1/rules", tags=["rules"])
    def list_rules(request: Request) -> list[dict[str, Any]]:
        db: VoluGuardStore = request.app.state.store
        return db.get_rules()

    @app.post("/api/v1/rules", status_code=status.HTTP_201_CREATED, tags=["rules"])
    def upsert_rules_endpoint(
        payload: RuleIn | list[RuleIn],
        request: Request,
    ) -> dict[str, Any]:
        db: VoluGuardStore = request.app.state.store
        items = payload if isinstance(payload, list) else [payload]
        if not items:
            raise HTTPException(status_code=422, detail="At least one rule is required")

        rule_dicts = [item.to_rule_dict() for item in items]
        existing = {str(r["id"]).strip(): r for r in db.get_rules()}
        for r in rule_dicts:
            existing[str(r["id"]).strip()] = r
        try:
            validate_rules(list(existing.values()))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        saved = db.upsert_rules(rule_dicts)
        triggered = run_incremental_check(db, rule_dicts)
        return {
            "saved": saved,
            "rules": rule_dicts,
            "alerts_triggered": [a.to_dict() for a in triggered],
        }

    @app.delete("/api/v1/rules/{rule_id}", tags=["rules"])
    def remove_rule(rule_id: str, request: Request) -> dict[str, Any]:
        db: VoluGuardStore = request.app.state.store
        deleted = db.delete_rule(rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id!r} not found")
        return {"deleted": rule_id}

    return app
