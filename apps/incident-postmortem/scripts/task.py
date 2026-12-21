#!/usr/bin/env python3
"""Incident postmortem CLI executor for StatePort (AGPL-3.0-or-later)."""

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

APP_ID = "incident-postmortem"
STATE_FORMAT = "incident-postmortem.state/v1"
ALLOWED_SEVERITIES = ("low", "medium", "high", "critical")
ALLOWED_ACTION_STATUSES = ("open", "done")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
ID_RE = re.compile(r"^(evt|act)-[0-9a-f]{12}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "set-summary": {
        "properties": {
            "title": {"minLength": 1, "maxLength": 200},
            "severity": {"minLength": 1, "maxLength": 16, "enum": ALLOWED_SEVERITIES},
            "summary": {"minLength": 1, "maxLength": 1000},
            "rootCause": {"maxLength": 1000},
            "impact": {"maxLength": 1000},
        },
        "required": ["title", "severity", "summary"],
    },
    "add-event": {
        "properties": {
            "timestamp": {"minLength": 1, "maxLength": 64},
            "description": {"minLength": 1, "maxLength": 600},
            "actor": {"maxLength": 120},
        },
        "required": ["timestamp", "description"],
    },
    "add-action": {
        "properties": {
            "actionKey": {"minLength": 1, "maxLength": 64},
            "description": {"minLength": 1, "maxLength": 500},
            "owner": {"maxLength": 120},
        },
        "required": ["actionKey", "description"],
    },
    "close-action": {
        "properties": {
            "actionKey": {"minLength": 1, "maxLength": 64},
            "resolution": {"minLength": 1, "maxLength": 600},
            "closedBy": {"maxLength": 120},
        },
        "required": ["actionKey", "resolution"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "set-summary": "set-summary",
    f"{APP_ID}.set-summary/v1": "set-summary",
    "add-event": "add-event",
    f"{APP_ID}.add-event/v1": "add-event",
    "add-action": "add-action",
    f"{APP_ID}.add-action/v1": "add-action",
    "close-action": "close-action",
    f"{APP_ID}.close-action/v1": "close-action",
}

STATE_KEYS = {"formatVersion", "summary", "events", "actions"}
SUMMARY_KEYS = {"title", "severity", "summary", "rootCause", "impact"}
EVENT_KEYS = {"id", "timestamp", "description", "actor", "source"}
ACTION_KEYS = {"id", "actionKey", "status", "description", "owner", "resolution", "closedBy", "source"}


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
    allow_empty_with_enum: bool = False,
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
    if enum is not None and val not in enum and not (allow_empty_with_enum and val == ""):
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

    summary = data.get("summary")
    if not isinstance(summary, dict):
        findings.append("summary must be an object.")
    else:
        s_extra = sorted(set(summary.keys()) - SUMMARY_KEYS)
        if s_extra:
            findings.append(f"summary has unexpected fields: {', '.join(s_extra)}.")
        findings.extend(_check_string_field(summary, "title", max_len=200, context="summary"))
        findings.extend(
            _check_string_field(
                summary,
                "severity",
                max_len=16,
                enum=ALLOWED_SEVERITIES,
                allow_empty_with_enum=True,
                context="summary",
            )
        )
        findings.extend(_check_string_field(summary, "summary", max_len=1000, context="summary"))
        findings.extend(_check_string_field(summary, "rootCause", max_len=1000, context="summary"))
        findings.extend(_check_string_field(summary, "impact", max_len=1000, context="summary"))

    seen_ids: set[str] = set()
    events = data.get("events")
    if not isinstance(events, list):
        findings.append("events must be an array.")
    else:
        for idx, evt in enumerate(events):
            ctx = f"events[{idx}]"
            if not isinstance(evt, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            e_extra = sorted(set(evt.keys()) - EVENT_KEYS)
            if e_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(e_extra)}.")
            evt_id = evt.get("id")
            if not isinstance(evt_id, str) or not ID_RE.match(evt_id) or not evt_id.startswith("evt-"):
                findings.append(f"{ctx}.id must match 'evt-<12 hex>'.")
            elif evt_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(evt_id)
            findings.extend(_check_string_field(evt, "timestamp", max_len=64, required_non_empty=True, context=ctx))
            findings.extend(_check_string_field(evt, "description", max_len=600, required_non_empty=True, context=ctx))
            findings.extend(_check_string_field(evt, "actor", max_len=120, context=ctx))
            if evt.get("source") != "self_reported":
                findings.append(f"{ctx}.source must equal 'self_reported'.")

    actions = data.get("actions")
    if not isinstance(actions, list):
        findings.append("actions must be an array.")
    else:
        for idx, act in enumerate(actions):
            ctx = f"actions[{idx}]"
            if not isinstance(act, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            a_extra = sorted(set(act.keys()) - ACTION_KEYS)
            if a_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(a_extra)}.")
            act_id = act.get("id")
            if not isinstance(act_id, str) or not ID_RE.match(act_id) or not act_id.startswith("act-"):
                findings.append(f"{ctx}.id must match 'act-<12 hex>'.")
            elif act_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(act_id)
            findings.extend(_check_string_field(act, "actionKey", max_len=64, required_non_empty=True, context=ctx))
            findings.extend(_check_string_field(act, "status", max_len=16, enum=ALLOWED_ACTION_STATUSES, context=ctx))
            status = act.get("status")
            findings.extend(
                _check_string_field(
                    act,
                    "description",
                    max_len=500,
                    required_non_empty=(status == "open"),
                    context=ctx,
                )
            )
            findings.extend(_check_string_field(act, "owner", max_len=120, context=ctx))
            findings.extend(
                _check_string_field(
                    act,
                    "resolution",
                    max_len=600,
                    required_non_empty=(status == "done"),
                    context=ctx,
                )
            )
            findings.extend(_check_string_field(act, "closedBy", max_len=120, context=ctx))
            if status == "open" and (act.get("resolution") != "" or act.get("closedBy") != ""):
                findings.append(f"{ctx} open action must leave resolution and closedBy empty.")
            if act.get("source") != "self_reported":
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


def _latest_actions(actions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    latest_by_key: dict[str, dict[str, Any]] = {}
    for entry in actions:
        latest_by_key[entry["actionKey"]] = entry
    open_items = [a for a in latest_by_key.values() if a["status"] == "open"]
    done_items = [a for a in latest_by_key.values() if a["status"] == "done"]
    return open_items, done_items


def _sorted_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(events, key=lambda evt: evt["timestamp"])


def _is_empty_state(state: dict[str, Any]) -> bool:
    s = state["summary"]
    return (
        not s["title"]
        and not s["severity"]
        and not s["summary"]
        and not s["rootCause"]
        and not s["impact"]
        and not state["events"]
        and not state["actions"]
    )


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    if _is_empty_state(state):
        return {
            "verdict": "not_yet",
            "summary": "No incident details recorded yet.",
            "findings": [
                "Use set-summary to record the incident title, severity, summary, root cause, and impact."
            ],
        }

    s = state["summary"]
    events = _sorted_events(state["events"])
    open_actions, done_actions = _latest_actions(state["actions"])
    issues: list[str] = []

    if not s["title"]:
        issues.append("Missing incident summary (run set-summary).")
    if not s["rootCause"]:
        issues.append("Missing root cause analysis.")
    if open_actions:
        issues.append(f"Open prevention action(s): {len(open_actions)}.")

    title_label = _inline(s["title"]) if s["title"] else "Untitled incident"
    sev_label = s["severity"] if s["severity"] else "unset"
    summary = (
        f"Incident: {title_label} | Severity: {sev_label} | "
        f"Root cause: {'recorded' if s['rootCause'] else 'missing'} | "
        f"Open actions: {len(open_actions)} | Done actions: {len(done_actions)}"
    )

    findings = list(issues)
    if s["impact"]:
        findings.append(f"Impact: {_inline(s['impact'])}")
    else:
        findings.append("Impact is not recorded yet.")

    if events:
        findings.append(f"Timeline events recorded: {len(events)} (earliest: {_inline(events[0]['timestamp'])}).")
    else:
        findings.append("No timeline events recorded yet.")

    for act in open_actions[:5]:
        owner = f", owner: {_inline(act['owner'])}" if act["owner"] else ""
        findings.append(f"Open [{_inline(act['actionKey'])}]: {_inline(act['description'])}{owner}.")
    if len(open_actions) > 5:
        findings.append(f"Additional open actions not shown: {len(open_actions) - 5}.")

    findings.append(
        f"History: {len(state['events'])} timeline event(s), {len(state['actions'])} action event(s)."
    )
    verdict = "passed" if not issues else "not_yet"
    return {"verdict": verdict, "summary": summary, "findings": findings}


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    s = state["summary"]
    events = _sorted_events(state["events"])
    open_actions, done_actions = _latest_actions(state["actions"])

    title = f"# Incident postmortem: {_inline(s['title'])}" if s["title"] else "# Incident postmortem"
    lines = [
        title,
        "",
        "Status: self-reported postmortem record.",
        "",
        "## Summary",
        f"- Severity: `{s['severity'] or 'unset'}`",
        f"- Overview: {_inline(s['summary']) or 'Not recorded yet.'}",
        f"- Impact: {_inline(s['impact']) or 'Not recorded yet.'}",
        f"- Root cause: {_inline(s['rootCause']) or 'Missing.'}",
        "",
        "## Timeline",
    ]
    if events:
        for evt in events:
            actor = f" ({_inline(evt['actor'])})" if evt["actor"] else ""
            lines.append(f"- `{_inline(evt['timestamp'])}`{actor}: {_inline(evt['description'])}")
    else:
        lines.append("No timeline events recorded yet.")

    lines.extend(["", "## Open prevention actions"])
    if open_actions:
        for act in open_actions:
            owner = f" (owner: {_inline(act['owner'])})" if act["owner"] else ""
            lines.append(f"- `{_inline(act['actionKey'])}`: {_inline(act['description'])}{owner}")
    else:
        lines.append("None open.")

    lines.extend(["", "## Completed prevention actions"])
    if done_actions:
        for act in done_actions:
            closed_by = _inline(act["closedBy"]) or "unspecified"
            desc = f" ({_inline(act['description'])})" if act["description"] else ""
            lines.append(
                f"- `{_inline(act['actionKey'])}`{desc}: {_inline(act['resolution'])} "
                f"(closed by: {closed_by})"
            )
    else:
        lines.append("None completed.")

    lines.extend(
        [
            "",
            "## History",
            f"- Timeline events preserved: {len(state['events'])}",
            f"- Action events preserved: {len(state['actions'])}",
        ]
    )
    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": "\n".join(lines) + "\n",
    }


def _apply_set_summary(
    state: dict[str, Any], inputs: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    current = state["summary"]
    new_summary = {
        "title": inputs["title"],
        "severity": inputs["severity"],
        "summary": inputs["summary"],
        "rootCause": inputs["rootCause"] if inputs.get("rootCause") else current["rootCause"],
        "impact": inputs["impact"] if inputs.get("impact") else current["impact"],
    }
    if new_summary == current:
        return None, {
            "summary": "No change: incident summary already matches these values.",
            "unchanged": True,
        }
    new_state = {
        "formatVersion": STATE_FORMAT,
        "summary": new_summary,
        "events": list(state["events"]),
        "actions": list(state["actions"]),
    }
    return new_state, {
        "summary": f"Updated incident summary for '{_inline(new_summary['title'])}' (severity: {new_summary['severity']}).",
        "unchanged": False,
    }


def _apply_add_event(
    state: dict[str, Any], inputs: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "timestamp": inputs["timestamp"],
        "description": inputs["description"],
        "actor": inputs.get("actor", ""),
        "source": "self_reported",
    }
    evt_id = _make_id("evt", payload)
    if any(existing["id"] == evt_id for existing in state["events"]):
        return None, {
            "summary": f"No change: identical timeline event ({evt_id}) is already recorded.",
            "id": evt_id,
            "unchanged": True,
        }
    new_state = {
        "formatVersion": STATE_FORMAT,
        "summary": dict(state["summary"]),
        "events": [*state["events"], {"id": evt_id, **payload}],
        "actions": list(state["actions"]),
    }
    return new_state, {
        "summary": f"Added timeline event {evt_id} at {_inline(payload['timestamp'])}.",
        "id": evt_id,
        "unchanged": False,
    }


def _apply_add_action(
    state: dict[str, Any], inputs: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "actionKey": inputs["actionKey"],
        "status": "open",
        "description": inputs["description"],
        "owner": inputs.get("owner", ""),
        "resolution": "",
        "closedBy": "",
        "source": "self_reported",
    }
    act_id = _make_id("act", payload)
    if any(existing["id"] == act_id for existing in state["actions"]):
        return None, {
            "summary": f"No change: identical open action '{_inline(payload['actionKey'])}' ({act_id}) is already recorded.",
            "id": act_id,
            "unchanged": True,
        }
    new_state = {
        "formatVersion": STATE_FORMAT,
        "summary": dict(state["summary"]),
        "events": list(state["events"]),
        "actions": [*state["actions"], {"id": act_id, **payload}],
    }
    return new_state, {
        "summary": f"Added open prevention action '{_inline(payload['actionKey'])}' ({act_id}).",
        "id": act_id,
        "unchanged": False,
    }


def _apply_close_action(
    state: dict[str, Any], inputs: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    key = inputs["actionKey"]
    prior = next((entry for entry in reversed(state["actions"]) if entry["actionKey"] == key), None)
    if prior is None:
        raise InputError(f"Unknown actionKey '{key}'.")

    payload = {
        "actionKey": key,
        "status": "done",
        "description": prior["description"],
        "owner": prior["owner"],
        "resolution": inputs["resolution"],
        "closedBy": inputs.get("closedBy", ""),
        "source": "self_reported",
    }
    act_id = _make_id("act", payload)
    if any(existing["id"] == act_id for existing in state["actions"]):
        return None, {
            "summary": f"No change: identical closure for '{_inline(key)}' ({act_id}) is already recorded.",
            "id": act_id,
            "unchanged": True,
        }
    new_state = {
        "formatVersion": STATE_FORMAT,
        "summary": dict(state["summary"]),
        "events": list(state["events"]),
        "actions": [*state["actions"], {"id": act_id, **payload}],
    }
    return new_state, {
        "summary": f"Closed prevention action '{_inline(key)}' ({act_id}).",
        "id": act_id,
        "unchanged": False,
    }


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Incident postmortem executor", add_help=True)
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
                    "Supported actions: check, validate, brief, set-summary, add-event, add-action, close-action."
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
                {"verdict": "invalid", "summary": "State validation failed.", "findings": findings},
                1,
            )
        return _emit({"verdict": "passed", "summary": "State structure is valid.", "findings": []}, 0)

    if action == "check":
        if findings or state is None:
            return _emit(
                {"verdict": "invalid", "summary": "State data is corrupt or missing.", "findings": findings},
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
        if action == "set-summary":
            new_state, report = _apply_set_summary(state, cleaned)
        elif action == "add-event":
            new_state, report = _apply_add_event(state, cleaned)
        elif action == "add-action":
            new_state, report = _apply_add_action(state, cleaned)
        else:
            new_state, report = _apply_close_action(state, cleaned)
    except InputError as exc:
        return _emit({"verdict": "invalid", "summary": str(exc), "findings": [str(exc)]}, 1)

    if new_state is None:
        return _emit(report, 0)

    post_findings = validate_state(new_state)
    if post_findings:
        return _emit(
            {"verdict": "invalid", "summary": "Refusing to write invalid state.", "findings": post_findings},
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
