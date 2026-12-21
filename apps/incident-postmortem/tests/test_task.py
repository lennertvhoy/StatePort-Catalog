"""Unit tests for the incident-postmortem StatePort application (AGPL-3.0-or-later)."""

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


class IncidentPostmortemTests(unittest.TestCase):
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
        self.assertEqual(app["applicationId"], "incident-postmortem")
        self.assertEqual(app["displayName"], "Incident postmortem")
        self.assertEqual(app["version"], "1.0.0")
        self.assertEqual(app["evaluatorAction"], "incident-postmortem.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(actions_doc["formatVersion"], "incident-postmortem.actions/v1")
        actions = actions_doc["actions"]
        self.assertEqual(actions[0]["id"], "incident-postmortem.check/v1")
        self.assertEqual(actions[0]["mutationPolicy"], "none")
        for action in actions:
            self.assertEqual(action["networkPolicy"], "disabled")
            self.assertFalse(action["inputSchema"]["additionalProperties"])

    def test_empty_state_check_validate_and_brief(self) -> None:
        before = self.state_bytes()
        code, val = self.run_cli("validate")
        self.assertEqual(code, 0)
        self.assertEqual(val["verdict"], "passed")

        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "not_yet")

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "not_yet")
        self.assertIn("# Incident postmortem", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_full_postmortem_workflow_and_idempotency(self) -> None:
        sum_inputs = {
            "title": "API timeout during peak traffic",
            "severity": "high",
            "summary": "Requests timed out for 18 minutes after a config reload.",
            "impact": "Roughly 12 percent of checkout requests failed.",
        }
        code, s1 = self.run_cli("set-summary", sum_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(s1["unchanged"])
        after_s1 = self.state_bytes()

        code, s_dup = self.run_cli("incident-postmortem.set-summary/v1", sum_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(s_dup["unchanged"])
        self.assertEqual(self.state_bytes(), after_s1)

        code, chk_missing = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_missing["verdict"], "not_yet")
        self.assertTrue(any("Missing root cause" in f for f in chk_missing["findings"]))

        # Add events out of chronological order; brief must sort them.
        code, e_late = self.run_cli(
            "add-event",
            {"timestamp": "2026-05-01T14:23Z", "description": "Rolled back pool size change.", "actor": "on-call"},
        )
        self.assertEqual(code, 0)
        self.assertFalse(e_late["unchanged"])

        evt_early = {"timestamp": "2026-05-01T14:05Z", "description": "Error rate alert fired.", "actor": "monitor"}
        code, e_early = self.run_cli("add-event", evt_early)
        self.assertEqual(code, 0)
        after_evt = self.state_bytes()

        code, e_dup = self.run_cli("add-event", evt_early)
        self.assertEqual(code, 0)
        self.assertTrue(e_dup["unchanged"])
        self.assertEqual(self.state_bytes(), after_evt)

        act_inputs = {
            "actionKey": "pool-alert",
            "description": "Add alert when connection pool wait exceeds 200ms.",
            "owner": "platform",
        }
        code, a1 = self.run_cli("add-action", act_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(a1["unchanged"])
        after_act = self.state_bytes()

        code, a_dup = self.run_cli("add-action", act_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(a_dup["unchanged"])
        self.assertEqual(self.state_bytes(), after_act)

        # Record root cause; open prevention action should still flag not_yet.
        code, s2 = self.run_cli(
            "set-summary",
            {
                "title": "API timeout during peak traffic",
                "severity": "high",
                "summary": "Requests timed out for 18 minutes after a config reload.",
                "rootCause": "Connection pool max size was halved in the reload template.",
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(s2["unchanged"])

        code, chk_open = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_open["verdict"], "not_yet")
        self.assertIn("Root cause: recorded", chk_open["summary"])
        self.assertIn("Open actions: 1", chk_open["summary"])

        # Close prevention action; history preserves original open entry.
        close_inputs = {
            "actionKey": "pool-alert",
            "resolution": "Alert rule deployed and tested in staging.",
            "closedBy": "platform-lead",
        }
        code, c1 = self.run_cli("close-action", close_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(c1["unchanged"])
        after_close = self.state_bytes()

        code, c_dup = self.run_cli("close-action", close_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(c_dup["unchanged"])
        self.assertEqual(self.state_bytes(), after_close)

        data = json.loads((self.root / "state" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["actions"]), 2)
        self.assertEqual(data["actions"][0]["status"], "open")
        self.assertEqual(data["actions"][1]["status"], "done")
        self.assertEqual(
            data["summary"]["impact"],
            "Roughly 12 percent of checkout requests failed.",
        )

        code, chk_done = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_done["verdict"], "passed")
        self.assertIn("Open actions: 0", chk_done["summary"])
        self.assertIn("Done actions: 1", chk_done["summary"])

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "passed")
        md = brief["markdown"]
        self.assertLess(md.index("14:05Z"), md.index("14:23Z"))
        self.assertIn("Connection pool max size was halved", md)
        self.assertIn("Alert rule deployed and tested in staging.", md)

    def test_invalid_inputs_do_not_modify_state(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("set-summary", '{"title": "x", "severity": "high"}'),
            ("set-summary", '{"title": "x", "severity": "extreme", "summary": "s"}'),
            ("set-summary", '{"title": "   ", "severity": "low", "summary": "s"}'),
            ("add-event", '{"timestamp": "2026-05-01T00:00Z"}'),
            ("add-action", '{"actionKey": "k"}'),
            ("close-action", '{"actionKey": "missing-key", "resolution": "done"}'),
            ("add-event", '["not-an-object"]'),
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
        secret_like = "do-not-echo-this-marker-" + ("x" * 220)
        code, res = self.run_cli(
            "set-summary",
            {"title": secret_like, "severity": "low", "summary": "ok"},
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli(
            "set-summary",
            {"title": "Sample outage", "severity": "low", "summary": "Short blip."},
        )
        self.run_cli("check")
        self.run_cli("brief")
        self.run_cli("validate")
        after = {
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, EXPECTED_FILES)


if __name__ == "__main__":
    unittest.main()
