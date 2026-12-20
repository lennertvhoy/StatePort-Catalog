#!/usr/bin/env python3
"""Tests for the audience benchmark oracle and question definitions."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
QUESTIONS_PATH = HERE / "questions.json"
ORACLE_PATH = HERE / "oracle.py"


def _load_oracle():
    spec = importlib.util.spec_from_file_location("audience_oracle", ORACLE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load oracle from {ORACLE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_path() -> Path:
    env_path = os.environ.get("AUDIENCE_FIXTURE")
    if env_path:
        return Path(env_path)
    return HERE.parents[1] / "apps" / "audience-lab" / "data" / "demo.json"


def _shuffled_copy(data: dict, seed: int) -> dict:
    rng = random.Random(seed)
    out = {}
    for table, rows in data.items():
        copied = [dict(row) for row in rows]
        rng.shuffle(copied)
        out[table] = copied
    return out


oracle = _load_oracle()


class BenchmarkContractTests(unittest.TestCase):
    def test_questions_schema_and_no_sql(self) -> None:
        questions = json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(questions, list)
        self.assertEqual(len(questions), 8)

        kebab = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        sql_keywords = re.compile(r"\b(SELECT|FROM|WHERE|JOIN|GROUP BY|ORDER BY|HAVING|UNION|CTE|WITH)\b")
        seen_ids: set[str] = set()

        for item in questions:
            self.assertEqual(set(item.keys()), {"id", "question", "skill"})
            qid = item["id"]
            self.assertIsInstance(qid, str)
            self.assertRegex(qid, kebab)
            self.assertNotIn(qid, seen_ids)
            seen_ids.add(qid)

            self.assertIsInstance(item["question"], str)
            self.assertTrue(item["question"].strip())
            self.assertIsNone(sql_keywords.search(item["question"]))
            self.assertIsNone(re.search(r"\bC\d{3}\b", item["question"]))

            self.assertIsInstance(item["skill"], str)
            self.assertTrue(item["skill"].strip())

    def test_oracle_has_no_database_imports(self) -> None:
        tree = ast.parse(ORACLE_PATH.read_text(encoding="utf-8"))
        banned = {"sqlite3", "duckdb", "sqlalchemy", "psycopg", "psycopg2", "pymysql", "apsw"}
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & banned, set())

    def test_fixture_nonempty_distinct_and_cli_matches(self) -> None:
        fixture_path = _fixture_path()
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        questions = json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))
        expected_ids = {item["id"] for item in questions}
        known_customers = {row["customer_id"] for row in data["customers"]}

        result = oracle.answers(data)
        self.assertEqual(set(result.keys()), expected_ids)

        seen_answers: dict[tuple[str, ...], str] = {}
        for qid, values in result.items():
            self.assertIsInstance(values, list, msg=qid)
            self.assertGreater(len(values), 0, msg=f"{qid} must be nonempty")
            self.assertTrue(all(isinstance(v, str) for v in values), msg=qid)
            self.assertEqual(values, sorted(set(values)), msg=f"{qid} must be sorted distinct")
            self.assertTrue(set(values).issubset(known_customers), msg=f"{qid} unknown customer")

            sig = tuple(values)
            self.assertNotIn(
                sig,
                seen_answers,
                msg=f"{qid} has the same answer as {seen_answers.get(sig)}",
            )
            seen_answers[sig] = qid

        # Input order invariance on actual fixture.
        shuffled = _shuffled_copy(data, seed=42)
        self.assertEqual(oracle.answers(shuffled), result)

        # CLI check with -IB as required.
        proc = subprocess.run(
            [sys.executable, "-IB", str(ORACLE_PATH), str(fixture_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        cli_result = json.loads(proc.stdout)
        self.assertEqual(cli_result, result)


class SyntheticEdgeCaseTests(unittest.TestCase):
    def test_consent_ties_out_of_order_and_denied_vs_missing(self) -> None:
        data = {
            "customers": [
                # Same-day tie: integer event_id 100 must beat 99 (denied wins).
                {"customer_id": "S01", "region": "north", "joined_on": "2026-01-01"},
                # Same-day tie: integer event_id 100 must beat 99 (allowed wins).
                {"customer_id": "S02", "region": "south", "joined_on": "2026-01-01"},
                # Out-of-order event_id: later date with smaller event_id wins.
                {"customer_id": "S03", "region": "north", "joined_on": "2026-01-01"},
                # No consent rows at all (missing, NOT denied).
                {"customer_id": "S04", "region": "north", "joined_on": "2026-01-01"},
                # Withdrawn AFTER Apr 15 and ON Jun 05.
                {"customer_id": "S05", "region": "south", "joined_on": "2026-01-01"},
                # First consent row AFTER Apr 30 (missing on Apr 30, denied on Jun 06).
                {"customer_id": "S06", "region": "north", "joined_on": "2026-01-01"},
                # Explicit sms=0 on Apr 30 (NOT missing on Apr 30).
                {"customer_id": "S07", "region": "north", "joined_on": "2026-01-01"},
                # Re-opted-in (0 then 1) before Jun 05.
                {"customer_id": "S08", "region": "south", "joined_on": "2026-01-01"},
            ],
            "orders": [
                {"order_id": "SO1", "customer_id": "S01", "ordered_on": "2026-02-01", "status": "paid", "total_cents": 15000},
                {"order_id": "SO2", "customer_id": "S02", "ordered_on": "2026-02-01", "status": "paid", "total_cents": 15000},
                {"order_id": "SO3", "customer_id": "S03", "ordered_on": "2026-02-01", "status": "paid", "total_cents": 15000},
                {"order_id": "SO4", "customer_id": "S04", "ordered_on": "2026-02-01", "status": "paid", "total_cents": 15000},
                {"order_id": "SO5", "customer_id": "S05", "ordered_on": "2026-02-01", "status": "paid", "total_cents": 15000},
                {"order_id": "SO8", "customer_id": "S08", "ordered_on": "2026-02-01", "status": "paid", "total_cents": 10000},
            ],
            "refunds": [],
            "consent": [
                {"event_id": 99, "customer_id": "S01", "channel": "email", "changed_on": "2026-04-15", "allowed": 1},
                {"event_id": 100, "customer_id": "S01", "channel": "email", "changed_on": "2026-04-15", "allowed": 0},
                {"event_id": 1, "customer_id": "S01", "channel": "sms", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 99, "customer_id": "S02", "channel": "email", "changed_on": "2026-04-15", "allowed": 0},
                {"event_id": 100, "customer_id": "S02", "channel": "email", "changed_on": "2026-04-15", "allowed": 1},
                {"event_id": 2, "customer_id": "S02", "channel": "sms", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 500, "customer_id": "S03", "channel": "email", "changed_on": "2026-03-01", "allowed": 0},
                {"event_id": 10, "customer_id": "S03", "channel": "email", "changed_on": "2026-04-01", "allowed": 1},
                {"event_id": 11, "customer_id": "S03", "channel": "sms", "changed_on": "2026-04-01", "allowed": 1},
                {"event_id": 20, "customer_id": "S05", "channel": "email", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 21, "customer_id": "S05", "channel": "sms", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 22, "customer_id": "S05", "channel": "sms", "changed_on": "2026-06-05", "allowed": 0},
                {"event_id": 30, "customer_id": "S06", "channel": "sms", "changed_on": "2026-05-01", "allowed": 1},
                {"event_id": 31, "customer_id": "S06", "channel": "email", "changed_on": "2026-06-06", "allowed": 0},
                {"event_id": 40, "customer_id": "S07", "channel": "sms", "changed_on": "2026-04-30", "allowed": 0},
                {"event_id": 50, "customer_id": "S08", "channel": "email", "changed_on": "2026-02-01", "allowed": 0},
                {"event_id": 51, "customer_id": "S08", "channel": "email", "changed_on": "2026-05-01", "allowed": 1},
                {"event_id": 52, "customer_id": "S08", "channel": "sms", "changed_on": "2026-05-01", "allowed": 1},
            ],
            "events": [],
        }

        res = oracle.answers(data)
        self.assertEqual(res["email-allowed-as-of-apr-15"], ["S02", "S03", "S05"])
        self.assertEqual(res["explicit-consent-denied-jun-05"], ["S01", "S05", "S07"])
        self.assertEqual(res["no-sms-choice-by-apr-30"], ["S04", "S06", "S08"])
        self.assertEqual(res["north-south-vip-reachable-jun-30"], ["S02", "S03", "S08"])

        # Reordering must not affect tie-breaking or resolution.
        self.assertEqual(oracle.answers(_shuffled_copy(data, seed=99)), res)

    def test_refunds_boundaries_statuses_and_unknown_records(self) -> None:
        data = {
            "customers": [
                {"customer_id": "R01", "region": "west", "joined_on": "2026-02-06"},
                {"customer_id": "R02", "region": "west", "joined_on": "2026-02-07"},
                {"customer_id": "R03", "region": "north", "joined_on": "2026-01-01"},
                {"customer_id": "R04", "region": "north", "joined_on": "2026-01-01"},
                {"customer_id": "R05", "region": "south", "joined_on": "2026-01-01"},
                {"customer_id": "R06", "region": "east", "joined_on": "2026-03-01"},
            ],
            "orders": [
                # R01: paid 9999 (below 10000 boundary), refunded after Apr 30.
                {"order_id": "RO1", "customer_id": "R01", "ordered_on": "2026-04-30", "status": "paid", "total_cents": 9999},
                # R02: paid 10000 exact boundary, no refunds.
                {"order_id": "RO2", "customer_id": "R02", "ordered_on": "2026-05-01", "status": "paid", "total_cents": 10000},
                # R03: paid 20000 with two refunds (4000 + 7000 = 11000) -> net 9000.
                {"order_id": "RO3", "customer_id": "R03", "ordered_on": "2026-03-01", "status": "paid", "total_cents": 20000},
                # R04: paid 11000 with refund 2500 on Jun 08 -> 11000 in May, 8500 in Jun.
                {"order_id": "RO4", "customer_id": "R04", "ordered_on": "2026-04-01", "status": "paid", "total_cents": 11000},
                # R05: paid 12000 + cancelled 5000 with refund on the cancelled order.
                {"order_id": "RO5", "customer_id": "R05", "ordered_on": "2026-04-10", "status": "paid", "total_cents": 12000},
                {"order_id": "RO5C", "customer_id": "R05", "ordered_on": "2026-04-11", "status": "cancelled", "total_cents": 5000},
                # R06: east region (ignored by west and north/south filters).
                {"order_id": "RO6", "customer_id": "R06", "ordered_on": "2026-04-01", "status": "paid", "total_cents": 50000},
                # Unknown customer order (ignored everywhere).
                {"order_id": "ROX", "customer_id": "GHOST", "ordered_on": "2026-04-01", "status": "paid", "total_cents": 99999},
            ],
            "refunds": [
                {"order_id": "RO1", "refunded_on": "2026-06-15", "amount_cents": 100},
                {"order_id": "RO3", "refunded_on": "2026-03-10", "amount_cents": 4000},
                {"order_id": "RO3", "refunded_on": "2026-05-20", "amount_cents": 7000},
                {"order_id": "RO4", "refunded_on": "2026-06-08", "amount_cents": 2500},
                {"order_id": "RO5C", "refunded_on": "2026-05-05", "amount_cents": 1000},
                {"order_id": "MISSING_ORDER", "refunded_on": "2026-04-01", "amount_cents": 9999},
            ],
            "consent": [
                {"event_id": 1, "customer_id": "R05", "channel": "email", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 2, "customer_id": "R05", "channel": "sms", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 3, "customer_id": "R06", "channel": "email", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 4, "customer_id": "R06", "channel": "sms", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 5, "customer_id": "R03", "channel": "push", "changed_on": "2026-01-01", "allowed": 0},
                {"event_id": 6, "customer_id": "GHOST", "channel": "email", "changed_on": "2026-01-01", "allowed": 1},
                {"event_id": 7, "customer_id": "GHOST", "channel": "sms", "changed_on": "2026-01-01", "allowed": 0},
            ],
            "events": [
                {"event_id": 1, "customer_id": "R01", "occurred_on": "2026-04-30", "kind": "support"},
                {"event_id": 2, "customer_id": "R02", "occurred_on": "2026-05-01", "kind": "cart"},
                {"event_id": 3, "customer_id": "R03", "occurred_on": "2026-05-31", "kind": "support"},
                {"event_id": 4, "customer_id": "R04", "occurred_on": "2026-06-01", "kind": "cart"},
                {"event_id": 5, "customer_id": "R05", "occurred_on": "2026-05-15", "kind": "newsletter"},
                {"event_id": 6, "customer_id": "GHOST", "occurred_on": "2026-05-15", "kind": "support"},
            ],
        }

        res = oracle.answers(data)
        self.assertEqual(res["west-joined-from-feb-07"], ["R02"])
        self.assertEqual(res["support-or-cart-events-may"], ["R02", "R03"])
        self.assertEqual(res["paid-by-apr-no-refund"], ["R06"])
        self.assertEqual(res["net-spend-10000-by-may"], ["R02", "R04", "R05", "R06"])
        self.assertEqual(res["email-allowed-as-of-apr-15"], ["R05", "R06"])
        self.assertEqual(res["explicit-consent-denied-jun-05"], [])
        self.assertEqual(res["no-sms-choice-by-apr-30"], ["R01", "R02", "R03", "R04"])
        self.assertEqual(res["north-south-vip-reachable-jun-30"], ["R05"])


if __name__ == "__main__":
    unittest.main()
