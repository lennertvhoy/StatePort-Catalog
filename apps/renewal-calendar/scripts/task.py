#!/usr/bin/env python3
"""Local executor for the Renewal calendar application (Python 3.11+ stdlib only)."""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import decimal
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

STATE_FORMAT_VERSION = "renewal-calendar.state/v1"
UPCOMING_WINDOW_DAYS = 30
MAX_NOTICE_DAYS = 3650
MAX_NAME_LEN = 120
MAX_COST_LEN = 24
MAX_NOTICE_LEN = 4

DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
COST_RE = re.compile(r"^[0-9]+(?:\.[0-9]{1,6})?$")
CURRENCY_INPUT_RE = re.compile(r"^[A-Za-z]{3}$")
CURRENCY_STATE_RE = re.compile(r"^[A-Z]{3}$")
NOTICE_RE = re.compile(r"^[0-9]+$")
VALID_CADENCES = ("monthly", "yearly")
VALID_STATUSES = ("active", "canceled")
RECORD_KEYS = frozenset(
    {
        "name",
        "cost",
        "currency",
        "cadence",
        "nextBillingDate",
        "anchorDay",
        "anchorMonth",
        "noticeDays",
        "status",
        "canceledOn",
    }
)
STATE_KEYS = frozenset({"formatVersion", "renewals"})

ACTION_ALIASES = {
    "validate": "validate",
    "check": "check",
    "renewal-calendar.check/v1": "check",
    "add-renewal": "add-renewal",
    "renewal-calendar.add-renewal/v1": "add-renewal",
    "advance": "advance",
    "renewal-calendar.advance/v1": "advance",
    "cancel": "cancel",
    "renewal-calendar.cancel/v1": "cancel",
}


class InputError(ValueError):
    """Raised when CLI arguments or action inputs are invalid."""


class StateError(ValueError):
    """Raised when state/data.json is missing, unreadable, or invalid."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token}")


def _loads_strict(raw: str) -> Any:
    return json.loads(
        raw,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
    )


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _state_path(root: Path) -> Path:
    resolved_root = root.resolve()
    state_dir = resolved_root / "state"
    if state_dir.is_symlink():
        raise StateError("State directory must not be a symlink.")
    candidate = state_dir / "data.json"
    if candidate.is_symlink():
        raise StateError("State file must not be a symlink.")
    try:
        resolved_candidate = candidate.resolve(strict=False)
    except OSError as exc:
        raise StateError("Could not resolve state file path.") from exc
    if not resolved_candidate.is_relative_to(resolved_root):
        raise StateError("State path must stay inside the root directory.")
    return candidate


def _load_raw_state(root: Path) -> Any:
    path = _state_path(root)
    if not path.is_file():
        raise StateError("Missing state/data.json.")
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise StateError("state/data.json is not valid UTF-8.") from exc
    except OSError as exc:
        raise StateError("Could not read state/data.json.") from exc
    try:
        return _loads_strict(raw)
    except json.JSONDecodeError as exc:
        raise StateError(f"state/data.json is not valid JSON (line {exc.lineno}).") from exc
    except ValueError as exc:
        raise StateError(f"state/data.json is invalid: {exc}") from exc


def _write_state_atomic(root: Path, state: dict[str, Any]) -> None:
    path = _state_path(root)
    state_dir = path.parent
    state_dir.mkdir(parents=True, exist_ok=True)
    if state_dir.is_symlink() or path.is_symlink():
        raise StateError("State path must not be a symlink.")
    payload = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_dir,
            prefix=".data.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _parse_strict_date(value: Any, field: str) -> dt.date:
    if not isinstance(value, str) or len(value) != 10 or not DATE_RE.match(value):
        raise InputError(f"Invalid '{field}': expected YYYY-MM-DD.")
    year = int(value[0:4])
    month = int(value[5:7])
    day = int(value[8:10])
    try:
        return dt.date(year, month, day)
    except ValueError as exc:
        raise InputError(f"Invalid '{field}': not a real calendar date.") from exc


def _normalize_cost(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_COST_LEN:
        raise InputError(f"Invalid 'cost': expected a decimal string up to {MAX_COST_LEN} characters.")
    if not COST_RE.match(value):
        raise InputError("Invalid 'cost': expected a non-negative decimal with up to 6 fractional digits.")
    with decimal.localcontext() as ctx:
        ctx.prec = 40
        amount = decimal.Decimal(value)
        if not amount.is_finite() or amount < 0:
            raise InputError("Invalid 'cost': must be finite and non-negative.")
        return format(amount, "f")


def _normalize_name(value: Any) -> str:
    if not isinstance(value, str):
        raise InputError("Invalid 'name': expected a string.")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_NAME_LEN:
        raise InputError(f"Invalid 'name': expected 1 to {MAX_NAME_LEN} non-whitespace characters.")
    if _has_control_chars(cleaned):
        raise InputError("Invalid 'name': control characters are not allowed.")
    return cleaned


def _normalize_currency(value: Any) -> str:
    if not isinstance(value, str) or not CURRENCY_INPUT_RE.match(value):
        raise InputError("Invalid 'currency': expected a 3-letter ASCII currency code.")
    return value.upper()


def _parse_notice_days(value: Any, billing_date: dt.date) -> int:
    if value is None or value == "":
        return 0
    if not isinstance(value, str) or len(value) > MAX_NOTICE_LEN or not NOTICE_RE.match(value):
        raise InputError(f"Invalid 'noticeDays': expected whole days (0 to {MAX_NOTICE_DAYS}).")
    days = int(value)
    if days > MAX_NOTICE_DAYS:
        raise InputError(f"Invalid 'noticeDays': must be between 0 and {MAX_NOTICE_DAYS}.")
    try:
        _ = billing_date - dt.timedelta(days=days)
    except OverflowError as exc:
        raise InputError("Invalid 'noticeDays': notice deadline falls before 0001-01-01.") from exc
    return days


def _validate_anchor_date_consistency(
    cadence: str, billing_date: dt.date, anchor_month: int, anchor_day: int
) -> bool:
    if cadence == "yearly" and billing_date.month != anchor_month:
        return False
    last_day = calendar.monthrange(billing_date.year, billing_date.month)[1]
    return billing_date.day == min(anchor_day, last_day)


def _advance_date(current: dt.date, cadence: str, anchor_month: int, anchor_day: int) -> dt.date:
    if cadence == "monthly":
        new_year = current.year + (current.month // 12)
        new_month = (current.month % 12) + 1
    elif cadence == "yearly":
        new_year = current.year + 1
        new_month = anchor_month
    else:
        raise StateError("Invalid cadence.")
    if new_year > dt.MAXYEAR:
        raise InputError("Cannot advance beyond year 9999.")
    last_day = calendar.monthrange(new_year, new_month)[1]
    return dt.date(new_year, new_month, min(anchor_day, last_day))


def _format_decimal_total(total: decimal.Decimal) -> str:
    text = format(total, "f")
    if "." in text:
        integer_part, frac_part = text.split(".", 1)
        if len(frac_part) < 2:
            frac_part = frac_part.ljust(2, "0")
        return f"{integer_part}.{frac_part}"
    return f"{text}.00"


def _validate_state_data(data: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Root state must be a JSON object."]
    keys = set(data.keys())
    extra = sorted(keys - STATE_KEYS)
    missing = sorted(STATE_KEYS - keys)
    if missing:
        errors.append(f"Missing top-level field(s): {', '.join(missing)}.")
    if extra:
        errors.append(f"Unexpected top-level field(s): {', '.join(extra)}.")
    if data.get("formatVersion") != STATE_FORMAT_VERSION:
        errors.append(f"formatVersion must be '{STATE_FORMAT_VERSION}'.")
    renewals = data.get("renewals")
    if not isinstance(renewals, list):
        errors.append("'renewals' must be a list.")
        return errors

    active_names: set[str] = set()
    for idx, item in enumerate(renewals):
        prefix = f"renewals[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: must be a JSON object.")
            continue
        item_keys = set(item.keys())
        item_missing = sorted(RECORD_KEYS - item_keys)
        item_extra = sorted(item_keys - RECORD_KEYS)
        if item_missing:
            errors.append(f"{prefix}: missing field(s): {', '.join(item_missing)}.")
        if item_extra:
            errors.append(f"{prefix}: unexpected field(s): {', '.join(item_extra)}.")

        name = item.get("name")
        norm_name: str | None = None
        if (
            not isinstance(name, str)
            or not name
            or name != name.strip()
            or len(name) > MAX_NAME_LEN
            or _has_control_chars(name)
        ):
            errors.append(f"{prefix}.name: invalid renewal name.")
        else:
            norm_name = name.casefold()

        cost = item.get("cost")
        if not isinstance(cost, str) or not cost or len(cost) > MAX_COST_LEN or not COST_RE.match(cost):
            errors.append(f"{prefix}.cost: must be a non-negative decimal string.")

        currency = item.get("currency")
        if not isinstance(currency, str) or not CURRENCY_STATE_RE.match(currency):
            errors.append(f"{prefix}.currency: must be a 3-letter uppercase code.")

        cadence = item.get("cadence")
        if cadence not in VALID_CADENCES:
            errors.append(f"{prefix}.cadence: must be 'monthly' or 'yearly'.")

        billing_date: dt.date | None = None
        try:
            billing_date = _parse_strict_date(item.get("nextBillingDate"), "nextBillingDate")
        except InputError:
            errors.append(f"{prefix}.nextBillingDate: must be a valid YYYY-MM-DD date.")

        anchor_month = item.get("anchorMonth")
        valid_anchor_month = isinstance(anchor_month, int) and not isinstance(anchor_month, bool) and 1 <= anchor_month <= 12
        if not valid_anchor_month:
            errors.append(f"{prefix}.anchorMonth: must be an integer from 1 to 12.")

        anchor_day = item.get("anchorDay")
        valid_anchor_day = isinstance(anchor_day, int) and not isinstance(anchor_day, bool) and 1 <= anchor_day <= 31
        if not valid_anchor_day:
            errors.append(f"{prefix}.anchorDay: must be an integer from 1 to 31.")
        elif valid_anchor_month:
            max_day = calendar.monthrange(2024, anchor_month)[1]
            if anchor_day > max_day:
                errors.append(f"{prefix}.anchorDay: invalid day for anchorMonth {anchor_month}.")
            elif billing_date is not None and cadence in VALID_CADENCES:
                if not _validate_anchor_date_consistency(cadence, billing_date, anchor_month, anchor_day):
                    errors.append(f"{prefix}: nextBillingDate does not match cadence anchor.")

        notice_days = item.get("noticeDays")
        if (
            not isinstance(notice_days, int)
            or isinstance(notice_days, bool)
            or not (0 <= notice_days <= MAX_NOTICE_DAYS)
        ):
            errors.append(f"{prefix}.noticeDays: must be an integer from 0 to {MAX_NOTICE_DAYS}.")
        elif billing_date is not None:
            try:
                _ = billing_date - dt.timedelta(days=notice_days)
            except OverflowError:
                errors.append(f"{prefix}.noticeDays: notice deadline falls before 0001-01-01.")

        status = item.get("status")
        canceled_on = item.get("canceledOn")
        if status not in VALID_STATUSES:
            errors.append(f"{prefix}.status: must be 'active' or 'canceled'.")
        elif status == "active":
            if canceled_on is not None:
                errors.append(f"{prefix}.canceledOn: must be null when active.")
            if norm_name is not None:
                if norm_name in active_names:
                    errors.append(f"{prefix}.name: duplicate active renewal name.")
                else:
                    active_names.add(norm_name)
        else:
            try:
                _parse_strict_date(canceled_on, "canceledOn")
            except InputError:
                errors.append(f"{prefix}.canceledOn: must be a valid YYYY-MM-DD date when canceled.")

    return errors


def _validate_inputs_object(inputs: Any, allowed: frozenset[str], required: frozenset[str]) -> dict[str, Any]:
    if not isinstance(inputs, dict):
        raise InputError("Inputs must be a JSON object.")
    keys = set(inputs.keys())
    extra = sorted(keys - allowed)
    missing = sorted(required - keys)
    if extra:
        raise InputError(f"Unexpected input field(s): {', '.join(extra)}.")
    if missing:
        raise InputError(f"Missing required input field(s): {', '.join(missing)}.")
    for key, value in inputs.items():
        if not isinstance(value, str):
            raise InputError(f"Invalid '{key}': expected a string.")
    return inputs


def _find_active_index(renewals: list[dict[str, Any]], name: str) -> int:
    target = name.casefold()
    matches = [
        idx
        for idx, item in enumerate(renewals)
        if item["status"] == "active" and item["name"].casefold() == target
    ]
    if len(matches) == 0:
        raise InputError("No active renewal found with that name.")
    if len(matches) > 1:
        raise StateError("Duplicate active renewals found in state.")
    return matches[0]


def _action_validate(root: Path, inputs: Any) -> tuple[int, dict[str, Any]]:
    _validate_inputs_object(inputs, frozenset(), frozenset())
    try:
        state = _load_raw_state(root)
    except StateError as exc:
        return 1, {"valid": False, "summary": str(exc), "errors": [str(exc)]}
    errors = _validate_state_data(state)
    if errors:
        return 1, {
            "valid": False,
            "summary": f"Invalid state: {len(errors)} error(s) found.",
            "errors": errors,
        }
    active = sum(1 for item in state["renewals"] if item["status"] == "active")
    canceled = len(state["renewals"]) - active
    return 0, {
        "valid": True,
        "summary": f"Valid state with {active} active and {canceled} canceled renewal(s).",
    }


def _action_check(root: Path, inputs: Any) -> tuple[int, dict[str, Any]]:
    data = _validate_inputs_object(inputs, frozenset({"asOf"}), frozenset())
    as_of_raw = data.get("asOf")
    if as_of_raw is None or as_of_raw == "":
        as_of = dt.date.today()
    else:
        as_of = _parse_strict_date(as_of_raw, "asOf")

    try:
        state = _load_raw_state(root)
    except StateError as exc:
        return 0, {"verdict": "invalid", "summary": str(exc), "findings": [str(exc)]}

    errors = _validate_state_data(state)
    if errors:
        return 0, {
            "verdict": "invalid",
            "summary": f"State is invalid ({len(errors)} error(s)).",
            "findings": errors,
        }

    renewals: list[dict[str, Any]] = state["renewals"]
    if not renewals:
        return 0, {
            "verdict": "not_yet",
            "summary": f"As of {as_of.isoformat()}: no renewals recorded yet.",
            "findings": ["Add a subscription or annual renewal to start tracking notice deadlines and annual costs."],
        }

    overdue: list[tuple[dt.date, str, str, str]] = []
    due_today: list[tuple[dt.date, str, str, str]] = []
    notice_missed: list[tuple[dt.date, dt.date, str, str, str]] = []
    upcoming: list[tuple[dt.date, dt.date, str, str, str]] = []
    later_count = 0
    canceled_count = 0
    totals: dict[str, decimal.Decimal] = {}
    currency_counts: dict[str, int] = {}

    with decimal.localcontext() as ctx:
        ctx.prec = 40
        for item in renewals:
            if item["status"] != "active":
                canceled_count += 1
                continue
            name = item["name"]
            cost_str = item["cost"]
            currency = item["currency"]
            cadence = item["cadence"]
            billing_date = _parse_strict_date(item["nextBillingDate"], "nextBillingDate")
            notice_days = item["noticeDays"]
            notice_date = billing_date - dt.timedelta(days=notice_days)

            amount = decimal.Decimal(cost_str)
            annual = amount * 12 if cadence == "monthly" else amount
            totals[currency] = totals.get(currency, decimal.Decimal("0")) + annual
            currency_counts[currency] = currency_counts.get(currency, 0) + 1

            label = f"{name} ({cost_str} {currency}/{cadence})"
            days_to_billing = (billing_date - as_of).days
            days_to_notice = (notice_date - as_of).days

            if billing_date < as_of:
                msg = f"Overdue billing: {label} was due {billing_date.isoformat()} ({abs(days_to_billing)}d ago)."
                overdue.append((billing_date, name.casefold(), name, msg))
            elif billing_date == as_of:
                msg = f"Due today: {label} bills on {billing_date.isoformat()}."
                due_today.append((billing_date, name.casefold(), name, msg))
            elif notice_days > 0 and notice_date < as_of:
                msg = (
                    f"Notice missed: {label} notice deadline was {notice_date.isoformat()} "
                    f"({abs(days_to_notice)}d ago; bills {billing_date.isoformat()})."
                )
                notice_missed.append((notice_date, billing_date, name.casefold(), name, msg))
            elif notice_days > 0 and days_to_notice <= UPCOMING_WINDOW_DAYS:
                if days_to_notice == 0:
                    msg = f"Notice due today: {label} cancel by {notice_date.isoformat()} (bills {billing_date.isoformat()})."
                else:
                    msg = (
                        f"Notice upcoming: {label} cancel by {notice_date.isoformat()} "
                        f"(in {days_to_notice}d; bills {billing_date.isoformat()})."
                    )
                upcoming.append((notice_date, billing_date, name.casefold(), name, msg))
            elif notice_days == 0 and days_to_billing <= UPCOMING_WINDOW_DAYS:
                msg = f"Upcoming billing: {label} bills {billing_date.isoformat()} (in {days_to_billing}d; no notice required)."
                upcoming.append((billing_date, billing_date, name.casefold(), name, msg))
            else:
                later_count += 1

    overdue.sort()
    due_today.sort()
    notice_missed.sort()
    upcoming.sort()

    findings: list[str] = []
    findings.extend(entry[3] for entry in overdue)
    findings.extend(entry[3] for entry in due_today)
    findings.extend(entry[4] for entry in notice_missed)
    findings.extend(entry[4] for entry in upcoming)
    if later_count:
        findings.append(
            f"Scheduled later: {later_count} active renewal(s) beyond {UPCOMING_WINDOW_DAYS} days."
        )
    sorted_currencies = sorted(totals.keys())
    for currency in sorted_currencies:
        findings.append(
            f"Annual total ({currency}): {_format_decimal_total(totals[currency])}/year "
            f"across {currency_counts[currency]} active renewal(s)."
        )
    if canceled_count:
        findings.append(f"Canceled: {canceled_count} inactive renewal(s) retained.")

    active_count = len(renewals) - canceled_count
    if active_count == 0:
        summary = f"As of {as_of.isoformat()}: 0 active, {canceled_count} canceled. No active annual costs."
    else:
        totals_summary = ", ".join(
            f"{currency} {_format_decimal_total(totals[currency])}/yr" for currency in sorted_currencies
        )
        summary = (
            f"As of {as_of.isoformat()}: {active_count} active, {canceled_count} canceled; "
            f"{len(overdue)} overdue, {len(due_today)} due today, "
            f"{len(notice_missed)} notice missed, {len(upcoming)} upcoming ({UPCOMING_WINDOW_DAYS}d). "
            f"Totals: {totals_summary}."
        )
    return 0, {"verdict": "passed", "summary": summary, "findings": findings}


def _load_validated_state(root: Path) -> dict[str, Any]:
    state = _load_raw_state(root)
    errors = _validate_state_data(state)
    if errors:
        raise StateError(f"State is invalid ({len(errors)} error(s)); fix state/data.json first.")
    return state


def _action_add_renewal(root: Path, inputs: Any) -> tuple[int, dict[str, Any]]:
    data = _validate_inputs_object(
        inputs,
        frozenset({"name", "cost", "currency", "cadence", "nextBillingDate", "noticeDays"}),
        frozenset({"name", "cost", "currency", "cadence", "nextBillingDate"}),
    )
    name = _normalize_name(data["name"])
    cost = _normalize_cost(data["cost"])
    currency = _normalize_currency(data["currency"])
    cadence = data["cadence"]
    if cadence not in VALID_CADENCES:
        raise InputError("Invalid 'cadence': expected 'monthly' or 'yearly'.")
    billing_date = _parse_strict_date(data["nextBillingDate"], "nextBillingDate")
    notice_days = _parse_notice_days(data.get("noticeDays"), billing_date)

    state = _load_validated_state(root)
    target = name.casefold()
    if any(item["status"] == "active" and item["name"].casefold() == target for item in state["renewals"]):
        raise InputError("An active renewal with that name already exists.")

    state["renewals"].append(
        {
            "name": name,
            "cost": cost,
            "currency": currency,
            "cadence": cadence,
            "nextBillingDate": billing_date.isoformat(),
            "anchorDay": billing_date.day,
            "anchorMonth": billing_date.month,
            "noticeDays": notice_days,
            "status": "active",
            "canceledOn": None,
        }
    )
    _write_state_atomic(root, state)
    return 0, {
        "summary": (
            f"Added renewal '{name}' ({cost} {currency}/{cadence}), "
            f"next billing {billing_date.isoformat()} (notice {notice_days}d)."
        )
    }


def _action_advance(root: Path, inputs: Any) -> tuple[int, dict[str, Any]]:
    data = _validate_inputs_object(
        inputs,
        frozenset({"name", "expectedBillingDate"}),
        frozenset({"name", "expectedBillingDate"}),
    )
    name = _normalize_name(data["name"])
    expected_date = _parse_strict_date(data["expectedBillingDate"], "expectedBillingDate")

    state = _load_validated_state(root)
    idx = _find_active_index(state["renewals"], name)
    record = state["renewals"][idx]
    current_date = _parse_strict_date(record["nextBillingDate"], "nextBillingDate")
    if expected_date != current_date:
        raise InputError(
            "Stale 'expectedBillingDate': does not match the renewal's current next billing date."
        )
    next_date = _advance_date(
        current_date,
        record["cadence"],
        record["anchorMonth"],
        record["anchorDay"],
    )
    try:
        _ = next_date - dt.timedelta(days=record["noticeDays"])
    except OverflowError as exc:
        raise InputError("Cannot advance: resulting notice deadline is out of range.") from exc
    record["nextBillingDate"] = next_date.isoformat()
    _write_state_atomic(root, state)
    return 0, {
        "summary": (
            f"Advanced renewal '{record['name']}' from {current_date.isoformat()} "
            f"to {next_date.isoformat()} ({record['cadence']})."
        )
    }


def _action_cancel(root: Path, inputs: Any) -> tuple[int, dict[str, Any]]:
    data = _validate_inputs_object(
        inputs,
        frozenset({"name", "canceledOn"}),
        frozenset({"name"}),
    )
    name = _normalize_name(data["name"])
    canceled_raw = data.get("canceledOn")
    if canceled_raw is None or canceled_raw == "":
        canceled_on = dt.date.today()
    else:
        canceled_on = _parse_strict_date(canceled_raw, "canceledOn")

    state = _load_validated_state(root)
    idx = _find_active_index(state["renewals"], name)
    record = state["renewals"][idx]
    record["status"] = "canceled"
    record["canceledOn"] = canceled_on.isoformat()
    _write_state_atomic(root, state)
    return 0, {
        "summary": (
            f"Canceled renewal '{record['name']}' effective {canceled_on.isoformat()}; "
            "retained as inactive record."
        )
    }


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True, description="Renewal calendar executor.")
    parser.add_argument("--root", default=".", help="Application root directory.")
    parser.add_argument("--action", required=True, help="Action name to run.")
    parser.add_argument("--inputs", default="{}", help="JSON object of action inputs.")
    return parser.parse_args(argv)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if code == 0:
            return 0
        _emit({"error": "Invalid command-line arguments."})
        return 1

    action = ACTION_ALIASES.get(args.action)
    if action is None:
        _emit({"error": "Unknown action."})
        return 1

    try:
        inputs = _loads_strict(args.inputs)
    except (json.JSONDecodeError, ValueError):
        _emit({"error": "Invalid JSON in --inputs."})
        return 1

    root = Path(args.root)
    try:
        if action == "validate":
            code, payload = _action_validate(root, inputs)
        elif action == "check":
            code, payload = _action_check(root, inputs)
        elif action == "add-renewal":
            code, payload = _action_add_renewal(root, inputs)
        elif action == "advance":
            code, payload = _action_advance(root, inputs)
        elif action == "cancel":
            code, payload = _action_cancel(root, inputs)
        else:
            _emit({"error": "Unknown action."})
            return 1
    except (InputError, StateError) as exc:
        _emit({"error": str(exc)})
        return 1
    except OSError:
        _emit({"error": "Filesystem operation failed."})
        return 1

    _emit(payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
