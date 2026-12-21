"""Unit tests for the lesson-prep StatePort application (AGPL-3.0-or-later)."""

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


class LessonPrepTests(unittest.TestCase):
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
        self.assertEqual(app["applicationId"], "lesson-prep")
        self.assertEqual(app["displayName"], "Lesson prep")
        self.assertEqual(app["version"], "1.0.0")
        self.assertEqual(app["evaluatorAction"], "lesson-prep.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(actions_doc["formatVersion"], "lesson-prep.actions/v1")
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
        self.assertIn("# Lesson plan", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_full_lesson_workflow_timing_and_idempotency(self) -> None:
        lesson_inputs = {
            "title": "Intro to Git",
            "objective": "Students can stage and commit changes locally.",
            "targetMinutes": 60,
            "materials": "Slides, starter repo",
            "materialsStatus": "not_ready",
            "demoStatus": "not_checked",
        }
        code, res = self.run_cli("set-lesson", lesson_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(res["unchanged"])
        after_lesson = self.state_bytes()

        # Idempotent replay does not rewrite bytes.
        code, replay = self.run_cli("lesson-prep.set-lesson/v1", lesson_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(replay["unchanged"])
        self.assertEqual(self.state_bytes(), after_lesson)

        # Add blocks out of order to verify sorting.
        block2 = {"title": "Lab", "minutes": 45, "activity": "Pair exercise", "order": 2}
        code, b2 = self.run_cli("add-block", block2)
        self.assertEqual(code, 0)
        self.assertFalse(b2["unchanged"])

        code, b2_replay = self.run_cli("add-block", block2)
        self.assertEqual(code, 0)
        self.assertTrue(b2_replay["unchanged"])

        code, b1 = self.run_cli("add-block", {"title": "Intro", "minutes": 20, "order": 1})
        self.assertEqual(code, 0)
        self.assertFalse(b1["unchanged"])

        # Over budget (65 > 60) + materials/demo not ready => not_yet.
        code, chk_over = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_over["verdict"], "not_yet")
        self.assertTrue(any("5 min over" in f for f in chk_over["findings"]))
        self.assertTrue(any("Materials" in f for f in chk_over["findings"]))
        self.assertTrue(any("Demo" in f for f in chk_over["findings"]))

        # Raise target to 65 and mark materials ready + demo verified => passed.
        code, _ = self.run_cli(
            "set-lesson",
            {
                "title": "Intro to Git",
                "objective": "Students can stage and commit changes locally.",
                "targetMinutes": 65,
                "materialsStatus": "ready",
                "demoStatus": "verified",
            },
        )
        self.assertEqual(code, 0)

        code, chk_ok = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk_ok["verdict"], "passed")
        self.assertIn("65/65 min", chk_ok["summary"])

        # Record reflection and check idempotency.
        ref_inputs = {
            "summary": "Finished on time.",
            "whatWorked": "Pair debugging.",
            "whatToChange": "Add one extra prompt.",
            "actualMinutes": 63,
            "recordedOn": "2026-12-21",
        }
        code, r1 = self.run_cli("record-reflection", ref_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(r1["unchanged"])
        code, r2 = self.run_cli("lesson-prep.record-reflection/v1", ref_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(r2["unchanged"])

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "passed")
        self.assertLess(brief["markdown"].index("Intro"), brief["markdown"].index("Lab"))
        self.assertIn("Pair debugging.", brief["markdown"])
        self.assertNotIn("—", brief["markdown"])

    def test_invalid_inputs_do_not_modify_state(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("set-lesson", '{"title": "t", "objective": "o", "targetMinutes": 2}'),
            ("set-lesson", '{"title": "t", "objective": "o", "targetMinutes": "60"}'),
            ("set-lesson", '{"title": "t", "objective": "o", "targetMinutes": true}'),
            ("add-block", '{"title": "t", "minutes": 0}'),
            ("add-block", '{"title": "t\\u0000x", "minutes": 10}'),
            ("record-reflection", '{"summary": "   "}'),
            ("record-reflection", '{"summary": "ok", "actualMinutes": 0}'),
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
            "add-block",
            {"title": secret_like, "minutes": 10},
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli("set-lesson", {"title": "t", "objective": "o", "targetMinutes": 30})
        self.run_cli("add-block", {"title": "b", "minutes": 15})
        self.run_cli("record-reflection", {"summary": "s"})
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
