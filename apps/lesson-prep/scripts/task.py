#!/usr/bin/env python3
"""Lesson prep CLI executor for StatePort (AGPL-3.0-or-later)."""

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

APP_ID = "lesson-prep"
STATE_FORMAT = "lesson-prep.state/v1"
MATERIALS_STATUSES = ("not_ready", "ready")
DEMO_STATUSES = ("not_checked", "verified", "not_needed")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
ID_RE = re.compile(r"^(blk|ref)-[0-9a-f]{12}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "set-lesson": {
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 160},
            "objective": {"type": "string", "minLength": 1, "maxLength": 600},
            "targetMinutes": {"type": "integer", "minimum": 5, "maximum": 600},
            "materials": {"type": "string", "maxLength": 800},
            "materialsStatus": {"type": "string", "maxLength": 16, "enum": MATERIALS_STATUSES},
            "demoStatus": {"type": "string", "maxLength": 16, "enum": DEMO_STATUSES},
        },
        "required": ["title", "objective", "targetMinutes"],
    },
    "add-block": {
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 160},
            "minutes": {"type": "integer", "minimum": 1, "maximum": 300},
            "activity": {"type": "string", "maxLength": 600},
            "notes": {"type": "string", "maxLength": 400},
            "order": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "required": ["title", "minutes"],
    },
    "record-reflection": {
        "properties": {
            "summary": {"type": "string", "minLength": 1, "maxLength": 800},
            "whatWorked": {"type": "string", "maxLength": 600},
            "whatToChange": {"type": "string", "maxLength": 600},
            "actualMinutes": {"type": "integer", "minimum": 1, "maximum": 600},
            "recordedOn": {"type": "string", "maxLength": 32},
        },
        "required": ["summary"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "set-lesson": "set-lesson",
    f"{APP_ID}.set-lesson/v1": "set-lesson",
    "add-block": "add-block",
    f"{APP_ID}.add-block/v1": "add-block",
    "record-reflection": "record-reflection",
    f"{APP_ID}.record-reflection/v1": "record-reflection",
}

STATE_KEYS = {"formatVersion", "lesson", "blocks", "reflections"}
LESSON_KEYS = {"title", "objective", "targetMinutes", "materials", "materialsStatus", "demoStatus"}
BLOCK_KEYS = {"id", "order", "title", "minutes", "activity", "notes"}
REFLECTION_KEYS = {"id", "summary", "whatWorked", "whatToChange", "actualMinutes", "recordedOn"}


class InputError(ValueError):
    """Safe, field-level error that avoids echoing full user content."""


def _is_int(value: object) -> bool:
    return type(value) is int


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
    allow_empty_enum: bool = False,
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
    if enum is not None:
        if not (allow_empty_enum and val == "") and val not in enum:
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

    lesson = data.get("lesson")
    if not isinstance(lesson, dict):
        findings.append("lesson must be an object.")
    else:
        l_extra = sorted(set(lesson.keys()) - LESSON_KEYS)
        if l_extra:
            findings.append(f"lesson has unexpected fields: {', '.join(l_extra)}.")
        findings.extend(_check_string_field(lesson, "title", max_len=160, context="lesson"))
        findings.extend(_check_string_field(lesson, "objective", max_len=600, context="lesson"))
        findings.extend(_check_string_field(lesson, "targetMinutes", max_len=8, context="lesson"))
        target_raw = lesson.get("targetMinutes")
        if isinstance(target_raw, str) and target_raw != "":
            if not target_raw.isdigit() or not (5 <= int(target_raw) <= 600):
                findings.append("lesson.targetMinutes must be empty or an integer string from 5 to 600.")
        findings.extend(_check_string_field(lesson, "materials", max_len=800, context="lesson"))
        findings.extend(
            _check_string_field(
                lesson,
                "materialsStatus",
                max_len=16,
                enum=MATERIALS_STATUSES,
                allow_empty_enum=True,
                context="lesson",
            )
        )
        findings.extend(
            _check_string_field(
                lesson,
                "demoStatus",
                max_len=16,
                enum=DEMO_STATUSES,
                allow_empty_enum=True,
                context="lesson",
            )
        )

    seen_ids: set[str] = set()
    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        findings.append("blocks must be an array.")
    else:
        for idx, block in enumerate(blocks):
            ctx = f"blocks[{idx}]"
            if not isinstance(block, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            b_extra = sorted(set(block.keys()) - BLOCK_KEYS)
            if b_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(b_extra)}.")
            blk_id = block.get("id")
            if not isinstance(blk_id, str) or not ID_RE.match(blk_id) or not blk_id.startswith("blk-"):
                findings.append(f"{ctx}.id must match 'blk-<12 hex>'.")
            elif blk_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(blk_id)
            order = block.get("order")
            if not _is_int(order) or not (1 <= order <= 100):
                findings.append(f"{ctx}.order must be an integer from 1 to 100.")
            minutes = block.get("minutes")
            if not _is_int(minutes) or not (1 <= minutes <= 300):
                findings.append(f"{ctx}.minutes must be an integer from 1 to 300.")
            findings.extend(_check_string_field(block, "title", max_len=160, required_non_empty=True, context=ctx))
            findings.extend(_check_string_field(block, "activity", max_len=600, context=ctx))
            findings.extend(_check_string_field(block, "notes", max_len=400, context=ctx))

    reflections = data.get("reflections")
    if not isinstance(reflections, list):
        findings.append("reflections must be an array.")
    else:
        for idx, ref in enumerate(reflections):
            ctx = f"reflections[{idx}]"
            if not isinstance(ref, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            r_extra = sorted(set(ref.keys()) - REFLECTION_KEYS)
            if r_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(r_extra)}.")
            ref_id = ref.get("id")
            if not isinstance(ref_id, str) or not ID_RE.match(ref_id) or not ref_id.startswith("ref-"):
                findings.append(f"{ctx}.id must match 'ref-<12 hex>'.")
            elif ref_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(ref_id)
            findings.extend(_check_string_field(ref, "summary", max_len=800, required_non_empty=True, context=ctx))
            findings.extend(_check_string_field(ref, "whatWorked", max_len=600, context=ctx))
            findings.extend(_check_string_field(ref, "whatToChange", max_len=600, context=ctx))
            findings.extend(_check_string_field(ref, "recordedOn", max_len=32, context=ctx))
            actual_raw = ref.get("actualMinutes")
            if not isinstance(actual_raw, str):
                findings.append(f"{ctx}.actualMinutes must be a string.")
            elif actual_raw != "" and (not actual_raw.isdigit() or not (1 <= int(actual_raw) <= 600)):
                findings.append(f"{ctx}.actualMinutes must be empty or an integer string from 1 to 600.")

    return findings


def _validate_inputs(action: str, inputs: dict[str, Any]) -> dict[str, Any]:
    spec = INPUT_SPECS[action]
    props: dict[str, dict[str, Any]] = spec["properties"]
    required: list[str] = spec["required"]

    extra = sorted(set(inputs.keys()) - set(props.keys()))
    if extra:
        raise InputError(f"Unexpected input field(s): {', '.join(extra)}.")

    for req_key in required:
        if req_key not in inputs:
            raise InputError(f"Missing required input field: '{req_key}'.")

    cleaned: dict[str, Any] = {}
    for key, value in inputs.items():
        rules = props[key]
        expected_type = rules["type"]
        if expected_type == "integer":
            if not _is_int(value):
                raise InputError(f"Input field '{key}' must be an integer.")
            if value < rules["minimum"] or value > rules["maximum"]:
                raise InputError(
                    f"Input field '{key}' must be between {rules['minimum']} and {rules['maximum']}."
                )
            cleaned[key] = value
            continue

        if not isinstance(value, str):
            raise InputError(f"Input field '{key}' must be a string.")
        if CONTROL_CHAR_RE.search(value):
            raise InputError(f"Input field '{key}' contains disallowed control characters.")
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


def _sorted_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(blocks, key=lambda item: (item["order"], item["id"]))


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    lesson = state["lesson"]
    blocks = _sorted_blocks(state["blocks"])
    reflections = state["reflections"]
    total_minutes = sum(block["minutes"] for block in blocks)
    target_minutes = int(lesson["targetMinutes"]) if lesson["targetMinutes"] else 0

    blockers: list[str] = []
    notes: list[str] = []

    if not lesson["title"]:
        blockers.append("Lesson title is missing. Use set-lesson first.")
    if not lesson["objective"]:
        blockers.append("Learning objective is missing. Use set-lesson to define it.")
    if target_minutes == 0:
        blockers.append("Target duration is not set. Use set-lesson to set targetMinutes.")
    if not blocks:
        blockers.append("No timed blocks planned yet. Use add-block to add lesson blocks.")
    elif target_minutes > 0:
        diff = total_minutes - target_minutes
        if diff > 0:
            blockers.append(
                f"Planned blocks total {total_minutes} min, which is {diff} min over the {target_minutes} min target."
            )
        elif diff == 0:
            notes.append(f"Timing fits exactly: {total_minutes} of {target_minutes} min planned.")
        else:
            notes.append(f"Timing fits with buffer: {total_minutes} of {target_minutes} min planned ({-diff} min free).")

    if lesson["materialsStatus"] != "ready":
        blockers.append("Materials are not marked ready yet (set materialsStatus to 'ready').")
    else:
        notes.append("Materials status: ready.")

    if lesson["demoStatus"] not in ("verified", "not_needed"):
        blockers.append("Demo is not verified yet (set demoStatus to 'verified' or 'not_needed').")
    else:
        notes.append(f"Demo status: {lesson['demoStatus']}.")

    if reflections:
        notes.append(f"Post-class reflections recorded: {len(reflections)}.")

    verdict = "passed" if not blockers else "not_yet"
    title_part = f"Lesson: {_inline(lesson['title'])}" if lesson["title"] else "Lesson: untitled"
    timing_part = f"Blocks: {total_minutes}/{target_minutes} min" if target_minutes else f"Blocks: {total_minutes} min (no target)"
    summary = f"{title_part} | {timing_part} | Materials: {lesson['materialsStatus'] or 'unset'} | Demo: {lesson['demoStatus'] or 'unset'}"
    findings = [*blockers, *notes]
    return {"verdict": verdict, "summary": summary, "findings": findings}


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    lesson = state["lesson"]
    blocks = _sorted_blocks(state["blocks"])
    reflections = state["reflections"]
    total_minutes = sum(block["minutes"] for block in blocks)
    target_minutes = lesson["targetMinutes"] or "unset"

    title = f"# Lesson plan: {_inline(lesson['title'])}" if lesson["title"] else "# Lesson plan"
    lines = [
        title,
        "",
        f"Readiness verdict: `{check['verdict']}`",
        "",
        "## Overview",
        f"- Objective: {_inline(lesson['objective']) or 'Not set yet'}",
        f"- Target duration: {target_minutes} min" if target_minutes != "unset" else "- Target duration: Not set yet",
        f"- Planned block total: {total_minutes} min",
        f"- Materials: {_inline(lesson['materials']) or 'None listed'} (status: `{lesson['materialsStatus'] or 'unset'}`)",
        f"- Demo verification: `{lesson['demoStatus'] or 'unset'}`",
        "",
        "## Timed blocks",
    ]

    if blocks:
        for block in blocks:
            detail = f"{block['order']}. **{block['minutes']} min**: {_inline(block['title'])}"
            if block["activity"]:
                detail += f" | Activity: {_inline(block['activity'])}"
            if block["notes"]:
                detail += f" | Notes: {_inline(block['notes'])}"
            lines.append(detail)
    else:
        lines.append("No timed blocks planned yet.")

    lines.extend(["", "## Post-class reflections"])
    if reflections:
        for ref in reflections:
            head = f"- `{ref['id']}`"
            if ref["recordedOn"]:
                head += f" ({_inline(ref['recordedOn'])})"
            if ref["actualMinutes"]:
                head += f" [{ref['actualMinutes']} min actual]"
            head += f": {_inline(ref['summary'])}"
            lines.append(head)
            if ref["whatWorked"]:
                lines.append(f"  - What worked: {_inline(ref['whatWorked'])}")
            if ref["whatToChange"]:
                lines.append(f"  - What to change: {_inline(ref['whatToChange'])}")
    else:
        lines.append("No reflections recorded yet.")

    markdown = "\n".join(lines) + "\n"
    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": markdown,
    }


def _apply_set_lesson(state: dict[str, Any], inputs: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    current = state["lesson"]
    new_lesson = {
        "title": inputs["title"],
        "objective": inputs["objective"],
        "targetMinutes": str(inputs["targetMinutes"]),
        "materials": inputs["materials"] if "materials" in inputs else current["materials"],
        "materialsStatus": inputs.get("materialsStatus", current["materialsStatus"] or "not_ready"),
        "demoStatus": inputs.get("demoStatus", current["demoStatus"] or "not_checked"),
    }
    if new_lesson == current:
        return None, {
            "summary": "No change: lesson details already match the current state.",
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "lesson": new_lesson,
        "blocks": list(state["blocks"]),
        "reflections": list(state["reflections"]),
    }
    return new_state, {
        "summary": f"Updated lesson '{_inline(new_lesson['title'])}' ({new_lesson['targetMinutes']} min target).",
        "unchanged": False,
    }


def _apply_add_block(state: dict[str, Any], inputs: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    blocks = state["blocks"]
    order = inputs["order"] if "order" in inputs else min(len(blocks) + 1, 100)
    payload = {
        "order": order,
        "title": inputs["title"],
        "minutes": inputs["minutes"],
        "activity": inputs.get("activity", ""),
        "notes": inputs.get("notes", ""),
    }
    blk_id = _make_id("blk", payload)
    if any(existing["id"] == blk_id for existing in blocks):
        return None, {
            "summary": f"No change: identical block ({blk_id}) is already recorded.",
            "id": blk_id,
            "unchanged": True,
        }

    new_blocks = _sorted_blocks([*blocks, {"id": blk_id, **payload}])
    new_state = {
        "formatVersion": STATE_FORMAT,
        "lesson": dict(state["lesson"]),
        "blocks": new_blocks,
        "reflections": list(state["reflections"]),
    }
    total = sum(b["minutes"] for b in new_blocks)
    return new_state, {
        "summary": f"Added block {blk_id} ({payload['minutes']} min): {_inline(payload['title'])}. Total planned: {total} min.",
        "id": blk_id,
        "unchanged": False,
    }


def _apply_record_reflection(state: dict[str, Any], inputs: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "summary": inputs["summary"],
        "whatWorked": inputs.get("whatWorked", ""),
        "whatToChange": inputs.get("whatToChange", ""),
        "actualMinutes": str(inputs["actualMinutes"]) if "actualMinutes" in inputs else "",
        "recordedOn": inputs.get("recordedOn", ""),
    }
    ref_id = _make_id("ref", payload)
    reflections = state["reflections"]
    if any(existing["id"] == ref_id for existing in reflections):
        return None, {
            "summary": f"No change: identical reflection ({ref_id}) is already recorded.",
            "id": ref_id,
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "lesson": dict(state["lesson"]),
        "blocks": list(state["blocks"]),
        "reflections": [*reflections, {"id": ref_id, **payload}],
    }
    return new_state, {
        "summary": f"Recorded post-class reflection {ref_id}.",
        "id": ref_id,
        "unchanged": False,
    }


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lesson prep executor", add_help=True)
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
                    "Supported actions: check, validate, brief, set-lesson, add-block, record-reflection."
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

    if action == "set-lesson":
        new_state, report = _apply_set_lesson(state, cleaned)
    elif action == "add-block":
        new_state, report = _apply_add_block(state, cleaned)
    else:
        new_state, report = _apply_record_reflection(state, cleaned)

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
