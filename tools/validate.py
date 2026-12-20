#!/usr/bin/env python3
"""Validate StatePort Catalog metadata and app descriptors as data only.

Uses only the Python 3.11+ standard library and never imports or executes
submitted application code.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import sys
from typing import Any
from urllib.parse import urlsplit

ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")
PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PROP_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
ACTION_SUFFIX_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

SHELL_FORBIDDEN_RE = re.compile(r"[;|&$`<>()\n\r\t\x00\\]")
UNQUOTED_SPECIAL_RE = re.compile(r"[*?~#!]")

LICENSE_FILES = (
    "LICENSE",
    "LICENSES/CC-BY-4.0.txt",
    "NOTICE",
)

REQUIRED_APP_FILES = (
    "application.yaml",
    "actions.yaml",
    "state/data.json",
    "scripts/task.py",
    "README.md",
    "tests/test_task.py",
)

OPTIONAL_APP_FILES = (
    "AGENTS.md",
    "data/demo.json",
    "scripts/analyst.py",
    "tests/test_analyst.py",
)

ALLOWED_APP_FILES = frozenset(REQUIRED_APP_FILES) | frozenset(OPTIONAL_APP_FILES)
ALLOWED_CATALOG_KEYS = frozenset({"version", "source", "entries"})
ALLOWED_ENTRY_KEYS = frozenset({"id", "name", "summary", "category", "outcome", "version"})
ALLOWED_APP_DESCRIPTOR_KEYS = frozenset(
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
    }
)
ALLOWED_STATE_LAYOUT_KEYS = frozenset({"ownership", "protectedPaths"})
ALLOWED_OWNERSHIP_VALUES = frozenset({"instance"})
ALLOWED_ACTIONS_DOC_KEYS = frozenset({"formatVersion", "actions"})
ALLOWED_ACTION_KEYS = frozenset(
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
    }
)
ALLOWED_MUTATION_POLICIES = frozenset({"none", "propose_only"})
ALLOWED_NETWORK_POLICIES = frozenset({"disabled"})
ALLOWED_CAPABILITIES = frozenset({"structuredEvents", "nonInteractiveExecution"})
ALLOWED_INPUT_SCHEMA_KEYS = frozenset({"type", "properties", "required", "additionalProperties"})
ALLOWED_OUTPUT_SCHEMA_KEYS = frozenset({"type", "properties", "required", "additionalProperties"})
ALLOWED_PROPERTY_KEYS = frozenset(
    {
        "title",
        "description",
        "type",
        "minLength",
        "maxLength",
        "enum",
        "minimum",
        "maximum",
        "default",
    }
)
ALLOWED_PROPERTY_TYPES = frozenset({"string", "integer", "number", "boolean"})
ALLOWED_CONTEXT_POLICY_KEYS = frozenset({"id", "includeCategories", "excludeCategories"})
FORBIDDEN_INCLUDE_CATEGORIES = frozenset({"credentials", "secrets"})
REQUIRED_EXCLUDE_CATEGORIES = frozenset({"credentials"})
ALLOWED_BUDGET_KEYS = frozenset({"token", "costMinor", "timeSeconds", "steps"})

MAX_STRING_MAX_LENGTH = 10000
MAX_TIMEOUT_SECONDS = 60
MAX_TOKEN_BUDGET = 10000
MAX_STEP_BUDGET = 10


class ValidationError(Exception):
    """Raised when a single fatal validation problem prevents continuing."""


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_number(value: object) -> bool:
    return (type(value) is int or type(value) is float) and math.isfinite(value)


def _is_nonempty_str(value: object, *, max_len: int | None = None) -> bool:
    if not isinstance(value, str):
        return False
    if "\x00" in value:
        return False
    stripped = value.strip()
    if not stripped:
        return False
    if max_len is not None and len(value) > max_len:
        return False
    return True


def _is_valid_id(value: object) -> bool:
    return isinstance(value, str) and 2 <= len(value) <= 48 and ID_RE.fullmatch(value) is not None


def _is_valid_semver(value: object) -> bool:
    return isinstance(value, str) and SEMVER_RE.fullmatch(value) is not None


def _is_valid_https_source(value: object) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    parsed = urlsplit(value)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def _is_safe_rel_posix(value: object, *, allow_trailing_slash: bool = False) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if "\x00" in value or "\\" in value or value.startswith("/") or value.startswith("~"):
        return False
    if ":" in value:
        return False
    trimmed = value
    if value.endswith("/"):
        if not allow_trailing_slash:
            return False
        trimmed = value[:-1]
        if not trimmed or trimmed.endswith("/"):
            return False
    parts = trimmed.split("/")
    for part in parts:
        if not part or part in (".", "..") or PATH_SEGMENT_RE.fullmatch(part) is None:
            return False
    return True


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> Any:
    raise ValidationError(f"invalid JSON constant {token!r}")


def _parse_json(text: str, label: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except ValidationError as exc:
        raise ValidationError(f"{label}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{label}: invalid JSON ({exc.msg} at line {exc.lineno}, col {exc.colno})") from exc


def _check_safe_mode(st: os.stat_result, label: str, errors: list[str]) -> None:
    if st.st_mode & stat.S_ISUID:
        errors.append(f"{label}: setuid bit is not allowed")
    if st.st_mode & stat.S_ISGID:
        errors.append(f"{label}: setgid bit is not allowed")
    if st.st_mode & stat.S_IWOTH:
        errors.append(f"{label}: world-writable permissions are not allowed")


def _read_regular_utf8(path: Path, label: str, errors: list[str]) -> str:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ValidationError(f"{label}: missing required file") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValidationError(f"{label}: symlink is not allowed")
    if not stat.S_ISREG(st.st_mode):
        raise ValidationError(f"{label}: not a regular file")
    _check_safe_mode(st, label, errors)
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise ValidationError(f"{label}: NUL byte is not allowed")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"{label}: invalid UTF-8 ({exc})") from exc
    if not text.strip():
        raise ValidationError(f"{label}: file must not be empty")
    return text


def _require_dir_not_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ValidationError(f"{label}: missing required directory") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValidationError(f"{label}: symlink is not allowed")
    if not stat.S_ISDIR(st.st_mode):
        raise ValidationError(f"{label}: not a directory")


def _check_exact_keys(
    obj: dict[str, Any],
    allowed: frozenset[str],
    label: str,
    errors: list[str],
    *,
    required: frozenset[str] | None = None,
) -> None:
    req = allowed if required is None else required
    missing = sorted(req - obj.keys())
    extra = sorted(obj.keys() - allowed)
    if missing:
        errors.append(f"{label}: missing required key(s): {', '.join(missing)}")
    if extra:
        errors.append(f"{label}: unexpected key(s): {', '.join(extra)}")


def _check_state_empty(value: Any, path_label: str, errors: list[str]) -> None:
    if isinstance(value, str):
        if value != "":
            errors.append(f"{path_label}: initial state string must be empty, got {value!r}")
    elif isinstance(value, list):
        if value:
            errors.append(f"{path_label}: initial state list must be empty, found {len(value)} item(s)")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not _is_nonempty_str(key):
                errors.append(f"{path_label}: state object keys must be non-empty strings")
                continue
            _check_state_empty(item, f"{path_label}.{key}", errors)
    else:
        errors.append(
            f"{path_label}: initial state must contain only empty strings, lists, or objects (got {type(value).__name__})"
        )


def _validate_licenses(root: Path, errors: list[str]) -> None:
    try:
        _require_dir_not_symlink(root / "LICENSES", "LICENSES")
    except ValidationError as exc:
        errors.append(str(exc))
        return
    for rel in LICENSE_FILES:
        try:
            _read_regular_utf8(root / rel, rel, errors)
        except ValidationError as exc:
            errors.append(str(exc))


def _validate_catalog(root: Path, errors: list[str]) -> list[dict[str, Any]]:
    catalog_path = root / "catalog.json"
    try:
        text = _read_regular_utf8(catalog_path, "catalog.json", errors)
        data = _parse_json(text, "catalog.json")
    except ValidationError as exc:
        errors.append(str(exc))
        return []

    if not isinstance(data, dict):
        errors.append("catalog.json: must be a JSON object")
        return []

    _check_exact_keys(data, ALLOWED_CATALOG_KEYS, "catalog.json", errors)

    version = data.get("version")
    if not _is_int(version) or version != 1:
        errors.append("catalog.json: version must be integer 1")

    source = data.get("source")
    if not _is_valid_https_source(source):
        errors.append("catalog.json: source must be a valid HTTPS URL without credentials, query, or fragment")

    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        errors.append("catalog.json: entries must be a non-empty list")
        return []

    valid_entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(entries):
        label = f"catalog.json entries[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{label}: must be a JSON object")
            continue

        _check_exact_keys(entry, ALLOWED_ENTRY_KEYS, label, errors)

        slug = entry.get("id")
        if not _is_valid_id(slug):
            errors.append(f"{label}.id: must be lowercase ASCII kebab-case (2-48 chars)")
            continue
        if slug in seen_ids:
            errors.append(f"{label}.id: duplicate catalog entry id {slug!r}")
            continue
        seen_ids.add(slug)

        for key, max_len in (("name", 120), ("summary", 400), ("category", 64), ("outcome", 400)):
            if key in entry and not _is_nonempty_str(entry[key], max_len=max_len):
                errors.append(f"{label}.{key}: must be a non-empty string (max {max_len} chars)")

        app_version = entry.get("version")
        if "version" in entry and not _is_valid_semver(app_version):
            errors.append(f"{label}.version: must be three-part semver (e.g. 1.0.0)")

        valid_entries.append(entry)

    return valid_entries


def _collect_app_files(app_dir: Path, slug: str, errors: list[str]) -> dict[str, str] | None:
    app_root_resolved = app_dir.resolve()
    files: dict[str, str] = {}
    seen_dirs: set[Path] = set()
    had_fatal = False

    def walk(current: Path) -> None:
        nonlocal had_fatal
        with os.scandir(current) as it:
            items = sorted(it, key=lambda e: e.name)
        for item in items:
            name = item.name
            item_path = Path(item.path)
            rel = item_path.relative_to(app_dir).as_posix()
            label = f"apps/{slug}/{rel}"
            try:
                st = os.lstat(item_path)
            except OSError as exc:
                errors.append(f"{label}: unable to stat ({exc})")
                had_fatal = True
                continue
            if stat.S_ISLNK(st.st_mode):
                errors.append(f"{label}: symlink is not allowed")
                had_fatal = True
                continue
            if PATH_SEGMENT_RE.fullmatch(name) is None:
                errors.append(f"{label}: unsafe path component {name!r}")
                had_fatal = True
                continue
            if stat.S_ISDIR(st.st_mode):
                if not item_path.resolve().is_relative_to(app_root_resolved):
                    errors.append(f"{label}: path escapes app root")
                    had_fatal = True
                    continue
                seen_dirs.add(item_path)
                walk(item_path)
                continue
            if not stat.S_ISREG(st.st_mode):
                errors.append(f"{label}: unsupported file type")
                had_fatal = True
                continue
            if not item_path.resolve().is_relative_to(app_root_resolved):
                errors.append(f"{label}: path escapes app root")
                had_fatal = True
                continue
            if rel not in ALLOWED_APP_FILES:
                errors.append(f"{label}: unexpected file in app directory")
                had_fatal = True
                continue
            try:
                files[rel] = _read_regular_utf8(item_path, label, errors)
            except ValidationError as exc:
                errors.append(str(exc))
                had_fatal = True

    walk(app_dir)

    for req in REQUIRED_APP_FILES:
        if req not in files:
            errors.append(f"apps/{slug}/{req}: missing required app file")
            had_fatal = True

    allowed_dirs = {
        app_dir / parent
        for rel in files
        for parent in Path(rel).parents
        if str(parent) != "."
    }
    for extra_dir in sorted(seen_dirs - allowed_dirs):
        rel_extra = extra_dir.relative_to(app_dir).as_posix()
        errors.append(f"apps/{slug}/{rel_extra}: unexpected or empty directory")
        had_fatal = True

    if had_fatal and not all(req in files for req in ("application.yaml", "actions.yaml", "state/data.json")):
        return None
    return files


def _path_is_covered(target: str, prefixes: list[str]) -> bool:
    for prefix in prefixes:
        if prefix.endswith("/"):
            if target.startswith(prefix):
                return True
        elif target == prefix:
            return True
    return False


def _validate_validation_command(cmd: object, executor_command: str | None, label: str, errors: list[str]) -> None:
    if not isinstance(cmd, str) or not cmd.strip():
        errors.append(f"{label}: must be a non-empty string")
        return
    if SHELL_FORBIDDEN_RE.search(cmd) is not None:
        errors.append(f"{label}: shell operators, expansions, escapes, or control characters are not allowed")
        return
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError as exc:
        errors.append(f"{label}: cannot parse command safely ({exc})")
        return

    if len(tokens) != 8:
        errors.append(
            f"{label}: must match shell-free form \"python3 <executorCommand> --root . --action validate --inputs '{{}}'\""
        )
        return

    if tokens[0] != "python3":
        errors.append(f"{label}: executable must be 'python3', got {tokens[0]!r}")
    if executor_command is not None and tokens[1] != executor_command:
        errors.append(f"{label}: script path {tokens[1]!r} must match executorCommand {executor_command!r}")
    elif executor_command is None and not _is_safe_rel_posix(tokens[1]):
        errors.append(f"{label}: script path must be a safe relative path")
    if tokens[2:6] != ["--root", ".", "--action", "validate"]:
        errors.append(f"{label}: flags must be '--root . --action validate'")
    if tokens[6] != "--inputs":
        errors.append(f"{label}: expected '--inputs' flag before JSON payload")
    for idx, tok in enumerate(tokens):
        if idx != 7 and UNQUOTED_SPECIAL_RE.search(tok) is not None:
            errors.append(f"{label}: shell glob/special character not allowed in token {tok!r}")
    try:
        inputs_obj = _parse_json(tokens[7], f"{label} --inputs")
    except ValidationError as exc:
        errors.append(str(exc))
    else:
        if not isinstance(inputs_obj, dict):
            errors.append(f"{label}: --inputs payload must be a JSON object")


def _validate_property_schema(prop_name: object, prop_schema: object, label: str, errors: list[str]) -> None:
    if not isinstance(prop_name, str) or len(prop_name) > 64 or PROP_NAME_RE.fullmatch(prop_name) is None:
        errors.append(f"{label}: invalid property name {prop_name!r}")
        return
    prop_label = f"{label}.{prop_name}"
    if not isinstance(prop_schema, dict):
        errors.append(f"{prop_label}: property schema must be a JSON object")
        return

    _check_exact_keys(prop_schema, ALLOWED_PROPERTY_KEYS, prop_label, errors, required=frozenset({"type"}))

    if "title" in prop_schema and not _is_nonempty_str(prop_schema["title"], max_len=120):
        errors.append(f"{prop_label}.title: must be a non-empty string (max 120 chars)")
    if "description" in prop_schema and not _is_nonempty_str(prop_schema["description"], max_len=400):
        errors.append(f"{prop_label}.description: must be a non-empty string (max 400 chars)")

    prop_type = prop_schema.get("type")
    if prop_type not in ALLOWED_PROPERTY_TYPES:
        errors.append(
            f"{prop_label}.type: must be one of {sorted(ALLOWED_PROPERTY_TYPES)}, got {prop_type!r}"
        )
        return

    if prop_type == "string":
        for bad in ("minimum", "maximum"):
            if bad in prop_schema:
                errors.append(f"{prop_label}.{bad}: not allowed on string property")
        max_len = prop_schema.get("maxLength")
        if not _is_int(max_len) or not (1 <= max_len <= MAX_STRING_MAX_LENGTH):
            errors.append(f"{prop_label}.maxLength: must be an integer between 1 and {MAX_STRING_MAX_LENGTH}")
            max_len = None
        min_len = prop_schema.get("minLength")
        if min_len is not None:
            if not _is_int(min_len) or min_len < 0:
                errors.append(f"{prop_label}.minLength: must be a non-negative integer")
                min_len = None
            elif max_len is not None and min_len > max_len:
                errors.append(f"{prop_label}.minLength: must not exceed maxLength")
        enum_vals = prop_schema.get("enum")
        if enum_vals is not None:
            if not isinstance(enum_vals, list) or not enum_vals:
                errors.append(f"{prop_label}.enum: must be a non-empty list")
            else:
                seen_enum: set[str] = set()
                for item in enum_vals:
                    if not isinstance(item, str):
                        errors.append(f"{prop_label}.enum: all entries must be strings")
                        continue
                    if item in seen_enum:
                        errors.append(f"{prop_label}.enum: duplicate value {item!r}")
                    seen_enum.add(item)
                    if min_len is not None and len(item) < min_len:
                        errors.append(f"{prop_label}.enum: value {item!r} is shorter than minLength {min_len}")
                    if max_len is not None and len(item) > max_len:
                        errors.append(f"{prop_label}.enum: value {item!r} exceeds maxLength {max_len}")
        if "default" in prop_schema:
            default = prop_schema["default"]
            if not isinstance(default, str):
                errors.append(f"{prop_label}.default: must be a string")
            else:
                if min_len is not None and len(default) < min_len:
                    errors.append(f"{prop_label}.default: shorter than minLength {min_len}")
                if max_len is not None and len(default) > max_len:
                    errors.append(f"{prop_label}.default: exceeds maxLength {max_len}")
                if isinstance(enum_vals, list) and default not in enum_vals:
                    errors.append(f"{prop_label}.default: must be listed in enum")
    elif prop_type in ("integer", "number"):
        for bad in ("minLength", "maxLength"):
            if bad in prop_schema:
                errors.append(f"{prop_label}.{bad}: not allowed on {prop_type} property")
        check_fn = _is_int if prop_type == "integer" else _is_number
        minimum = prop_schema.get("minimum")
        maximum = prop_schema.get("maximum")
        if minimum is not None and not check_fn(minimum):
            errors.append(f"{prop_label}.minimum: must be a finite {prop_type}")
            minimum = None
        if maximum is not None and not check_fn(maximum):
            errors.append(f"{prop_label}.maximum: must be a finite {prop_type}")
            maximum = None
        if minimum is not None and maximum is not None and minimum > maximum:
            errors.append(f"{prop_label}.minimum: must not exceed maximum")
        enum_vals = prop_schema.get("enum")
        if enum_vals is not None:
            if not isinstance(enum_vals, list) or not enum_vals:
                errors.append(f"{prop_label}.enum: must be a non-empty list")
            else:
                seen_num: set[Any] = set()
                for item in enum_vals:
                    if not check_fn(item):
                        errors.append(f"{prop_label}.enum: all entries must be finite {prop_type}s")
                        continue
                    if item in seen_num:
                        errors.append(f"{prop_label}.enum: duplicate value {item!r}")
                    seen_num.add(item)
                    if minimum is not None and item < minimum:
                        errors.append(f"{prop_label}.enum: value {item!r} is below minimum {minimum}")
                    if maximum is not None and item > maximum:
                        errors.append(f"{prop_label}.enum: value {item!r} exceeds maximum {maximum}")
        if "default" in prop_schema:
            default = prop_schema["default"]
            if not check_fn(default):
                errors.append(f"{prop_label}.default: must be a finite {prop_type}")
            else:
                if minimum is not None and default < minimum:
                    errors.append(f"{prop_label}.default: below minimum {minimum}")
                if maximum is not None and default > maximum:
                    errors.append(f"{prop_label}.default: exceeds maximum {maximum}")
                if isinstance(enum_vals, list) and default not in enum_vals:
                    errors.append(f"{prop_label}.default: must be listed in enum")
    elif prop_type == "boolean":
        for bad in ("minLength", "maxLength", "minimum", "maximum"):
            if bad in prop_schema:
                errors.append(f"{prop_label}.{bad}: not allowed on boolean property")
        enum_vals = prop_schema.get("enum")
        if enum_vals is not None:
            if not isinstance(enum_vals, list) or not enum_vals:
                errors.append(f"{prop_label}.enum: must be a non-empty list")
            else:
                seen_bool: set[bool] = set()
                for item in enum_vals:
                    if type(item) is not bool:
                        errors.append(f"{prop_label}.enum: all entries must be booleans")
                        continue
                    if item in seen_bool:
                        errors.append(f"{prop_label}.enum: duplicate value {item!r}")
                    seen_bool.add(item)
        if "default" in prop_schema:
            default = prop_schema["default"]
            if type(default) is not bool:
                errors.append(f"{prop_label}.default: must be a boolean")
            elif isinstance(enum_vals, list) and default not in enum_vals:
                errors.append(f"{prop_label}.default: must be listed in enum")


def _validate_actions_doc(
    slug: str,
    raw_text: str,
    errors: list[str],
) -> dict[str, dict[str, Any]]:
    label = f"apps/{slug}/actions.yaml"
    try:
        doc = _parse_json(raw_text, label)
    except ValidationError as exc:
        errors.append(str(exc))
        return {}

    if not isinstance(doc, dict):
        errors.append(f"{label}: must be a JSON object")
        return {}

    _check_exact_keys(doc, ALLOWED_ACTIONS_DOC_KEYS, label, errors)

    expected_format = f"{slug}.actions/v1"
    if doc.get("formatVersion") != expected_format:
        errors.append(f"{label}.formatVersion: must equal {expected_format!r}, got {doc.get('formatVersion')!r}")

    actions = doc.get("actions")
    if not isinstance(actions, list) or not actions:
        errors.append(f"{label}.actions: must be a non-empty list")
        return {}

    by_id: dict[str, dict[str, Any]] = {}
    expected_action_format = f"{slug}.action/v1"
    expected_context_id = f"{slug}.context/v1"
    id_prefix = f"{slug}."

    for idx, action in enumerate(actions):
        act_label = f"{label} actions[{idx}]"
        if not isinstance(action, dict):
            errors.append(f"{act_label}: must be a JSON object")
            continue

        _check_exact_keys(action, ALLOWED_ACTION_KEYS, act_label, errors)

        if action.get("formatVersion") != expected_action_format:
            errors.append(
                f"{act_label}.formatVersion: must equal {expected_action_format!r}, got {action.get('formatVersion')!r}"
            )

        action_id = action.get("id")
        if not isinstance(action_id, str):
            errors.append(f"{act_label}.id: must be a string")
        else:
            valid_shape = (
                action_id.startswith(id_prefix)
                and action_id.endswith("/v1")
                and ACTION_SUFFIX_RE.fullmatch(action_id[len(id_prefix):-3]) is not None
            )
            if not valid_shape:
                errors.append(f"{act_label}.id: must match '{slug}.<kebab-name>/v1', got {action_id!r}")
            elif action_id in by_id:
                errors.append(f"{act_label}.id: duplicate action id {action_id!r}")
            else:
                by_id[action_id] = action

        if not _is_nonempty_str(action.get("displayName"), max_len=120):
            errors.append(f"{act_label}.displayName: must be a non-empty string (max 120 chars)")
        if not _is_nonempty_str(action.get("purpose"), max_len=500):
            errors.append(f"{act_label}.purpose: must be a non-empty string (max 500 chars)")

        mut = action.get("mutationPolicy")
        if mut not in ALLOWED_MUTATION_POLICIES:
            errors.append(
                f"{act_label}.mutationPolicy: must be one of {sorted(ALLOWED_MUTATION_POLICIES)}, got {mut!r}"
            )

        net = action.get("networkPolicy")
        if net not in ALLOWED_NETWORK_POLICIES:
            errors.append(f"{act_label}.networkPolicy: must be 'disabled', got {net!r}")

        # inputSchema
        input_schema = action.get("inputSchema")
        if not isinstance(input_schema, dict):
            errors.append(f"{act_label}.inputSchema: must be a JSON object")
        else:
            _check_exact_keys(input_schema, ALLOWED_INPUT_SCHEMA_KEYS, f"{act_label}.inputSchema", errors)
            if input_schema.get("type") != "object":
                errors.append(f"{act_label}.inputSchema.type: must be 'object'")
            if type(input_schema.get("additionalProperties")) is not bool or input_schema.get("additionalProperties") is not False:
                errors.append(f"{act_label}.inputSchema.additionalProperties: must be boolean false")
            props = input_schema.get("properties")
            if not isinstance(props, dict):
                errors.append(f"{act_label}.inputSchema.properties: must be a JSON object")
                props = {}
            else:
                for prop_name, prop_schema in props.items():
                    _validate_property_schema(prop_name, prop_schema, f"{act_label}.inputSchema.properties", errors)
            required = input_schema.get("required")
            if not isinstance(required, list):
                errors.append(f"{act_label}.inputSchema.required: must be a list of property names")
            else:
                seen_req: set[str] = set()
                for req_name in required:
                    if not isinstance(req_name, str) or req_name not in props:
                        errors.append(
                            f"{act_label}.inputSchema.required: entry {req_name!r} is not defined in properties"
                        )
                    elif req_name in seen_req:
                        errors.append(f"{act_label}.inputSchema.required: duplicate entry {req_name!r}")
                    else:
                        seen_req.add(req_name)

        # outputSchema
        output_schema = action.get("outputSchema")
        if not isinstance(output_schema, dict):
            errors.append(f"{act_label}.outputSchema: must be a JSON object")
        else:
            _check_exact_keys(
                output_schema,
                ALLOWED_OUTPUT_SCHEMA_KEYS,
                f"{act_label}.outputSchema",
                errors,
                required=frozenset({"type"}),
            )
            if output_schema.get("type") != "object":
                errors.append(f"{act_label}.outputSchema.type: must be 'object'")
            if "additionalProperties" in output_schema and type(output_schema["additionalProperties"]) is not bool:
                errors.append(f"{act_label}.outputSchema.additionalProperties: must be a boolean")
            if "properties" in output_schema and not isinstance(output_schema["properties"], dict):
                errors.append(f"{act_label}.outputSchema.properties: must be a JSON object")
            if "required" in output_schema and not isinstance(output_schema["required"], list):
                errors.append(f"{act_label}.outputSchema.required: must be a list")

        # contextPolicy
        ctx = action.get("contextPolicy")
        if not isinstance(ctx, dict):
            errors.append(f"{act_label}.contextPolicy: must be a JSON object")
        else:
            _check_exact_keys(ctx, ALLOWED_CONTEXT_POLICY_KEYS, f"{act_label}.contextPolicy", errors)
            if ctx.get("id") != expected_context_id:
                errors.append(
                    f"{act_label}.contextPolicy.id: must equal {expected_context_id!r}, got {ctx.get('id')!r}"
                )
            inc = ctx.get("includeCategories")
            exc = ctx.get("excludeCategories")
            inc_set: set[str] = set()
            exc_set: set[str] = set()
            if not isinstance(inc, list):
                errors.append(f"{act_label}.contextPolicy.includeCategories: must be a list")
            else:
                for item in inc:
                    if not _is_nonempty_str(item, max_len=64):
                        errors.append(f"{act_label}.contextPolicy.includeCategories: entries must be non-empty strings")
                        continue
                    if item in FORBIDDEN_INCLUDE_CATEGORIES:
                        errors.append(f"{act_label}.contextPolicy.includeCategories: {item!r} is not allowed")
                    if item in inc_set:
                        errors.append(f"{act_label}.contextPolicy.includeCategories: duplicate entry {item!r}")
                    inc_set.add(item)
            if not isinstance(exc, list):
                errors.append(f"{act_label}.contextPolicy.excludeCategories: must be a list")
            else:
                for item in exc:
                    if not _is_nonempty_str(item, max_len=64):
                        errors.append(f"{act_label}.contextPolicy.excludeCategories: entries must be non-empty strings")
                        continue
                    if item in exc_set:
                        errors.append(f"{act_label}.contextPolicy.excludeCategories: duplicate entry {item!r}")
                    exc_set.add(item)
                for req_exc in sorted(REQUIRED_EXCLUDE_CATEGORIES - exc_set):
                    errors.append(
                        f"{act_label}.contextPolicy.excludeCategories: must include {req_exc!r}"
                    )
            overlap = sorted(inc_set & exc_set)
            if overlap:
                errors.append(
                    f"{act_label}.contextPolicy: category overlap between include and exclude: {', '.join(overlap)}"
                )

        # requiredCapabilities
        caps = action.get("requiredCapabilities")
        if not isinstance(caps, list) or not caps:
            errors.append(f"{act_label}.requiredCapabilities: must be a non-empty list")
        else:
            seen_caps: set[str] = set()
            for cap in caps:
                if not isinstance(cap, str) or cap not in ALLOWED_CAPABILITIES:
                    errors.append(
                        f"{act_label}.requiredCapabilities: capability {cap!r} is not allowed "
                        f"(allowed: {', '.join(sorted(ALLOWED_CAPABILITIES))})"
                    )
                elif cap in seen_caps:
                    errors.append(f"{act_label}.requiredCapabilities: duplicate capability {cap!r}")
                else:
                    seen_caps.add(cap)

        # timeoutSeconds & budgetDefaults
        timeout = action.get("timeoutSeconds")
        timeout_ok = _is_int(timeout) and (1 <= timeout <= MAX_TIMEOUT_SECONDS)
        if not timeout_ok:
            errors.append(
                f"{act_label}.timeoutSeconds: must be an integer between 1 and {MAX_TIMEOUT_SECONDS}"
            )

        budget = action.get("budgetDefaults")
        if not isinstance(budget, dict):
            errors.append(f"{act_label}.budgetDefaults: must be a JSON object")
        else:
            _check_exact_keys(budget, ALLOWED_BUDGET_KEYS, f"{act_label}.budgetDefaults", errors)
            token = budget.get("token")
            if not _is_int(token) or not (1 <= token <= MAX_TOKEN_BUDGET):
                errors.append(
                    f"{act_label}.budgetDefaults.token: must be an integer between 1 and {MAX_TOKEN_BUDGET}"
                )
            cost_minor = budget.get("costMinor")
            if not _is_int(cost_minor) or cost_minor != 0:
                errors.append(f"{act_label}.budgetDefaults.costMinor: must be integer 0")
            time_seconds = budget.get("timeSeconds")
            if not _is_int(time_seconds) or time_seconds < 1:
                errors.append(f"{act_label}.budgetDefaults.timeSeconds: must be a positive integer")
            elif timeout_ok and time_seconds > timeout:
                errors.append(
                    f"{act_label}.budgetDefaults.timeSeconds: {time_seconds} exceeds timeoutSeconds {timeout}"
                )
            steps = budget.get("steps")
            if not _is_int(steps) or not (1 <= steps <= MAX_STEP_BUDGET):
                errors.append(
                    f"{act_label}.budgetDefaults.steps: must be an integer between 1 and {MAX_STEP_BUDGET}"
                )

    return by_id


def _validate_app(root: Path, entry: dict[str, Any], errors: list[str]) -> None:
    slug = str(entry["id"])
    app_dir = root / "apps" / slug
    files = _collect_app_files(app_dir, slug, errors)
    if files is None:
        return

    app_label = f"apps/{slug}/application.yaml"
    try:
        app_meta = _parse_json(files["application.yaml"], app_label)
    except ValidationError as exc:
        errors.append(str(exc))
        app_meta = None

    actions_by_id = _validate_actions_doc(slug, files["actions.yaml"], errors)

    state_label = f"apps/{slug}/state/data.json"
    try:
        state_data = _parse_json(files["state/data.json"], state_label)
    except ValidationError as exc:
        errors.append(str(exc))
    else:
        if not isinstance(state_data, dict):
            errors.append(f"{state_label}: must be a JSON object")
        else:
            expected_state_format = f"{slug}.state/v1"
            if state_data.get("formatVersion") != expected_state_format:
                errors.append(
                    f"{state_label}.formatVersion: must equal {expected_state_format!r}, got {state_data.get('formatVersion')!r}"
                )
            for key, value in state_data.items():
                if key == "formatVersion":
                    continue
                _check_state_empty(value, f"{state_label}.{key}", errors)

    if "data/demo.json" in files:
        demo_label = f"apps/{slug}/data/demo.json"
        try:
            demo_data = _parse_json(files["data/demo.json"], demo_label)
        except ValidationError as exc:
            errors.append(str(exc))
        else:
            if not isinstance(demo_data, (dict, list)):
                errors.append(f"{demo_label}: must be a JSON object or array")

    if not isinstance(app_meta, dict):
        if app_meta is not None:
            errors.append(f"{app_label}: must be a JSON object")
        return

    _check_exact_keys(app_meta, ALLOWED_APP_DESCRIPTOR_KEYS, app_label, errors)

    if app_meta.get("formatVersion") != "stateport.application/v1":
        errors.append(
            f"{app_label}.formatVersion: must equal 'stateport.application/v1', got {app_meta.get('formatVersion')!r}"
        )

    if app_meta.get("applicationId") != slug:
        errors.append(
            f"{app_label}.applicationId: must match catalog id {slug!r}, got {app_meta.get('applicationId')!r}"
        )

    if "version" in entry and app_meta.get("version") != entry["version"]:
        errors.append(
            f"{app_label}.version: must match catalog version {entry['version']!r}, got {app_meta.get('version')!r}"
        )

    if "name" in entry and app_meta.get("displayName") != entry["name"]:
        errors.append(
            f"{app_label}.displayName: must match catalog name {entry['name']!r}, got {app_meta.get('displayName')!r}"
        )

    if not _is_nonempty_str(app_meta.get("description"), max_len=500):
        errors.append(f"{app_label}.description: must be a non-empty string (max 500 chars)")

    actions_path = app_meta.get("actionsPath")
    if actions_path != "actions.yaml":
        errors.append(f"{app_label}.actionsPath: must equal 'actions.yaml', got {actions_path!r}")

    executor_command = app_meta.get("executorCommand")
    valid_executor: str | None = None
    if not _is_safe_rel_posix(executor_command):
        errors.append(f"{app_label}.executorCommand: must be a safe relative path, got {executor_command!r}")
    elif executor_command not in files:
        errors.append(f"{app_label}.executorCommand: file {executor_command!r} does not exist in app directory")
    elif not executor_command.startswith("scripts/") or not executor_command.endswith(".py"):
        errors.append(f"{app_label}.executorCommand: must point to a Python file under scripts/")
    else:
        valid_executor = str(executor_command)

    state_layout = app_meta.get("stateLayout")
    protected_list: list[str] = []
    if not isinstance(state_layout, dict):
        errors.append(f"{app_label}.stateLayout: must be a JSON object")
    else:
        _check_exact_keys(state_layout, ALLOWED_STATE_LAYOUT_KEYS, f"{app_label}.stateLayout", errors)
        ownership = state_layout.get("ownership")
        if not isinstance(ownership, dict) or not ownership:
            errors.append(f"{app_label}.stateLayout.ownership: must be a non-empty JSON object")
        else:
            if ownership.get("state/") != "instance":
                errors.append(f"{app_label}.stateLayout.ownership: must map 'state/' to 'instance'")
            for own_path, own_role in ownership.items():
                if not _is_safe_rel_posix(own_path, allow_trailing_slash=True) or not own_path.endswith("/"):
                    errors.append(
                        f"{app_label}.stateLayout.ownership: key {own_path!r} must be a safe relative directory path ending with '/'"
                    )
                    continue
                if own_role not in ALLOWED_OWNERSHIP_VALUES:
                    errors.append(
                        f"{app_label}.stateLayout.ownership[{own_path!r}]: role must be 'instance', got {own_role!r}"
                    )
                target = app_dir / own_path.rstrip("/")
                try:
                    _require_dir_not_symlink(target, f"{app_label}.stateLayout.ownership[{own_path!r}]")
                except ValidationError as exc:
                    errors.append(str(exc))

        protected = state_layout.get("protectedPaths")
        if not isinstance(protected, list) or not protected:
            errors.append(f"{app_label}.stateLayout.protectedPaths: must be a non-empty list")
        else:
            seen_prot: set[str] = set()
            for ppath in protected:
                if not _is_safe_rel_posix(ppath, allow_trailing_slash=True):
                    errors.append(f"{app_label}.stateLayout.protectedPaths: unsafe path {ppath!r}")
                    continue
                if ppath in seen_prot:
                    errors.append(f"{app_label}.stateLayout.protectedPaths: duplicate path {ppath!r}")
                    continue
                seen_prot.add(ppath)
                if ppath == "state/" or ppath.startswith("state/"):
                    errors.append(f"{app_label}.stateLayout.protectedPaths: must not protect {ppath!r}")
                    continue
                target = app_dir / ppath.rstrip("/")
                try:
                    st = os.lstat(target)
                except FileNotFoundError:
                    errors.append(f"{app_label}.stateLayout.protectedPaths: missing path {ppath!r}")
                    continue
                if stat.S_ISLNK(st.st_mode):
                    errors.append(f"{app_label}.stateLayout.protectedPaths: symlink not allowed at {ppath!r}")
                    continue
                if ppath.endswith("/") and not stat.S_ISDIR(st.st_mode):
                    errors.append(f"{app_label}.stateLayout.protectedPaths: {ppath!r} is not a directory")
                    continue
                if not ppath.endswith("/") and not stat.S_ISREG(st.st_mode):
                    errors.append(f"{app_label}.stateLayout.protectedPaths: {ppath!r} is not a regular file")
                    continue
                protected_list.append(ppath)
            if "scripts/" not in seen_prot:
                errors.append(f"{app_label}.stateLayout.protectedPaths: must include 'scripts/'")

    if valid_executor is not None and protected_list and not _path_is_covered(valid_executor, protected_list):
        errors.append(
            f"{app_label}.stateLayout.protectedPaths: must cover executorCommand {valid_executor!r}"
        )

    _validate_validation_command(
        app_meta.get("validationCommand"),
        valid_executor,
        f"{app_label}.validationCommand",
        errors,
    )

    evaluator = app_meta.get("evaluatorAction")
    if not isinstance(evaluator, str) or not evaluator:
        errors.append(f"{app_label}.evaluatorAction: must be a non-empty string")
    elif evaluator not in actions_by_id:
        errors.append(f"{app_label}.evaluatorAction: action {evaluator!r} is not defined in actions.yaml")
    else:
        eval_action = actions_by_id[evaluator]
        if eval_action.get("mutationPolicy") != "none":
            errors.append(
                f"{app_label}.evaluatorAction: {evaluator!r} must have mutationPolicy 'none'"
            )
        if eval_action.get("networkPolicy") != "disabled":
            errors.append(
                f"{app_label}.evaluatorAction: {evaluator!r} must have networkPolicy 'disabled'"
            )


def validate_catalog(root: Path) -> list[str]:
    """Validate the catalog rooted at ``root`` and return a list of errors."""
    errors: list[str] = []

    _validate_licenses(root, errors)
    entries = _validate_catalog(root, errors)

    apps_dir = root / "apps"
    try:
        _require_dir_not_symlink(apps_dir, "apps")
    except ValidationError as exc:
        errors.append(str(exc))
        return errors

    actual_ids: set[str] = set()
    with os.scandir(apps_dir) as it:
        for item in sorted(it, key=lambda e: e.name):
            label = f"apps/{item.name}"
            st = os.lstat(item.path)
            if stat.S_ISLNK(st.st_mode):
                errors.append(f"{label}: symlink is not allowed")
                continue
            if not stat.S_ISDIR(st.st_mode):
                errors.append(f"{label}: unexpected non-directory entry in apps/")
                continue
            if not _is_valid_id(item.name):
                errors.append(f"{label}: directory name must be lowercase ASCII kebab-case (2-48 chars)")
                continue
            actual_ids.add(item.name)

    expected_ids = {str(entry["id"]) for entry in entries}
    for missing in sorted(expected_ids - actual_ids):
        errors.append(f"apps/{missing}: missing app directory for catalog entry")
    for extra in sorted(actual_ids - expected_ids):
        errors.append(f"apps/{extra}: app directory is missing from catalog.json")

    for entry in entries:
        slug = str(entry["id"])
        if slug in actual_ids:
            _validate_app(root, entry, errors)

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate StatePort Catalog registry and app descriptors as data only."
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Path to the catalog root directory (defaults to the repository root).",
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root is not None else Path(__file__).resolve().parent.parent
    errors = validate_catalog(root)
    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        print(f"FAILED: {len(errors)} validation error(s)", file=sys.stderr)
        return 1

    catalog_data = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
    count = len(catalog_data["entries"])
    print(f"OK: validated {count} catalog app(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
