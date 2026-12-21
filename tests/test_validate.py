#!/usr/bin/env python3
"""Unit tests for tools/validate.py using temporary synthetic catalog copies."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import validate  # noqa: E402


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _add_minimal_app(root: Path, slug: str, name: str = "Sample checklist", version: str = "1.0.0") -> Path:
    catalog = _read_json(root / "catalog.json")
    assert isinstance(catalog, dict)
    catalog["entries"].append(
        {
            "id": slug,
            "name": name,
            "summary": "Track local checklist items without an account.",
            "category": "Tasks",
            "outcome": "A clean checklist summary saved locally.",
            "version": version,
        }
    )
    _write_json(root / "catalog.json", catalog)

    app_dir = root / "apps" / slug
    (app_dir / "state").mkdir(parents=True)
    (app_dir / "scripts").mkdir(parents=True)
    (app_dir / "tests").mkdir(parents=True)

    _write_json(
        app_dir / "application.yaml",
        {
            "formatVersion": "stateport.application/v1",
            "applicationId": slug,
            "version": version,
            "displayName": name,
            "description": "Local checklist example for synthetic validation tests.",
            "actionsPath": "actions.yaml",
            "executorCommand": "scripts/task.py",
            "evaluatorAction": f"{slug}.check/v1",
            "stateLayout": {
                "ownership": {"state/": "instance"},
                "protectedPaths": ["scripts/"],
            },
            "validationCommand": "python3 scripts/task.py --root . --action validate --inputs '{}'",
        },
    )
    _write_json(
        app_dir / "actions.yaml",
        {
            "formatVersion": f"{slug}.actions/v1",
            "actions": [
                {
                    "formatVersion": f"{slug}.action/v1",
                    "id": f"{slug}.check/v1",
                    "displayName": "Check checklist",
                    "purpose": "Inspect checklist status without modifying state.",
                    "mutationPolicy": "none",
                    "networkPolicy": "disabled",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "maxItems": {
                                "title": "Maximum items",
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "default": 10,
                            },
                            "includeDone": {
                                "title": "Include done",
                                "type": "boolean",
                                "default": False,
                            },
                        },
                        "required": [],
                        "additionalProperties": False,
                    },
                    "outputSchema": {"type": "object"},
                    "contextPolicy": {
                        "id": f"{slug}.context/v1",
                        "includeCategories": [],
                        "excludeCategories": ["credentials"],
                    },
                    "requiredCapabilities": ["structuredEvents", "nonInteractiveExecution"],
                    "timeoutSeconds": 20,
                    "budgetDefaults": {
                        "token": 100,
                        "costMinor": 0,
                        "timeSeconds": 20,
                        "steps": 1,
                    },
                }
            ],
        },
    )
    _write_json(
        app_dir / "state" / "data.json",
        {
            "formatVersion": f"{slug}.state/v1",
            "items": [],
        },
    )
    (app_dir / "scripts" / "task.py").write_text(
        "# Marker-free synthetic stub; never executed by validator.\n",
        encoding="utf-8",
    )
    (app_dir / "README.md").write_text(f"# {name}\n\nSynthetic test app.\n", encoding="utf-8")
    (app_dir / "tests" / "test_task.py").write_text("# Synthetic unit test placeholder.\n", encoding="utf-8")
    return app_dir


class CatalogValidationTest(unittest.TestCase):
    def _copy_catalog(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        tmp = tempfile.TemporaryDirectory(prefix="stateport-catalog-test-")
        dest = Path(tmp.name) / "catalog"
        shutil.copytree(REPO_ROOT / "apps", dest / "apps")
        shutil.copytree(REPO_ROOT / "LICENSES", dest / "LICENSES")
        for filename in ("catalog.json", "LICENSE", "NOTICE"):
            shutil.copy2(REPO_ROOT / filename, dest / filename)
        self.addCleanup(tmp.cleanup)
        return tmp, dest

    def test_real_catalog_passes_and_cli_succeeds(self) -> None:
        errors = validate.validate_catalog(REPO_ROOT)
        self.assertEqual(errors, [])

        proc = subprocess.run(
            [sys.executable, "-IB", str(REPO_ROOT / "tools" / "validate.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("OK: validated 10 catalog app(s)", proc.stdout)

    def test_catalog_schema_file_matches_registry_constraints(self) -> None:
        schema = _read_json(REPO_ROOT / "schema" / "catalog.schema.json")
        self.assertIsInstance(schema, dict)
        assert isinstance(schema, dict)
        self.assertEqual(schema.get("$schema"), "https://json-schema.org/draft/2020-12/schema")
        self.assertIs(schema.get("additionalProperties"), False)
        self.assertEqual(schema["properties"]["version"]["const"], 1)
        self.assertEqual(set(schema["required"]), {"version", "source", "entries"})
        entry_schema = schema["$defs"]["entry"]
        self.assertIs(entry_schema.get("additionalProperties"), False)
        self.assertEqual(
            set(entry_schema["required"]),
            {"id", "name", "summary", "category", "outcome", "version"},
        )

    def test_new_catalog_entry_passes_and_is_never_executed(self) -> None:
        _, root = self._copy_catalog()
        app_dir = _add_minimal_app(root, "sample-checklist")
        marker = root / "SHOULD_NOT_EXIST"
        (app_dir / "scripts" / "task.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\nraise RuntimeError('executed')\n",
            encoding="utf-8",
        )

        self.assertEqual(validate.validate_catalog(root), [])

        proc = subprocess.run(
            [sys.executable, "-IB", str(REPO_ROOT / "tools" / "validate.py"), "--root", str(root)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("OK: validated 11 catalog app(s)", proc.stdout)
        self.assertFalse(marker.exists())

    def test_catalog_version_and_source_failures(self) -> None:
        _, root = self._copy_catalog()
        cat = _read_json(root / "catalog.json")
        assert isinstance(cat, dict)
        cat["version"] = True  # bool is a subclass of int in Python
        cat["source"] = "http://example.com/repo?token=bad"
        cat["entries"][0]["commit"] = "0" * 40
        _write_json(root / "catalog.json", cat)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("version must be integer 1", errors)
        self.assertIn("source must be a valid HTTPS URL", errors)
        self.assertIn("unexpected key(s): commit", errors)

    def test_duplicate_and_invalid_ids(self) -> None:
        _, root = self._copy_catalog()
        cat = _read_json(root / "catalog.json")
        assert isinstance(cat, dict)
        dup = dict(cat["entries"][0])
        cat["entries"].append(dup)
        bad = dict(cat["entries"][0])
        bad["id"] = "Bad_ID"
        cat["entries"].append(bad)
        _write_json(root / "catalog.json", cat)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("duplicate catalog entry id", errors)
        self.assertIn("lowercase ASCII kebab-case", errors)

    def test_duplicate_json_keys_and_nan_rejected(self) -> None:
        _, root = self._copy_catalog()
        (root / "apps" / "recall-practice" / "state" / "data.json").write_text(
            '{"formatVersion": "recall-practice.state/v1", "cards": [], "cards": []}\n',
            encoding="utf-8",
        )
        (root / "apps" / "renewal-calendar" / "data").mkdir()
        (root / "apps" / "renewal-calendar" / "data" / "demo.json").write_text(
            '{"value": NaN}\n',
            encoding="utf-8",
        )

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("duplicate JSON key 'cards'", errors)
        self.assertIn("invalid JSON constant 'NaN'", errors)

    def test_display_name_version_and_id_mismatch(self) -> None:
        _, root = self._copy_catalog()
        app_path = root / "apps" / "handoff-book" / "application.yaml"
        meta = _read_json(app_path)
        assert isinstance(meta, dict)
        meta["applicationId"] = "other-app"
        meta["displayName"] = "Wrong Name"
        meta["version"] = "2.0.0"
        _write_json(app_path, meta)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("applicationId: must match catalog id", errors)
        self.assertIn("displayName: must match catalog name", errors)
        self.assertIn("version: must match catalog version", errors)

    def test_input_schema_and_tool_name_failures(self) -> None:
        _, root = self._copy_catalog()
        actions_path = root / "apps" / "audience-lab" / "actions.yaml"
        doc = _read_json(actions_path)
        assert isinstance(doc, dict)
        action = doc["actions"][1]
        action["id"] = "wrong-prefix.query/v2"
        action["inputSchema"]["additionalProperties"] = True
        action["inputSchema"]["required"] = ["missingProp"]
        action["inputSchema"]["properties"]["sql"]["minLength"] = 5000
        action["inputSchema"]["properties"]["badField"] = {
            "type": "string",
            "maxLength": 3,
            "enum": ["toolong"],
        }
        _write_json(actions_path, doc)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("must match 'audience-lab.<kebab-name>/v1'", errors)
        self.assertIn("additionalProperties: must be boolean false", errors)
        self.assertIn("entry 'missingProp' is not defined in properties", errors)
        self.assertIn("minLength: must not exceed maxLength", errors)
        self.assertIn("value 'toolong' exceeds maxLength 3", errors)

    def test_evaluator_action_must_exist_and_be_readonly(self) -> None:
        _, root = self._copy_catalog()
        app_path = root / "apps" / "handoff-book" / "application.yaml"
        meta = _read_json(app_path)
        assert isinstance(meta, dict)
        meta["evaluatorAction"] = "handoff-book.save-progress/v1"
        _write_json(app_path, meta)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("must have mutationPolicy 'none'", errors)

        meta["evaluatorAction"] = "handoff-book.missing/v1"
        _write_json(app_path, meta)
        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("is not defined in actions.yaml", errors)

    def test_executable_path_and_shell_command_failures(self) -> None:
        _, root = self._copy_catalog()
        app_path = root / "apps" / "recall-practice" / "application.yaml"
        meta = _read_json(app_path)
        assert isinstance(meta, dict)
        meta["executorCommand"] = "../outside/task.py"
        meta["validationCommand"] = "python3 scripts/task.py --root . --action validate --inputs '{}'; id"
        _write_json(app_path, meta)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("executorCommand: must be a safe relative path", errors)
        self.assertIn("shell operators, expansions, escapes, or control characters", errors)

        meta["executorCommand"] = "scripts/task.py"
        meta["validationCommand"] = "sh -c 'python3 scripts/task.py'"
        _write_json(app_path, meta)
        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("must match shell-free form", errors)

        meta["validationCommand"] = "bash scripts/task.py --root . --action validate --inputs '{}'"
        _write_json(app_path, meta)
        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("executable must be 'python3'", errors)

    def test_permissions_and_budget_limits(self) -> None:
        _, root = self._copy_catalog()
        actions_path = root / "apps" / "renewal-calendar" / "actions.yaml"
        doc = _read_json(actions_path)
        assert isinstance(doc, dict)
        action = doc["actions"][0]
        action["mutationPolicy"] = "write"
        action["networkPolicy"] = "enabled"
        action["requiredCapabilities"] = ["shell"]
        action["contextPolicy"]["includeCategories"] = ["credentials"]
        action["contextPolicy"]["excludeCategories"] = []
        action["budgetDefaults"]["costMinor"] = 5
        action["budgetDefaults"]["timeSeconds"] = 99
        _write_json(actions_path, doc)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("mutationPolicy: must be one of", errors)
        self.assertIn("networkPolicy: must be 'disabled'", errors)
        self.assertIn("capability 'shell' is not allowed", errors)
        self.assertIn("includeCategories: 'credentials' is not allowed", errors)
        self.assertIn("excludeCategories: must include 'credentials'", errors)
        self.assertIn("costMinor: must be integer 0", errors)
        self.assertIn("exceeds timeoutSeconds", errors)

    def test_symlinks_rejected(self) -> None:
        _, root = self._copy_catalog()
        readme = root / "apps" / "handoff-book" / "README.md"
        target = root / "NOTICE"
        readme.unlink()
        os.symlink(target, readme)

        extra_link = root / "apps" / "linked-app"
        os.symlink(root / "apps" / "handoff-book", extra_link)

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("apps/handoff-book/README.md: symlink is not allowed", errors)
        self.assertIn("apps/linked-app: symlink is not allowed", errors)

    def test_user_state_and_extra_files_rejected(self) -> None:
        _, root = self._copy_catalog()
        _write_json(
            root / "apps" / "recall-practice" / "state" / "data.json",
            {
                "formatVersion": "recall-practice.state/v1",
                "cards": [{"id": "c-0001", "question": "real user note"}],
                "reviews": [],
            },
        )
        _write_json(
            root / "apps" / "handoff-book" / "state" / "data.json",
            {
                "formatVersion": "handoff-book.state/v1",
                "project": {"name": "Private project", "aim": ""},
                "snapshots": [],
                "decisions": [],
            },
        )
        (root / "apps" / "renewal-calendar" / "state" / "history.json").write_text("{}\n", encoding="utf-8")
        (root / "apps" / "audience-lab" / "empty-dir").mkdir()

        errors = "\n".join(validate.validate_catalog(root))
        self.assertIn("state/data.json.cards: initial state list must be empty", errors)
        self.assertIn("state/data.json.project.name: initial state string must be empty", errors)
        self.assertIn("apps/renewal-calendar/state/history.json: unexpected file", errors)
        self.assertIn("apps/audience-lab/empty-dir: unexpected or empty directory", errors)

    def test_missing_required_file_and_world_writable_mode_rejected(self) -> None:
        _, root = self._copy_catalog()
        (root / "apps" / "recall-practice" / "tests" / "test_task.py").unlink()
        script = root / "apps" / "handoff-book" / "scripts" / "task.py"
        old_mode = os.stat(script).st_mode
        os.chmod(script, old_mode | 0o002)
        try:
            errors = "\n".join(validate.validate_catalog(root))
        finally:
            os.chmod(script, old_mode)

        self.assertIn("apps/recall-practice/tests/test_task.py: missing required app file", errors)
        self.assertIn("world-writable permissions are not allowed", errors)


if __name__ == "__main__":
    unittest.main()
