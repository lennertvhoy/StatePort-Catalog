"""Unit tests for scripts/analyst.py using disposable copies and stubbed broker replies."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COPY_FILES = (
    "AGENTS.md",
    "application.yaml",
    "actions.yaml",
    "data/demo.json",
    "state/data.json",
    "scripts/task.py",
    "scripts/analyst.py",
)


def make_copy(tmp: str) -> Path:
    dest = Path(tmp)
    for rel in COPY_FILES:
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    return dest


def snapshot_tree(root: Path) -> dict[str, tuple[bytes, int]]:
    snap: dict[str, tuple[bytes, int]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(root))
            snap[rel] = (p.read_bytes(), os.stat(p).st_mtime_ns)
    return snap


def expected_ids(work: Path, sql: str) -> list[str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-IB",
            str(work / "scripts" / "task.py"),
            "--root",
            str(work),
            "--action",
            "query",
            "--inputs",
            json.dumps({"sql": sql}),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    payload = json.loads(proc.stdout)
    return sorted({r[0] for r in payload["rows"]})


def run_broker_session(
    work: Path,
    replies: list[str],
    *,
    question: str | None = "Which customers match the test query?",
    raw_lines: list[str] | None = None,
) -> tuple[int, list[dict[str, object]], dict[str, object] | None, str]:
    cmd = [sys.executable, "-IB", str(work / "scripts" / "analyst.py")]
    if question is not None:
        cmd.extend(["--question", question])

    proc = subprocess.Popen(
        cmd,
        cwd=str(work),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    requests: list[dict[str, object]] = []
    final: dict[str, object] | None = None
    reply_iter = iter(raw_lines) if raw_lines is not None else iter(
        json.dumps({"stateport": "response", "text": text}) + "\n" for text in replies
    )

    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            obj = json.loads(line)
            if obj.get("stateport") == "request":
                requests.append(obj)
                nxt = next(reply_iter, None)
                if nxt is None:
                    proc.stdin.close()
                else:
                    proc.stdin.write(nxt)
                    proc.stdin.flush()
            else:
                if final is not None:
                    raise AssertionError(f"Unexpected extra stdout line: {line!r}")
                final = obj
        stderr = proc.stderr.read()
        rc = proc.wait(timeout=15)
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if not stream.closed:
                stream.close()
        proc.wait(timeout=15)

    return rc, requests, final, stderr


class AnalystTests(unittest.TestCase):
    def test_successful_formats_sorting_dedup_and_no_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            before = snapshot_tree(work)

            north_sql = "SELECT customer_id FROM customers WHERE region = 'north' ORDER BY customer_id DESC"
            want_north = expected_ids(work, north_sql)
            self.assertEqual(len(want_north), 8)

            cases = [
                ("raw", north_sql, north_sql, want_north),
                (
                    "fenced",
                    f"Here is the SQL:\n```sql\n{north_sql}\n```",
                    north_sql,
                    want_north,
                ),
                (
                    "json",
                    json.dumps({"sql": north_sql}),
                    north_sql,
                    want_north,
                ),
                (
                    "fenced-json",
                    f"```json\n{json.dumps({'sql': north_sql})}\n```",
                    north_sql,
                    want_north,
                ),
                (
                    "empty",
                    "SELECT customer_id FROM customers WHERE 1 = 0",
                    "SELECT customer_id FROM customers WHERE 1 = 0",
                    [],
                ),
            ]

            for label, reply_text, exp_sql, exp_answer in cases:
                with self.subTest(case=label):
                    rc, reqs, final, stderr = run_broker_session(work, [reply_text], question="Test north cohort")
                    self.assertEqual(rc, 0, msg=stderr)
                    self.assertEqual(stderr, "")
                    self.assertEqual(len(reqs), 1)
                    self.assertEqual(set(reqs[0].keys()), {"stateport", "prompt"})
                    self.assertEqual(reqs[0]["stateport"], "request")
                    prompt = reqs[0]["prompt"]
                    assert isinstance(prompt, str)
                    self.assertIn("Audience lab", prompt)
                    self.assertIn("Test north cohort", prompt)
                    self.assertIn("24 customers", prompt)
                    self.assertIsNotNone(final)
                    assert final is not None
                    self.assertEqual(set(final.keys()), {"answer", "sql", "attempts"})
                    self.assertEqual(final["answer"], exp_answer)
                    self.assertEqual(final["sql"], exp_sql)
                    self.assertEqual(final["attempts"], 1)

            # Deduplicates repeated customer IDs from orders join and sorts output.
            dup_sql = "SELECT customer_id FROM orders WHERE status = 'paid'"
            want_dup = expected_ids(work, dup_sql)
            rc, reqs, final, stderr = run_broker_session(work, [dup_sql])
            self.assertEqual(rc, 0, msg=stderr)
            assert final is not None
            self.assertEqual(final["answer"], want_dup)
            self.assertEqual(final["sql"], dup_sql)
            self.assertEqual(final["attempts"], 1)
            self.assertEqual(snapshot_tree(work), before)

    def test_reads_default_question_txt_and_compact_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            q_file = work / "question.txt"
            q_file.write_text("Which customers are in west?\n", encoding="utf-8")
            before = snapshot_tree(work)

            west_sql = "SELECT DISTINCT customer_id FROM customers WHERE region = 'west' ORDER BY customer_id"
            want_west = expected_ids(work, west_sql)

            proc = subprocess.Popen(
                [sys.executable, "-IB", str(work / "scripts" / "analyst.py")],
                cwd=str(work),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            try:
                req_line = proc.stdout.readline()
                req = json.loads(req_line)
                self.assertEqual(set(req.keys()), {"stateport", "prompt"})
                self.assertIn("Which customers are in west?", req["prompt"])
                self.assertNotIn(" ", req_line.split('","prompt"')[0])  # compact JSON

                proc.stdin.write(json.dumps({"stateport": "response", "text": west_sql}) + "\n")
                proc.stdin.flush()
                proc.stdin.close()

                final_line = proc.stdout.readline()
                self.assertEqual(proc.stdout.readline(), "")
                stderr = proc.stderr.read()
                self.assertEqual(proc.wait(timeout=15), 0, msg=stderr)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if not stream.closed:
                        stream.close()
                proc.wait(timeout=15)
            self.assertEqual(final_line, json.dumps({"answer": want_west, "sql": west_sql, "attempts": 1}, separators=(",", ":")) + "\n")
            self.assertEqual(snapshot_tree(work), before)

    def test_repair_turn_recovers_from_tool_and_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            before = snapshot_tree(work)
            good_sql = "SELECT DISTINCT customer_id FROM customers WHERE region = 'south'"
            want_south = expected_ids(work, good_sql)

            bad_first_replies = [
                ("mutating", "DELETE FROM customers", "SELECT"),
                ("multi-col", "SELECT customer_id, region FROM customers", "exactly one column"),
                ("wrong-col-name", "SELECT customer_id AS cid FROM customers", "customer_id"),
                ("unknown-id", "SELECT 'C999' AS customer_id", "unknown"),
                ("null-id", "SELECT NULL AS customer_id", "non-string"),
                (
                    "truncated",
                    "WITH a AS (SELECT customer_id FROM customers) SELECT a.customer_id FROM a, a AS b",
                    "truncated",
                ),
                ("comment", "SELECT customer_id FROM customers -- comment", "comment"),
                ("multi-stmt", "SELECT customer_id FROM customers; SELECT 1", "single SQL statement"),
                ("empty-reply", "   ", "empty"),
                ("bad-json", '{"sql": 123}', "sql"),
                ("unclosed-fence", "```sql\nSELECT customer_id FROM customers", "Unclosed"),
                ("two-fences", "```sql\nSELECT 1\n```\n```sql\nSELECT 2\n```", "multiple fenced"),
            ]

            for label, bad_reply, expected_hint in bad_first_replies:
                with self.subTest(case=label):
                    rc, reqs, final, stderr = run_broker_session(work, [bad_reply, good_sql])
                    self.assertEqual(rc, 0, msg=stderr)
                    self.assertEqual(len(reqs), 2)
                    self.assertEqual(set(reqs[1].keys()), {"stateport", "prompt"})
                    self.assertIn(expected_hint.lower(), str(reqs[1]["prompt"]).lower())
                    assert final is not None
                    self.assertEqual(final, {"answer": want_south, "sql": good_sql, "attempts": 2})

            self.assertEqual(snapshot_tree(work), before)

    def test_exhausted_repair_fails_cleanly_without_final_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            before = snapshot_tree(work)

            rc, reqs, final, stderr = run_broker_session(
                work,
                ["DELETE FROM customers", "SELECT customer_id, region FROM customers"],
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(reqs), 2)
            self.assertIsNone(final)
            self.assertIn("2 attempt(s)", stderr)
            self.assertEqual(snapshot_tree(work), before)

    def test_malformed_broker_messages_and_preflight_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            before = snapshot_tree(work)

            bad_raw_lines = [
                ("non-json", "not-json\n"),
                ("array-json", "[]\n"),
                ("wrong-tag", json.dumps({"stateport": "request", "text": "SELECT 1"}) + "\n"),
                ("missing-text", json.dumps({"stateport": "response"}) + "\n"),
                ("non-string-text", json.dumps({"stateport": "response", "text": 42}) + "\n"),
                ("empty-line", "\n"),
            ]
            for label, raw in bad_raw_lines:
                with self.subTest(case=label):
                    rc, reqs, final, stderr = run_broker_session(work, [], raw_lines=[raw])
                    self.assertNotEqual(rc, 0)
                    self.assertEqual(len(reqs), 1)
                    self.assertIsNone(final)
                    self.assertTrue(stderr.startswith("error:"))

            # EOF before response
            rc, reqs, final, stderr = run_broker_session(work, [], raw_lines=[])
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(reqs), 1)
            self.assertIsNone(final)
            self.assertIn("EOF", stderr)

            # Missing question.txt when --question is omitted
            rc, reqs, final, stderr = run_broker_session(work, ["SELECT customer_id FROM customers"], question=None)
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(reqs), 0)
            self.assertIsNone(final)
            self.assertIn("question.txt", stderr)

            # Empty --question
            rc, reqs, final, stderr = run_broker_session(work, ["SELECT customer_id FROM customers"], question="   ")
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(reqs), 0)
            self.assertIsNone(final)
            self.assertIn("empty", stderr.lower())

            self.assertEqual(snapshot_tree(work), before)

            # Corrupt state triggers preflight check failure before contacting broker.
            (work / "state" / "data.json").write_text('{"bad": true}\n', encoding="utf-8")
            rc, reqs, final, stderr = run_broker_session(work, ["SELECT customer_id FROM customers"])
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(reqs), 0)
            self.assertIsNone(final)
            self.assertIn("Preflight check", stderr)


if __name__ == "__main__":
    unittest.main()
