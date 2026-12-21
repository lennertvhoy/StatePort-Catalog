"""Unit tests for the meeting-notes StatePort application (AGPL-3.0-or-later)."""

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


class MeetingNotesTests(unittest.TestCase):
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
        self.assertEqual(app["applicationId"], "meeting-notes")
        self.assertEqual(app["displayName"], "Meeting notes")
        self.assertEqual(app["version"], "1.0.0")
        self.assertEqual(app["evaluatorAction"], "meeting-notes.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(actions_doc["formatVersion"], "meeting-notes.actions/v1")
        actions = actions_doc["actions"]
        self.assertEqual(actions[0]["id"], "meeting-notes.check/v1")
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
        self.assertEqual(check["openActionCount"], 0)
        self.assertEqual(check["meetingCount"], 0)

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "not_yet")
        self.assertIn("# Meeting notes", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_record_order_complete_and_idempotency(self) -> None:
        mtg_inputs = {
            "date": "2026-12-01",
            "topic": "Release checklist",
            "attendees": "Sam (maintainer), Priya (tester)",
            "keyNotes": "Smoke test passed.\nDocs draft ready.",
            "decisions": "Ship 1.0.0 on Friday.",
            "actionItems": (
                "Publish notes | Sam | 2026-12-05\n"
                "Check checksums | Priya | 2026-12-03\n"
                "Archive draft"
            ),
        }
        code, r1 = self.run_cli("record-meeting", mtg_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(r1["unchanged"])
        self.assertEqual(len(r1["actionIds"]), 3)
        after_first = self.state_bytes()

        # Identical repeat is idempotent
        code, r2 = self.run_cli("meeting-notes.record-meeting/v1", mtg_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(r2["unchanged"])
        self.assertEqual(self.state_bytes(), after_first)

        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        self.assertEqual(chk["meetingCount"], 1)
        self.assertEqual(chk["decisionCount"], 1)
        self.assertEqual(chk["openActionCount"], 3)
        self.assertEqual(chk["completedActionCount"], 0)
        # Open actions must be ordered by due date, undated last
        due_order = [a["dueDate"] for a in chk["openActions"]]
        self.assertEqual(due_order, ["2026-12-03", "2026-12-05", ""])

        earliest_id = chk["openActions"][0]["id"]
        code, done_res = self.run_cli("complete-action", {"actionId": earliest_id})
        self.assertEqual(code, 0)
        self.assertFalse(done_res["unchanged"])
        after_done = self.state_bytes()

        # Completing an already-done action is a no-op
        code, done_again = self.run_cli("complete-action", {"actionId": earliest_id})
        self.assertEqual(code, 0)
        self.assertTrue(done_again["unchanged"])
        self.assertEqual(self.state_bytes(), after_done)

        code, chk_after = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_after["openActionCount"], 2)
        self.assertEqual(chk_after["completedActionCount"], 1)

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertIn("Release checklist", brief["markdown"])
        self.assertIn("Ship 1.0.0 on Friday.", brief["markdown"])
        self.assertIn("[done]", brief["markdown"])
        self.assertIn("Publish notes", brief["markdown"])

    def test_invalid_inputs_do_not_modify_state(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("record-meeting", '{"date": "2026-12-01"}'),
            ("record-meeting", '{"date": "2026-02-30", "topic": "Sync"}'),
            ("record-meeting", '{"date": "2026-12-01", "topic": "   "}'),
            ("record-meeting", '{"date": "2026-12-01", "topic": "Sync", "actionItems": "Task | Owner | 2026-99-01"}'),
            ("record-meeting", '{"date": "2026-12-01", "topic": "Sync", "actionItems": "a | b | 2026-12-01 | extra"}'),
            ("complete-action", '{"actionId": "act-000000000000"}'),
            ("complete-action", '{"actionId": "bad-id"}'),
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
        secret_like = "do-not-echo-this-marker-" + ("x" * 180)
        code, res = self.run_cli(
            "record-meeting",
            {"date": "2026-12-01", "topic": secret_like},
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli("record-meeting", {"date": "2026-12-01", "topic": "Quick sync"})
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
