"""Host disk and inode telemetry collector using the Python standard library."""

from __future__ import annotations

import csv
import datetime as dt
import os
import shutil
import socket
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from voluguard.models import Snapshot

_BYTES_PER_GIB = Decimal(1024**3)
_QUANT = Decimal("0.01")


def _to_gib(num_bytes: int) -> Decimal:
    return (Decimal(num_bytes) / _BYTES_PER_GIB).quantize(_QUANT, rounding=ROUND_HALF_UP)


def collect_inode_pct(
    path: str | Path,
    statvfs_fn: Callable[[str | Path], Any] | None = None,
) -> Decimal:
    """Return filesystem inode utilization percentage on POSIX platforms."""
    fn = statvfs_fn if statvfs_fn is not None else getattr(os, "statvfs", None)
    if fn is None:
        return Decimal("0.00")
    stat = fn(str(path))
    total_inodes = int(stat.f_files)
    free_inodes = int(stat.f_ffree)
    if total_inodes <= 0:
        return Decimal("0.00")
    used_inodes = max(0, total_inodes - free_inodes)
    return ((Decimal(used_inodes) / Decimal(total_inodes)) * Decimal(100)).quantize(
        _QUANT, rounding=ROUND_HALF_UP
    )


def collect_snapshot(
    path: str | Path = ".",
    host: str | None = None,
    snap_date: dt.date | None = None,
    inode_pct_override: Decimal | None = None,
    disk_usage_fn: Callable[[str | Path], Any] = shutil.disk_usage,
    statvfs_fn: Callable[[str | Path], Any] | None = None,
) -> Snapshot:
    """Collect a disk and inode Snapshot for the filesystem containing `path`."""
    resolved_host = (host or socket.gethostname()).strip()
    if not resolved_host:
        raise ValueError("Host name must be non-empty")

    usage = disk_usage_fn(path)
    total_gb = _to_gib(int(usage.total))
    used_gb = _to_gib(int(usage.used))

    if inode_pct_override is not None:
        inode_pct = inode_pct_override.quantize(_QUANT, rounding=ROUND_HALF_UP)
    else:
        inode_pct = collect_inode_pct(path, statvfs_fn=statvfs_fn)

    return Snapshot(
        date=snap_date or dt.date.today(),
        host=resolved_host,
        used_gb=used_gb,
        total_gb=total_gb,
        inode_pct=inode_pct,
    )


def append_snapshot_csv(csv_path: Path, snap: Snapshot) -> None:
    """Append a Snapshot row to a CSV file, writing header if new or empty."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if needs_header:
            writer.writerow(["date", "host", "used_gb", "total_gb", "inode_pct"])
        writer.writerow([
            snap.date.isoformat(),
            snap.host,
            str(snap.used_gb),
            str(snap.total_gb),
            str(snap.inode_pct),
        ])
