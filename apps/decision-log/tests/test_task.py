"""Unit tests for the decision-log StatePort application (AGPL-3.0-or-later)."""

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


class DecisionLogTests(unittest.TestCase):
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
        self.assertEqual(app["applicationId"], "decision-log")
        self.assertEqual(app["displayName"], "Decision log")
        self.assertEqual(app["version"], "1.0.0")
        self.assertEqual(app["evaluatorAction"], "decision-log.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(actions_doc["formatVersion"], "decision-log.actions/v1")
        for action in actions_doc["actions"]:
            self.assertEqual(action["networkPolicy"], "disabled")
            self.assertFalse(action["inputSchema"]["additionalProperties"])

    def test_empty_state_check_validate_and_brief(self) -> None:
        before = self.state_bytes()
        code, val = self.run_cli("validate")
        self.assertEqual(code, 0)
        self.assertEqual(val["verdict"], "passed")

        code, check = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(check["verdict"], "not_yet")

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "not_yet")
        self.assertIn("# Decision log", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_add_supersede_idempotency_and_brief(self) -> None:
        first_inputs = {
            "title": "Store index in SQLite",
            "context": "Need fast local prefix search.",
            "alternatives": "Plain JSON scan",
            "chosenOption": "SQLite FTS5",
            "status": "accepted",
            "reversalConditions": "Switch if multiple writers are needed.",
            "decidedBy": "maintainer",
            "decidedOn": "2026-12-21",
        }
        code, added = self.run_cli("add-decision", first_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(added["unchanged"])
        old_id = added["id"]
        after_first = self.state_bytes()

        # Idempotent replay does not rewrite file or duplicate entry.
        code, replay = self.run_cli("decision-log.add-decision/v1", first_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(replay["unchanged"])
        self.assertEqual(self.state_bytes(), after_first)

        # Add a proposed decision too.
        code, prop = self.run_cli(
            "add-decision",
            {
                "title": "Add export shortcut",
                "context": "Users ask for one-key Markdown export.",
                "chosenOption": "Ctrl+E shortcut",
                "status": "proposed",
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(prop["unchanged"])

        # Supersede first decision without deleting history.
        sup_inputs = {
            "oldDecisionId": old_id,
            "title": "Store index in plain JSON",
            "context": "Dataset stayed small and diffs matter.",
            "alternatives": "Keep SQLite FTS5",
            "chosenOption": "Plain JSON file",
            "status": "accepted",
            "reversalConditions": "Switch back if search takes over 200 ms.",
            "reason": "Easier to inspect and diff.",
            "decidedBy": "maintainer",
            "decidedOn": "2026-12-22",
        }
        code, sup = self.run_cli("supersede-decision", sup_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(sup["unchanged"])
        new_id = sup["id"]
        after_sup = self.state_bytes()

        # Replaying identical supersede is idempotent.
        code, sup_replay = self.run_cli("decision-log.supersede-decision/v1", sup_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(sup_replay["unchanged"])
        self.assertEqual(self.state_bytes(), after_sup)

        # Superseding an already superseded decision fails cleanly.
        code, sup_again = self.run_cli(
            "supersede-decision",
            {
                "oldDecisionId": old_id,
                "title": "Third option",
                "context": "Trying to overwrite history.",
                "chosenOption": "CSV",
            },
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(sup_again["verdict"], "invalid")
        self.assertEqual(self.state_bytes(), after_sup)

        data = json.loads((self.root / "state" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["decisions"]), 3)
        self.assertEqual(data["decisions"][0]["id"], old_id)
        self.assertEqual(data["decisions"][0]["status"], "superseded")
        self.assertEqual(data["decisions"][0]["supersededBy"], new_id)
        self.assertEqual(data["decisions"][2]["id"], new_id)
        self.assertEqual(data["decisions"][2]["supersedes"], old_id)

        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        self.assertIn("Total: 3", chk["summary"])
        self.assertIn("Accepted: 1", chk["summary"])
        self.assertIn("Proposed: 1", chk["summary"])
        self.assertIn("Superseded: 1", chk["summary"])

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "passed")
        self.assertIn(old_id, brief["markdown"])
        self.assertIn(new_id, brief["markdown"])
        self.assertIn("Easier to inspect and diff.", brief["markdown"])
        self.assertNotIn("—", brief["markdown"])

    def test_invalid_inputs_and_unknown_old_id(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("add-decision", '{"title": "t", "context": "c"}'),
            ("add-decision", '{"title": "   ", "context": "c", "chosenOption": "o"}'),
            ("add-decision", '{"title": "t", "context": "c", "chosenOption": "o", "status": "bogus"}'),
            ("add-decision", '{"title": "t", "context": "c\\u0000x", "chosenOption": "o"}'),
            ("add-decision", '{"title": "t", "context": "c", "chosenOption": "o", "title": "dup"}'),
            ("supersede-decision", '{"oldDecisionId": "dec-000000000000", "title": "t", "context": "c", "chosenOption": "o"}'),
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

        outside = Path(self._tmp.name) / "outside.json"
        outside.write_text((PKG_ROOT / "state" / "data.json").read_text(encoding="utf-8"), encoding="utf-8")
        state_file.unlink()
        state_file.symlink_to(outside)
        code, sym_val = self.run_cli("validate")
        self.assertNotEqual(code, 0)
        self.assertEqual(sym_val["verdict"], "invalid")

    def test_error_does_not_leak_full_input_value(self) -> None:
        secret_like = "do-not-echo-this-marker-" + ("x" * 200)
        code, res = self.run_cli(
            "add-decision",
            {"title": secret_like, "context": "c", "chosenOption": "o"},
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli("add-decision", {"title": "t", "context": "c", "chosenOption": "o"})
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
