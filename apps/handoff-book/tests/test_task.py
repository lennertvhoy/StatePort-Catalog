"""Unit tests for the handoff-book StatePort application (AGPL-3.0-or-later)."""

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


class HandoffBookTests(unittest.TestCase):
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
        self.assertEqual(
            set(app.keys()),
            {
                "formatVersion",
                "applicationId",
                "version",
                "displayName",
                "description",
                "actionsPath",
                "executorCommand",
                "evaluatorAction",
                "stateLayout",
                "validationCommand",
            },
        )
        self.assertEqual(app["applicationId"], "handoff-book")
        self.assertEqual(app["displayName"], "Project handoff")
        self.assertEqual(app["evaluatorAction"], "handoff-book.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(actions_doc.keys()), {"formatVersion", "actions"})
        self.assertEqual(actions_doc["formatVersion"], "handoff-book.actions/v1")
        actions = actions_doc["actions"]
        self.assertEqual(actions[0]["id"], "handoff-book.check/v1")
        self.assertEqual(actions[0]["mutationPolicy"], "none")
        for action in actions:
            self.assertEqual(
                set(action.keys()),
                {
                    "formatVersion",
                    "id",
                    "displayName",
                    "purpose",
                    "mutationPolicy",
                    "networkPolicy",
                    "inputSchema",
                    "outputSchema",
                    "contextPolicy",
                    "requiredCapabilities",
                    "timeoutSeconds",
                    "budgetDefaults",
                },
            )
            schema = action["inputSchema"]
            self.assertFalse(schema["additionalProperties"])
            for prop_name, prop in schema["properties"].items():
                self.assertEqual(prop["type"], "string")
                self.assertTrue(prop["title"])
                self.assertIn("maxLength", prop)
                if prop_name in schema["required"]:
                    self.assertEqual(prop["minLength"], 1)

    def test_empty_state_check_validate_and_brief(self) -> None:
        before = self.state_bytes()
        code, res = self.run_cli("validate")
        self.assertEqual(code, 0)
        self.assertEqual(res["verdict"], "passed")

        code, check = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(check["verdict"], "not_yet")
        self.assertTrue(check["summary"])
        self.assertTrue(check["findings"])

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "not_yet")
        self.assertIn("# Project handoff", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_full_handoff_workflow_and_idempotency(self) -> None:
        snap_inputs = {
            "projectName": "Lantern Notes",
            "projectAim": "Offline markdown indexer.",
            "lastVerifiedRevision": "rev-042",
            "checksRun": "tokenizer tests",
            "checkOutcome": "mixed",
            "failingOrUnknown": "Hyphen handling unverified.",
            "nextAction": "Add hyphen test.",
        }
        code, res1 = self.run_cli("save-progress", snap_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(res1["unchanged"])
        after_first = self.state_bytes()

        # Repeating identical input must not duplicate or rewrite bytes.
        code, res2 = self.run_cli("handoff-book.save-progress/v1", snap_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(res2["unchanged"])
        self.assertEqual(self.state_bytes(), after_first)

        # Follow-up snapshot with empty optional fields preserves project name/aim.
        code, res3 = self.run_cli(
            "save-progress",
            {
                "projectName": "",
                "lastVerifiedRevision": "rev-043",
                "nextAction": "Run index benchmark.",
                "checkOutcome": "passed",
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(res3["unchanged"])

        code, open_res = self.run_cli(
            "open-decision",
            {
                "decisionKey": "index-format",
                "question": "SQLite or JSON?",
                "options": "SQLite FTS5, JSON",
                "impact": "Blocks storage.",
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(open_res["unchanged"])

        code, check_pending = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(check_pending["verdict"], "passed")
        self.assertIn("Pending decisions: 1", check_pending["summary"])
        self.assertFalse(any("Hyphen" in f for f in check_pending["findings"]))
        self.assertTrue(any("index-format" in f for f in check_pending["findings"]))

        code, dec_res = self.run_cli(
            "record-decision",
            {
                "decisionKey": "index-format",
                "chosenOption": "SQLite FTS5",
                "reason": "Fast prefix queries.",
                "decidedBy": "maintainer",
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(dec_res["unchanged"])
        after_dec = self.state_bytes()

        # Replaying old open-decision or identical record-decision is harmless.
        code, replay_open = self.run_cli(
            "open-decision",
            {
                "decisionKey": "index-format",
                "question": "SQLite or JSON?",
                "options": "SQLite FTS5, JSON",
                "impact": "Blocks storage.",
            },
        )
        self.assertEqual(code, 0)
        self.assertTrue(replay_open["unchanged"])
        code, replay_dec = self.run_cli(
            "record-decision",
            {
                "decisionKey": "index-format",
                "chosenOption": "SQLite FTS5",
                "reason": "Fast prefix queries.",
                "decidedBy": "maintainer",
            },
        )
        self.assertEqual(code, 0)
        self.assertTrue(replay_dec["unchanged"])
        self.assertEqual(self.state_bytes(), after_dec)

        data = json.loads((self.root / "state" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["name"], "Lantern Notes")
        self.assertEqual(len(data["snapshots"]), 2)
        self.assertEqual(len(data["decisions"]), 2)
        self.assertEqual(data["decisions"][0]["status"], "pending")
        self.assertEqual(data["decisions"][1]["status"], "decided")
        self.assertEqual(data["decisions"][1]["question"], "SQLite or JSON?")

        # Revising a decision preserves prior pending and decided entries.
        code, rev_res = self.run_cli(
            "record-decision",
            {
                "decisionKey": "index-format",
                "chosenOption": "Plain JSON",
                "reason": "Keep zero extra schema migrations for now.",
                "decidedBy": "maintainer",
            },
        )
        self.assertEqual(code, 0)
        self.assertFalse(rev_res["unchanged"])
        data = json.loads((self.root / "state" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["decisions"]), 3)
        self.assertEqual(data["decisions"][1]["chosenOption"], "SQLite FTS5")
        self.assertEqual(data["decisions"][2]["chosenOption"], "Plain JSON")

        code, check_done = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(check_done["verdict"], "passed")
        self.assertIn("Pending decisions: 0", check_done["summary"])
        self.assertIn("Recorded decisions: 1", check_done["summary"])
        self.assertTrue(any("Plain JSON" in f for f in check_done["findings"]))
        self.assertTrue(any("self-reported" in f for f in check_done["findings"]))

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "passed")
        self.assertIn("# Project handoff: Lantern Notes", brief["markdown"])
        self.assertIn("Plain JSON", brief["markdown"])
        self.assertIn("rev-042", brief["markdown"])
        self.assertIn("rev-043", brief["markdown"])
        self.assertIn("self-reported", brief["markdown"])

    def test_invalid_inputs_do_not_modify_state(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("save-progress", '{"lastVerifiedRevision": "r1"}'),
            ("save-progress", '{"lastVerifiedRevision": "   ", "nextAction": "x"}'),
            ("save-progress", '{"lastVerifiedRevision": "r1", "nextAction": "x", "checkOutcome": "bogus"}'),
            ("save-progress", '{"lastVerifiedRevision": "r1", "nextAction": "x", "extra": "y"}'),
            ("save-progress", '["not-an-object"]'),
            ("save-progress", '{"lastVerifiedRevision": "r1", "nextAction": "x", "nextAction": "y"}'),
            ("open-decision", '{"decisionKey": "k", "question": "a\\u0000b"}'),
            ("record-decision", '{"decisionKey": "k", "chosenOption": "a", "reason": "' + ("r" * 601) + '"}'),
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

        code, edit = self.run_cli(
            "save-progress",
            {"lastVerifiedRevision": "r1", "nextAction": "fix"},
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(state_file.read_text(encoding="utf-8"), "{corrupt")

        # Symlink escape rejected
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
        secret_like = "do-not-echo-this-marker-" + ("x" * 150)
        code, res = self.run_cli(
            "save-progress",
            {"lastVerifiedRevision": secret_like, "nextAction": "go"},
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli("save-progress", {"lastVerifiedRevision": "r1", "nextAction": "go"})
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
