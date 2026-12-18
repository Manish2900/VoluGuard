#!/usr/bin/env python3
"""Backwards-compatible CLI shim and re-exports for Server Disk Capacity Monitor."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from voluguard.cli import main  # noqa: E402
from voluguard.engine import (  # noqa: E402
    evaluate_alerts,
    format_alerts,
    load_rules,
    load_snapshots,
    run,
)
from voluguard.models import Alert, Snapshot  # noqa: E402

__all__ = [
    "Alert",
    "Snapshot",
    "evaluate_alerts",
    "format_alerts",
    "load_rules",
    "load_snapshots",
    "main",
    "run",
]


if __name__ == "__main__":
    raise SystemExit(main())
