"""Unit tests for the expense-ledger StatePort application (AGPL-3.0-or-later)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PKG_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = PKG_ROOT / "scripts" / "task.py"
EXPECTED_FILES = {
    "application.yaml",
    "actions.yaml",
    "scripts/task.py",
    "state/data.json",
    "README.md",
    "tests/test_task.py",
}


class ExpenseLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "app"
        shutil.copytree(PKG_ROOT, self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(
        self,
        action: str,
        inputs: dict | str | None = None,
        *,
        raw_inputs: str | None = None,
    ) -> tuple[int, dict]:
        if raw_inputs is not None:
            payload = raw_inputs
        elif inputs is None:
            payload = "{}"
        elif isinstance(inputs, str):
            payload = inputs
        else:
            payload = json.dumps(inputs)
        proc = subprocess.run(
            [sys.executable, "-IB", str(SCRIPT), "--root", str(self.root), "--action", action, "--inputs", payload],
            capture_output=True,
            text=True,
            check=False,
        )
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"Expected single JSON line, got stdout={proc.stdout!r}, stderr={proc.stderr!r}")
        return proc.returncode, json.loads(lines[0])

    def state_bytes(self) -> bytes:
        return (self.root / "state" / "data.json").read_bytes()

    def test_package_layout_and_descriptors(self) -> None:
        actual = {
            path.relative_to(PKG_ROOT).as_posix()
            for path in PKG_ROOT.rglob("*")
            if path.is_file()
        }
        self.assertEqual(actual, EXPECTED_FILES)

        app = json.loads((PKG_ROOT / "application.yaml").read_text(encoding="utf-8"))
        self.assertEqual(app["applicationId"], "expense-ledger")
        self.assertEqual(app["displayName"], "Expense ledger")
        self.assertEqual(app["version"], "1.0.0")
        self.assertEqual(app["evaluatorAction"], "expense-ledger.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(actions_doc["formatVersion"], "expense-ledger.actions/v1")
        actions = actions_doc["actions"]
        self.assertEqual(actions[0]["id"], "expense-ledger.check/v1")
        self.assertEqual(actions[0]["mutationPolicy"], "none")
        for action in actions:
            self.assertEqual(action["networkPolicy"], "disabled")
            self.assertFalse(action["inputSchema"]["additionalProperties"])

    def test_empty_state_check_validate_and_brief(self) -> None:
        before = self.state_bytes()
        code, res = self.run_cli("validate")
        self.assertEqual(code, 0)
        self.assertEqual(res["verdict"], "passed")

        code, check = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(check["verdict"], "not_yet")
        self.assertEqual(check["missingReceiptCount"], 0)
        self.assertEqual(check["pendingReimbursementCount"], 0)

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "not_yet")
        self.assertIn("# Expense ledger", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_multi_currency_workflow_and_idempotency(self) -> None:
        eur_expense = {
            "date": "2026-12-01",
            "description": "Train ticket",
            "category": "travel",
            "amountMinor": 1250,
            "currency": "eur",
            "reimbursementStatus": "pending",
            "receiptAttached": True,
            "note": "Return fare",
        }
        code, r1 = self.run_cli("add-expense", eur_expense)
        self.assertEqual(code, 0)
        self.assertFalse(r1["unchanged"])
        eur_id = r1["id"]
        after_first = self.state_bytes()

        # Identical repeat is idempotent
        code, r2 = self.run_cli("expense-ledger.add-expense/v1", eur_expense)
        self.assertEqual(code, 0)
        self.assertTrue(r2["unchanged"])
        self.assertEqual(r2["id"], eur_id)
        self.assertEqual(self.state_bytes(), after_first)

        # Second EUR expense in same category, missing receipt
        code, r3 = self.run_cli(
            "add-expense",
            {
                "date": "2026-12-02",
                "description": "Metro pass",
                "category": "travel",
                "amountMinor": 450,
                "currency": "EUR",
                "reimbursementStatus": "pending",
                "receiptAttached": False,
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(r3["unchanged"])

        # Separate USD expense (personal, missing receipt)
        code, r4 = self.run_cli(
            "add-expense",
            {
                "date": "2026-12-03",
                "description": "Reference book",
                "category": "books",
                "amountMinor": 3999,
                "currency": "USD",
                "reimbursementStatus": "personal",
                "receiptAttached": False,
            },
        )
        self.assertEqual(code, 0)
        usd_id = r4["id"]

        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        self.assertEqual(chk["totalsByCurrency"]["EUR"]["totalMinor"], 1700)
        self.assertEqual(chk["totalsByCurrency"]["EUR"]["pendingMinor"], 1700)
        self.assertEqual(chk["totalsByCurrency"]["EUR"]["byCategoryMinor"]["travel"], 1700)
        self.assertEqual(chk["totalsByCurrency"]["USD"]["totalMinor"], 3999)
        self.assertEqual(chk["totalsByCurrency"]["USD"]["personalMinor"], 3999)
        self.assertEqual(chk["missingReceiptCount"], 2)
        self.assertEqual(chk["pendingReimbursementCount"], 2)

        # Personal expense cannot be marked reimbursed
        code, bad_reimb = self.run_cli("mark-reimbursed", {"expenseId": usd_id})
        self.assertNotEqual(code, 0)
        self.assertEqual(bad_reimb["verdict"], "invalid")

        # Mark first EUR expense reimbursed
        code, reimb = self.run_cli(
            "mark-reimbursed",
            {"expenseId": eur_id, "note": "Paid in batch 4"},
        )
        self.assertEqual(code, 0)
        self.assertFalse(reimb["unchanged"])
        after_reimb = self.state_bytes()

        # Repeating mark-reimbursed without new info is a no-op
        code, reimb_again = self.run_cli("mark-reimbursed", {"expenseId": eur_id})
        self.assertEqual(code, 0)
        self.assertTrue(reimb_again["unchanged"])
        self.assertEqual(self.state_bytes(), after_reimb)

        code, chk_after = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_after["totalsByCurrency"]["EUR"]["reimbursedMinor"], 1250)
        self.assertEqual(chk_after["totalsByCurrency"]["EUR"]["pendingMinor"], 450)
        self.assertEqual(chk_after["pendingReimbursementCount"], 1)

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertIn("17.00 EUR", brief["markdown"])
        self.assertIn("39.99 USD", brief["markdown"])
        self.assertIn("Paid in batch 4", brief["markdown"])

    def test_invalid_inputs_do_not_modify_state(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("add-expense", '{"date": "2026-12-01"}'),
            # Float amounts must be rejected
            (
                "add-expense",
                json.dumps(
                    {
                        "date": "2026-12-01",
                        "description": "Coffee",
                        "category": "food",
                        "amountMinor": 3.5,
                        "currency": "EUR",
                        "reimbursementStatus": "personal",
                        "receiptAttached": True,
                    }
                ),
            ),
            # Boolean is not an integer in Python
            (
                "add-expense",
                json.dumps(
                    {
                        "date": "2026-12-01",
                        "description": "Coffee",
                        "category": "food",
                        "amountMinor": True,
                        "currency": "EUR",
                        "reimbursementStatus": "personal",
                        "receiptAttached": True,
                    }
                ),
            ),
            # Bad date
            (
                "add-expense",
                json.dumps(
                    {
                        "date": "2026-02-30",
                        "description": "Coffee",
                        "category": "food",
                        "amountMinor": 350,
                        "currency": "EUR",
                        "reimbursementStatus": "personal",
                        "receiptAttached": True,
                    }
                ),
            ),
            # Bad currency
            (
                "add-expense",
                json.dumps(
                    {
                        "date": "2026-12-01",
                        "description": "Coffee",
                        "category": "food",
                        "amountMinor": 350,
                        "currency": "EU1",
                        "reimbursementStatus": "personal",
                        "receiptAttached": True,
                    }
                ),
            ),
            ("mark-reimbursed", '{"expenseId": "exp-000000000000"}'),
            ("mark-reimbursed", '{"expenseId": "not-an-id"}'),
        ]
        for action, raw in bad_cases:
            code, res = self.run_cli(action, raw_inputs=raw)
            self.assertNotEqual(code, 0, f"Expected failure for {action} {raw}")
            self.assertIn("summary", res)
            self.assertEqual(self.state_bytes(), before)

    def test_corrupt_state_and_symlink_protection(self) -> None:
        state_file = self.root / "state" / "data.json"
        state_file.write_text("{corrupt", encoding="utf-8")

        code, val = self.run_cli("validate")
        self.assertNotEqual(code, 0)
        self.assertEqual(val["verdict"], "invalid")

        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "invalid")

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "invalid")

        outside = Path(self._tmp.name) / "outside.json"
        outside.write_text(
            (PKG_ROOT / "state" / "data.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        state_file.unlink()
        state_file.symlink_to(outside)
        code, sym_val = self.run_cli("validate")
        self.assertNotEqual(code, 0)
        self.assertEqual(sym_val["verdict"], "invalid")

    def test_error_does_not_leak_full_input_value(self) -> None:
        secret_like = "do-not-echo-this-marker-" + ("x" * 210)
        code, res = self.run_cli(
            "add-expense",
            {
                "date": "2026-12-01",
                "description": secret_like,
                "category": "misc",
                "amountMinor": 100,
                "currency": "EUR",
                "reimbursementStatus": "personal",
                "receiptAttached": False,
            },
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli(
            "add-expense",
            {
                "date": "2026-12-01",
                "description": "Item",
                "category": "misc",
                "amountMinor": 100,
                "currency": "EUR",
                "reimbursementStatus": "personal",
                "receiptAttached": True,
            },
        )
        self.run_cli("brief")
        self.run_cli("check")
        self.run_cli("validate")
        after = {
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, EXPECTED_FILES)


if __name__ == "__main__":
    unittest.main()
