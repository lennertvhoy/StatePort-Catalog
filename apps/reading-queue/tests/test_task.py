"""Unit tests for the reading-queue StatePort application (AGPL-3.0-or-later)."""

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


class ReadingQueueTests(unittest.TestCase):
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
        self.assertEqual(app["applicationId"], "reading-queue")
        self.assertEqual(app["displayName"], "Reading queue")
        self.assertEqual(app["version"], "1.0.0")
        self.assertEqual(app["evaluatorAction"], "reading-queue.check/v1")

        actions_doc = json.loads((PKG_ROOT / "actions.yaml").read_text(encoding="utf-8"))
        self.assertEqual(actions_doc["formatVersion"], "reading-queue.actions/v1")
        actions = actions_doc["actions"]
        self.assertEqual(actions[0]["id"], "reading-queue.check/v1")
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
        self.assertIn("# Reading queue", brief["markdown"])
        self.assertEqual(self.state_bytes(), before)

    def test_full_reading_workflow_and_idempotency(self) -> None:
        item_inputs = {
            "title": "Designing Data-Intensive Applications",
            "mediaType": "book",
            "priority": "high",
            "sourceLink": "https://example.org/ddia",
            "notes": "Focus on replication chapters.",
        }
        code, add1 = self.run_cli("add-item", item_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(add1["unchanged"])
        book_id = add1["id"]
        after_first = self.state_bytes()

        code, add_dup = self.run_cli("reading-queue.add-item/v1", item_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(add_dup["unchanged"])
        self.assertEqual(self.state_bytes(), after_first)

        code, add2 = self.run_cli(
            "add-item",
            {"title": "Short caching essay", "mediaType": "article", "priority": "low"},
        )
        self.assertEqual(code, 0)
        article_id = add2["id"]

        update_inputs = {
            "itemId": book_id,
            "status": "reading",
            "takeaways": "Write-ahead logs simplify recovery.",
            "followUp": "Compare with our current storage format.",
        }
        code, upd1 = self.run_cli("update-status", update_inputs)
        self.assertEqual(code, 0)
        self.assertFalse(upd1["unchanged"])
        after_upd = self.state_bytes()

        code, upd_dup = self.run_cli("update-status", update_inputs)
        self.assertEqual(code, 0)
        self.assertTrue(upd_dup["unchanged"])
        self.assertEqual(self.state_bytes(), after_upd)

        code, upd_fin = self.run_cli(
            "update-status",
            {"itemId": article_id, "status": "finished", "takeaways": "Measure hit rate first."},
        )
        self.assertEqual(code, 0)
        self.assertFalse(upd_fin["unchanged"])

        data = json.loads((self.root / "state" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(len(data["events"]), 4)

        code, chk = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertEqual(chk["verdict"], "passed")
        self.assertIn("Items: 2", chk["summary"])
        self.assertIn("Reading: 1", chk["summary"])
        self.assertIn("Finished: 1", chk["summary"])
        self.assertTrue(any("Designing Data-Intensive Applications" in f for f in chk["findings"]))

        code, brief = self.run_cli("brief")
        self.assertEqual(code, 0)
        self.assertEqual(brief["verdict"], "passed")
        self.assertIn("## Currently reading (1)", brief["markdown"])
        self.assertIn("## Finished (1)", brief["markdown"])
        self.assertIn("Write-ahead logs simplify recovery.", brief["markdown"])
        self.assertIn("Compare with our current storage format.", brief["markdown"])

    def test_invalid_inputs_do_not_modify_state(self) -> None:
        before = self.state_bytes()
        bad_cases = [
            ("unknown-action", "{}"),
            ("check", '{"extra": "x"}'),
            ("add-item", "{}"),
            ("add-item", '{"title": "   "}'),
            ("add-item", '{"title": "X", "mediaType": "podcast"}'),
            ("add-item", '{"title": "X", "priority": "urgent"}'),
            ("add-item", '{"title": "X", "extra": "y"}'),
            ("add-item", '["not-an-object"]'),
            ("update-status", '{"itemId": "item-000000000000", "status": "finished"}'),
            ("update-status", '{"itemId": "item-000000000000", "status": "unknown"}'),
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
        code, res = self.run_cli("add-item", {"title": secret_like})
        self.assertNotEqual(code, 0)
        self.assertNotIn("do-not-echo-this-marker", json.dumps(res))

    def test_no_extra_files_created_by_actions(self) -> None:
        self.run_cli("add-item", {"title": "Sample article"})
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
