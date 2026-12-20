#!/usr/bin/env python3
"""Unit and CLI tests for benchmarks/audience/score.py."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent.parent
SCORE_SCRIPT = BENCH_DIR / "score.py"
ORACLE_SCRIPT = BENCH_DIR / "oracle.py"
QUESTIONS_PATH = BENCH_DIR / "questions.json"
APP_ROOT = REPO_ROOT / "apps" / "audience-lab"
TASK_SCRIPT = APP_ROOT / "scripts" / "task.py"
DEMO_PATH = APP_ROOT / "data" / "demo.json"


def _load_score_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("score_under_test", str(SCORE_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SCORE = _load_score_module()
QUESTION_IDS: list[str] = [item["id"] for item in json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))]

TINY_FIXTURE = {
    "customers": [
        {"customer_id": "C001", "region": "north", "joined_on": "2026-01-01"},
        {"customer_id": "C002", "region": "north", "joined_on": "2026-01-02"},
        {"customer_id": "C003", "region": "south", "joined_on": "2026-01-03"},
    ],
    "orders": [
        {"order_id": "O001", "customer_id": "C001", "ordered_on": "2026-01-10", "status": "paid", "total_cents": 1000},
        {"order_id": "O002", "customer_id": "C001", "ordered_on": "2026-01-11", "status": "paid", "total_cents": 2000},
        {"order_id": "O003", "customer_id": "C002", "ordered_on": "2026-01-12", "status": "paid", "total_cents": 3000},
    ],
    "refunds": [],
    "consent": [],
    "events": [],
}

TRIVIAL_SQL_ALL = "SELECT customer_id FROM customers ORDER BY customer_id"
TRIVIAL_SQL_NORTH = "SELECT customer_id FROM customers WHERE region = 'north'"
TRIVIAL_SQL_DUP = "SELECT customer_id FROM orders WHERE status = 'paid'"
TRIVIAL_SQL_EMPTY = "SELECT customer_id FROM customers WHERE 1 = 0"


def _make_temp_app(tmp: str) -> tuple[Path, Path, Path]:
    app_root = Path(tmp) / "app"
    (app_root / "scripts").mkdir(parents=True)
    (app_root / "data").mkdir(parents=True)
    (app_root / "state").mkdir(parents=True)
    task_dst = app_root / "scripts" / "task.py"
    shutil.copy2(TASK_SCRIPT, task_dst)
    demo_dst = app_root / "data" / "demo.json"
    demo_dst.write_text(json.dumps(TINY_FIXTURE), encoding="utf-8")
    (app_root / "state" / "data.json").write_text(
        json.dumps({"formatVersion": "audience-lab.state/v1", "segments": {}}),
        encoding="utf-8",
    )
    return app_root, task_dst, demo_dst


def _build_runs(
    mode: str,
    *,
    answer: list[str] | None = None,
    sql: str = TRIVIAL_SQL_NORTH,
    attempts: int = 1,
) -> list[dict[str, object]]:
    chosen = ["C001", "C002"] if answer is None else list(answer)
    return [
        {"id": qid, "mode": mode, "answer": list(chosen), "sql": sql, "attempts": attempts}
        for qid in QUESTION_IDS
    ]


def _write_fake_oracle(tmp: str, expected_by_q: dict[str, list[str]]) -> Path:
    oracle_path = Path(tmp) / "fake_oracle.py"
    oracle_path.write_text(
        f"def answers(data):\n    return {expected_by_q!r}\n",
        encoding="utf-8",
    )
    return oracle_path


class ScoreTests(unittest.TestCase):
    def test_perfect_single_and_dual_mode_with_temp_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_root, task_dst, demo_dst = _make_temp_app(tmp)
            expected = {qid: ["C001", "C002"] for qid in QUESTION_IDS}
            oracle_path = _write_fake_oracle(tmp, expected)
            before = demo_dst.read_bytes()

            # Single mode with mix of attempt 1 and attempt 2, plus deduplicating SQL.
            host_runs = _build_runs("host", sql=TRIVIAL_SQL_DUP, attempts=1)
            host_runs[0]["attempts"] = 2
            doc = {"version": 1, "runs": host_runs}
            rc, report = SCORE.score_results(
                doc,
                questions_path=QUESTIONS_PATH,
                oracle_path=oracle_path,
                app_root=app_root,
                task_script=task_dst,
                fixture_path=demo_dst,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(
                report["byMode"],
                {
                    "host": {
                        "correct": 8,
                        "total": 8,
                        "failed": 0,
                        "replayed": 8,
                        "firstTryCorrect": 7,
                    }
                },
            )
            self.assertEqual(len(report["byQuestion"]), 8)
            for idx, row in enumerate(report["byQuestion"]):
                self.assertEqual(row["id"], QUESTION_IDS[idx])
                self.assertEqual(row["mode"], "host")
                self.assertFalse(row["error"])
                self.assertTrue(row["reportedValid"])
                self.assertTrue(row["replayed"])
                self.assertTrue(row["matchesReplay"])
                self.assertTrue(row["matchesOracle"])
                self.assertTrue(row["correct"])
                self.assertEqual(row["firstTryCorrect"], idx != 0)

            # Both modes together (input reversed to verify deterministic output ordering).
            dual_runs = list(reversed(_build_runs("container", sql=TRIVIAL_SQL_NORTH, attempts=1))) + host_runs
            rc_dual, report_dual = SCORE.score_results(
                {"version": 1, "runs": dual_runs},
                questions_path=QUESTIONS_PATH,
                oracle_path=oracle_path,
                app_root=app_root,
                task_script=task_dst,
                fixture_path=demo_dst,
            )
            self.assertEqual(rc_dual, 0)
            self.assertEqual(list(report_dual["byMode"].keys()), ["host", "container"])
            self.assertEqual(report_dual["byMode"]["container"]["firstTryCorrect"], 8)
            self.assertEqual(len(report_dual["byQuestion"]), 16)
            self.assertEqual(demo_dst.read_bytes(), before)

    def test_reported_list_mutations_fail_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_root, task_dst, demo_dst = _make_temp_app(tmp)
            expected = {qid: ["C001", "C002"] for qid in QUESTION_IDS}
            oracle_path = _write_fake_oracle(tmp, expected)

            mutations = [
                ("dropped", ["C001"], True, False),
                ("extra", ["C001", "C002", "C003"], True, False),
                ("unsorted", ["C002", "C001"], False, False),
                ("duplicate", ["C001", "C001", "C002"], False, False),
                ("unknown", ["C001", "C999"], False, False),
            ]
            for label, mutated_answer, exp_reported_valid, exp_matches_oracle in mutations:
                with self.subTest(mutation=label):
                    runs = _build_runs("host")
                    runs[0]["answer"] = mutated_answer
                    rc, report = SCORE.score_results(
                        {"version": 1, "runs": runs},
                        questions_path=QUESTIONS_PATH,
                        oracle_path=oracle_path,
                        app_root=app_root,
                        task_script=task_dst,
                        fixture_path=demo_dst,
                    )
                    self.assertEqual(rc, 1)
                    row = report["byQuestion"][0]
                    self.assertEqual(row["reportedValid"], exp_reported_valid)
                    self.assertTrue(row["replayed"])
                    self.assertFalse(row["matchesReplay"])
                    self.assertEqual(row["matchesOracle"], exp_matches_oracle)
                    self.assertFalse(row["correct"])
                    self.assertFalse(row["firstTryCorrect"])
                    self.assertEqual(report["byMode"]["host"]["correct"], 7)
                    self.assertEqual(report["byMode"]["host"]["failed"], 1)
                    self.assertEqual(report["byMode"]["host"]["replayed"], 8)

    def test_wrong_sql_with_claimed_correct_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_root, task_dst, demo_dst = _make_temp_app(tmp)
            expected = {qid: ["C001", "C002"] for qid in QUESTION_IDS}
            oracle_path = _write_fake_oracle(tmp, expected)

            runs = _build_runs("host")
            runs[1]["sql"] = TRIVIAL_SQL_EMPTY
            runs[2]["sql"] = TRIVIAL_SQL_ALL
            rc, report = SCORE.score_results(
                {"version": 1, "runs": runs},
                questions_path=QUESTIONS_PATH,
                oracle_path=oracle_path,
                app_root=app_root,
                task_script=task_dst,
                fixture_path=demo_dst,
            )
            self.assertEqual(rc, 1)
            for idx in (1, 2):
                row = report["byQuestion"][idx]
                self.assertTrue(row["replayed"])
                self.assertTrue(row["reportedValid"])
                self.assertTrue(row["matchesOracle"])
                self.assertFalse(row["matchesReplay"])
                self.assertFalse(row["correct"])
                self.assertFalse(row["firstTryCorrect"])
            self.assertEqual(report["byMode"]["host"]["correct"], 6)
            self.assertEqual(report["byMode"]["host"]["failed"], 2)
            self.assertEqual(report["byMode"]["host"]["replayed"], 8)

    def test_sql_mutation_refusal_and_invalid_sql_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_root, task_dst, demo_dst = _make_temp_app(tmp)
            expected = {qid: ["C001", "C002"] for qid in QUESTION_IDS}
            oracle_path = _write_fake_oracle(tmp, expected)
            before = demo_dst.read_bytes()

            bad_sqls = [
                ("delete", "DELETE FROM customers"),
                ("nul-byte", "SELECT customer_id FROM customers\x00"),
                ("pragma", "PRAGMA table_info(customers)"),
                ("attach", "ATTACH DATABASE 'x.db' AS x"),
                ("multi-stmt", "SELECT customer_id FROM customers; SELECT customer_id FROM customers"),
                ("comment", "SELECT customer_id FROM customers -- note"),
                ("wrong-col", "SELECT customer_id AS cid FROM customers"),
                ("two-cols", "SELECT customer_id, region FROM customers"),
                ("unknown-id", "SELECT 'C999' AS customer_id"),
                ("null-id", "SELECT NULL AS customer_id"),
                (
                    "truncated",
                    "WITH a AS (SELECT customer_id FROM customers) "
                    "SELECT a.customer_id FROM a, a AS b, a AS c, a AS d, a AS e, a AS f",
                ),
            ]
            for label, bad_sql in bad_sqls:
                with self.subTest(sql=label):
                    runs = _build_runs("host")
                    runs[0]["sql"] = bad_sql
                    rc, report = SCORE.score_results(
                        {"version": 1, "runs": runs},
                        questions_path=QUESTIONS_PATH,
                        oracle_path=oracle_path,
                        app_root=app_root,
                        task_script=task_dst,
                        fixture_path=demo_dst,
                    )
                    self.assertEqual(rc, 1)
                    row = report["byQuestion"][0]
                    self.assertFalse(row["replayed"])
                    self.assertFalse(row["matchesReplay"])
                    self.assertFalse(row["correct"])
                    self.assertFalse(row["firstTryCorrect"])
                    self.assertIn("reason", row)
                    self.assertEqual(report["byMode"]["host"]["replayed"], 7)

            self.assertEqual(demo_dst.read_bytes(), before)

    def test_error_records_and_mocked_subprocess_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_root, task_dst, demo_dst = _make_temp_app(tmp)
            expected = {qid: ["C001", "C002"] for qid in QUESTION_IDS}
            oracle_path = _write_fake_oracle(tmp, expected)

            runs = _build_runs("host")
            runs[0] = {"id": QUESTION_IDS[0], "mode": "host", "error": True}
            rc, report = SCORE.score_results(
                {"version": 1, "runs": runs},
                questions_path=QUESTIONS_PATH,
                oracle_path=oracle_path,
                app_root=app_root,
                task_script=task_dst,
                fixture_path=demo_dst,
            )
            self.assertEqual(rc, 1)
            row = report["byQuestion"][0]
            self.assertTrue(row["error"])
            self.assertIsNone(row["attempts"])
            self.assertFalse(row["replayed"])
            self.assertFalse(row["matchesReplay"])
            self.assertFalse(row["matchesOracle"])
            self.assertFalse(row["correct"])
            self.assertFalse(row["firstTryCorrect"])
            self.assertEqual(
                report["byMode"]["host"],
                {"correct": 7, "total": 8, "failed": 1, "replayed": 7, "firstTryCorrect": 7},
            )

            # Mocked payload edge cases: rowCount mismatch, invalid row shape, timeout, nonstandard JSON.
            bad_procs = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps({"columns": ["customer_id"], "rows": [["C001"]], "rowCount": 2, "truncated": False}),
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps({"columns": ["customer_id"], "rows": [["C001", "extra"]], "rowCount": 1, "truncated": False}),
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout='{"columns":["customer_id"],"rows":[],"rowCount":0,"truncated":false,"x":NaN}',
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps({"columns": ["customer_id"], "rows": [], "rowCount": 0, "truncated": False, "error": "boom"}),
                    stderr="",
                ),
            ]
            for idx, fake_proc in enumerate(bad_procs):
                with self.subTest(mock_case=idx):
                    with mock.patch.object(SCORE.subprocess, "run", return_value=fake_proc):
                        ok, ans, err = SCORE.replay_sql(task_dst, app_root, TRIVIAL_SQL_NORTH, frozenset({"C001"}))
                    self.assertFalse(ok)
                    self.assertIsNone(ans)
                    self.assertIsNotNone(err)

            with mock.patch.object(SCORE.subprocess, "run", side_effect=subprocess.TimeoutExpired(["x"], 30)):
                ok, ans, err = SCORE.replay_sql(task_dst, app_root, TRIVIAL_SQL_NORTH, frozenset({"C001"}))
            self.assertFalse(ok)
            self.assertIsNone(ans)
            self.assertIn("timed out", err or "")

            with mock.patch.object(SCORE.subprocess, "run", side_effect=OSError("no python")):
                ok, ans, err = SCORE.replay_sql(task_dst, app_root, TRIVIAL_SQL_NORTH, frozenset({"C001"}))
            self.assertFalse(ok)
            self.assertIsNone(ans)
            self.assertIn("failed to execute", err or "")

    def test_malformed_unknown_missing_duplicate_and_nonstandard_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = _build_runs("host")
            bad_docs: list[tuple[str, object]] = [
                ("root-list", []),
                ("missing-version", {"runs": base}),
                ("extra-root-key", {"version": 1, "runs": base, "extra": True}),
                ("wrong-version", {"version": 2, "runs": base}),
                ("bool-version", {"version": True, "runs": base}),
                ("str-version", {"version": "1", "runs": base}),
                ("empty-runs", {"version": 1, "runs": []}),
                ("runs-not-list", {"version": 1, "runs": {}}),
                ("run-not-obj", {"version": 1, "runs": ["bad"] + base[1:]}),
                ("unknown-id", {"version": 1, "runs": [{**base[0], "id": "nope"}] + base[1:]}),
                ("unknown-mode", {"version": 1, "runs": [{**r, "mode": "docker"} for r in base]}),
                ("missing-one-host", {"version": 1, "runs": base[:-1]}),
                (
                    "missing-one-container",
                    {"version": 1, "runs": base + _build_runs("container")[:-1]},
                ),
                ("duplicate-pair", {"version": 1, "runs": base + [base[0]]}),
                ("attempts-zero", {"version": 1, "runs": [{**base[0], "attempts": 0}] + base[1:]}),
                ("attempts-three", {"version": 1, "runs": [{**base[0], "attempts": 3}] + base[1:]}),
                ("attempts-bool", {"version": 1, "runs": [{**base[0], "attempts": True}] + base[1:]}),
                ("attempts-float", {"version": 1, "runs": [{**base[0], "attempts": 1.0}] + base[1:]}),
                ("error-false", {"version": 1, "runs": [{"id": QUESTION_IDS[0], "mode": "host", "error": False}] + base[1:]}),
                ("error-int", {"version": 1, "runs": [{"id": QUESTION_IDS[0], "mode": "host", "error": 1}] + base[1:]}),
                (
                    "error-extra-key",
                    {"version": 1, "runs": [{"id": QUESTION_IDS[0], "mode": "host", "error": True, "sql": TRIVIAL_SQL_EMPTY}] + base[1:]},
                ),
                ("empty-sql", {"version": 1, "runs": [{**base[0], "sql": "   "}] + base[1:]}),
                ("non-str-sql", {"version": 1, "runs": [{**base[0], "sql": 123}] + base[1:]}),
                ("non-list-answer", {"version": 1, "runs": [{**base[0], "answer": "C001"}] + base[1:]}),
                ("non-str-answer-item", {"version": 1, "runs": [{**base[0], "answer": [123]}] + base[1:]}),
            ]
            for label, doc in bad_docs:
                with self.subTest(doc=label):
                    with self.assertRaises(SCORE.ScoreError):
                        SCORE.validate_results_doc(doc, QUESTION_IDS)

            bad_raw_json = [
                ("syntax", "{bad json"),
                ("nan", '{"version":1,"runs":[],"bad":NaN}'),
                ("infinity", '{"version":1,"runs":[],"bad":Infinity}'),
                ("neg-infinity", '{"version":1,"runs":[],"bad":-Infinity}'),
                ("dup-root-key", '{"version":1,"version":1,"runs":[]}'),
                ("dup-nested-key", '{"version":1,"runs":[{"id":"a","id":"b"}]}'),
                ("bom", '\ufeff{"version":1,"runs":[]}'),
            ]
            for label, raw in bad_raw_json:
                with self.subTest(raw=label):
                    with self.assertRaises(SCORE.ScoreError):
                        SCORE.parse_json_strict(raw, label)

    def test_cli_works_from_any_cwd_against_real_oracle_and_demo(self) -> None:
        demo_before = DEMO_PATH.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "other-cwd"
            cwd.mkdir()

            # Imperfect real run with mix of error records and a mutation refusal (no solved queries).
            runs = [
                {"id": qid, "mode": "host", "error": True}
                for qid in QUESTION_IDS
            ]
            runs[0] = {
                "id": QUESTION_IDS[0],
                "mode": "host",
                "answer": ["C001"],
                "sql": "DELETE FROM customers",
                "attempts": 2,
            }
            results_file = Path(tmp) / "results.json"
            results_file.write_text(json.dumps({"version": 1, "runs": runs}), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, "-IB", str(SCORE_SCRIPT), str(results_file)],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=proc.stderr)
            self.assertEqual(proc.stderr, "")
            report = json.loads(proc.stdout)
            self.assertEqual(
                report["byMode"]["host"],
                {"correct": 0, "total": 8, "failed": 8, "replayed": 0, "firstTryCorrect": 0},
            )
            self.assertFalse(report["byQuestion"][0]["replayed"])
            self.assertIn("rejected", report["byQuestion"][0]["reason"])
            self.assertTrue(report["byQuestion"][1]["error"])

            # Malformed JSON -> exit 2 from any cwd.
            bad_file = Path(tmp) / "bad.json"
            bad_file.write_text('{"version":1,"runs":[],"x":NaN}', encoding="utf-8")
            bad_proc = subprocess.run(
                [sys.executable, "-IB", str(SCORE_SCRIPT), str(bad_file)],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(bad_proc.returncode, 2)
            self.assertEqual(bad_proc.stdout, "")
            self.assertTrue(bad_proc.stderr.startswith("error:"))

            # Wrong CLI arg count -> exit 2.
            usage_proc = subprocess.run(
                [sys.executable, "-IB", str(SCORE_SCRIPT)],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(usage_proc.returncode, 2)

        self.assertEqual(DEMO_PATH.read_bytes(), demo_before)


if __name__ == "__main__":
    unittest.main()
