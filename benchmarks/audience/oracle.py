#!/usr/bin/env python3
"""Independent stdlib-only oracle for the synthetic audience benchmark."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
import json
from pathlib import Path
import sys
from typing import Any


def _parse_date(value: str) -> date:
    return date.fromisoformat(value)


def _known_customers(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for row in data["customers"]:
        cid = row["customer_id"]
        result[cid] = row
    return result


def _latest_consent(
    data: dict[str, Any],
    known_ids: set[str],
    channel: str,
    cutoff: date,
) -> dict[str, int]:
    """Return customer_id -> latest allowed (0/1) for channel on or before cutoff."""
    best: dict[str, tuple[tuple[date, int], int]] = {}
    for row in data["consent"]:
        cid = row["customer_id"]
        if cid not in known_ids or row["channel"] != channel:
            continue
        changed_on = _parse_date(row["changed_on"])
        if changed_on > cutoff:
            continue
        key = (changed_on, int(row["event_id"]))
        prev = best.get(cid)
        if prev is None or key > prev[0]:
            best[cid] = (key, int(row["allowed"]))
    return {cid: allowed for cid, (_, allowed) in best.items()}


def _net_spend_by_customer(
    data: dict[str, Any],
    known_ids: set[str],
    order_cutoff: date,
    refund_cutoff: date,
) -> dict[str, int]:
    """Compute net cents on paid orders placed <= order_cutoff minus refunds <= refund_cutoff."""
    paid_orders: dict[str, str] = {}
    spend: dict[str, int] = defaultdict(int)
    for order in data["orders"]:
        cid = order["customer_id"]
        if cid not in known_ids or order["status"] != "paid":
            continue
        if _parse_date(order["ordered_on"]) > order_cutoff:
            continue
        oid = order["order_id"]
        paid_orders[oid] = cid
        spend[cid] += int(order["total_cents"])

    for refund in data["refunds"]:
        oid = refund["order_id"]
        cid = paid_orders.get(oid)
        if cid is None:
            continue
        if _parse_date(refund["refunded_on"]) > refund_cutoff:
            continue
        spend[cid] -= int(refund["amount_cents"])

    return dict(spend)


def answers(data: dict[str, Any]) -> dict[str, list[str]]:
    """Compute sorted distinct customer_id lists for every benchmark question."""
    customers = _known_customers(data)
    known_ids = set(customers)

    # 1. west-joined-from-feb-07
    feb_07 = date(2026, 2, 7)
    q1 = sorted(
        cid
        for cid, row in customers.items()
        if row["region"] == "west" and _parse_date(row["joined_on"]) >= feb_07
    )

    # 2. support-or-cart-events-may
    may_01 = date(2026, 5, 1)
    may_31 = date(2026, 5, 31)
    q2 = sorted(
        {
            event["customer_id"]
            for event in data["events"]
            if event["customer_id"] in known_ids
            and event["kind"] in {"support", "cart"}
            and may_01 <= _parse_date(event["occurred_on"]) <= may_31
        }
    )

    # 3. paid-by-apr-no-refund
    apr_30 = date(2026, 4, 30)
    order_owner = {
        order["order_id"]: order["customer_id"]
        for order in data["orders"]
        if order["customer_id"] in known_ids
    }
    refunded_customers = {
        order_owner[refund["order_id"]]
        for refund in data["refunds"]
        if refund["order_id"] in order_owner
    }
    paid_by_apr = {
        order["customer_id"]
        for order in data["orders"]
        if order["customer_id"] in known_ids
        and order["status"] == "paid"
        and _parse_date(order["ordered_on"]) <= apr_30
    }
    q3 = sorted(paid_by_apr - refunded_customers)

    # 4. net-spend-10000-by-may
    spend_may = _net_spend_by_customer(data, known_ids, may_31, may_31)
    q4 = sorted(cid for cid, cents in spend_may.items() if cents >= 10000)

    # 5. email-allowed-as-of-apr-15
    apr_15 = date(2026, 4, 15)
    email_apr_15 = _latest_consent(data, known_ids, "email", apr_15)
    q5 = sorted(cid for cid, allowed in email_apr_15.items() if allowed == 1)

    # 6. explicit-consent-denied-jun-05
    jun_05 = date(2026, 6, 5)
    email_jun_05 = _latest_consent(data, known_ids, "email", jun_05)
    sms_jun_05 = _latest_consent(data, known_ids, "sms", jun_05)
    q6 = sorted(
        cid
        for cid in known_ids
        if email_jun_05.get(cid) == 0 or sms_jun_05.get(cid) == 0
    )

    # 7. no-sms-choice-by-apr-30
    sms_apr_30 = _latest_consent(data, known_ids, "sms", apr_30)
    q7 = sorted(cid for cid in known_ids if cid not in sms_apr_30)

    # 8. north-south-vip-reachable-jun-30
    jun_30 = date(2026, 6, 30)
    spend_jun = _net_spend_by_customer(data, known_ids, jun_30, jun_30)
    email_jun_30 = _latest_consent(data, known_ids, "email", jun_30)
    sms_jun_30 = _latest_consent(data, known_ids, "sms", jun_30)
    q8 = sorted(
        cid
        for cid, row in customers.items()
        if row["region"] in {"north", "south"}
        and spend_jun.get(cid, 0) >= 10000
        and email_jun_30.get(cid) == 1
        and sms_jun_30.get(cid) == 1
    )

    return {
        "west-joined-from-feb-07": q1,
        "support-or-cart-events-may": q2,
        "paid-by-apr-no-refund": q3,
        "net-spend-10000-by-may": q4,
        "email-allowed-as-of-apr-15": q5,
        "explicit-consent-denied-jun-05": q6,
        "no-sms-choice-by-apr-30": q7,
        "north-south-vip-reachable-jun-30": q8,
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("Usage: oracle.py <fixture.json>\n")
        return 2
    fixture_path = Path(args[0])
    with fixture_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    print(json.dumps(answers(data), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
