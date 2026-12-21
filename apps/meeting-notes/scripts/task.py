#!/usr/bin/env python3
"""Meeting notes CLI executor for StatePort (AGPL-3.0-or-later)."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

APP_ID = "meeting-notes"
STATE_FORMAT = "meeting-notes.state/v1"
ALLOWED_ACTION_STATUSES = ("open", "done")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MTG_ID_RE = re.compile(r"^mtg-[0-9a-f]{12}$")
ACT_ID_RE = re.compile(r"^act-[0-9a-f]{12}$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "record-meeting": {
        "properties": {
            "date": {"minLength": 1, "maxLength": 10},
            "topic": {"minLength": 1, "maxLength": 160},
            "attendees": {"maxLength": 500},
            "keyNotes": {"maxLength": 2000},
            "decisions": {"maxLength": 2000},
            "actionItems": {"maxLength": 2000},
        },
        "required": ["date", "topic"],
    },
    "complete-action": {
        "properties": {
            "actionId": {"minLength": 1, "maxLength": 32},
        },
        "required": ["actionId"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "record-meeting": "record-meeting",
    f"{APP_ID}.record-meeting/v1": "record-meeting",
    "complete-action": "complete-action",
    f"{APP_ID}.complete-action/v1": "complete-action",
}

STATE_KEYS = {"formatVersion", "meetings"}
MEETING_KEYS = {"id", "date", "topic", "attendees", "keyNotes", "decisions", "actionItems"}
ACTION_KEYS = {"id", "text", "owner", "dueDate", "status"}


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


def _is_valid_date(value: str) -> bool:
    if not DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _make_id(prefix: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


def _split_attendees(raw: str) -> list[str]:
    items: list[str] = []
    for part in re.split(r"[\n,]+", raw):
        cleaned = _inline(part)
        if cleaned:
            items.append(cleaned)
    return items


def _split_lines(raw: str) -> list[str]:
    items: list[str] = []
    for line in raw.split("\n"):
        cleaned = _inline(line)
        if cleaned:
            items.append(cleaned)
    return items


def _parse_action_items(raw: str, meeting_key: dict[str, Any]) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    for idx, line in enumerate(_split_lines(raw)):
        parts = [_inline(p) for p in line.split("|")]
        if len(parts) > 3:
            raise InputError(f"Action item line {idx + 1} has more than 3 pipe-separated fields.")
        text = parts[0]
        if not text:
            raise InputError(f"Action item line {idx + 1} is missing task text.")
        if len(text) > 300:
            raise InputError(f"Action item line {idx + 1} exceeds max length 300.")
        owner = parts[1] if len(parts) >= 2 else ""
        if len(owner) > 80:
            raise InputError(f"Action item line {idx + 1} owner exceeds max length 80.")
        due_date = parts[2] if len(parts) == 3 else ""
        if due_date and not _is_valid_date(due_date):
            raise InputError(f"Action item line {idx + 1} due date must be a valid YYYY-MM-DD date.")
        act_id = _make_id(
            "act",
            {
                "meetingDate": meeting_key["date"],
                "meetingTopic": meeting_key["topic"],
                "index": idx,
                "text": text,
                "owner": owner,
                "dueDate": due_date,
            },
        )
        parsed.append(
            {
                "id": act_id,
                "text": text,
                "owner": owner,
                "dueDate": due_date,
                "status": "open",
            }
        )
    return parsed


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


def _check_string_list(obj: dict[str, Any], key: str, *, max_item_len: int, context: str) -> list[str]:
    findings: list[str] = []
    if key not in obj:
        findings.append(f"{context} is missing field '{key}'.")
        return findings
    val = obj[key]
    if not isinstance(val, list):
        findings.append(f"{context}.{key} must be an array.")
        return findings
    for idx, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            findings.append(f"{context}.{key}[{idx}] must be a non-empty string.")
        elif CONTROL_CHAR_RE.search(item):
            findings.append(f"{context}.{key}[{idx}] contains disallowed control characters.")
        elif len(item) > max_item_len:
            findings.append(f"{context}.{key}[{idx}] exceeds max length {max_item_len}.")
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

    meetings = data.get("meetings")
    seen_ids: set[str] = set()
    if not isinstance(meetings, list):
        findings.append("meetings must be an array.")
    else:
        for idx, mtg in enumerate(meetings):
            ctx = f"meetings[{idx}]"
            if not isinstance(mtg, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            m_extra = sorted(set(mtg.keys()) - MEETING_KEYS)
            if m_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(m_extra)}.")
            mtg_id = mtg.get("id")
            if not isinstance(mtg_id, str) or not MTG_ID_RE.match(mtg_id):
                findings.append(f"{ctx}.id must match 'mtg-<12 hex>'.")
            elif mtg_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(mtg_id)
            findings.extend(_check_string_field(mtg, "date", max_len=10, required_non_empty=True, context=ctx))
            if isinstance(mtg.get("date"), str) and not _is_valid_date(mtg["date"]):
                findings.append(f"{ctx}.date must be a valid YYYY-MM-DD date.")
            findings.extend(_check_string_field(mtg, "topic", max_len=160, required_non_empty=True, context=ctx))
            findings.extend(_check_string_list(mtg, "attendees", max_item_len=120, context=ctx))
            findings.extend(_check_string_list(mtg, "keyNotes", max_item_len=500, context=ctx))
            findings.extend(_check_string_list(mtg, "decisions", max_item_len=500, context=ctx))

            items = mtg.get("actionItems")
            if not isinstance(items, list):
                findings.append(f"{ctx}.actionItems must be an array.")
            else:
                for a_idx, act in enumerate(items):
                    act_ctx = f"{ctx}.actionItems[{a_idx}]"
                    if not isinstance(act, dict):
                        findings.append(f"{act_ctx} must be an object.")
                        continue
                    a_extra = sorted(set(act.keys()) - ACTION_KEYS)
                    if a_extra:
                        findings.append(f"{act_ctx} has unexpected fields: {', '.join(a_extra)}.")
                    act_id = act.get("id")
                    if not isinstance(act_id, str) or not ACT_ID_RE.match(act_id):
                        findings.append(f"{act_ctx}.id must match 'act-<12 hex>'.")
                    elif act_id in seen_ids:
                        findings.append(f"{act_ctx}.id duplicates an existing entry.")
                    else:
                        seen_ids.add(act_id)
                    findings.extend(_check_string_field(act, "text", max_len=300, required_non_empty=True, context=act_ctx))
                    findings.extend(_check_string_field(act, "owner", max_len=80, context=act_ctx))
                    findings.extend(_check_string_field(act, "dueDate", max_len=10, context=act_ctx))
                    if isinstance(act.get("dueDate"), str) and act["dueDate"] and not _is_valid_date(act["dueDate"]):
                        findings.append(f"{act_ctx}.dueDate must be a valid YYYY-MM-DD date or empty.")
                    findings.extend(
                        _check_string_field(
                            act,
                            "status",
                            max_len=8,
                            enum=ALLOWED_ACTION_STATUSES,
                            context=act_ctx,
                        )
                    )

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
        if len(norm) < rules.get("minLength", 0):
            raise InputError(f"Input field '{key}' must not be empty.")
        cleaned[key] = norm

    if action == "record-meeting":
        if not _is_valid_date(cleaned["date"]):
            raise InputError("Input field 'date' must be a valid YYYY-MM-DD date.")
    elif action == "complete-action":
        if not ACT_ID_RE.match(cleaned["actionId"]):
            raise InputError("Input field 'actionId' must match 'act-<12 hex>'.")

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


def _collect_actions(meetings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    open_items: list[dict[str, Any]] = []
    done_count = 0
    decision_count = 0
    for mtg in meetings:
        decision_count += len(mtg["decisions"])
        for act in mtg["actionItems"]:
            if act["status"] == "open":
                open_items.append(
                    {
                        **act,
                        "meetingId": mtg["id"],
                        "meetingDate": mtg["date"],
                        "meetingTopic": mtg["topic"],
                    }
                )
            else:
                done_count += 1
    open_items.sort(key=lambda item: (item["dueDate"] == "", item["dueDate"], item["meetingDate"], item["id"]))
    return open_items, done_count, decision_count


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    meetings = state["meetings"]
    if not meetings:
        return {
            "verdict": "not_yet",
            "summary": "No meetings recorded yet.",
            "findings": [
                "Use record-meeting to log attendees, notes, decisions, and dated action items."
            ],
            "openActions": [],
            "meetingCount": 0,
            "decisionCount": 0,
            "openActionCount": 0,
            "completedActionCount": 0,
        }

    open_items, done_count, decision_count = _collect_actions(meetings)
    summary = (
        f"Meetings: {len(meetings)} | Decisions: {decision_count} | "
        f"Open actions: {len(open_items)} | Completed actions: {done_count}"
    )

    findings: list[str] = []
    for item in open_items[:10]:
        due_part = f"due {item['dueDate']}" if item["dueDate"] else "no due date"
        owner_part = _inline(item["owner"]) if item["owner"] else "unassigned"
        findings.append(
            f"Open [{item['id']}] ({due_part}, {owner_part}): {_inline(item['text'])} "
            f"(from {item['meetingDate']} {_inline(item['meetingTopic'])})."
        )
    if len(open_items) > 10:
        findings.append(f"Additional open actions not shown: {len(open_items) - 10}.")
    if not open_items:
        findings.append("No open action items remaining.")

    return {
        "verdict": "passed",
        "summary": summary,
        "findings": findings,
        "openActions": open_items,
        "meetingCount": len(meetings),
        "decisionCount": decision_count,
        "openActionCount": len(open_items),
        "completedActionCount": done_count,
    }


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    meetings = state["meetings"]
    open_items, _, _ = _collect_actions(meetings)

    lines = [
        "# Meeting notes",
        "",
        "Structured recap of meetings, decisions, and open action items ordered by due date.",
        "",
        "## Open action items",
    ]
    if open_items:
        for item in open_items:
            due_part = item["dueDate"] if item["dueDate"] else "no due date"
            owner_part = _inline(item["owner"]) if item["owner"] else "unassigned"
            lines.append(
                f"- `{item['id']}` [{due_part}] {_inline(item['text'])} "
                f"(owner: {owner_part}; meeting: {item['meetingDate']} {_inline(item['meetingTopic'])})"
            )
    else:
        lines.append("None open.")

    lines.extend(["", "## Meetings"])
    if meetings:
        for mtg in sorted(meetings, key=lambda m: (m["date"], m["id"]), reverse=True):
            lines.append(f"### {mtg['date']}: {_inline(mtg['topic'])} (`{mtg['id']}`)")
            if mtg["attendees"]:
                lines.append(f"- Attendees: {', '.join(_inline(a) for a in mtg['attendees'])}")
            else:
                lines.append("- Attendees: not listed")
            if mtg["keyNotes"]:
                lines.append("- Key notes:")
                for note in mtg["keyNotes"]:
                    lines.append(f"  - {_inline(note)}")
            if mtg["decisions"]:
                lines.append("- Decisions:")
                for dec in mtg["decisions"]:
                    lines.append(f"  - {_inline(dec)}")
            if mtg["actionItems"]:
                lines.append("- Action items:")
                for act in mtg["actionItems"]:
                    owner_part = _inline(act["owner"]) if act["owner"] else "unassigned"
                    due_part = act["dueDate"] if act["dueDate"] else "no due date"
                    lines.append(
                        f"  - `{act['id']}` [{act['status']}] {_inline(act['text'])} "
                        f"(owner: {owner_part}, due: {due_part})"
                    )
            lines.append("")
    else:
        lines.append("No meetings recorded yet.")

    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": "\n".join(lines).rstrip() + "\n",
    }


def _apply_record_meeting(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    attendees = _split_attendees(inputs.get("attendees", ""))
    for person in attendees:
        if len(person) > 120:
            raise InputError("An attendee entry exceeds max length 120.")
    key_notes = _split_lines(inputs.get("keyNotes", ""))
    for note in key_notes:
        if len(note) > 500:
            raise InputError("A key note line exceeds max length 500.")
    decisions = _split_lines(inputs.get("decisions", ""))
    for dec in decisions:
        if len(dec) > 500:
            raise InputError("A decision line exceeds max length 500.")
    action_items = _parse_action_items(inputs.get("actionItems", ""), inputs)

    payload = {
        "date": inputs["date"],
        "topic": inputs["topic"],
        "attendees": attendees,
        "keyNotes": key_notes,
        "decisions": decisions,
        "actionItems": action_items,
    }
    mtg_id = _make_id("mtg", payload)
    meetings = state["meetings"]
    if any(existing["id"] == mtg_id for existing in meetings):
        return None, {
            "summary": f"No change: identical meeting ({mtg_id}) is already recorded.",
            "id": mtg_id,
            "actionIds": [act["id"] for act in action_items],
            "unchanged": True,
        }

    # Prevent duplicate action IDs if a meeting with the exact same date+topic already exists
    existing_act_ids = {
        act["id"] for mtg in meetings for act in mtg["actionItems"]
    }
    for act in action_items:
        if act["id"] in existing_act_ids:
            raise InputError("Duplicate action item ID generated for this date and topic.")

    new_state = {
        "formatVersion": STATE_FORMAT,
        "meetings": [*meetings, {"id": mtg_id, **payload}],
    }
    return new_state, {
        "summary": (
            f"Recorded meeting {mtg_id} on {payload['date']} ({_inline(payload['topic'])}) "
            f"with {len(decisions)} decision(s) and {len(action_items)} action item(s)."
        ),
        "id": mtg_id,
        "actionIds": [act["id"] for act in action_items],
        "unchanged": False,
    }


def _apply_complete_action(state: dict[str, Any], inputs: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    action_id = inputs["actionId"]
    meetings = state["meetings"]
    for m_idx, mtg in enumerate(meetings):
        for a_idx, act in enumerate(mtg["actionItems"]):
            if act["id"] == action_id:
                if act["status"] == "done":
                    return None, {
                        "summary": f"No change: action item {action_id} is already marked done.",
                        "id": action_id,
                        "unchanged": True,
                    }
                updated_items = list(mtg["actionItems"])
                updated_items[a_idx] = {**act, "status": "done"}
                updated_meetings = list(meetings)
                updated_meetings[m_idx] = {**mtg, "actionItems": updated_items}
                new_state = {"formatVersion": STATE_FORMAT, "meetings": updated_meetings}
                return new_state, {
                    "summary": f"Marked action item {action_id} as done.",
                    "id": action_id,
                    "unchanged": False,
                }
    raise InputError(f"Action item ID '{action_id}' was not found.")


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Meeting notes executor", add_help=True)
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
                    "Supported actions: check, validate, brief, record-meeting, complete-action."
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
        if action == "record-meeting":
            new_state, report = _apply_record_meeting(state, cleaned)
        else:
            new_state, report = _apply_complete_action(state, cleaned)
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
