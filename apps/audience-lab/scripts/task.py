#!/usr/bin/env python3
"""Audience lab local task runner (pure Python 3.11+ stdlib)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

APP_ID = "audience-lab"
STATE_VERSION = "audience-lab.state/v1"
TABLES = ("customers", "orders", "refunds", "consent", "events")
TABLE_SET = frozenset(TABLES)
REGIONS = frozenset({"north", "south", "west"})
FILTER_REGIONS = frozenset({"north", "south", "west", "all"})
CHANNELS = frozenset({"email", "sms"})
STATUSES = frozenset({"paid", "cancelled", "pending"})
EXCL_KEYS = ("not_joined", "region_mismatch", "missing_consent", "opted_out", "below_minimum_spend")
EXCL_SET = frozenset(EXCL_KEYS)

TABLE_KEYS = {
    "customers": frozenset({"customer_id", "region", "joined_on"}),
    "orders": frozenset({"order_id", "customer_id", "ordered_on", "status", "total_cents"}),
    "refunds": frozenset({"order_id", "refunded_on", "amount_cents"}),
    "consent": frozenset({"event_id", "customer_id", "channel", "changed_on", "allowed"}),
    "events": frozenset({"event_id", "customer_id", "occurred_on", "kind"}),
}
SEL_KEYS = frozenset({"asOf", "channel", "region", "minimumCents"})
SEG_KEYS = frozenset({"name", "asOf", "selection", "memberIds", "memberCount", "exclusionReasons", "history"})
HIST_KEYS = frozenset({"asOf", "selection", "memberIds", "memberCount", "exclusionReasons", "addedIds", "removedIds"})
SNAP_FIELDS = ("asOf", "selection", "memberIds", "memberCount", "exclusionReasons")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CID_RE = re.compile(r"^C[0-9]{3,6}$")
OID_RE = re.compile(r"^O[0-9]{3,6}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,63}$")
INT_RE = re.compile(r"^[0-9]{1,12}$")

MAX_SQL, MAX_ROWS, MAX_STEPS, MAX_BYTES = 4000, 500, 500_000, 1_000_000
SAFE_FUNCS = frozenset({
    "abs", "avg", "coalesce", "count", "date", "dense_rank", "first_value",
    "group_concat", "ifnull", "iif", "instr", "julianday", "lag", "last_value",
    "lead", "length", "like", "lower", "ltrim", "max", "min", "nullif", "printf",
    "rank", "replace", "round", "row_number", "rtrim", "strftime", "substr",
    "substring", "sum", "total", "trim", "typeof", "upper",
})
ACTIONS = {
    "check": "check", f"{APP_ID}.check/v1": "check", "validate": "validate",
    "query": "query", f"{APP_ID}.query/v1": "query",
    "save-segment": "save-segment", f"{APP_ID}.save-segment/v1": "save-segment",
}
SCHEMA_SQL = """
CREATE TABLE customers (customer_id TEXT PRIMARY KEY, region TEXT NOT NULL, joined_on TEXT NOT NULL);
CREATE TABLE orders (order_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(customer_id),
  ordered_on TEXT NOT NULL, status TEXT NOT NULL, total_cents INTEGER NOT NULL);
CREATE TABLE refunds (order_id TEXT NOT NULL REFERENCES orders(order_id), refunded_on TEXT NOT NULL, amount_cents INTEGER NOT NULL);
CREATE TABLE consent (event_id INTEGER PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(customer_id),
  channel TEXT NOT NULL, changed_on TEXT NOT NULL, allowed INTEGER NOT NULL);
CREATE TABLE events (event_id INTEGER PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(customer_id),
  occurred_on TEXT NOT NULL, kind TEXT NOT NULL);
"""
SEGMENT_SQL = """
WITH lc AS (
  SELECT customer_id, allowed, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY changed_on DESC, event_id DESC) AS rn
  FROM consent WHERE channel = ? AND changed_on <= ?
), po AS (
  SELECT order_id, customer_id, total_cents FROM orders WHERE status = 'paid' AND ordered_on <= ?
), rf AS (
  SELECT r.order_id, SUM(r.amount_cents) AS amt FROM refunds r JOIN po ON po.order_id = r.order_id
  WHERE r.refunded_on <= ? GROUP BY r.order_id
), ns AS (
  SELECT po.customer_id, SUM(po.total_cents - COALESCE(rf.amt, 0)) AS net FROM po LEFT JOIN rf ON rf.order_id = po.order_id GROUP BY po.customer_id
)
SELECT c.customer_id, c.region, c.joined_on, lc.allowed, COALESCE(ns.net, 0)
FROM customers c LEFT JOIN lc ON lc.customer_id = c.customer_id AND lc.rn = 1
LEFT JOIN ns ON ns.customer_id = c.customer_id ORDER BY c.customer_id ASC
"""


class TaskError(Exception):
    pass


class JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise TaskError(f"Invalid command arguments: {message}")


def emit(payload: dict[str, Any], code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return code


def is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def ok_date(v: Any) -> bool:
    if not isinstance(v, str) or not DATE_RE.match(v):
        return False
    try:
        dt.date.fromisoformat(v)
        return True
    except ValueError:
        return False


def ok_seg(v: Any) -> bool:
    return isinstance(v, str) and v == v.strip() and bool(SEG_RE.match(v))


def safe_path(root: Path, *parts: str) -> Path:
    base = root.resolve()
    cand = base.joinpath(*parts)
    if cand.is_symlink():
        raise TaskError(f"Refusing symlink path: {'/'.join(parts)}")
    resolved = cand.resolve()
    if not resolved.is_relative_to(base):
        raise TaskError(f"Path escapes root: {'/'.join(parts)}")
    return resolved


def load_json(path: Path, label: str) -> dict[str, Any]:
    if not path.exists() or not path.is_file():
        raise TaskError(f"Missing file: {label}")
    if path.stat().st_size > MAX_BYTES:
        raise TaskError(f"File too large: {label}")
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TaskError(f"Invalid UTF-8 JSON in {label}: {type(exc).__name__}") from exc
    if not isinstance(obj, dict):
        raise TaskError(f"Expected JSON object in {label}")
    return obj


def atomic_write(root: Path, parts: tuple[str, ...], payload: dict[str, Any]) -> None:
    target = safe_path(root, *parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".data.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def validate_demo(data: dict[str, Any]) -> tuple[list[str], set[str]]:
    errs: list[str] = []
    if set(data) != TABLE_SET:
        return [f"data/demo.json must have exact keys: {', '.join(TABLES)}"], set()
    for t in TABLES:
        if not isinstance(data[t], list):
            return [f"data/demo.json '{t}' must be a list"], set()
        for i, r in enumerate(data[t]):
            if not isinstance(r, dict) or set(r) != TABLE_KEYS[t]:
                errs.append(f"{t}[{i}] invalid keys")
    if errs:
        return errs, set()

    cids: set[str] = set()
    for i, r in enumerate(data["customers"]):
        cid = r["customer_id"]
        if not isinstance(cid, str) or not CID_RE.match(cid) or cid in cids:
            errs.append(f"customers[{i}].customer_id invalid or duplicate")
        else:
            cids.add(cid)
        if r["region"] not in REGIONS or not ok_date(r["joined_on"]):
            errs.append(f"customers[{i}] invalid region or joined_on")

    otot: dict[str, int] = {}
    for i, r in enumerate(data["orders"]):
        oid, tot = r["order_id"], r["total_cents"]
        if not isinstance(oid, str) or not OID_RE.match(oid) or oid in otot:
            errs.append(f"orders[{i}].order_id invalid or duplicate")
        elif is_int(tot) and tot >= 0:
            otot[oid] = tot
        if r["customer_id"] not in cids or not ok_date(r["ordered_on"]) or r["status"] not in STATUSES or not is_int(tot) or tot < 0:
            errs.append(f"orders[{i}] invalid field")

    rsum: dict[str, int] = {}
    for i, r in enumerate(data["refunds"]):
        oid, amt = r["order_id"], r["amount_cents"]
        if oid not in otot or not ok_date(r["refunded_on"]) or not is_int(amt) or amt <= 0:
            errs.append(f"refunds[{i}] invalid field")
        else:
            rsum[oid] = rsum.get(oid, 0) + amt
    errs.extend(f"refunds for {o} exceed total_cents" for o, a in sorted(rsum.items()) if a > otot[o])

    ceids: set[int] = set()
    for i, r in enumerate(data["consent"]):
        eid = r["event_id"]
        if not is_int(eid) or eid <= 0 or eid in ceids:
            errs.append(f"consent[{i}].event_id invalid or duplicate")
        else:
            ceids.add(eid)
        if r["customer_id"] not in cids or r["channel"] not in CHANNELS or not ok_date(r["changed_on"]) or not is_int(r["allowed"]) or r["allowed"] not in (0, 1):
            errs.append(f"consent[{i}] invalid field")

    eeids: set[int] = set()
    for i, r in enumerate(data["events"]):
        eid = r["event_id"]
        if not is_int(eid) or eid <= 0 or eid in eeids:
            errs.append(f"events[{i}].event_id invalid or duplicate")
        else:
            eeids.add(eid)
        if r["customer_id"] not in cids or not ok_date(r["occurred_on"]) or not isinstance(r["kind"], str) or not KIND_RE.match(r["kind"]):
            errs.append(f"events[{i}] invalid field")
    return errs, cids


def build_db(demo: dict[str, Any]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    for tbl, cols in (
        ("customers", ("customer_id", "region", "joined_on")),
        ("orders", ("order_id", "customer_id", "ordered_on", "status", "total_cents")),
        ("refunds", ("order_id", "refunded_on", "amount_cents")),
        ("consent", ("event_id", "customer_id", "channel", "changed_on", "allowed")),
        ("events", ("event_id", "customer_id", "occurred_on", "kind")),
    ):
        marks = ",".join("?" * len(cols))
        conn.executemany(f"INSERT INTO {tbl} VALUES ({marks})", [tuple(r[c] for c in cols) for r in demo[tbl]])
    conn.commit()
    return conn


def compute_snapshot(conn: sqlite3.Connection, sel: dict[str, Any]) -> dict[str, Any]:
    as_of, ch, reg, min_c = sel["asOf"], sel["channel"], sel["region"], sel["minimumCents"]
    excl = {k: 0 for k in EXCL_KEYS}
    members: list[str] = []
    for cid, c_reg, joined, allowed, net in conn.execute(SEGMENT_SQL, (ch, as_of, as_of, as_of)):
        if joined > as_of:
            excl["not_joined"] += 1
        elif reg != "all" and c_reg != reg:
            excl["region_mismatch"] += 1
        elif allowed is None:
            excl["missing_consent"] += 1
        elif allowed == 0:
            excl["opted_out"] += 1
        elif net < min_c:
            excl["below_minimum_spend"] += 1
        else:
            members.append(cid)
    return {
        "asOf": as_of,
        "selection": {"asOf": as_of, "channel": ch, "region": reg, "minimumCents": min_c},
        "memberIds": members, "memberCount": len(members), "exclusionReasons": excl,
    }


def check_ids(val: Any, label: str, cids: set[str], errs: list[str]) -> bool:
    if not isinstance(val, list) or any(not isinstance(x, str) or not CID_RE.match(x) for x in val):
        errs.append(f"{label} invalid customer ID list")
        return False
    if val != sorted(set(val)) or any(x not in cids for x in val):
        errs.append(f"{label} must be sorted unique known IDs")
        return False
    return True


def check_snap(obj: dict[str, Any], label: str, conn: sqlite3.Connection, cids: set[str], errs: list[str]) -> bool:
    sel, excl = obj["selection"], obj["exclusionReasons"]
    sel_ok = (isinstance(sel, dict) and set(sel) == SEL_KEYS and ok_date(sel["asOf"])
              and sel["channel"] in CHANNELS and sel["region"] in FILTER_REGIONS
              and is_int(sel["minimumCents"]) and sel["minimumCents"] >= 0)
    if not sel_ok:
        errs.append(f"{label}.selection invalid")
    if not ok_date(obj["asOf"]) or (sel_ok and obj["asOf"] != sel["asOf"]):
        errs.append(f"{label}.asOf mismatch or invalid")
        sel_ok = False
    ids_ok = check_ids(obj["memberIds"], f"{label}.memberIds", cids, errs)
    cnt_ok = is_int(obj["memberCount"]) and ids_ok and obj["memberCount"] == len(obj["memberIds"])
    if not cnt_ok:
        errs.append(f"{label}.memberCount mismatch or invalid")
    ex_ok = isinstance(excl, dict) and set(excl) == EXCL_SET and all(is_int(excl[k]) and excl[k] >= 0 for k in EXCL_KEYS)
    if not ex_ok:
        errs.append(f"{label}.exclusionReasons invalid")
    elif cnt_ok and obj["memberCount"] + sum(excl.values()) != len(cids):
        errs.append(f"{label} counts do not sum to customer count")
        ex_ok = False
    if sel_ok and ids_ok and cnt_ok and ex_ok:
        exp = compute_snapshot(conn, sel)
        if obj["memberIds"] != exp["memberIds"] or excl != exp["exclusionReasons"]:
            errs.append(f"Drift detected in {label}: does not match recomputation")
            return False
        return True
    return False


def validate_state(state: dict[str, Any], conn: sqlite3.Connection, cids: set[str]) -> list[str]:
    if set(state) != {"formatVersion", "segments"}:
        return ["state/data.json must have exact keys formatVersion, segments"]
    errs = [] if state["formatVersion"] == STATE_VERSION else [f"formatVersion must be {STATE_VERSION}"]
    segs = state["segments"]
    if not isinstance(segs, dict):
        return errs + ["state/data.json segments must be an object"]
    for key, seg in segs.items():
        p = f"segments[{key}]"
        if not ok_seg(key) or not isinstance(seg, dict) or set(seg) != SEG_KEYS or seg.get("name") != key:
            errs.append(f"{p} invalid structure or key mismatch")
            continue
        top_ok = check_snap(seg, p, conn, cids, errs)
        hist = seg["history"]
        if not isinstance(hist, list) or not hist:
            errs.append(f"{p}.history must be a non-empty list")
            continue
        prev: set[str] = set()
        last = None
        for i, h in enumerate(hist):
            hp = f"{p}.history[{i}]"
            if not isinstance(h, dict) or set(h) != HIST_KEYS:
                errs.append(f"{hp} invalid keys")
                continue
            h_ok = check_snap(h, hp, conn, cids, errs)
            a_ok = check_ids(h["addedIds"], f"{hp}.addedIds", cids, errs)
            r_ok = check_ids(h["removedIds"], f"{hp}.removedIds", cids, errs)
            if h_ok and a_ok and r_ok:
                cur = set(h["memberIds"])
                if h["addedIds"] != sorted(cur - prev) or h["removedIds"] != sorted(prev - cur):
                    errs.append(f"{hp} addedIds/removedIds mismatch")
                prev = cur
            last = h
        if last is not None and top_ok and any(seg[f] != last.get(f) for f in SNAP_FIELDS):
            errs.append(f"{p} does not match latest history entry")
    return errs


def load_verified(root: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None, sqlite3.Connection | None, list[str]]:
    try:
        demo = load_json(safe_path(root, "data", "demo.json"), "data/demo.json")
    except TaskError as exc:
        return None, None, None, [str(exc)]
    d_errs, cids = validate_demo(demo)
    if d_errs:
        return demo, None, None, d_errs
    conn = build_db(demo)
    try:
        state = load_json(safe_path(root, "state", "data.json"), "state/data.json")
    except TaskError as exc:
        return demo, None, conn, [str(exc)]
    return demo, state, conn, validate_state(state, conn, cids)


def coverage_findings(conn: sqlite3.Connection, state: dict[str, Any]) -> list[str]:
    q1 = lambda sql: conn.execute(sql).fetchone()
    counts = ", ".join(f"{t}={q1(f'SELECT COUNT(*) FROM {t}')[0]}" for t in TABLES)
    mj, xj = q1("SELECT MIN(joined_on), MAX(joined_on) FROM customers")
    mo, xo = q1("SELECT MIN(ordered_on), MAX(ordered_on) FROM orders")
    mc, xc = q1("SELECT MIN(changed_on), MAX(changed_on) FROM consent")
    me, xe = q1("SELECT MIN(occurred_on), MAX(occurred_on) FROM events")
    regs = ", ".join(f"{r}={n}" for r, n in conn.execute("SELECT region, COUNT(*) FROM customers GROUP BY region ORDER BY region"))
    stats = ", ".join(f"{s}={n}" for s, n in conn.execute("SELECT status, COUNT(*) FROM orders GROUP BY status ORDER BY status"))
    ties = q1("SELECT COUNT(*) FROM (SELECT 1 FROM consent GROUP BY customer_id, channel, changed_on HAVING COUNT(*)>1)")[0]
    miss_e, miss_s = q1(
        "SELECT (SELECT COUNT(*) FROM customers c WHERE NOT EXISTS (SELECT 1 FROM consent k WHERE k.customer_id=c.customer_id AND k.channel='email')),"
        "(SELECT COUNT(*) FROM customers c WHERE NOT EXISTS (SELECT 1 FROM consent k WHERE k.customer_id=c.customer_id AND k.channel='sms'))"
    )
    out = [
        f"Counts: {counts}",
        f"Date coverage: joins={mj}..{xj}, orders={mo}..{xo}, consent={mc}..{xc}, events={me}..{xe}",
        f"Regions: {regs or 'none'}; Order statuses: {stats or 'none'}",
        f"Consent edges: missing_email={miss_e}, missing_sms={miss_s}, same_day_ties={ties}",
    ]
    segs = state["segments"]
    if not segs:
        out.append("Saved segments: none yet.")
    for k in sorted(segs):
        s = segs[k]
        sel = s["selection"]
        out.append(f"Segment '{k}': asOf={s['asOf']}, channel={sel['channel']}, region={sel['region']}, minCents={sel['minimumCents']}, members={s['memberCount']}, history={len(s['history'])}")
    return out


def validate_sql(raw: Any) -> str:
    if not isinstance(raw, str):
        raise TaskError("Input 'sql' must be a string")
    sql = raw.strip()
    if not sql or len(sql) > MAX_SQL:
        raise TaskError(f"Input 'sql' must be 1-{MAX_SQL} characters")
    i, n, semis = 0, len(sql), []
    while i < n:
        ch, nxt = sql[i], sql[i + 1] if i + 1 < n else ""
        if (ch == "-" and nxt == "-") or (ch == "/" and nxt == "*"):
            raise TaskError("SQL comments are not permitted")
        if ch in ("'", '"', "`"):
            q, i, closed = ch, i + 1, False
            while i < n:
                if sql[i] == q:
                    if i + 1 < n and sql[i + 1] == q:
                        i += 2
                        continue
                    closed, i = True, i + 1
                    break
                i += 1
            if not closed:
                raise TaskError("Unterminated SQL literal or identifier")
            continue
        if ch == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                raise TaskError("Unterminated bracket identifier")
            i = end + 1
            continue
        if ch == ";":
            semis.append(i)
        i += 1
    if len(semis) > 1 or (len(semis) == 1 and semis[0] != len(sql) - 1):
        raise TaskError("Only a single SQL statement is permitted")
    if semis:
        sql = sql[: semis[0]].strip()
    m = re.match(r"^[A-Za-z]+", sql)
    if not m or m.group(0).upper() not in ("SELECT", "WITH"):
        raise TaskError("Only read-only SELECT or WITH queries are permitted")
    return sql


def authorizer(action: int, a1: str | None, a2: str | None, _db: str | None, _src: str | None) -> int:
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if isinstance(a1, str) and a1.lower() in TABLE_SET else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_OK if isinstance(a2, str) and a2.lower() in SAFE_FUNCS else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def handle_check(root: Path, inputs: dict[str, Any]) -> int:
    if inputs:
        raise TaskError("Action 'check' does not accept inputs")
    demo, state, conn, errs = load_verified(root)
    try:
        if errs or conn is None or state is None or demo is None:
            return emit({"verdict": "invalid", "summary": f"Check failed with {len(errs)} issue(s).", "findings": errs[:20]})
        cnt = len(state["segments"])
        verdict = "not_yet" if cnt == 0 else "passed"
        summary = (f"Synthetic data valid ({len(demo['customers'])} customers); no segments saved yet."
                   if cnt == 0 else f"Valid: {len(demo['customers'])} synthetic customers, {cnt} saved segment(s), no drift.")
        return emit({"verdict": verdict, "summary": summary, "findings": coverage_findings(conn, state)})
    finally:
        if conn is not None:
            conn.close()


def handle_validate(root: Path, inputs: dict[str, Any]) -> int:
    if inputs:
        raise TaskError("Action 'validate' does not accept inputs")
    demo, state, conn, errs = load_verified(root)
    try:
        if errs or conn is None or state is None or demo is None:
            return emit({"valid": False, "status": "invalid", "summary": f"Validation failed ({len(errs)} issue(s)).", "findings": errs[:20]}, 1)
        cnt = len(state["segments"])
        status = "empty" if cnt == 0 else "ok"
        note = "All saved segments match recomputation." if cnt else "state/data.json is a valid empty store."
        return emit({"valid": True, "status": status, "summary": f"Validation passed ({status}): {len(demo['customers'])} customers, {cnt} segment(s).", "findings": [note]})
    finally:
        if conn is not None:
            conn.close()


def handle_query(root: Path, inputs: dict[str, Any]) -> int:
    if set(inputs) != {"sql"}:
        raise TaskError("Action 'query' requires exact input key: sql")
    sql = validate_sql(inputs["sql"])
    demo = load_json(safe_path(root, "data", "demo.json"), "data/demo.json")
    d_errs, _ = validate_demo(demo)
    if d_errs:
        return emit({"error": "Invalid data/demo.json", "summary": f"Query blocked: {len(d_errs)} data issue(s).", "findings": d_errs[:10]}, 1)
    conn = build_db(demo)
    steps = [0]
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.set_progress_handler(lambda: 1 if (steps.__setitem__(0, steps[0] + 1) or steps[0]) > MAX_STEPS else 0, 1000)
        conn.set_authorizer(authorizer)
        cur = conn.execute(sql)
        cols = [d[0] for d in (cur.description or ())]
        fetched = cur.fetchmany(MAX_ROWS + 1)
        truncated = len(fetched) > MAX_ROWS
        rows = [[bytes(c).hex() if isinstance(c, (bytes, bytearray)) else c for c in r] for r in fetched[:MAX_ROWS]]
        findings = [f"Returned {len(rows)} row(s) across {len(cols)} column(s)."] + ([f"Truncated at {MAX_ROWS} rows."] if truncated else [])
        return emit({"columns": cols, "rows": rows, "rowCount": len(rows), "truncated": truncated,
                     "summary": f"Query returned {len(rows)} row(s)" + (" (truncated)." if truncated else "."), "findings": findings})
    except sqlite3.DatabaseError as exc:
        return emit({"error": str(exc), "summary": f"Read-only query rejected: {exc}",
                     "findings": ["Allowed tables: customers, orders, refunds, consent, events."]}, 1)
    finally:
        conn.close()


def handle_save_segment(root: Path, inputs: dict[str, Any]) -> int:
    req = {"name", "asOf", "channel", "region", "minimumCents"}
    if set(inputs) != req or not all(isinstance(inputs[k], str) for k in req):
        raise TaskError("Action 'save-segment' requires string inputs: name, asOf, channel, region, minimumCents")
    name, as_of, ch, reg, min_raw = (inputs[k] for k in ("name", "asOf", "channel", "region", "minimumCents"))
    if not ok_seg(name) or not ok_date(as_of) or ch not in CHANNELS or reg not in FILTER_REGIONS or not INT_RE.match(min_raw):
        raise TaskError("Invalid save-segment input format or value")
    sel = {"asOf": as_of, "channel": ch, "region": reg, "minimumCents": int(min_raw)}
    demo, state, conn, errs = load_verified(root)
    try:
        if errs or conn is None or state is None or demo is None:
            return emit({"error": "Invalid data or state", "summary": f"Save blocked: {len(errs)} issue(s).", "findings": errs[:20]}, 1)
        snap = compute_snapshot(conn, sel)
        segs, existing = state["segments"], state["segments"].get(name)
        if existing is not None and all(existing[f] == snap[f] for f in SNAP_FIELDS):
            return emit({
                "summary": f"Segment '{name}' unchanged ({snap['memberCount']} members as of {as_of}); no bytes written.",
                "findings": ["Matches saved snapshot; state/data.json untouched."],
                "segment": {"name": name, **snap}, "changed": False, "addedIds": [], "removedIds": [],
            })
        if existing is not None:
            prev, cur = set(existing["memberIds"]), set(snap["memberIds"])
            added, removed, hist = sorted(cur - prev), sorted(prev - cur), list(existing["history"])
        else:
            added, removed, hist = list(snap["memberIds"]), [], []
        hist.append({**snap, "addedIds": added, "removedIds": removed})
        updated = {**segs, name: {"name": name, **snap, "history": hist}}
        atomic_write(root, ("state", "data.json"), {"formatVersion": STATE_VERSION, "segments": {k: updated[k] for k in sorted(updated)}})
        verb, excl = ("Updated" if existing else "Saved"), snap["exclusionReasons"]
        return emit({
            "summary": f"{verb} segment '{name}' as of {as_of}: {snap['memberCount']} member(s) (+{len(added)}/-{len(removed)}).",
            "findings": [
                f"Members: {', '.join(snap['memberIds']) or 'none'}.",
                "Exclusions: " + ", ".join(f"{k}={excl[k]}" for k in EXCL_KEYS),
                f"Delta: added={len(added)}, removed={len(removed)}, history={len(hist)}.",
                "Synthetic snapshot only; not legal eligibility and never sends or activates.",
            ],
            "segment": {"name": name, **snap}, "changed": True, "addedIds": added, "removedIds": removed,
        })
    finally:
        if conn is not None:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = JsonParser(prog="task.py")
    parser.add_argument("--root", default=".")
    parser.add_argument("--action", required=True)
    parser.add_argument("--inputs", default="{}")
    try:
        args = parser.parse_args(argv)
        canonical = ACTIONS.get(args.action)
        if canonical is None:
            raise TaskError(f"Unknown action: {args.action}")
        try:
            inputs = json.loads(args.inputs)
        except json.JSONDecodeError as exc:
            raise TaskError(f"Malformed --inputs JSON: line {exc.lineno}") from exc
        if not isinstance(inputs, dict):
            raise TaskError("--inputs must be a JSON object")
        root = Path(args.root)
        if not root.exists() or not root.is_dir():
            raise TaskError("--root directory does not exist")
        handler = {"check": handle_check, "validate": handle_validate, "query": handle_query, "save-segment": handle_save_segment}[canonical]
        return handler(root, inputs)
    except TaskError as exc:
        return emit({"error": str(exc), "summary": str(exc), "findings": [str(exc)]}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
