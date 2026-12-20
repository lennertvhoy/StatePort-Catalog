# Audience lab — Agent Operator Manual

This repository is a self-contained, account-free customer data platform starter built on synthetic data only. It constructs an in-memory SQLite database from `data/demo.json` on each run and stores deterministic segment snapshots in `state/data.json`.

## Files

- `application.yaml` — StatePort application descriptor (JSON-formatted YAML).
- `actions.yaml` — Action manifest (`check`, `query`, `save-segment`).
- `scripts/task.py` — Pure Python 3.11+ stdlib runner (protected path; do not edit during normal operation).
- `data/demo.json` — Synthetic relational dataset with 5 tables: `customers`, `orders`, `refunds`, `consent`, `events`.
- `state/data.json` — Instance state storing saved segment snapshots and snapshot history.
- `tests/test_task.py` — Stdlib `unittest` suite using disposable temporary copies.

## CLI Contract

Always invoke from the workspace root with a single JSON object expected on stdout:

```bash
python3 scripts/task.py --root . --action check --inputs '{}'
python3 scripts/task.py --root . --action validate --inputs '{}'
python3 scripts/task.py --root . --action query --inputs '{"sql":"SELECT COUNT(*) AS n FROM customers"}'
python3 scripts/task.py --root . --action save-segment --inputs '{"name":"email-100","asOf":"2026-06-30","channel":"email","region":"all","minimumCents":"10000"}'
```

## Actions and Rules

1. **`check`** (read-only, no inputs): validates `data/demo.json` and `state/data.json`, recomputes every saved snapshot and history entry to detect drift, and reports coverage, counts, and saved segments. Returns verdict `not_yet` (valid empty state), `passed` (valid non-empty state), or `invalid` (malformed or drifted).
2. **`validate`** (read-only, no inputs): returns exit code `0` for valid empty or non-empty state, and exit code `1` for any malformed data, malformed state, or recomputation drift.
3. **`query`** (read-only, input `sql`): executes one `SELECT` or `WITH` query against the five demo tables using SQLite `query_only`, an authorizer allowlist, and a step limit. Comments, multiple statements, `PRAGMA`, `ATTACH`, mutations, system tables (`sqlite_master`), recursion, and unsafe functions are rejected. Output contains `columns`, `rows`, `rowCount`, `truncated`, `summary`, and `findings`.
4. **`save-segment`** (writes `state/data.json` atomically; inputs `name`, `asOf`, `channel`, `region`, `minimumCents` as strings):
   - Latest consent per `(customer_id, channel)` on or before `asOf`, tie-breaking same-day rows by highest `event_id`. Missing consent defaults to deny.
   - Net spend = sum of `paid` orders with `ordered_on <= asOf` minus sum of refunds on those orders with `refunded_on <= asOf`.
   - Exclusion reasons are evaluated in order: `not_joined`, `region_mismatch`, `missing_consent`, `opted_out`, `below_minimum_spend`.
   - Repeating an identical snapshot makes no file write (`"changed": false`). Saving a changed snapshot for the same segment name appends to `history` with `addedIds` and `removedIds`.
   - Never modify `data/demo.json` or `scripts/task.py`, and never treat synthetic eligibility as legal permission to message real people.

## Data Schema (`data/demo.json`)

- `customers(customer_id TEXT, region TEXT, joined_on TEXT)` — `region` in `north|south|west`.
- `orders(order_id TEXT, customer_id TEXT, ordered_on TEXT, status TEXT, total_cents INTEGER)` — `status` in `paid|cancelled|pending`.
- `refunds(order_id TEXT, refunded_on TEXT, amount_cents INTEGER)`.
- `consent(event_id INTEGER, customer_id TEXT, channel TEXT, changed_on TEXT, allowed INTEGER)` — `channel` in `email|sms`, `allowed` in `0|1`.
- `events(event_id INTEGER, customer_id TEXT, occurred_on TEXT, kind TEXT)`.

## Operating Workflow

1. Run `check` first to verify data integrity and see existing segments.
2. Explore edge cases with `query` (same-day consent ties, out-of-order `event_id` dates, partial/full refunds, pending/cancelled orders, late joiners).
3. Save explicit snapshots with `save-segment` (one `asOf` date per snapshot).
4. Run `validate` after any state change and review `addedIds`, `removedIds`, and `exclusionReasons`.
5. Run tests in isolation with `python3 -IB -m unittest discover -s tests`.
