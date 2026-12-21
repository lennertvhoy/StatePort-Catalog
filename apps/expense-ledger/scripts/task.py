#!/usr/bin/env python3
"""Expense ledger CLI executor for StatePort (AGPL-3.0-or-later)."""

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

APP_ID = "expense-ledger"
STATE_FORMAT = "expense-ledger.state/v1"
ALLOWED_STATUSES = ("personal", "pending", "reimbursed")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
ID_RE = re.compile(r"^exp-[0-9a-f]{12}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

INPUT_SPECS: dict[str, dict[str, Any]] = {
    "check": {"properties": {}, "required": []},
    "validate": {"properties": {}, "required": []},
    "brief": {"properties": {}, "required": []},
    "add-expense": {
        "properties": {
            "date": {"type": "string", "minLength": 1, "maxLength": 10},
            "description": {"type": "string", "minLength": 1, "maxLength": 200},
            "category": {"type": "string", "minLength": 1, "maxLength": 64},
            "amountMinor": {"type": "integer", "minimum": 1, "maximum": 1000000000},
            "currency": {"type": "string", "minLength": 1, "maxLength": 3},
            "reimbursementStatus": {"type": "string", "maxLength": 16, "enum": ALLOWED_STATUSES},
            "receiptAttached": {"type": "boolean"},
            "note": {"type": "string", "maxLength": 300},
        },
        "required": [
            "date",
            "description",
            "category",
            "amountMinor",
            "currency",
            "reimbursementStatus",
            "receiptAttached",
        ],
    },
    "mark-reimbursed": {
        "properties": {
            "expenseId": {"type": "string", "minLength": 1, "maxLength": 32},
            "note": {"type": "string", "maxLength": 300},
        },
        "required": ["expenseId"],
    },
}

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "validate": "validate",
    "brief": "brief",
    f"{APP_ID}.brief/v1": "brief",
    "add-expense": "add-expense",
    f"{APP_ID}.add-expense/v1": "add-expense",
    "mark-reimbursed": "mark-reimbursed",
    f"{APP_ID}.mark-reimbursed/v1": "mark-reimbursed",
}

STATE_KEYS = {"formatVersion", "expenses"}
EXPENSE_KEYS = {
    "id",
    "date",
    "description",
    "category",
    "amountMinor",
    "currency",
    "reimbursementStatus",
    "receiptAttached",
    "note",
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


def _is_valid_date(value: str) -> bool:
    if not DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _format_minor(amount_minor: int, currency: str) -> str:
    sign = "-" if amount_minor < 0 else ""
    whole, frac = divmod(abs(amount_minor), 100)
    return f"{sign}{whole}.{frac:02d} {currency}"


def _make_id(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"exp-{digest}"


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

    expenses = data.get("expenses")
    seen_ids: set[str] = set()
    if not isinstance(expenses, list):
        findings.append("expenses must be an array.")
    else:
        for idx, item in enumerate(expenses):
            ctx = f"expenses[{idx}]"
            if not isinstance(item, dict):
                findings.append(f"{ctx} must be an object.")
                continue
            i_extra = sorted(set(item.keys()) - EXPENSE_KEYS)
            if i_extra:
                findings.append(f"{ctx} has unexpected fields: {', '.join(i_extra)}.")
            exp_id = item.get("id")
            if not isinstance(exp_id, str) or not ID_RE.match(exp_id):
                findings.append(f"{ctx}.id must match 'exp-<12 hex>'.")
            elif exp_id in seen_ids:
                findings.append(f"{ctx}.id duplicates an existing entry.")
            else:
                seen_ids.add(exp_id)
            findings.extend(
                _check_string_field(item, "date", max_len=10, required_non_empty=True, context=ctx)
            )
            if isinstance(item.get("date"), str) and not _is_valid_date(item["date"]):
                findings.append(f"{ctx}.date must be a valid YYYY-MM-DD date.")
            findings.extend(
                _check_string_field(item, "description", max_len=200, required_non_empty=True, context=ctx)
            )
            findings.extend(
                _check_string_field(item, "category", max_len=64, required_non_empty=True, context=ctx)
            )
            amount = item.get("amountMinor")
            if type(amount) is not int or amount < 1 or amount > 1000000000:
                findings.append(f"{ctx}.amountMinor must be an integer between 1 and 1000000000.")
            findings.extend(
                _check_string_field(item, "currency", max_len=3, required_non_empty=True, context=ctx)
            )
            if isinstance(item.get("currency"), str) and not CURRENCY_RE.match(item["currency"]):
                findings.append(f"{ctx}.currency must be a 3-letter uppercase code.")
            findings.extend(
                _check_string_field(
                    item,
                    "reimbursementStatus",
                    max_len=16,
                    enum=ALLOWED_STATUSES,
                    context=ctx,
                )
            )
            if "receiptAttached" not in item:
                findings.append(f"{ctx} is missing field 'receiptAttached'.")
            elif type(item["receiptAttached"]) is not bool:
                findings.append(f"{ctx}.receiptAttached must be a boolean.")
            findings.extend(_check_string_field(item, "note", max_len=300, context=ctx))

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
        if expected_type == "string":
            if not isinstance(value, str):
                raise InputError(f"Input field '{key}' must be a string.")
            if CONTROL_CHAR_RE.search(value):
                raise InputError(f"Input field '{key}' contains disallowed control characters.")
            if len(value) > rules["maxLength"]:
                raise InputError(f"Input field '{key}' exceeds maxLength {rules['maxLength']}.")
            norm = _normalize_text(value)
            if len(norm) < rules.get("minLength", 0):
                raise InputError(f"Input field '{key}' must not be empty.")
            if "enum" in rules and norm not in rules["enum"]:
                allowed = ", ".join(rules["enum"])
                raise InputError(f"Input field '{key}' must be one of: {allowed}.")
            cleaned[key] = norm
        elif expected_type == "integer":
            if type(value) is not int:
                raise InputError(f"Input field '{key}' must be an integer.")
            if value < rules["minimum"] or value > rules["maximum"]:
                raise InputError(
                    f"Input field '{key}' must be between {rules['minimum']} and {rules['maximum']}."
                )
            cleaned[key] = value
        elif expected_type == "boolean":
            if type(value) is not bool:
                raise InputError(f"Input field '{key}' must be a boolean.")
            cleaned[key] = value

    if action == "add-expense":
        if not _is_valid_date(cleaned["date"]):
            raise InputError("Input field 'date' must be a valid YYYY-MM-DD date.")
        currency = cleaned["currency"].upper()
        if not CURRENCY_RE.match(currency):
            raise InputError("Input field 'currency' must be a 3-letter ASCII currency code.")
        cleaned["currency"] = currency
    elif action == "mark-reimbursed":
        if not ID_RE.match(cleaned["expenseId"]):
            raise InputError("Input field 'expenseId' must match 'exp-<12 hex>'.")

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


def _compute_totals(expenses: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    by_currency: dict[str, dict[str, Any]] = {}
    missing_receipts: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    for exp in expenses:
        cur = exp["currency"]
        amt = exp["amountMinor"]
        cat = exp["category"]
        status = exp["reimbursementStatus"]
        bucket = by_currency.setdefault(
            cur,
            {
                "totalMinor": 0,
                "pendingMinor": 0,
                "reimbursedMinor": 0,
                "personalMinor": 0,
                "byCategoryMinor": {},
            },
        )
        bucket["totalMinor"] += amt
        bucket[f"{status}Minor"] += amt
        bucket["byCategoryMinor"][cat] = bucket["byCategoryMinor"].get(cat, 0) + amt

        if not exp["receiptAttached"]:
            missing_receipts.append(exp)
        if status == "pending":
            pending.append(exp)

    ordered: dict[str, dict[str, Any]] = {}
    for cur in sorted(by_currency):
        entry = by_currency[cur]
        ordered[cur] = {
            "totalMinor": entry["totalMinor"],
            "pendingMinor": entry["pendingMinor"],
            "reimbursedMinor": entry["reimbursedMinor"],
            "personalMinor": entry["personalMinor"],
            "byCategoryMinor": {k: entry["byCategoryMinor"][k] for k in sorted(entry["byCategoryMinor"])},
        }
    return ordered, missing_receipts, pending


def _format_check(state: dict[str, Any]) -> dict[str, Any]:
    expenses = state["expenses"]
    if not expenses:
        return {
            "verdict": "not_yet",
            "summary": "No expenses recorded yet.",
            "findings": [
                "Use add-expense to record an expense with integer minor units, currency, category, and receipt status."
            ],
            "totalsByCurrency": {},
            "missingReceiptCount": 0,
            "pendingReimbursementCount": 0,
        }

    totals, missing_receipts, pending = _compute_totals(expenses)
    total_parts = [f"{_format_minor(info['totalMinor'], cur)}" for cur, info in totals.items()]
    summary = (
        f"Entries: {len(expenses)} | Totals: {', '.join(total_parts)} | "
        f"Pending reimbursements: {len(pending)} | Missing receipts: {len(missing_receipts)}"
    )

    findings: list[str] = []
    for cur, info in totals.items():
        cat_parts = [f"{cat}: {_format_minor(amt, cur)}" for cat, amt in info["byCategoryMinor"].items()]
        findings.append(
            f"{cur} total {_format_minor(info['totalMinor'], cur)} "
            f"(personal: {_format_minor(info['personalMinor'], cur)}, "
            f"pending: {_format_minor(info['pendingMinor'], cur)}, "
            f"reimbursed: {_format_minor(info['reimbursedMinor'], cur)}). "
            f"Categories: {', '.join(cat_parts)}."
        )

    for exp in missing_receipts[:5]:
        findings.append(
            f"Missing receipt [{exp['id']}]: {exp['date']} {_inline(exp['description'])} "
            f"({_format_minor(exp['amountMinor'], exp['currency'])})."
        )
    if len(missing_receipts) > 5:
        findings.append(f"Additional missing receipts not shown: {len(missing_receipts) - 5}.")

    for exp in pending[:5]:
        findings.append(
            f"Pending reimbursement [{exp['id']}]: {exp['date']} {_inline(exp['description'])} "
            f"({_format_minor(exp['amountMinor'], exp['currency'])})."
        )
    if len(pending) > 5:
        findings.append(f"Additional pending reimbursements not shown: {len(pending) - 5}.")

    return {
        "verdict": "passed",
        "summary": summary,
        "findings": findings,
        "totalsByCurrency": totals,
        "missingReceiptCount": len(missing_receipts),
        "pendingReimbursementCount": len(pending),
    }


def _format_brief(state: dict[str, Any]) -> dict[str, Any]:
    check = _format_check(state)
    expenses = state["expenses"]
    totals, missing_receipts, pending = _compute_totals(expenses)

    lines = [
        "# Expense ledger",
        "",
        "Amounts are stored as integer minor units and grouped separately per currency.",
        "",
        "## Totals by currency",
    ]
    if totals:
        for cur, info in totals.items():
            lines.append(f"### {cur}")
            lines.append(f"- Total: `{_format_minor(info['totalMinor'], cur)}` ({info['totalMinor']} minor units)")
            lines.append(f"- Personal: `{_format_minor(info['personalMinor'], cur)}`")
            lines.append(f"- Pending reimbursement: `{_format_minor(info['pendingMinor'], cur)}`")
            lines.append(f"- Reimbursed: `{_format_minor(info['reimbursedMinor'], cur)}`")
            lines.append("- By category:")
            for cat, amt in info["byCategoryMinor"].items():
                lines.append(f"  - {_inline(cat)}: `{_format_minor(amt, cur)}`")
    else:
        lines.append("No expenses recorded yet.")

    lines.extend(["", "## Pending reimbursements"])
    if pending:
        for exp in pending:
            receipt = "receipt attached" if exp["receiptAttached"] else "missing receipt"
            lines.append(
                f"- `{exp['id']}` {exp['date']} {_inline(exp['description'])} "
                f"({_format_minor(exp['amountMinor'], exp['currency'])}, {_inline(exp['category'])}, {receipt})"
            )
    else:
        lines.append("None pending.")

    lines.extend(["", "## Missing receipts"])
    if missing_receipts:
        for exp in missing_receipts:
            lines.append(
                f"- `{exp['id']}` {exp['date']} {_inline(exp['description'])} "
                f"({_format_minor(exp['amountMinor'], exp['currency'])}, status: {exp['reimbursementStatus']})"
            )
    else:
        lines.append("All recorded expenses have receipts attached.")

    lines.extend(["", "## Entries"])
    if expenses:
        for exp in sorted(expenses, key=lambda e: (e["date"], e["id"]), reverse=True):
            receipt = "yes" if exp["receiptAttached"] else "no"
            note_part = f" | Note: {_inline(exp['note'])}" if exp["note"] else ""
            lines.append(
                f"- `{exp['id']}` {exp['date']} | {_inline(exp['category'])} | "
                f"{_format_minor(exp['amountMinor'], exp['currency'])} | "
                f"{_inline(exp['description'])} | status: {exp['reimbursementStatus']} | "
                f"receipt: {receipt}{note_part}"
            )
    else:
        lines.append("None recorded.")

    return {
        "verdict": check["verdict"],
        "summary": check["summary"],
        "markdown": "\n".join(lines) + "\n",
    }


def _apply_add_expense(state: dict[str, Any], inputs: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {
        "date": inputs["date"],
        "description": inputs["description"],
        "category": inputs["category"],
        "amountMinor": inputs["amountMinor"],
        "currency": inputs["currency"],
        "reimbursementStatus": inputs["reimbursementStatus"],
        "receiptAttached": inputs["receiptAttached"],
        "note": inputs.get("note", ""),
    }
    exp_id = _make_id(payload)
    expenses = state["expenses"]
    if any(existing["id"] == exp_id for existing in expenses):
        return None, {
            "summary": f"No change: identical expense ({exp_id}) is already recorded.",
            "id": exp_id,
            "unchanged": True,
        }

    new_state = {
        "formatVersion": STATE_FORMAT,
        "expenses": [*expenses, {"id": exp_id, **payload}],
    }
    return new_state, {
        "summary": (
            f"Recorded expense {exp_id}: {_format_minor(payload['amountMinor'], payload['currency'])} "
            f"for {_inline(payload['description'])}."
        ),
        "id": exp_id,
        "unchanged": False,
    }


def _apply_mark_reimbursed(state: dict[str, Any], inputs: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    exp_id = inputs["expenseId"]
    note_update = inputs.get("note", "")
    expenses = state["expenses"]
    idx = next((i for i, entry in enumerate(expenses) if entry["id"] == exp_id), None)
    if idx is None:
        raise InputError(f"Expense ID '{exp_id}' was not found.")

    current = expenses[idx]
    if current["reimbursementStatus"] == "personal":
        raise InputError(f"Expense '{exp_id}' is marked personal and cannot be marked reimbursed.")
    if current["reimbursementStatus"] == "reimbursed":
        if not note_update or note_update == current["note"]:
            return None, {
                "summary": f"No change: expense {exp_id} is already marked reimbursed.",
                "id": exp_id,
                "unchanged": True,
            }

    updated_note = current["note"]
    if note_update:
        updated_note = note_update if not current["note"] else f"{current['note']}; {note_update}"
        if len(updated_note) > 300:
            raise InputError("Combined note exceeds maxLength 300.")

    updated_entry = {**current, "reimbursementStatus": "reimbursed", "note": updated_note}
    updated_expenses = list(expenses)
    updated_expenses[idx] = updated_entry
    new_state = {"formatVersion": STATE_FORMAT, "expenses": updated_expenses}
    return new_state, {
        "summary": f"Marked expense {exp_id} as reimbursed.",
        "id": exp_id,
        "unchanged": False,
    }


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Expense ledger executor", add_help=True)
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
                    "Supported actions: check, validate, brief, add-expense, mark-reimbursed."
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
        if action == "add-expense":
            new_state, report = _apply_add_expense(state, cleaned)
        else:
            new_state, report = _apply_mark_reimbursed(state, cleaned)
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
