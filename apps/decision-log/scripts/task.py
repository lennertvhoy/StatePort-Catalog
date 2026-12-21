#!/usr/bin/env python3
"""Decision log CLI executor for StatePort (AGPL-3.0-or-later)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

APP_ID = "decision-log"
STATE_FORMAT = "decision-log.state/v1"
ALLOWED_STATUSES = ("proposed", "accepted", "superseded", "reverted")
NEW_SUPERSEDING_STATUSES = ("proposed", "accepted")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
DEC_ID_RE = re.compile(r"^dec-[0-9a-f]{12}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "add-decision": {
        "properties": {
            "title": {"minLength": 1, "maxLength": 160},
            "context": {"minLength": 1, "maxLength": 800},
            "alternatives": {"maxLength": 800},
            "chosenOption": {"minLength": 1, "maxLength": 300},
            "status": {"maxLength": 16, "enum": ALLOWED_STATUSES},
            "reversalConditions": {"maxLength": 600},
            "decidedBy": {"maxLength": 80},
            "decidedOn": {"maxLength": 32},
        },
        "required": ["title", "context", "chosenOption"],
    },
    "supersede-decision": {
        "properties": {
            "oldDecisionId": {"minLength": 1, "maxLength": 32},
            "title": {"minLength": 1, "maxLength": 160},
            "context": {"minLength": 1, "maxLength": 800},
            "alternatives": {"maxLength": 800},
            "chosenOption": {"minLength": 1, "maxLength": 300},
            "status": {"maxLength": 16, "enum": NEW_SUPERSEDING_STATUSES},
            "reversalConditions": {"maxLength": 600},
            "reason": {"maxLength": 600},
            "decidedBy": {"maxLength": 80},
            "decidedOn": {"maxLength": 32},
        },
        "required": ["oldDecisionId", "title", "context", "chosenOption"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "add-decision": "add-decision",
    f"{APP_ID}.add-decision/v1": "add-decision",
    "supersede-decision": "supersede-decision",
    f"{APP_ID}.supersede-decision/v1": "supersede-decision",
}

STATE_KEYS = {"formatVersion", "decisions"}
DECISION_KEYS = {
    "id",
    "title",
    "context",
    "alternatives",
    "chosenOption",
    "status",
    "reversalConditions",
    "decidedBy",
    "decidedOn",
    "supersedes",
    "supersededBy",
    "supersedeReason",
    "source",
}


class InputError(ValueError):
    """Safe, field-level error that avoids echoing full user content."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_non_standard_constant(token: str) -> Any:
    raise ValueError(f"Disallowed JSON constant: {token}")


def _parse_json_object(raw: str, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_standard_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise InputError(f"Invalid JSON in {label}.") from exc
    if not isinstance(parsed, dict):
        raise InputError(f"{label} must be a JSON object.")
    return parsed


def _normalize_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _inline(value: str) -> str:
    return " ".join(value.split())


def _make_id(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"dec-{digest}"


def _resolve_state_path(root: Path) -> Path:
    root_real = root.resolve(strict=True)
    if not root_real.is_dir():
        raise InputError("Root path must be a directory.")
    state_dir = root_real / "state"
    if state_dir.is_symlink():
        raise InputError("State directory must not be a symlink.")
    candidate = state_dir / "data.json"
    if candidate.is_symlink():
        raise InputError("State file must not be a symlink.")
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(root_real)
    except ValueError as exc:
        raise InputError("State path escapes root directory.") from exc
    return candidate


def _load_state(root: Path) -> tuple[dict[str, Any] | None, list[str], Path | None]:
    try:
        state_path = _resolve_state_path(root)
    except (OSError, InputError) as exc:
        return None, [str(exc) if isinstance(exc, InputError) else "Root directory is unavailable."], None
    if not state_path.exists():
        return None, ["Missing state/data.json."], state_path
    if not state_path.is_file():
        return None, ["state/data.json is not a regular file."], state_path
    try:
        raw = state_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, ["state/data.json cannot be read as UTF-8."], state_path
    try:
        data = _parse_json_object(raw, "state/data.json")
    except InputError as exc:
        return None, [str(exc)], state_path
    findings = validate_state(data)
    if findings:
        return None, findings, state_path
    return data, [], state_path


def _check_string_field(
    obj: dict[str, Any],
    key: str,
    *,
    max_len: int,
    required_non_empty: bool = False,
    enum: tuple[str, ...] | None = None,
    context: str,
) -> list[str]:
    findings: list[str] = []
    if key not in obj:
        findings.append(f"{context} is missing field '{key}'.")
        return findings
    val = obj[key]
    if not isinstance(val, str):
        findings.append(f"{context}.{key} must be a string.")
        return findings
    if CONTROL_CHAR_RE.search(val):
        findings.append(f"{context}.{key} contains disallowed control characters.")
    if len(val) > max_len:
        findings.append(f"{context}.{key} exceeds max length {max_len}.")
    if required_non_empty and not val.strip():
        findings.append(f"{context}.{key} must not be empty.")
    if enum is not None and val not in enum:
        findings.append(f"{context}.{key} must be one of: {', '.join(enum)}.")
    return findings


def validate_state(data: Any) -> list[str]:
    findings: list[str] = []
    if not isinstance(data, dict):
        return ["State must be a JSON object."]

    extra = sorted(set(data.keys()) - STATE_KEYS)
    missing = sorted(STATE_KEYS - set(data.keys()))
    if extra:
        findings.append(f"State has unexpected top-level fields: {', '.join(extra)}.")
    if missing:
        findings.append(f"State is missing top-level fields: {', '.join(missing)}.")
    if data.get("formatVersion") != STATE_FORMAT:
        findings.append(f"formatVersion must equal '{STATE_FORMAT}'.")

    decisions = data.get("decisions")
    if not isinstance(decisions, list):
        findings.append("decisions must be an array.")
        return findings

    seen_ids: set[str] = set()
    by_id: dict[str, dict[str, Any]] = {}
    for idx, dec in enumerate(decisions):
        ctx = f"decisions[{idx}]"
        if not isinstance(dec, dict):
            findings.append(f"{ctx} must be an object.")
            continue
        d_extra = sorted(set(dec.keys()) - DECISION_KEYS)
        if d_extra:
            findings.append(f"{ctx} has unexpected fields: {', '.join(d_extra)}.")
        dec_id = dec.get("id")
        if not isinstance(dec_id, str) or not DEC_ID_RE.match(dec_id):
            findings.append(f"{ctx}.id must match 'dec-<12 hex>'.")
        elif dec_id in seen_ids:
            findings.append(f"{ctx}.id duplicates an existing entry.")
        else:
            seen_ids.add(dec_id)
            by_id[dec_id] = dec

        findings.extend(_check_string_field(dec, "title", max_len=160, required_non_empty=True, context=ctx))
        findings.extend(_check_string_field(dec, "context", max_len=800, required_non_empty=True, context=ctx))
        findings.extend(_check_string_field(dec, "alternatives", max_len=800, context=ctx))
        findings.extend(_check_string_field(dec, "chosenOption", max_len=300, required_non_empty=True, context=ctx))
        findings.extend(_check_string_field(dec, "status", max_len=16, enum=ALLOWED_STATUSES, context=ctx))
        findings.extend(_check_string_field(dec, "reversalConditions", max_len=600, context=ctx))
        findings.extend(_check_string_field(dec, "decidedBy", max_len=80, context=ctx))
        findings.extend(_check_string_field(dec, "decidedOn", max_len=32, context=ctx))
        findings.extend(_check_string_field(dec, "supersedes", max_len=32, context=ctx))
        findings.extend(_check_string_field(dec, "supersededBy", max_len=32, context=ctx))
        findings.extend(_check_string_field(dec, "supersedeReason", max_len=600, context=ctx))
        if dec.get("source") != "self_reported":
            findings.append(f"{ctx}.source must equal 'self_reported'.")

    for idx, dec in enumerate(decisions):
        if not isinstance(dec, dict):
            continue
        ctx = f"decisions[{idx}]"
        supersedes = dec.get("supersedes")
        if isinstance(supersedes, str) and supersedes and supersedes not in by_id:
            findings.append(f"{ctx}.supersedes references unknown decision ID '{supersedes}'.")
        superseded_by = dec.get("supersededBy")
        if isinstance(superseded_by, str) and superseded_by:
            if superseded_by not in by_id:
                findings.append(f"{ctx}.supersededBy references unknown decision ID '{superseded_by}'.")
            elif dec.get("status") != "superseded":
                findings.append(f"{ctx} has supersededBy set but status is not 'superseded'.")

    return findings


def _validate_inputs(action: str, inputs: dict[str, Any]) -> dict[str, str]:
    spec = INPUT_SPECS[action]
    props: dict[str, dict[str, Any]] = spec["properties"]
    required: list[str] = spec["required"]

    extra = sorted(set(inputs.keys()) - set(props.keys()))
    if extra:
        raise InputError(f"Unexpected input field(s): {', '.join(extra)}.")

    for req_key in required:
        if req_key not in inputs:
            raise InputError(f"Missing required input field: '{req_key}'.")

    cleaned: dict[str, str] = {}
    for key, value in inputs.items():
        if not isinstance(value, str):
            raise InputError(f"Input field '{key}' must be a string.")
        if CONTROL_CHAR_RE.search(value):
            raise InputError(f"Input field '{key}' contains disallowed control characters.")
        rules = props[key]
        if len(value) > rules["maxLength"]:
            raise InputError(f"Input field '{key}' exceeds maxLength {rules['maxLength']}.")
        norm = _normalize_text(value)
        min_len = rules.get("minLength", 0)
        if len(norm) < min_len:
            raise InputError(f"Input field '{key}' must not be empty.")
        if "enum" in rules and norm not in rules["enum"]:
            allowed = ", ".join(rules["enum"])
            raise InputError(f"Input field '{key}' must be one of: {allowed}.")
        cleaned[key] = norm

    return cleaned


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".data.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _status_counts(decisions: list[dict[str, Any]]) -> dict[str, int]:
    counts = {status: 0 for status in ALLOWED_STATUSES}
    for dec in decisions:
        counts[dec["status"]] += 1
    return counts


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    decisions = state["decisions"]
    if not decisions:
        return {
            "verdict": "not_yet",
            "summary": "No decisions recorded yet.",
            "findings": [
                "Use add-decision to record a decision with context, alternatives, chosen option, and reversal conditions."
            ],
        }

    counts = _status_counts(decisions)
    summary = (
        f"Total: {len(decisions)} | "
        f"Accepted: {counts['accepted']} | "
        f"Proposed: {counts['proposed']} | "
        f"Superseded: {counts['superseded']} | "
        f"Reverted: {counts['reverted']}"
    )

    findings: list[str] = []
    for dec in decisions[:10]:
        line = f"[{dec['status']}] {dec['id']}: {_inline(dec['title'])} -> {_inline(dec['chosenOption'])}"
        if dec["supersededBy"]:
            line += f" (superseded by {dec['supersededBy']})"
        elif dec["supersedes"]:
            line += f" (supersedes {dec['supersedes']})"
        if dec["reversalConditions"]:
            line += f" | Reversal: {_inline(dec['reversalConditions'])}"
        findings.append(line + ".")
    if len(decisions) > 10:
        findings.append(f"Additional decisions not shown: {len(decisions) - 10}.")

    return {"verdict": "passed", "summary": summary, "findings": findings}


def _render_decision_block(dec: dict[str, Any]) -> list[str]:
    header = f"### `{dec['id']}`: {_inline(dec['title'])} ({dec['status']})"
    lines = [
        header,
        f"- Chosen option: {_inline(dec['chosenOption'])}",
        f"- Context: {_inline(dec['context'])}",
        f"- Alternatives considered: {_inline(dec['alternatives']) or 'None listed'}",
        f"- Reversal conditions: {_inline(dec['reversalConditions']) or 'None listed'}",
    ]
    if dec["decidedBy"] or dec["decidedOn"]:
        by = _inline(dec["decidedBy"]) or "unspecified"
        on = _inline(dec["decidedOn"]) or "date not recorded"
        lines.append(f"- Recorded by: {by} ({on})")
    if dec["supersedes"]:
        reason_part = f" | Reason: {_inline(dec['supersedeReason'])}" if dec["supersedeReason"] else ""
        lines.append(f"- Supersedes: `{dec['supersedes']}`{reason_part}")
    if dec["supersededBy"]:
        lines.append(f"- Superseded by: `{dec['supersededBy']}`")
    return lines


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    decisions = state["decisions"]
    active = [d for d in decisions if d["status"] in ("accepted", "proposed")]
    history = [d for d in decisions if d["status"] in ("superseded", "reverted")]

    lines = [
        "# Decision log",
        "",
        "Status: self-reported decision record stored in plain files.",
        "",
        f"## Summary",
        check["summary"],
        "",
        "## Active and proposed decisions",
    ]

    if active:
        for dec in active:
            lines.extend(_render_decision_block(dec))
            lines.append("")
    else:
        lines.extend(["None recorded.", ""])

    lines.append("## Superseded and reverted decisions")
    if history:
        for dec in history:
            lines.extend(_render_decision_block(dec))
            lines.append("")
    else:
        lines.extend(["None recorded.", ""])

    markdown = "\n".join(lines).rstrip() + "\n"
    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": markdown,
    }


def _apply_add_decision(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "title": inputs["title"],
        "context": inputs["context"],
        "alternatives": inputs.get("alternatives", ""),
        "chosenOption": inputs["chosenOption"],
        "status": inputs.get("status", "accepted"),
        "reversalConditions": inputs.get("reversalConditions", ""),
        "decidedBy": inputs.get("decidedBy", ""),
        "decidedOn": inputs.get("decidedOn", ""),
        "supersedes": "",
        "supersedeReason": "",
        "source": "self_reported",
    }
    dec_id = _make_id(payload)
    decisions = state["decisions"]
    if any(existing["id"] == dec_id for existing in decisions):
        return None, {
            "summary": f"No change: identical decision ({dec_id}) is already recorded.",
            "id": dec_id,
            "unchanged": True,
        }

    entry = {"id": dec_id, **payload, "supersededBy": ""}
    new_state = {
        "formatVersion": STATE_FORMAT,
        "decisions": [*decisions, entry],
    }
    return new_state, {
        "summary": f"Added decision {dec_id} ({entry['status']}): {_inline(entry['title'])}.",
        "id": dec_id,
        "unchanged": False,
    }


def _apply_supersede_decision(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    old_id = inputs["oldDecisionId"]
    decisions = state["decisions"]
    old_index = next((idx for idx, entry in enumerate(decisions) if entry["id"] == old_id), None)
    if old_index is None:
        raise InputError(f"Unknown decision ID '{old_id}'.")

    payload = {
        "title": inputs["title"],
        "context": inputs["context"],
        "alternatives": inputs.get("alternatives", ""),
        "chosenOption": inputs["chosenOption"],
        "status": inputs.get("status", "accepted"),
        "reversalConditions": inputs.get("reversalConditions", ""),
        "decidedBy": inputs.get("decidedBy", ""),
        "decidedOn": inputs.get("decidedOn", ""),
        "supersedes": old_id,
        "supersedeReason": inputs.get("reason", ""),
        "source": "self_reported",
    }
    new_id = _make_id(payload)

    old_entry = decisions[old_index]
    if old_entry["status"] == "superseded" and old_entry["supersededBy"] == new_id and any(
        existing["id"] == new_id for existing in decisions
    ):
        return None, {
            "summary": f"No change: decision {old_id} is already superseded by {new_id}.",
            "id": new_id,
            "oldDecisionId": old_id,
            "unchanged": True,
        }

    if old_entry["supersededBy"]:
        raise InputError(f"Decision '{old_id}' is already superseded by '{old_entry['supersededBy']}'.")
    if any(existing["id"] == new_id for existing in decisions):
        raise InputError(f"Replacement decision '{new_id}' already exists.")

    updated_old = {
        **old_entry,
        "status": "superseded",
        "supersededBy": new_id,
    }
    new_entry = {"id": new_id, **payload, "supersededBy": ""}
    new_decisions = list(decisions)
    new_decisions[old_index] = updated_old
    new_decisions.append(new_entry)

    new_state = {
        "formatVersion": STATE_FORMAT,
        "decisions": new_decisions,
    }
    return new_state, {
        "summary": f"Superseded {old_id} with {new_id} ({new_entry['status']}): {_inline(new_entry['title'])}.",
        "id": new_id,
        "oldDecisionId": old_id,
        "unchanged": False,
    }


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Decision log executor", add_help=True)
    parser.add_argument("--root", default=".", help="Application root directory")
    parser.add_argument("--action", required=True, help="Action name or full action ID")
    parser.add_argument("--inputs", default="{}", help="JSON object of action inputs")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if code == 0:
            return 0
        return _emit(
            {
                "verdict": "invalid",
                "summary": "Invalid command-line arguments.",
                "findings": ["Expected --root DIR --action NAME --inputs JSON."],
            },
            2,
        )

    action = ACTION_ALIASES.get(args.action)
    if action is None:
        return _emit(
            {
                "verdict": "invalid",
                "summary": "Unknown action.",
                "findings": [
                    "Supported actions: check, validate, brief, add-decision, supersede-decision."
                ],
            },
            1,
        )

    try:
        raw_inputs = _parse_json_object(args.inputs, "--inputs")
        cleaned = _validate_inputs(action, raw_inputs)
    except InputError as exc:
        return _emit({"verdict": "invalid", "summary": str(exc), "findings": [str(exc)]}, 1)

    root = Path(args.root)
    state, findings, state_path = _load_state(root)

    if action == "validate":
        if findings or state is None:
            return _emit(
                {
                    "verdict": "invalid",
                    "summary": "State validation failed.",
                    "findings": findings,
                },
                1,
            )
        return _emit(
            {
                "verdict": "passed",
                "summary": "State structure is valid.",
                "findings": [],
            },
            0,
        )

    if action == "check":
        if findings or state is None:
            return _emit(
                {
                    "verdict": "invalid",
                    "summary": "State data is corrupt or missing.",
                    "findings": findings,
                },
                0,
            )
        return _emit(_format_check(state), 0)

    if action == "brief":
        if findings or state is None:
            return _emit(
                {
                    "verdict": "invalid",
                    "summary": "State data is corrupt or missing.",
                    "markdown": "",
                    "findings": findings,
                },
                0,
            )
        return _emit(_format_brief(state), 0)

    if findings or state is None or state_path is None:
        return _emit(
            {
                "verdict": "invalid",
                "summary": "Cannot update state because existing state is invalid.",
                "findings": findings,
            },
            1,
        )

    try:
        if action == "add-decision":
            new_state, report = _apply_add_decision(state, cleaned)
        else:
            new_state, report = _apply_supersede_decision(state, cleaned)
    except InputError as exc:
        return _emit({"verdict": "invalid", "summary": str(exc), "findings": [str(exc)]}, 1)

    if new_state is None:
        return _emit(report, 0)

    post_findings = validate_state(new_state)
    if post_findings:
        return _emit(
            {
                "verdict": "invalid",
                "summary": "Refusing to write invalid state.",
                "findings": post_findings,
            },
            1,
        )

    try:
        _atomic_write_json(state_path, new_state)
    except OSError:
        return _emit(
            {
                "verdict": "invalid",
                "summary": "Failed to write state/data.json atomically.",
                "findings": ["Write error inside state directory."],
            },
            1,
        )

    return _emit(report, 0)


if __name__ == "__main__":
    raise SystemExit(main())
