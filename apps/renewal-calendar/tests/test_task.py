"""Tests for the Renewal calendar executor."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = APP_ROOT / "scripts" / "task.py"


class RenewalCalendarTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        state_dir = self.root / "state"
        state_dir.mkdir(parents=True)
        self.state_file = state_dir / "data.json"
        self.state_file.write_bytes((APP_ROOT / "state" / "data.json").read_bytes())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_action(self, action: str, inputs: dict[str, object] | str = "{}") -> tuple[int, dict[str, object]]:
        raw = inputs if isinstance(inputs, str) else json.dumps(inputs)
        proc = subprocess.run(
            [sys.executable, "-IB", str(SCRIPT), "--root", str(self.root), "--action", action, "--inputs", raw],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.stderr, "")
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"Expected single JSON line, got: {proc.stdout!r}")
        return proc.returncode, json.loads(lines[0])

    def read_state(self) -> dict[str, object]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def test_empty_state_validate_and_check(self) -> None:
        code, val = self.run_action("validate")
        self.assertEqual(code, 0)
        self.assertTrue(val["valid"])

        before = self.state_file.read_bytes()
        code, chk = self.run_action("check", {"asOf": "2026-01-15"})
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "not_yet")
        self.assertEqual(self.state_file.read_bytes(), before)

    def test_add_check_currency_totals_and_ordering(self) -> None:
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "Zeta Cloud",
                    "cost": "10.00",
                    "currency": "usd",
                    "cadence": "monthly",
                    "nextBillingDate": "2026-01-20",
                    "noticeDays": "5",
                },
            )[0],
            0,
        )
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "Alpha News",
                    "cost": "120.50",
                    "currency": "EUR",
                    "cadence": "yearly",
                    "nextBillingDate": "2026-02-05",
                    "noticeDays": "14",
                },
            )[0],
            0,
        )
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "Beta Music",
                    "cost": "9.99",
                    "currency": "EUR",
                    "cadence": "monthly",
                    "nextBillingDate": "2026-01-10",
                },
            )[0],
            0,
        )
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "Later Domain",
                    "cost": "15.125",
                    "currency": "EUR",
                    "cadence": "yearly",
                    "nextBillingDate": "2026-10-01",
                    "noticeDays": "10",
                },
            )[0],
            0,
        )
        code, chk = self.run_action("check", {"asOf": "2026-01-16"})
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        findings = chk["findings"]
        self.assertTrue(findings[0].startswith("Overdue billing: Beta Music"))
        self.assertTrue(findings[1].startswith("Notice missed: Zeta Cloud"))
        self.assertTrue(findings[2].startswith("Notice upcoming: Alpha News"))
        self.assertIn("Scheduled later: 1 active renewal(s)", findings[3])
        self.assertIn("Annual total (EUR): 255.505/year across 3 active renewal(s).", findings[4])
        self.assertIn("Annual total (USD): 120.00/year across 1 active renewal(s).", findings[5])

        # Exact predictable ordering across repeated runs
        self.assertEqual(self.run_action("check", {"asOf": "2026-01-16"})[1], chk)

    def test_advance_preserves_month_end_and_leap_day_anchors(self) -> None:
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "MonthEnd",
                    "cost": "5.00",
                    "currency": "EUR",
                    "cadence": "monthly",
                    "nextBillingDate": "2026-01-31",
                    "noticeDays": "3",
                },
            )[0],
            0,
        )
        self.assertEqual(
            self.run_action("advance", {"name": "MonthEnd", "expectedBillingDate": "2026-01-31"})[0],
            0,
        )
        self.assertEqual(self.read_state()["renewals"][0]["nextBillingDate"], "2026-02-28")

        # Stale date refused without mutation
        before = self.state_file.read_bytes()
        code, err = self.run_action("advance", {"name": "MonthEnd", "expectedBillingDate": "2026-01-31"})
        self.assertNotEqual(code, 0)
        self.assertIn("Stale", str(err["error"]))
        self.assertEqual(self.state_file.read_bytes(), before)

        self.assertEqual(
            self.run_action("advance", {"name": "MonthEnd", "expectedBillingDate": "2026-02-28"})[0],
            0,
        )
        self.assertEqual(self.read_state()["renewals"][0]["nextBillingDate"], "2026-03-31")

        # Leap-day yearly anchor
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "LeapYear",
                    "cost": "24.00",
                    "currency": "USD",
                    "cadence": "yearly",
                    "nextBillingDate": "2024-02-29",
                },
            )[0],
            0,
        )
        for expected, after in [
            ("2024-02-29", "2025-02-28"),
            ("2025-02-28", "2026-02-28"),
            ("2026-02-28", "2027-02-28"),
            ("2027-02-28", "2028-02-29"),
        ]:
            self.assertEqual(
                self.run_action("advance", {"name": "LeapYear", "expectedBillingDate": expected})[0],
                0,
            )
            self.assertEqual(self.read_state()["renewals"][1]["nextBillingDate"], after)

    def test_cancel_retains_inactive_record_and_allows_resubscribe(self) -> None:
        self.run_action(
            "add-renewal",
            {
                "name": "Streaming",
                "cost": "12.00",
                "currency": "EUR",
                "cadence": "monthly",
                "nextBillingDate": "2026-03-01",
            },
        )
        code, _ = self.run_action("cancel", {"name": "Streaming", "canceledOn": "2026-02-15"})
        self.assertEqual(code, 0)
        rec = self.read_state()["renewals"][0]
        self.assertEqual(rec["status"], "canceled")
        self.assertEqual(rec["canceledOn"], "2026-02-15")

        # Canceling again fails without modifying bytes
        before = self.state_file.read_bytes()
        self.assertNotEqual(self.run_action("cancel", {"name": "Streaming"})[0], 0)
        self.assertEqual(self.state_file.read_bytes(), before)

        # Check still passes with retained inactive record
        code, chk = self.run_action("check", {"asOf": "2026-02-20"})
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        self.assertIn("0 active, 1 canceled", chk["summary"])

        # Re-subscribing after cancellation succeeds
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "Streaming",
                    "cost": "15.00",
                    "currency": "EUR",
                    "cadence": "monthly",
                    "nextBillingDate": "2026-04-01",
                },
            )[0],
            0,
        )
        self.assertEqual(len(self.read_state()["renewals"]), 2)

    def test_duplicates_invalid_inputs_and_no_write_on_failure(self) -> None:
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "Docs",
                    "cost": "0.00",
                    "currency": "GBP",
                    "cadence": "yearly",
                    "nextBillingDate": "2026-06-01",
                    "noticeDays": "",
                },
            )[0],
            0,
        )
        before = self.state_file.read_bytes()
        bad_calls: list[tuple[str, dict[str, object] | str]] = [
            ("add-renewal", {"name": "docs", "cost": "1.00", "currency": "GBP", "cadence": "yearly", "nextBillingDate": "2026-06-01"}),
            ("add-renewal", {"name": "Neg", "cost": "-1.00", "currency": "EUR", "cadence": "monthly", "nextBillingDate": "2026-06-01"}),
            ("add-renewal", {"name": "BadAmt", "cost": "12.3456789", "currency": "EUR", "cadence": "monthly", "nextBillingDate": "2026-06-01"}),
            ("add-renewal", {"name": "Sci", "cost": "1e3", "currency": "EUR", "cadence": "monthly", "nextBillingDate": "2026-06-01"}),
            ("add-renewal", {"name": "BadDate", "cost": "1.00", "currency": "EUR", "cadence": "monthly", "nextBillingDate": "2026-02-29"}),
            ("add-renewal", {"name": "BadCur", "cost": "1.00", "currency": "EU", "cadence": "monthly", "nextBillingDate": "2026-06-01"}),
            ("add-renewal", {"name": "Underflow", "cost": "1.00", "currency": "EUR", "cadence": "monthly", "nextBillingDate": "0001-01-05", "noticeDays": "10"}),
            ("add-renewal", {"name": "Extra", "cost": "1.00", "currency": "EUR", "cadence": "monthly", "nextBillingDate": "2026-06-01", "extra": "x"}),
            ("check", {"asOf": "2026-13-01"}),
            ("check", {"extra": "1"}),
            ("validate", {"extra": "1"}),
            ("add-renewal", "{not-json"),
            ("unknown", {}),
        ]
        for action, payload in bad_calls:
            code, _ = self.run_action(action, payload)
            self.assertNotEqual(code, 0, f"Expected failure for {action} {payload!r}")
            self.assertEqual(self.state_file.read_bytes(), before)

    def test_boundary_advance_at_year_9999(self) -> None:
        self.assertEqual(
            self.run_action(
                "add-renewal",
                {
                    "name": "FarFuture",
                    "cost": "1.00",
                    "currency": "EUR",
                    "cadence": "yearly",
                    "nextBillingDate": "9999-12-31",
                },
            )[0],
            0,
        )
        before = self.state_file.read_bytes()
        code, _ = self.run_action("advance", {"name": "FarFuture", "expectedBillingDate": "9999-12-31"})
        self.assertNotEqual(code, 0)
        self.assertEqual(self.state_file.read_bytes(), before)

    def test_corrupt_state_reported_by_validate_and_check(self) -> None:
        self.state_file.write_text("{broken", encoding="utf-8")
        code, val = self.run_action("validate")
        self.assertNotEqual(code, 0)
        self.assertFalse(val["valid"])
        code, chk = self.run_action("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "invalid")

        # Duplicate active records in state
        self.state_file.write_text(
            json.dumps(
                {
                    "formatVersion": "renewal-calendar.state/v1",
                    "renewals": [
                        {
                            "name": "Dup",
                            "cost": "1.00",
                            "currency": "EUR",
                            "cadence": "monthly",
                            "nextBillingDate": "2026-01-15",
                            "anchorDay": 15,
                            "anchorMonth": 1,
                            "noticeDays": 0,
                            "status": "active",
                            "canceledOn": None,
                        },
                        {
                            "name": "dup",
                            "cost": "2.00",
                            "currency": "EUR",
                            "cadence": "monthly",
                            "nextBillingDate": "2026-01-15",
                            "anchorDay": 15,
                            "anchorMonth": 1,
                            "noticeDays": 0,
                            "status": "active",
                            "canceledOn": None,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.assertNotEqual(self.run_action("validate")[0], 0)
        self.assertEqual(self.run_action("check")[1]["verdict"], "invalid")


if __name__ == "__main__":
    unittest.main()
