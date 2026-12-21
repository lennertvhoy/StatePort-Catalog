#!/usr/bin/env python3
"""Reading queue CLI executor for StatePort (AGPL-3.0-or-later)."""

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

APP_ID = "reading-queue"
STATE_FORMAT = "reading-queue.state/v1"
ALLOWED_MEDIA_TYPES = ("article", "paper", "book", "video")
ALLOWED_PRIORITIES = ("high", "normal", "low")
ALLOWED_STATUSES = ("queued", "reading", "finished", "dropped")
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
STATUS_RANK = {"reading": 0, "queued": 1, "finished": 2, "dropped": 3}
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
ITEM_ID_RE = re.compile(r"^item-[0-9a-f]{12}$")
EVENT_ID_RE = re.compile(r"^evt-[0-9a-f]{12}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "add-item": {
        "properties": {
            "title": {"minLength": 1, "maxLength": 200},
            "mediaType": {"maxLength": 16, "enum": ALLOWED_MEDIA_TYPES},
            "priority": {"maxLength": 16, "enum": ALLOWED_PRIORITIES},
            "sourceLink": {"maxLength": 500},
            "notes": {"maxLength": 600},
        },
        "required": ["title"],
    },
    "update-status": {
        "properties": {
            "itemId": {"minLength": 1, "maxLength": 32},
            "status": {"minLength": 1, "maxLength": 16, "enum": ALLOWED_STATUSES},
            "takeaways": {"maxLength": 1000},
            "followUp": {"maxLength": 400},
        },
        "required": ["itemId", "status"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "add-item": "add-item",
    f"{APP_ID}.add-item/v1": "add-item",
    "update-status": "update-status",
    f"{APP_ID}.update-status/v1": "update-status",
}

STATE_KEYS = {"formatVersion", "items", "events"}
ITEM_KEYS = {"id", "title", "mediaType", "priority", "sourceLink", "notes", "source"}
EVENT_KEYS = {"id", "itemId", "status", "takeaways", "followUp", "source"}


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

    items = data.get("items")
    seen_item_ids: set[str] = set()
    if not isinstance(items, list):
        findings.append("items must be an array.")
    else:
        for idx, item in enumerate(items):
            ctx = f"items[{idx}]"
            if not isinstance(item, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            i_extra = sorted(set(item.keys()) - ITEM_KEYS)
            if i_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(i_extra)}.")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not ITEM_ID_RE.match(item_id):
                findings.append(f"{ctx}.id must match 'item-<12 hex>'.")
            elif item_id in seen_item_ids:
                findings.append(f"{ctx}.id duplicates an existing item.")
            else:
                seen_item_ids.add(item_id)
            findings.extend(_check_string_field(item, "title", max_len=200, required_non_empty=True, context=ctx))
            findings.extend(_check_string_field(item, "mediaType", max_len=16, enum=ALLOWED_MEDIA_TYPES, context=ctx))
            findings.extend(_check_string_field(item, "priority", max_len=16, enum=ALLOWED_PRIORITIES, context=ctx))
            findings.extend(_check_string_field(item, "sourceLink", max_len=500, context=ctx))
            findings.extend(_check_string_field(item, "notes", max_len=600, context=ctx))
            if item.get("source") != "self_reported":
                findings.append(f"{ctx}.source must equal 'self_reported'.")

    events = data.get("events")
    seen_event_ids: set[str] = set()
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
            if not isinstance(evt_id, str) or not EVENT_ID_RE.match(evt_id):
                findings.append(f"{ctx}.id must match 'evt-<12 hex>'.")
            elif evt_id in seen_event_ids:
                findings.append(f"{ctx}.id duplicates an existing event.")
            else:
                seen_event_ids.add(evt_id)
            ref_id = evt.get("itemId")
            if not isinstance(ref_id, str) or not ITEM_ID_RE.match(ref_id):
                findings.append(f"{ctx}.itemId must match 'item-<12 hex>'.")
            elif ref_id not in seen_item_ids:
                findings.append(f"{ctx}.itemId references an unknown item.")
            findings.extend(_check_string_field(evt, "status", max_len=16, enum=ALLOWED_STATUSES, context=ctx))
            findings.extend(_check_string_field(evt, "takeaways", max_len=1000, context=ctx))
            findings.extend(_check_string_field(evt, "followUp", max_len=400, context=ctx))
            if evt.get("source") != "self_reported":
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


def _resolve_items(state: dict[str, Any]) -> list[dict[str, Any]]:
    latest_status: dict[str, str] = {}
    latest_takeaways: dict[str, str] = {}
    latest_followup: dict[str, str] = {}
    event_counts: dict[str, int] = {}
    for evt in state["events"]:
        iid = evt["itemId"]
        latest_status[iid] = evt["status"]
        if evt["takeaways"]:
            latest_takeaways[iid] = evt["takeaways"]
        if evt["followUp"]:
            latest_followup[iid] = evt["followUp"]
        event_counts[iid] = event_counts.get(iid, 0) + 1

    resolved: list[dict[str, Any]] = []
    for item in state["items"]:
        iid = item["id"]
        resolved.append(
            {
                **item,
                "status": latest_status.get(iid, "queued"),
                "takeaways": latest_takeaways.get(iid, ""),
                "followUp": latest_followup.get(iid, ""),
                "eventCount": event_counts.get(iid, 0),
            }
        )
    return resolved


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    resolved = _resolve_items(state)
    if not resolved:
        return {
            "verdict": "not_yet",
            "summary": "No reading items recorded yet.",
            "findings": [
                "Use add-item to add an article, paper, book, or video to your queue."
            ],
        }

    status_counts = {s: 0 for s in ALLOWED_STATUSES}
    priority_counts = {p: 0 for p in ALLOWED_PRIORITIES}
    unfinished: list[dict[str, Any]] = []
    for item in resolved:
        status_counts[item["status"]] += 1
        priority_counts[item["priority"]] += 1
        if item["status"] in ("queued", "reading"):
            unfinished.append(item)

    unfinished.sort(
        key=lambda x: (STATUS_RANK[x["status"]], PRIORITY_RANK[x["priority"]], x["title"].lower())
    )

    summary = (
        f"Items: {len(resolved)} | "
        f"Queued: {status_counts['queued']} | "
        f"Reading: {status_counts['reading']} | "
        f"Finished: {status_counts['finished']} | "
        f"Dropped: {status_counts['dropped']}"
    )

    findings = [
        (
            f"Counts by priority: high {priority_counts['high']}, "
            f"normal {priority_counts['normal']}, low {priority_counts['low']}."
        )
    ]

    if unfinished:
        findings.append(f"Top unfinished items ({min(len(unfinished), 5)} of {len(unfinished)}):")
        for item in unfinished[:5]:
            line = (
                f"[{item['priority']}/{item['status']}] {_inline(item['title'])} "
                f"({item['mediaType']}, {item['id']})"
            )
            if item["followUp"]:
                line += f" | follow-up: {_inline(item['followUp'])}"
            findings.append(line)
    else:
        findings.append("No unfinished items remain in the queue.")

    findings.append(
        f"History: {len(state['items'])} item(s), {len(state['events'])} status event(s)."
    )
    return {"verdict": "passed", "summary": summary, "findings": findings}


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    resolved = _resolve_items(state)
    lines = [
        "# Reading queue",
        "",
        "Status: self-reported reading list (no links fetched or verified).",
        "",
    ]

    if not resolved:
        lines.append("No reading items recorded yet.")
        return {
            "verdict": check["verdict"],
            "summary": check["summary"],
            "markdown": "\n".join(lines) + "\n",
        }

    status_labels = (
        ("reading", "Currently reading"),
        ("queued", "Queued"),
        ("finished", "Finished"),
        ("dropped", "Dropped"),
    )
    for status_key, heading in status_labels:
        group = [item for item in resolved if item["status"] == status_key]
        group.sort(key=lambda x: (PRIORITY_RANK[x["priority"]], x["title"].lower()))
        lines.append(f"## {heading} ({len(group)})")
        if not group:
            lines.append("None.")
            lines.append("")
            continue
        for item in group:
            entry = (
                f"- **{_inline(item['title'])}** "
                f"(`{item['id']}`, {item['mediaType']}, priority: {item['priority']})"
            )
            lines.append(entry)
            if item["sourceLink"]:
                lines.append(f"  - Source: {_inline(item['sourceLink'])}")
            if item["notes"]:
                lines.append(f"  - Notes: {_inline(item['notes'])}")
            if item["takeaways"]:
                lines.append(f"  - Takeaways: {_inline(item['takeaways'])}")
            if item["followUp"]:
                lines.append(f"  - Follow-up: {_inline(item['followUp'])}")
        lines.append("")

    lines.extend(
        [
            "## History",
            f"- Items preserved: {len(state['items'])}",
            f"- Status events preserved: {len(state['events'])}",
        ]
    )
    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": "\n".join(lines) + "\n",
    }


def _apply_add_item(
    state: dict[str, Any], inputs: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "title": inputs["title"],
        "mediaType": inputs.get("mediaType") or "article",
        "priority": inputs.get("priority") or "normal",
        "sourceLink": inputs.get("sourceLink", ""),
        "notes": inputs.get("notes", ""),
        "source": "self_reported",
    }
    item_id = _make_id("item", payload)
    items = state["items"]
    if any(existing["id"] == item_id for existing in items):
        return None, {
            "summary": f"No change: identical item ({item_id}) is already in the queue.",
            "id": item_id,
            "unchanged": True,
        }

    event_payload = {
        "itemId": item_id,
        "status": "queued",
        "takeaways": "",
        "followUp": "",
        "source": "self_reported",
    }
    evt_id = _make_id("evt", event_payload)

    new_state = {
        "formatVersion": STATE_FORMAT,
        "items": [*items, {"id": item_id, **payload}],
        "events": [*state["events"], {"id": evt_id, **event_payload}],
    }
    return new_state, {
        "summary": f"Added {payload['mediaType']} '{_inline(payload['title'])}' ({item_id}) with priority {payload['priority']}.",
        "id": item_id,
        "unchanged": False,
    }


def _apply_update_status(
    state: dict[str, Any], inputs: dict[str, str]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    item_id = inputs["itemId"]
    item = next((entry for entry in state["items"] if entry["id"] == item_id), None)
    if item is None:
        raise InputError(f"Unknown itemId '{item_id}'.")

    payload = {
        "itemId": item_id,
        "status": inputs["status"],
        "takeaways": inputs.get("takeaways", ""),
        "followUp": inputs.get("followUp", ""),
        "source": "self_reported",
    }
    evt_id = _make_id("evt", payload)
    events = state["events"]
    if any(existing["id"] == evt_id for existing in events):
        return None, {
            "summary": f"No change: identical status update ({evt_id}) is already recorded.",
            "id": evt_id,
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "items": list(state["items"]),
        "events": [*events, {"id": evt_id, **payload}],
    }
    return new_state, {
        "summary": f"Updated '{_inline(item['title'])}' ({item_id}) to status {payload['status']} ({evt_id}).",
        "id": evt_id,
        "unchanged": False,
    }


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reading queue executor", add_help=True)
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
                "findings": ["Supported actions: check, validate, brief, add-item, update-status."],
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
        if action == "add-item":
            new_state, report = _apply_add_item(state, cleaned)
        else:
            new_state, report = _apply_update_status(state, cleaned)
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
