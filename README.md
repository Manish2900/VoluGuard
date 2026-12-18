# VoluGuard

**Stateful disk and inode capacity monitoring engine with exact `Decimal` arithmetic, SQLite persistence, webhook alerting, and a FastAPI observability dashboard.**

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Core Dependencies](https://img.shields.io/badge/core%20dependencies-zero%20(stdlib)-brightgreen)
![FastAPI](https://img.shields.io/badge/API-FastAPI%20%2B%20SQLite-009688)
![Tests](https://img.shields.io/badge/tests-35%20passed%20(91%25%20cov)-success)

VoluGuard prevents silent storage outages caused by runaway disk growth or inode exhaustion (`No space left on device` while `df -h` still reports free blocks). Its core rule engine is written in pure Python standard library with exact `Decimal` cross-multiplication to eliminate floating-point boundary drift, and runs as a standalone CLI agent, an incremental cron checker, or a containerized FastAPI service.

---

## Key Features

- **Zero-Dependency Core & Collector:** Built on Python 3.10+ stdlib (`decimal`, `sqlite3`, `fnmatch`, `shutil`, `os.statvfs`, `urllib.request`) with no external runtime packages required for CLI evaluation, collection, or webhook delivery.
- **Exact `Decimal` Cross-Multiplication:** Rewrites threshold, lookback average, and hysteresis comparisons as exact integer/decimal cross-products to avoid IEEE-754 and repeating-decimal rounding traps.
- **Four Stateful Rule Types:** Supports `utilization_pct` (with hysteresis suppression), `daily_growth_gb` (consecutive-day streaks), `days_to_full` (moving-window runway projection), and `inode_divergence` (inode-vs-block gap detection).
- **Glob Host Matching:** Match fleets cleanly using `fnmatch` patterns (e.g., `db-prod-*`, `app-node-*`, `*`).
- **Incremental SQLite Persistence:** `voluguard check` tracks per-`(rule_id, host)` state across runs so scheduled cron jobs never duplicate alerts.
- **Webhook Integrations:** Auto-detects Slack, Discord, or generic JSON webhook payloads via `--webhook-url` or `VOLUGUARD_WEBHOOK_URL`.
- **FastAPI Service & Dashboard (`voluguard[api]`):** REST endpoints for snapshot ingestion, host runway summaries, rule CRUD, and a zero-CDN dark-mode observability UI.

---

## Architecture

```text
[Host Collector (stdlib)] ──▶ [SQLite State & History] ──▶ [Core Rule Engine (Decimal)]
                                                                   │
                                       ┌───────────────────────────┴───────────────────────────┐
                                       ▼                                                       ▼
                          [CLI Output / Webhooks]                                 [FastAPI + Dashboard]
```

### Project Layout

```text
├── src/voluguard/
│   ├── engine.py              # Pure stdlib CSV/rule loaders, validators, & Decimal state machines
│   ├── models.py              # Snapshot, Alert, and RuleState dataclasses
│   ├── collector.py           # Live disk (shutil.disk_usage) & POSIX inode (os.statvfs) collector
│   ├── storage.py             # SQLite persistence for snapshots, rules, rule states, & alert history
│   ├── webhooks.py            # Slack, Discord, and generic JSON webhook delivery (urllib.request)
│   ├── cli.py                 # Unified `voluguard` CLI entrypoint
│   └── api/
│       ├── app.py             # FastAPI service & background collector lifespan
│       ├── schemas.py         # Pydantic request/response contracts
│       └── templates/
│           └── dashboard.html # Single-page Disk & Inode Capacity Dashboard
├── tests/                     # API, engine, storage, and CLI test suites
├── scripts/benchmark.py       # Synthetic 100k-row throughput & memory benchmark
├── alerts.py                  # Backwards-compatible CLI & module re-export shim
├── rules.json                 # Sample alerting rules
├── disk_usage.csv             # Sample telemetry dataset
├── Dockerfile & docker-compose.yml
└── .github/workflows/ci.yml   # GitHub Actions CI (ruff, mypy, pytest on Python 3.10, 3.12, 3.14)
```

---

## Rule Semantics & State Machines

VoluGuard evaluates each rule independently per `(rule_id, matched_host)` pair, ordering alerts deterministically by `(date, rule_id, host)`:

1. **`utilization_pct`** — Fires once when `used_gb / total_gb * 100 >= threshold_pct`, then stays suppressed until utilization drops **strictly below** `threshold_pct - hysteresis_pct`.
2. **`daily_growth_gb`** — Fires on entry to a streak of `streak_days` consecutive calendar days with `used_gb - prev_used_gb >= min_delta_gb`.
3. **`days_to_full`** — Computes moving-window average daily growth over `lookback_days` consecutive days and fires on transition into `remaining_gb / avg_growth <= max_days_left` (ignoring `avg_growth <= 0`).
4. **`inode_divergence`** — Fires when `(inode_pct - disk_util_pct) >= min_gap_pct` **only if** the immediately preceding calendar day was strictly below `min_gap_pct` (never fires on Day 1 without a prior below-threshold baseline).

```mermaid
stateDiagram-v2
    [*] --> Clear
    Clear --> Suppressed : "util_pct >= threshold_pct (Emit Alert)"
    Suppressed --> Suppressed : "util_pct >= threshold_pct - hysteresis_pct"
    Suppressed --> Clear : "util_pct < threshold_pct - hysteresis_pct"
```

### Exact `Decimal` Cross-Multiplication

Standard binary floats (`57 / 100 * 100 == 56.99999999999999`) and naive repeating-decimal division (`40 / (40 / 3) == 3.000...001`) introduce boundary drift on strict `<` / `<=` checks. VoluGuard evaluates thresholds using exact cross-products:

- `utilization_pct` reset: `used_gb * 100 < (threshold_pct - hysteresis_pct) * total_gb`
- `days_to_full`: `remaining_gb * lookback_days <= max_days_left * sum(deltas)`
- `inode_divergence`: `(inode_pct - min_gap_pct) * total_gb >= used_gb * 100`

### Calendar-Day Gaps & Corrupt Telemetry

- **Missing calendar dates (`(curr.date - prev.date).days != 1`):** Break `daily_growth_gb` streaks, clear `days_to_full` lookback windows, and reset `inode_divergence` Day-1 state so multi-day gaps never masquerade as single-day jumps. `utilization_pct` retains hysteresis suppression across missing days.
- **Corrupt rows (`total_gb <= 0`):** Safely skipped by `utilization_pct` and cleanly reset prior state in `daily_growth_gb`, `days_to_full`, and `inode_divergence` so bad rows cannot bridge transitions.

---

## Configuration

### Rules (`rules.json`)

Rules are validated against strict schema and uniqueness rules (`voluguard validate rules.json`):

```json
[
  {"id": "1", "host": "db-prod-*", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
  {"id": "2", "host": "app-node-*", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 2},
  {"id": "3", "host": "db-prod-*", "type": "days_to_full", "lookback_days": 4, "max_days_left": 5},
  {"id": "4", "host": "*", "type": "inode_divergence", "min_gap_pct": 25}
]
```

### CSV Snapshot Format (`disk_usage.csv`)

Required headers (column order flexible; whitespace trimmed, blank lines skipped, `(date, host)` deduplicated by latest row):

```csv
date,host,used_gb,total_gb,inode_pct
2026-09-01,db-prod-01,740,1000,62.0
2026-09-01,app-node-02,310,500,78.5
```

### Environment Variables

| Variable | Description |
| :--- | :--- |
| `VOLUGUARD_WEBHOOK_URL` | Fallback Slack, Discord, or generic JSON webhook URL used when `--webhook-url` is not passed to `evaluate` or `check`. |

---

## Installation & CLI Quickstart

```bash
# Core CLI only (zero third-party runtime dependencies)
pip install -e .

# Full install with FastAPI service, dashboard, and dev tooling
pip install -e ".[api,dev]"
```

### CLI Commands

```bash
# 1. Evaluate a CSV snapshot file against JSON rules (text or JSON output)
voluguard evaluate disk_usage.csv rules.json
voluguard evaluate disk_usage.csv rules.json --format json

# Backwards-compatible legacy shim
python alerts.py disk_usage.csv rules.json

# 2. Validate rules schema and host patterns upfront
voluguard validate rules.json

# 3. Collect live disk & inode telemetry from the current host into SQLite / CSV
voluguard collect --path . --db voluguard.db --csv disk_usage.csv

# 4. Run incremental cron check (evaluates only unseen dates; never duplicates alerts)
voluguard check --rules rules.json --db voluguard.db --webhook-url https://hooks.slack.com/services/...

# 5. Launch FastAPI REST API + Dashboard UI (with optional periodic self-collection)
voluguard serve --db voluguard.db --rules rules.json --host 127.0.0.1 --port 8000 --collect-interval 3600
```

---

## REST API & Dashboard

Run `voluguard serve` and open `http://127.0.0.1:8000/` for the single-page observability dashboard:

- **Fleet Overview:** Aggregate disk utilization (`%` and `GB`), average inode usage, monitored host count with latest sample date, and earliest `days_to_full` ETA.
- **Host Health Cards:** Interactive per-host utilization gauges, `ETA` pills, GB used/total summaries, inode usage bars, and sample counts.
- **Disk vs. Inode Trend:** Inline SVG time-series chart comparing `Disk %` and `Inode %` over collected dates.
- **Alert Timeline & Rule Manager:** Host-filterable chronological alert feed plus inline rule creation (`POST /api/v1/rules`) and removal (`DELETE /api/v1/rules/{rule_id}`).

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Single-page Disk & Inode Capacity Dashboard |
| `GET` | `/health` | Service health check (`{"status": "ok"}`) |
| `POST` | `/api/v1/collect` | Collect a live disk & inode snapshot from the server host |
| `POST` | `/api/v1/snapshots` | Ingest a single snapshot or batch and evaluate rules incrementally |
| `POST` | `/api/v1/check` | Evaluate stored snapshots incrementally against configured rules |
| `GET` | `/api/v1/hosts` | Per-host utilization, inode usage, daily delta, inode gap, 30-day history, and `days_to_full` ETA |
| `GET` | `/api/v1/alerts` | Filterable alert history (`?host=&rule_id=&since=&until=`) |
| `GET` / `POST` | `/api/v1/rules` | List or create/update alerting rules with Pydantic + engine validation |
| `DELETE` | `/api/v1/rules/{rule_id}` | Remove a rule and its saved state |

Example snapshot ingestion:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/snapshots \
  -H "Content-Type: application/json" \
  -d '{"date": "2026-09-09", "host": "db-prod-01", "used_gb": "915", "total_gb": "1000", "inode_pct": "70.0"}'
```

---

## Docker

```bash
docker compose up --build
```

The container seeds rules from `rules.json`, enables hourly self-collection (`--collect-interval 3600 --collect-path /`), persists SQLite storage at `/data/voluguard.db`, and exposes the dashboard and API on `http://localhost:8000`. Set `VOLUGUARD_WEBHOOK_URL` in your environment before starting Compose to enable webhook delivery.

Trigger an immediate manual collection inside the running container:

```bash
docker compose exec voluguard voluguard collect --db /data/voluguard.db --path /
```

---

## Testing, Static Analysis & Benchmarks

Run the full quality suite locally:

```bash
pytest --cov=voluguard --cov-report=term-missing
ruff check src tests scripts
mypy src
python scripts/benchmark.py
```

Measured locally on Python 3.14.5:

- **Test Suite (`pytest --cov=voluguard`):** `35 passed` across unit, adversarial boundary, CLI, SQLite incremental state, and FastAPI tests (**91% total coverage** across `src/voluguard/`).
- **Static Analysis:** `ruff check src tests scripts` and `mypy src` pass with zero errors.
- **Load Benchmark (`python scripts/benchmark.py`):** Evaluated **100,000 rows across 500 hosts** (`4` glob rules, `4,449` alerts) in **2,743.14 ms** (**36,455 rows/s**, peak traced memory **1.27 MB**).
