from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "task.py"
EXPECTED_FILES = {
    "application.yaml",
    "actions.yaml",
    "scripts/task.py",
    "state/data.json",
    "README.md",
    "tests/test_task.py",
}


class RecallPracticeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        shutil.copytree(REPO_ROOT / "state", self.work / "state")
        shutil.copytree(REPO_ROOT / "scripts", self.work / "scripts")
        self.data_file = self.work / "state" / "data.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(
        self, action: str, inputs: dict[str, object] | str = "{}"
    ) -> tuple[int, dict[str, object]]:
        raw_inputs = inputs if isinstance(inputs, str) else json.dumps(inputs)
        proc = subprocess.run(
            [
                sys.executable,
                "-IB",
                str(self.work / "scripts" / "task.py"),
                "--root",
                str(self.work),
                "--action",
                action,
                "--inputs",
                raw_inputs,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.stderr, "", f"Unexpected stderr: {proc.stderr}")
        payload = json.loads(proc.stdout)
        self.assertIsInstance(payload, dict)
        return proc.returncode, payload

    def test_package_layout_and_descriptors(self) -> None:
        actual = {
            p.relative_to(REPO_ROOT).as_posix()
            for p in REPO_ROOT.rglob("*")
            if p.is_file()
        }
        self.assertEqual(actual, EXPECTED_FILES)

        app = json.loads((REPO_ROOT / "application.yaml").read_text(encoding="utf-8"))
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
        self.assertEqual(app["formatVersion"], "stateport.application/v1")
        self.assertEqual(app["applicationId"], "recall-practice")
        self.assertEqual(app["evaluatorAction"], "recall-practice.check/v1")
        self.assertEqual(
            app["stateLayout"],
            {"ownership": {"state/": "instance"}, "protectedPaths": ["scripts/"]},
        )

        actions_doc = json.loads((REPO_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(set(actions_doc.keys()), {"formatVersion", "actions"})
        self.assertEqual(actions_doc["formatVersion"], "recall-practice.actions/v1")
        actions = actions_doc["actions"]
        self.assertEqual(
            [a["id"] for a in actions],
            [
                "recall-practice.check/v1",
                "recall-practice.add-card/v1",
                "recall-practice.reveal/v1",
                "recall-practice.grade/v1",
            ],
        )
        expected_action_keys = {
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
        }
        for action in actions:
            self.assertEqual(set(action.keys()), expected_action_keys)
            schema = action["inputSchema"]
            self.assertFalse(schema["additionalProperties"])
            for field, prop in schema["properties"].items():
                self.assertEqual(prop["type"], "string")
                self.assertIn("title", prop)
                self.assertIn("maxLength", prop)
                if field in schema["required"]:
                    self.assertEqual(prop["minLength"], 1)

        initial = json.loads((REPO_ROOT / "state" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(
            initial,
            {"formatVersion": "recall-practice.state/v1", "cards": [], "reviews": []},
        )

    def test_empty_validate_and_check_read_only(self) -> None:
        before = self.data_file.read_bytes()
        code, val = self.run_cli("validate")
        self.assertEqual(code, 0)
        self.assertTrue(val["valid"])

        code, chk = self.run_cli("check", {"date": "2026-03-01"})
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "not_yet")
        self.assertIn("summary", chk)
        self.assertIn("findings", chk)
        self.assertEqual(self.data_file.read_bytes(), before)

    def test_full_review_flow_and_no_answer_leak(self) -> None:
        secret_answer = "UNIQUE_ANSWER_TOKEN_42"
        code, add1 = self.run_cli(
            "add-card",
            {
                "question": "What does DNS translate?",
                "answer": secret_answer,
                "hint": "Names to addresses",
                "date": "2026-03-01",
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(add1["cardId"], "c-0001")

        code, add2 = self.run_cli(
            "add-card",
            {
                "question": "Which port is HTTPS by default?",
                "answer": "443",
                "date": "2026-03-02",
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(add2["cardId"], "c-0002")

        before_check = self.data_file.read_bytes()
        code, chk = self.run_cli("recall-practice.check/v1", {"date": "2026-03-02"})
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        joined = json.dumps(chk)
        self.assertNotIn(secret_answer, joined)
        self.assertIn("What does DNS translate?", joined)
        self.assertIn("Names to addresses", joined)
        self.assertIn("2 due", chk["summary"])
        self.assertEqual(self.data_file.read_bytes(), before_check)

        before_reveal = self.data_file.read_bytes()
        code, rev = self.run_cli("recall-practice.reveal/v1", {"cardId": "c-0001"})
        self.assertEqual(code, 0)
        self.assertEqual(rev["answer"], secret_answer)
        self.assertIn("summary", rev)
        self.assertIn("findings", rev)
        self.assertEqual(self.data_file.read_bytes(), before_reveal)

        # First review: good -> 3 days
        code, g1 = self.run_cli(
            "grade", {"cardId": "c-0001", "rating": "good", "date": "2026-03-02"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(g1["nextIntervalDays"], 3)
        self.assertEqual(g1["nextDueDate"], "2026-03-05")

        # Same-day regrade rejected
        before_bad = self.data_file.read_bytes()
        code, _ = self.run_cli(
            "grade", {"cardId": "c-0001", "rating": "easy", "date": "2026-03-02"}
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self.data_file.read_bytes(), before_bad)

        # Grading before due rejected
        code, _ = self.run_cli(
            "grade", {"cardId": "c-0001", "rating": "easy", "date": "2026-03-04"}
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(self.data_file.read_bytes(), before_bad)

        # Subsequent reviews: good (3 -> 6), easy (6 -> 18), again (18 -> 1)
        code, g2 = self.run_cli(
            "grade", {"cardId": "c-0001", "rating": "good", "date": "2026-03-05"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(g2["nextIntervalDays"], 6)
        self.assertEqual(g2["nextDueDate"], "2026-03-11")

        code, g3 = self.run_cli(
            "grade", {"cardId": "c-0001", "rating": "easy", "date": "2026-03-11"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(g3["nextIntervalDays"], 18)

        code, g4 = self.run_cli(
            "grade", {"cardId": "c-0001", "rating": "again", "date": "2026-03-29"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(g4["nextIntervalDays"], 1)

        # Grade card 2 so nothing is due on 2026-03-02 -> check still passes
        code, _ = self.run_cli(
            "grade", {"cardId": "c-0002", "rating": "hard", "date": "2026-03-02"}
        )
        self.assertEqual(code, 0)
        code, chk_none = self.run_cli("check", {"date": "2026-03-02"})
        self.assertEqual(code, 0)
        self.assertEqual(chk_none["verdict"], "passed")
        self.assertIn("No cards due", chk_none["summary"])

        # History preserved and valid
        state = json.loads(self.data_file.read_text(encoding="utf-8"))
        self.assertEqual(len(state["reviews"]), 5)
        code, val = self.run_cli("validate")
        self.assertEqual(code, 0)
        self.assertTrue(val["valid"])

    def test_rejections_and_no_write_on_failure(self) -> None:
        code, _ = self.run_cli(
            "add-card",
            {"question": "Capital of Belgium?", "answer": "Brussels", "date": ""},
        )
        self.assertEqual(code, 0)
        state = json.loads(self.data_file.read_text(encoding="utf-8"))
        self.assertEqual(state["cards"][0]["createdDate"], dt.date.today().isoformat())

        before = self.data_file.read_bytes()
        bad_calls = [
            ("add-card", {"question": "  capital   of belgium? ", "answer": "Other"}),
            ("add-card", {"question": "New?", "answer": "Yes", "extra": "nope"}),
            ("add-card", {"question": " ", "answer": "Yes"}),
            ("add-card", {"question": "New?", "answer": 123}),
            ("add-card", {"question": "New?", "answer": "Yes", "date": "2026-02-30"}),
            ("add-card", {"question": "New?", "answer": "Yes", "date": "   "}),
            ("reveal", {"cardId": "bad-id"}),
            ("reveal", {"cardId": "c-9999"}),
            ("grade", {"cardId": "c-0001", "rating": "perfect"}),
            ("grade", {"cardId": "c-0001", "rating": "good", "date": "01-03-2026"}),
            ("check", '{"date":"2026-03-01","date":"2026-03-02"}'),
            ("check", {"extra": "nope"}),
            ("validate", {"extra": "nope"}),
            ("unknown-action", {}),
            ("add-card", "not-json"),
        ]
        for action, payload in bad_calls:
            with self.subTest(action=action, payload=payload):
                code, out = self.run_cli(action, payload)
                self.assertNotEqual(code, 0)
                self.assertNotIn("Brussels", json.dumps(out))
                self.assertEqual(self.data_file.read_bytes(), before)

    def test_corrupt_and_missing_state(self) -> None:
        self.data_file.write_text("{corrupt", encoding="utf-8")
        code, val = self.run_cli("validate")
        self.assertNotEqual(code, 0)
        self.assertFalse(val["valid"])
        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "invalid")

        # Inconsistent state: review referencing missing card
        bad_state = {
            "formatVersion": "recall-practice.state/v1",
            "cards": [],
            "reviews": [
                {
                    "cardId": "c-0001",
                    "date": "2026-03-01",
                    "rating": "good",
                    "previousIntervalDays": 0,
                    "nextIntervalDays": 3,
                    "nextDueDate": "2026-03-04",
                }
            ],
        }
        self.data_file.write_text(json.dumps(bad_state), encoding="utf-8")
        code, val = self.run_cli("validate")
        self.assertNotEqual(code, 0)
        self.assertFalse(val["valid"])

        self.data_file.unlink()
        code, val = self.run_cli("validate")
        self.assertNotEqual(code, 0)
        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "invalid")
        self.assertFalse(self.data_file.exists())

        # Symlink escaping root rejected
        with tempfile.TemporaryDirectory() as other_dir:
            outside = Path(other_dir) / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            self.data_file.symlink_to(outside)
            code, val = self.run_cli("validate")
            self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
