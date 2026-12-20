"""Unit tests for Audience lab using disposable working copies."""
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
SCRIPT = ROOT / "scripts" / "task.py"
COPY_FILES = ("application.yaml", "actions.yaml", "data/demo.json", "state/data.json", "scripts/task.py")


def make_copy(tmp: str) -> Path:
    dest = Path(tmp)
    for rel in COPY_FILES:
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    return dest


def run_cli(work: Path, action: str, inputs: object = None) -> tuple[int, dict]:
    raw_inputs = "{}" if inputs is None else (inputs if isinstance(inputs, str) else json.dumps(inputs))
    proc = subprocess.run(
        [sys.executable, "-IB", str(work / "scripts" / "task.py"), "--root", str(work), "--action", action, "--inputs", raw_inputs],
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    return proc.returncode, payload


class AudienceLabTests(unittest.TestCase):
    def test_descriptors_and_empty_initial_state(self) -> None:
        app = json.loads((ROOT / "application.yaml").read_text(encoding="utf-8"))
        manifest = json.loads((ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            set(app.keys()),
            {"formatVersion", "applicationId", "version", "displayName", "description",
             "actionsPath", "executorCommand", "evaluatorAction", "stateLayout", "validationCommand"},
        )
        self.assertEqual(app["applicationId"], "audience-lab")
        self.assertEqual(app["evaluatorAction"], "audience-lab.check/v1")
        self.assertEqual(manifest["formatVersion"], "audience-lab.actions/v1")
        self.assertEqual([a["id"] for a in manifest["actions"]],
                         ["audience-lab.check/v1", "audience-lab.query/v1", "audience-lab.save-segment/v1"])
        self.assertEqual(manifest["actions"][0]["mutationPolicy"], "none")
        self.assertEqual(manifest["actions"][1]["mutationPolicy"], "none")
        self.assertEqual(manifest["actions"][2]["mutationPolicy"], "propose_only")

        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            rc, chk = run_cli(work, "check")
            self.assertEqual(rc, 0)
            self.assertEqual(chk["verdict"], "not_yet")
            self.assertIn("24 customers", chk["summary"])

            rc, val = run_cli(work, "validate")
            self.assertEqual(rc, 0)
            self.assertTrue(val["valid"])
            self.assertEqual(val["status"], "empty")

    def test_query_allows_select_and_with_and_blocks_unsafe_sql(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            rc, res = run_cli(work, "query", {
                "sql": "WITH x AS (SELECT region, strftime('%Y-%m', joined_on) AS ym FROM customers) "
                       "SELECT region, COUNT(*) AS n FROM x GROUP BY region ORDER BY region;"
            })
            self.assertEqual(rc, 0)
            self.assertEqual(res["columns"], ["region", "n"])
            self.assertEqual(res["rows"], [["north", 8], ["south", 8], ["west", 8]])
            self.assertFalse(res["truncated"])

            # Literals containing ; and -- must be allowed.
            rc, lit = run_cli(work, "query", {"sql": "SELECT 'a;b--c' AS note"})
            self.assertEqual(rc, 0)
            self.assertEqual(lit["rows"], [["a;b--c"]])

            unsafe_queries = [
                "DELETE FROM customers",
                "PRAGMA table_info(customers)",
                "ATTACH DATABASE 'x.db' AS x",
                "SELECT name FROM sqlite_master",
                "SELECT load_extension('foo')",
                "SELECT randomblob(10)",
                "SELECT 1; SELECT 2",
                "SELECT 1 -- comment",
                "WITH r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) SELECT * FROM r",
            ]
            for bad in unsafe_queries:
                with self.subTest(sql=bad):
                    rc, err = run_cli(work, "query", {"sql": bad})
                    self.assertNotEqual(rc, 0)
                    self.assertIn("error", err)

    def test_save_segment_history_tricky_edges_and_idempotent_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            state_path = work / "state" / "data.json"

            # Cutoff 2026-03-31
            rc, r1 = run_cli(work, "save-segment", {
                "name": "email-100", "asOf": "2026-03-31", "channel": "email", "region": "all", "minimumCents": "10000"
            })
            self.assertEqual(rc, 0)
            self.assertTrue(r1["changed"])
            self.assertEqual(r1["segment"]["memberIds"], ["C001", "C002", "C004", "C009", "C011", "C017", "C018", "C021"])
            self.assertEqual(sum(r1["segment"]["exclusionReasons"].values()) + r1["segment"]["memberCount"], 24)

            # Cutoff 2026-04-30: C010 tie-break opt-in, C014 newer lower event_id wins, C002 opted out, C003 tie-break opt-out
            rc, r2 = run_cli(work, "save-segment", {
                "name": "email-100", "asOf": "2026-04-30", "channel": "email", "region": "all", "minimumCents": "10000"
            })
            self.assertEqual(rc, 0)
            self.assertTrue(r2["changed"])
            self.assertEqual(r2["addedIds"], ["C010", "C014"])
            self.assertEqual(r2["removedIds"], ["C002"])

            # Cutoff 2026-05-31: C007 joined, C012 re-opted-in, C004 & C011 dropped by partial refunds
            rc, r3 = run_cli(work, "save-segment", {
                "name": "email-100", "asOf": "2026-05-31", "channel": "email", "region": "all", "minimumCents": "10000"
            })
            self.assertEqual(rc, 0)
            self.assertEqual(r3["addedIds"], ["C007", "C012"])
            self.assertEqual(r3["removedIds"], ["C004", "C011"])

            # Repeat same snapshot -> no bytes written
            before_bytes = state_path.read_bytes()
            before_mtime = os.stat(state_path).st_mtime_ns
            rc, rep = run_cli(work, "save-segment", {
                "name": "email-100", "asOf": "2026-05-31", "channel": "email", "region": "all", "minimumCents": "10000"
            })
            self.assertEqual(rc, 0)
            self.assertFalse(rep["changed"])
            self.assertEqual(state_path.read_bytes(), before_bytes)
            self.assertEqual(os.stat(state_path).st_mtime_ns, before_mtime)

            # Check passes & validate passes
            rc, chk = run_cli(work, "check")
            self.assertEqual(rc, 0)
            self.assertEqual(chk["verdict"], "passed")
            rc, val = run_cli(work, "validate")
            self.assertEqual(rc, 0)
            self.assertEqual(val["status"], "ok")

            # Region filter + sms channel check
            rc, sms = run_cli(work, "save-segment", {
                "name": "sms-west", "asOf": "2026-06-30", "channel": "sms", "region": "west", "minimumCents": "5000"
            })
            self.assertEqual(rc, 0)
            self.assertEqual(sms["segment"]["memberIds"], ["C017", "C019", "C022", "C023"])

    def test_drift_and_malformed_inputs_and_no_write_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = make_copy(tmp)
            state_path = work / "state" / "data.json"
            orig = state_path.read_bytes()

            bad_calls = [
                ("check", {"extra": "1"}),
                ("validate", {"extra": "1"}),
                ("query", {"sql": "SELECT 1", "extra": "x"}),
                ("save-segment", {"name": "a", "asOf": "2026-02-30", "channel": "email", "region": "all", "minimumCents": "0"}),
                ("save-segment", {"name": "a", "asOf": "2026-06-30", "channel": "email", "region": "all", "minimumCents": "-5"}),
                ("save-segment", {"name": "a", "asOf": "2026-06-30", "channel": "push", "region": "all", "minimumCents": "0"}),
                ("unknown", {}),
                ("check", "{not-json"),
            ]
            for action, inp in bad_calls:
                with self.subTest(action=action, inp=inp):
                    rc, payload = run_cli(work, action, inp)
                    self.assertNotEqual(rc, 0)
                    self.assertIn("error", payload)
                    self.assertEqual(state_path.read_bytes(), orig)

            # Save a valid segment, then tamper it to trigger drift detection.
            rc, _ = run_cli(work, "save-segment", {
                "name": "s1", "asOf": "2026-06-30", "channel": "email", "region": "north", "minimumCents": "0"
            })
            self.assertEqual(rc, 0)
            data = json.loads(state_path.read_text(encoding="utf-8"))
            data["segments"]["s1"]["memberIds"].remove("C001")
            data["segments"]["s1"]["memberCount"] -= 1
            data["segments"]["s1"]["exclusionReasons"]["opted_out"] += 1
            state_path.write_text(json.dumps(data), encoding="utf-8")

            rc, chk = run_cli(work, "check")
            self.assertEqual(rc, 0)
            self.assertEqual(chk["verdict"], "invalid")
            self.assertTrue(any("Drift detected" in f for f in chk["findings"]))
            rc, val = run_cli(work, "validate")
            self.assertNotEqual(rc, 0)
            self.assertFalse(val["valid"])

            # Corrupt demo.json (refund exceeds order total) -> validate fails.
            demo = json.loads((work / "data" / "demo.json").read_text(encoding="utf-8"))
            demo["refunds"].append({"order_id": "O001", "refunded_on": "2026-02-01", "amount_cents": 99999})
            (work / "data" / "demo.json").write_text(json.dumps(demo), encoding="utf-8")
            rc, val = run_cli(work, "validate")
            self.assertNotEqual(rc, 0)
            self.assertFalse(val["valid"])

            # Bool-as-int in demo.json must be rejected.
            demo["refunds"].pop()
            demo["consent"][0]["allowed"] = True
            (work / "data" / "demo.json").write_text(json.dumps(demo), encoding="utf-8")
            rc, val = run_cli(work, "validate")
            self.assertNotEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
