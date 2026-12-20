#!/usr/bin/env python3
"""Project handoff CLI executor for StatePort (AGPL-3.0-or-later)."""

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

APP_ID = "handoff-book"
STATE_FORMAT = "handoff-book.state/v1"
STATE_REL = Path("state") / "data.json"
ALLOWED_OUTCOMES = ("not_run", "passed", "failed", "mixed", "unknown")
ALLOWED_DECISION_STATUSES = ("pending", "decided")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
ID_RE = re.compile(r"^(snap|dec)-[0-9a-f]{12}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "save-progress": {
        "properties": {
            "projectName": {"maxLength": 120},
            "projectAim": {"maxLength": 500},
            "lastVerifiedRevision": {"minLength": 1, "maxLength": 120},
            "checksRun": {"maxLength": 600},
            "checkOutcome": {"maxLength": 16, "enum": ALLOWED_OUTCOMES},
            "failingOrUnknown": {"maxLength": 600},
            "nextAction": {"minLength": 1, "maxLength": 400},
        },
        "required": ["lastVerifiedRevision", "nextAction"],
    },
    "open-decision": {
        "properties": {
            "decisionKey": {"minLength": 1, "maxLength": 64},
            "question": {"minLength": 1, "maxLength": 300},
            "options": {"maxLength": 400},
            "impact": {"maxLength": 300},
        },
        "required": ["decisionKey", "question"],
    },
    "record-decision": {
        "properties": {
            "decisionKey": {"minLength": 1, "maxLength": 64},
            "chosenOption": {"minLength": 1, "maxLength": 200},
            "reason": {"minLength": 1, "maxLength": 600},
            "decidedBy": {"maxLength": 80},
            "question": {"maxLength": 300},
            "options": {"maxLength": 400},
            "impact": {"maxLength": 300},
        },
        "required": ["decisionKey", "chosenOption", "reason"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "save-progress": "save-progress",
    f"{APP_ID}.save-progress/v1": "save-progress",
    "open-decision": "open-decision",
    f"{APP_ID}.open-decision/v1": "open-decision",
    "record-decision": "record-decision",
    f"{APP_ID}.record-decision/v1": "record-decision",
}

STATE_KEYS = {"formatVersion", "project", "snapshots", "decisions"}
PROJECT_KEYS = {"name", "aim"}
SNAPSHOT_KEYS = {
    "id",
    "projectName",
    "projectAim",
    "lastVerifiedRevision",
    "checksRun",
    "checkOutcome",
    "failingOrUnknown",
    "nextAction",
    "source",
}
DECISION_KEYS = {
    "id",
    "decisionKey",
    "status",
    "question",
    "options",
    "impact",
    "chosenOption",
    "reason",
    "decidedBy",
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


def _make_id(prefix: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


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

    project = data.get("project")
    if not isinstance(project, dict):
        findings.append("project must be an object.")
    else:
        p_extra = sorted(set(project.keys()) - PROJECT_KEYS)
        if p_extra:
            findings.append(f"project has unexpected fields: {', '.join(p_extra)}.")
        findings.extend(_check_string_field(project, "name", max_len=120, context="project"))
        findings.extend(_check_string_field(project, "aim", max_len=500, context="project"))

    snapshots = data.get("snapshots")
    seen_ids: set[str] = set()
    if not isinstance(snapshots, list):
        findings.append("snapshots must be an array.")
    else:
        for idx, snap in enumerate(snapshots):
            ctx = f"snapshots[{idx}]"
            if not isinstance(snap, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            s_extra = sorted(set(snap.keys()) - SNAPSHOT_KEYS)
            if s_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(s_extra)}.")
            snap_id = snap.get("id")
            if not isinstance(snap_id, str) or not ID_RE.match(snap_id) or not snap_id.startswith("snap-"):
                findings.append(f"{ctx}.id must match 'snap-<12 hex>'.")
            elif snap_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(snap_id)
            findings.extend(_check_string_field(snap, "projectName", max_len=120, context=ctx))
            findings.extend(_check_string_field(snap, "projectAim", max_len=500, context=ctx))
            findings.extend(
                _check_string_field(
                    snap,
                    "lastVerifiedRevision",
                    max_len=120,
                    required_non_empty=True,
                    context=ctx,
                )
            )
            findings.extend(_check_string_field(snap, "checksRun", max_len=600, context=ctx))
            findings.extend(
                _check_string_field(
                    snap,
                    "checkOutcome",
                    max_len=16,
                    enum=ALLOWED_OUTCOMES,
                    context=ctx,
                )
            )
            findings.extend(_check_string_field(snap, "failingOrUnknown", max_len=600, context=ctx))
            findings.extend(
                _check_string_field(snap, "nextAction", max_len=400, required_non_empty=True, context=ctx)
            )
            if snap.get("source") != "self_reported":
                findings.append(f"{ctx}.source must equal 'self_reported'.")

    decisions = data.get("decisions")
    if not isinstance(decisions, list):
        findings.append("decisions must be an array.")
    else:
        for idx, dec in enumerate(decisions):
            ctx = f"decisions[{idx}]"
            if not isinstance(dec, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            d_extra = sorted(set(dec.keys()) - DECISION_KEYS)
            if d_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(d_extra)}.")
            dec_id = dec.get("id")
            if not isinstance(dec_id, str) or not ID_RE.match(dec_id) or not dec_id.startswith("dec-"):
                findings.append(f"{ctx}.id must match 'dec-<12 hex>'.")
            elif dec_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(dec_id)
            findings.extend(
                _check_string_field(dec, "decisionKey", max_len=64, required_non_empty=True, context=ctx)
            )
            findings.extend(
                _check_string_field(
                    dec,
                    "status",
                    max_len=16,
                    enum=ALLOWED_DECISION_STATUSES,
                    context=ctx,
                )
            )
            status = dec.get("status")
            findings.extend(
                _check_string_field(
                    dec,
                    "question",
                    max_len=300,
                    required_non_empty=(status == "pending"),
                    context=ctx,
                )
            )
            findings.extend(_check_string_field(dec, "options", max_len=400, context=ctx))
            findings.extend(_check_string_field(dec, "impact", max_len=300, context=ctx))
            findings.extend(
                _check_string_field(
                    dec,
                    "chosenOption",
                    max_len=200,
                    required_non_empty=(status == "decided"),
                    context=ctx,
                )
            )
            findings.extend(
                _check_string_field(
                    dec,
                    "reason",
                    max_len=600,
                    required_non_empty=(status == "decided"),
                    context=ctx,
                )
            )
            findings.extend(_check_string_field(dec, "decidedBy", max_len=80, context=ctx))
            if status == "pending" and (dec.get("chosenOption") != "" or dec.get("reason") != "" or dec.get("decidedBy") != ""):
                findings.append(f"{ctx} pending entry must leave chosenOption, reason, and decidedBy empty.")
            if dec.get("source") != "self_reported":
                findings.append(f"{ctx}.source must equal 'self_reported'.")

    return findings


def _validate_inputs(action: str, inputs: dict[str, Any]) -> dict[str, str]:
    spec = INPUT_SPECS[action]
    props: dict[str, dict[str, Any]] = spec["properties"]
    required: list[str] = spec["required"]

    extra = sorted(set(inputs.keys()) - set(props.keys()))
    if extra:
        raise InputError(f"Unexpected input field(s): {', '.join(extra)}.")

    cleaned: dict[str, str] = {}
    for req_key in required:
        if req_key not in inputs:
            raise InputError(f"Missing required input field: '{req_key}'.")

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


def _latest_decisions(decisions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    latest_by_key: dict[str, dict[str, Any]] = {}
    for entry in decisions:
        latest_by_key[entry["decisionKey"]] = entry
    pending = [d for d in latest_by_key.values() if d["status"] == "pending"]
    decided = [d for d in latest_by_key.values() if d["status"] == "decided"]
    return pending, decided


def _is_empty_state(state: dict[str, Any]) -> bool:
    project = state["project"]
    return (
        not project["name"]
        and not project["aim"]
        and not state["snapshots"]
        and not state["decisions"]
    )


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    if _is_empty_state(state):
        return {
            "verdict": "not_yet",
            "summary": "No handoff entries recorded yet.",
            "findings": [
                "Use save-progress to record a revision, checks run, unknowns, and next action."
            ],
        }

    project = state["project"]
    snapshots = state["snapshots"]
    decisions = state["decisions"]
    pending, decided = _latest_decisions(decisions)
    latest_snap = snapshots[-1] if snapshots else None

    parts: list[str] = []
    if project["name"]:
        parts.append(f"Project: {_inline(project['name'])}")
    if latest_snap is not None:
        parts.append(f"Rev: {_inline(latest_snap['lastVerifiedRevision'])}")
        parts.append(f"Next: {_inline(latest_snap['nextAction'])}")
    else:
        parts.append("Rev: none recorded")
    parts.append(f"Pending decisions: {len(pending)}")
    parts.append(f"Recorded decisions: {len(decided)}")
    summary = " | ".join(parts)

    findings: list[str] = []
    if project["aim"]:
        findings.append(f"Aim: {_inline(project['aim'])}")
    else:
        findings.append("Project aim is not recorded yet.")

    if latest_snap is not None:
        checks = _inline(latest_snap["checksRun"]) or "none listed"
        findings.append(
            f"Latest checks ({latest_snap['checkOutcome']}, self-reported): {checks}."
        )
        if latest_snap["failingOrUnknown"]:
            findings.append(
                f"Failing or unknown: {_inline(latest_snap['failingOrUnknown'])}."
            )
        else:
            findings.append("Failing or unknown: none reported in latest snapshot.")
    else:
        findings.append("No progress snapshot recorded yet.")

    for entry in pending[:5]:
        extra = ""
        if entry["impact"]:
            extra = f" (impact: {_inline(entry['impact'])})"
        findings.append(
            f"Pending [{_inline(entry['decisionKey'])}]: {_inline(entry['question'])}{extra}."
        )
    if len(pending) > 5:
        findings.append(f"Additional pending decisions not shown: {len(pending) - 5}.")

    for entry in decided[:5]:
        by = f", by {_inline(entry['decidedBy'])}" if entry["decidedBy"] else ""
        findings.append(
            f"Decided [{_inline(entry['decisionKey'])}]: {_inline(entry['chosenOption'])} "
            f"— {_inline(entry['reason'])} (self-reported{by})."
        )
    if len(decided) > 5:
        findings.append(f"Additional recorded decisions not shown: {len(decided) - 5}.")

    findings.append(
        f"History: {len(snapshots)} snapshot(s), {len(decisions)} decision event(s)."
    )
    return {"verdict": "passed", "summary": summary, "findings": findings}


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    project = state["project"]
    snapshots = state["snapshots"]
    decisions = state["decisions"]
    pending, decided = _latest_decisions(decisions)

    title = f"# Project handoff: {_inline(project['name'])}" if project["name"] else "# Project handoff"
    lines = [
        title,
        "",
        "Status: self-reported handoff record (no independent verification attached).",
        "",
        "## Aim",
        _inline(project["aim"]) if project["aim"] else "Not recorded yet.",
        "",
        "## Latest snapshot",
    ]

    if snapshots:
        latest = snapshots[-1]
        lines.extend(
            [
                f"- Last verified revision: `{_inline(latest['lastVerifiedRevision'])}` (self-reported)",
                f"- Checks run: {_inline(latest['checksRun']) or 'None listed'}",
                f"- Check outcome: `{latest['checkOutcome']}`",
                f"- Failing or unknown: {_inline(latest['failingOrUnknown']) or 'None reported'}",
                f"- Next action: {_inline(latest['nextAction'])}",
            ]
        )
    else:
        lines.append("No progress snapshot recorded yet.")

    lines.extend(["", "## Pending decisions"])
    if pending:
        for entry in pending:
            item = f"- `{_inline(entry['decisionKey'])}`: {_inline(entry['question'])}"
            if entry["options"]:
                item += f" | Options: {_inline(entry['options'])}"
            if entry["impact"]:
                item += f" | Impact: {_inline(entry['impact'])}"
            lines.append(item)
    else:
        lines.append("None pending.")

    lines.extend(["", "## Recorded decisions"])
    if decided:
        for entry in decided:
            by = _inline(entry["decidedBy"]) or "unspecified"
            question_part = f" ({_inline(entry['question'])})" if entry["question"] else ""
            lines.append(
                f"- `{_inline(entry['decisionKey'])}`{question_part}: "
                f"**{_inline(entry['chosenOption'])}** — {_inline(entry['reason'])} "
                f"(decided by: {by}; self-reported)"
            )
    else:
        lines.append("None recorded.")

    lines.extend(
        [
            "",
            "## History",
            f"- Snapshots preserved: {len(snapshots)}",
            f"- Decision events preserved: {len(decisions)}",
        ]
    )
    if len(snapshots) > 1:
        lines.append("- Prior revisions (oldest first):")
        for snap in snapshots[:-1][-5:]:
            lines.append(
                f"  - `{_inline(snap['lastVerifiedRevision'])}` ({snap['checkOutcome']}) — next: {_inline(snap['nextAction'])}"
            )

    markdown = "\n".join(lines) + "\n"
    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": markdown,
    }


def _apply_save_progress(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    project = state["project"]
    resolved_name = inputs["projectName"] if inputs.get("projectName") else project["name"]
    resolved_aim = inputs["projectAim"] if inputs.get("projectAim") else project["aim"]
    payload = {
        "projectName": resolved_name,
        "projectAim": resolved_aim,
        "lastVerifiedRevision": inputs["lastVerifiedRevision"],
        "checksRun": inputs.get("checksRun", ""),
        "checkOutcome": inputs.get("checkOutcome", "unknown"),
        "failingOrUnknown": inputs.get("failingOrUnknown", ""),
        "nextAction": inputs["nextAction"],
        "source": "self_reported",
    }
    snap_id = _make_id("snap", payload)
    snapshots = state["snapshots"]
    if (
        snapshots
        and snapshots[-1]["id"] == snap_id
        and project["name"] == resolved_name
        and project["aim"] == resolved_aim
    ):
        return None, {
            "summary": f"No change: identical snapshot ({snap_id}) is already the latest entry.",
            "id": snap_id,
            "unchanged": True,
        }

    # Keep IDs unique even if the user intentionally reverts to an older snapshot.
    if any(existing["id"] == snap_id for existing in snapshots):
        return None, {
            "summary": f"No change: identical snapshot ({snap_id}) is already recorded in history.",
            "id": snap_id,
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "project": {"name": resolved_name, "aim": resolved_aim},
        "snapshots": [*snapshots, {"id": snap_id, **payload}],
        "decisions": list(state["decisions"]),
    }
    return new_state, {
        "summary": (
            f"Saved self-reported snapshot {snap_id} at revision "
            f"{_inline(payload['lastVerifiedRevision'])}; next action recorded."
        ),
        "id": snap_id,
        "unchanged": False,
    }


def _apply_open_decision(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "decisionKey": inputs["decisionKey"],
        "status": "pending",
        "question": inputs["question"],
        "options": inputs.get("options", ""),
        "impact": inputs.get("impact", ""),
        "chosenOption": "",
        "reason": "",
        "decidedBy": "",
        "source": "self_reported",
    }
    dec_id = _make_id("dec", payload)
    decisions = state["decisions"]
    if any(existing["id"] == dec_id for existing in decisions):
        return None, {
            "summary": (
                f"No change: identical pending decision '{_inline(payload['decisionKey'])}' "
                f"({dec_id}) is already recorded."
            ),
            "id": dec_id,
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "project": dict(state["project"]),
        "snapshots": list(state["snapshots"]),
        "decisions": [*decisions, {"id": dec_id, **payload}],
    }
    return new_state, {
        "summary": f"Logged pending decision '{_inline(payload['decisionKey'])}' ({dec_id}).",
        "id": dec_id,
        "unchanged": False,
    }


def _apply_record_decision(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    key = inputs["decisionKey"]
    decisions = state["decisions"]
    prior = next((entry for entry in reversed(decisions) if entry["decisionKey"] == key), None)

    question = inputs["question"] if inputs.get("question") else (prior["question"] if prior else "")
    options = inputs["options"] if inputs.get("options") else (prior["options"] if prior else "")
    impact = inputs["impact"] if inputs.get("impact") else (prior["impact"] if prior else "")

    payload = {
        "decisionKey": key,
        "status": "decided",
        "question": question,
        "options": options,
        "impact": impact,
        "chosenOption": inputs["chosenOption"],
        "reason": inputs["reason"],
        "decidedBy": inputs.get("decidedBy", ""),
        "source": "self_reported",
    }
    dec_id = _make_id("dec", payload)
    if any(existing["id"] == dec_id for existing in decisions):
        return None, {
            "summary": (
                f"No change: identical decision for '{_inline(key)}' ({dec_id}) is already recorded."
            ),
            "id": dec_id,
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "project": dict(state["project"]),
        "snapshots": list(state["snapshots"]),
        "decisions": [*decisions, {"id": dec_id, **payload}],
    }
    return new_state, {
        "summary": (
            f"Recorded self-reported decision for '{_inline(key)}' ({dec_id}): "
            f"{_inline(payload['chosenOption'])}."
        ),
        "id": dec_id,
        "unchanged": False,
    }


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Project handoff executor", add_help=True)
    parser.add_argument("--root", default=".", help="Application root directory")
    parser.add_argument("--action", required=True, help="Action name or full action ID")
    parser.add_argument("--inputs", default="{}", help="JSON object of action inputs")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if code == 0:
            return 0
        return _emit({"verdict": "invalid", "summary": "Invalid command-line arguments.", "findings": ["Expected --root DIR --action NAME --inputs JSON."]}, 2)

    action = ACTION_ALIASES.get(args.action)
    if action is None:
        return _emit(
            {
                "verdict": "invalid",
                "summary": "Unknown action.",
                "findings": [
                    "Supported actions: check, validate, brief, save-progress, open-decision, record-decision."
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

    if action == "save-progress":
        new_state, report = _apply_save_progress(state, cleaned)
    elif action == "open-decision":
        new_state, report = _apply_open_decision(state, cleaned)
    else:
        new_state, report = _apply_record_decision(state, cleaned)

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
