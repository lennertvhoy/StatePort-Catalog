#!/usr/bin/env python3
"""Recall practice queue executor for StatePort Catalog.

Pure Python 3.11+ standard library only. Local state lives solely in
<root>/state/data.json. Read-only actions never write to disk.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

APP_ID = "recall-practice"
STATE_FORMAT_VERSION = "recall-practice.state/v1"
VALID_RATINGS = ("again", "hard", "good", "easy")
FIRST_REVIEW_INTERVALS = {
    "again": 1,
    "hard": 2,
    "good": 3,
    "easy": 5,
}
MAX_INTERVAL_DAYS = 365
MAX_QUESTION_LEN = 500
MAX_ANSWER_LEN = 1000
MAX_HINT_LEN = 200
MAX_CARD_ID_LEN = 16

CARD_ID_RE = re.compile(r"^c-[0-9]{4,}$")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

ACTION_ALIASES = {
    "check": "check",
    f"{APP_ID}.check/v1": "check",
    "add-card": "add-card",
    f"{APP_ID}.add-card/v1": "add-card",
    "reveal": "reveal",
    f"{APP_ID}.reveal/v1": "reveal",
    "grade": "grade",
    f"{APP_ID}.grade/v1": "grade",
    "validate": "validate",
}

TOP_KEYS = frozenset({"formatVersion", "cards", "reviews"})
CARD_KEYS = frozenset(
    {
        "id",
        "question",
        "answer",
        "hint",
        "createdDate",
        "dueDate",
        "intervalDays",
        "reviewCount",
        "lastReviewedDate",
        "lastRating",
    }
)
REVIEW_KEYS = frozenset(
    {
        "cardId",
        "date",
        "rating",
        "previousIntervalDays",
        "nextIntervalDays",
        "nextDueDate",
    }
)


class TaskError(Exception):
    """Expected input, state, or rule error with a safe message."""


def emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    """Print exactly one UTF-8 JSON object to stdout."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return exit_code


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise TaskError("Malformed JSON: duplicate object key.")
        obj[key] = value
    return obj


def parse_json_object(raw: str, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except TaskError:
        raise
    except (ValueError, TypeError):
        raise TaskError(f"{label} must be valid JSON.") from None
    if not isinstance(parsed, dict):
        raise TaskError(f"{label} must be a JSON object.")
    return parsed


def has_disallowed_control(text: str, allow_newlines: bool) -> bool:
    for ch in text:
        code = ord(ch)
        if code == 0 or code == 127:
            return True
        if code < 32:
            if allow_newlines and ch in ("\n", "\r", "\t"):
                continue
            return True
    return False


def normalize_question(text: str) -> str:
    return " ".join(text.split()).casefold()


def parse_iso_date(value: str, field_name: str) -> dt.date:
    if not DATE_RE.match(value):
        raise TaskError(f"Malformed {field_name}: expected YYYY-MM-DD.")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise TaskError(f"Malformed {field_name}: invalid calendar date.") from None


def resolve_optional_date(inputs: dict[str, Any], field_name: str = "date") -> dt.date:
    if field_name not in inputs:
        return dt.date.today()
    raw = inputs[field_name]
    if not isinstance(raw, str):
        raise TaskError(f"Field '{field_name}' must be a string.")
    if len(raw) > 10:
        raise TaskError(f"Field '{field_name}' exceeds maximum length of 10.")
    if raw == "":
        return dt.date.today()
    return parse_iso_date(raw, field_name)


def validate_exact_keys(
    inputs: dict[str, Any],
    allowed: set[str],
    required: set[str],
) -> None:
    keys = set(inputs.keys())
    extra = sorted(keys - allowed)
    if extra:
        raise TaskError(f"Unexpected input field(s): {', '.join(extra)}.")
    missing = sorted(required - keys)
    if missing:
        raise TaskError(f"Missing required input field(s): {', '.join(missing)}.")


def validate_text_field(
    inputs: dict[str, Any],
    name: str,
    max_len: int,
    *,
    required: bool,
    allow_newlines: bool,
) -> str:
    if name not in inputs:
        if required:
            raise TaskError(f"Missing required input field: {name}.")
        return ""
    value = inputs[name]
    if not isinstance(value, str):
        raise TaskError(f"Field '{name}' must be a string.")
    if len(value) > max_len:
        raise TaskError(f"Field '{name}' exceeds maximum length of {max_len}.")
    if has_disallowed_control(value, allow_newlines=allow_newlines):
        raise TaskError(f"Field '{name}' contains unsupported control characters.")
    cleaned = value.strip()
    if required and not cleaned:
        raise TaskError(f"Field '{name}' must not be blank.")
    return cleaned


def validate_card_id_input(inputs: dict[str, Any]) -> str:
    value = inputs.get("cardId")
    if not isinstance(value, str):
        raise TaskError("Field 'cardId' must be a string.")
    if len(value) > MAX_CARD_ID_LEN:
        raise TaskError(f"Field 'cardId' exceeds maximum length of {MAX_CARD_ID_LEN}.")
    if has_disallowed_control(value, allow_newlines=False):
        raise TaskError("Invalid cardId format.")
    cleaned = value.strip()
    if not cleaned or not CARD_ID_RE.match(cleaned):
        raise TaskError("Invalid cardId format: expected pattern c-0001.")
    return cleaned


def validate_rating_input(inputs: dict[str, Any]) -> str:
    value = inputs.get("rating")
    if not isinstance(value, str):
        raise TaskError("Field 'rating' must be a string.")
    if len(value) > 5:
        raise TaskError("Field 'rating' exceeds maximum length of 5.")
    if value not in VALID_RATINGS:
        raise TaskError(
            "Invalid rating: expected one of again, hard, good, easy."
        )
    return value


def compute_next_interval(current_days: int, rating: str) -> int:
    if current_days == 0:
        return FIRST_REVIEW_INTERVALS[rating]
    if rating == "again":
        return 1
    if rating == "hard":
        return min(MAX_INTERVAL_DAYS, current_days + 1)
    if rating == "good":
        return min(MAX_INTERVAL_DAYS, max(current_days + 2, current_days * 2))
    if rating == "easy":
        return min(MAX_INTERVAL_DAYS, max(current_days + 3, current_days * 3))
    raise TaskError("Invalid rating: expected one of again, hard, good, easy.")


def resolve_state_paths(root_arg: str) -> tuple[Path, Path, Path]:
    root = Path(root_arg).resolve(strict=False)
    if not root.exists() or not root.is_dir():
        raise TaskError("Root directory does not exist.")
    state_dir = root / "state"
    if state_dir.is_symlink():
        raise TaskError("State directory must not be a symlink.")
    data_path = state_dir / "data.json"
    if data_path.is_symlink():
        raise TaskError("State data file must not be a symlink.")
    resolved_data = data_path.resolve(strict=False)
    if not resolved_data.is_relative_to(root):
        raise TaskError("State data path escapes root directory.")
    return root, state_dir, data_path


def _is_non_neg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_state_data(data: Any) -> list[str]:
    findings: list[str] = []
    if not isinstance(data, dict):
        return ["State root must be a JSON object."]

    keys = set(data.keys())
    if keys != TOP_KEYS:
        extra = sorted(keys - TOP_KEYS)
        missing = sorted(TOP_KEYS - keys)
        if extra:
            findings.append(f"Unexpected top-level state key(s): {', '.join(extra)}.")
        if missing:
            findings.append(f"Missing top-level state key(s): {', '.join(missing)}.")
        return findings

    if data["formatVersion"] != STATE_FORMAT_VERSION:
        findings.append(f"Unsupported formatVersion; expected {STATE_FORMAT_VERSION}.")

    cards = data["cards"]
    reviews = data["reviews"]
    if not isinstance(cards, list):
        findings.append("State field 'cards' must be an array.")
    if not isinstance(reviews, list):
        findings.append("State field 'reviews' must be an array.")
    if not isinstance(cards, list) or not isinstance(reviews, list):
        return findings

    cards_by_id: dict[str, dict[str, Any]] = {}
    card_created_dates: dict[str, dt.date] = {}
    card_due_dates: dict[str, dt.date] = {}
    seen_questions: set[str] = set()

    for idx, card in enumerate(cards):
        prefix = f"cards[{idx}]"
        if not isinstance(card, dict):
            findings.append(f"{prefix} must be an object.")
            continue
        ckeys = set(card.keys())
        if ckeys != CARD_KEYS:
            extra = sorted(ckeys - CARD_KEYS)
            missing = sorted(CARD_KEYS - ckeys)
            if extra:
                findings.append(f"{prefix} has unexpected key(s): {', '.join(extra)}.")
            if missing:
                findings.append(f"{prefix} is missing key(s): {', '.join(missing)}.")
            continue

        cid = card["id"]
        if (
            not isinstance(cid, str)
            or len(cid) > MAX_CARD_ID_LEN
            or not CARD_ID_RE.match(cid)
        ):
            findings.append(f"{prefix}.id is invalid.")
            continue
        if cid in cards_by_id:
            findings.append(f"Duplicate card ID: {cid}.")
            continue

        question = card["question"]
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question) > MAX_QUESTION_LEN
            or has_disallowed_control(question, allow_newlines=True)
        ):
            findings.append(f"{cid}: invalid question field.")
        else:
            norm_q = normalize_question(question)
            if norm_q in seen_questions:
                findings.append(f"{cid}: duplicate card question detected.")
            else:
                seen_questions.add(norm_q)

        answer = card["answer"]
        if (
            not isinstance(answer, str)
            or not answer.strip()
            or len(answer) > MAX_ANSWER_LEN
            or has_disallowed_control(answer, allow_newlines=True)
        ):
            findings.append(f"{cid}: invalid answer field.")

        hint = card["hint"]
        if (
            not isinstance(hint, str)
            or len(hint) > MAX_HINT_LEN
            or has_disallowed_control(hint, allow_newlines=False)
        ):
            findings.append(f"{cid}: invalid hint field.")

        created_dt: dt.date | None = None
        due_dt: dt.date | None = None
        try:
            if not isinstance(card["createdDate"], str):
                raise TaskError("invalid")
            created_dt = parse_iso_date(card["createdDate"], f"{cid}.createdDate")
        except TaskError:
            findings.append(f"{cid}: malformed createdDate.")

        try:
            if not isinstance(card["dueDate"], str):
                raise TaskError("invalid")
            due_dt = parse_iso_date(card["dueDate"], f"{cid}.dueDate")
        except TaskError:
            findings.append(f"{cid}: malformed dueDate.")

        if created_dt and due_dt and due_dt < created_dt:
            findings.append(f"{cid}: dueDate precedes createdDate.")

        interval_days = card["intervalDays"]
        if not _is_non_neg_int(interval_days) or interval_days > MAX_INTERVAL_DAYS:
            findings.append(f"{cid}: invalid intervalDays.")

        review_count = card["reviewCount"]
        if not _is_non_neg_int(review_count):
            findings.append(f"{cid}: invalid reviewCount.")

        last_reviewed_raw = card["lastReviewedDate"]
        last_reviewed_dt: dt.date | None = None
        if last_reviewed_raw is not None:
            if not isinstance(last_reviewed_raw, str):
                findings.append(f"{cid}: invalid lastReviewedDate.")
            else:
                try:
                    last_reviewed_dt = parse_iso_date(
                        last_reviewed_raw, f"{cid}.lastReviewedDate"
                    )
                    if created_dt and last_reviewed_dt < created_dt:
                        findings.append(
                            f"{cid}: lastReviewedDate precedes createdDate."
                        )
                except TaskError:
                    findings.append(f"{cid}: malformed lastReviewedDate.")

        last_rating = card["lastRating"]
        if last_rating is not None and last_rating not in VALID_RATINGS:
            findings.append(f"{cid}: invalid lastRating.")

        if _is_non_neg_int(review_count):
            if review_count == 0:
                if interval_days != 0:
                    findings.append(f"{cid}: unreviewed card must have intervalDays 0.")
                if last_reviewed_raw is not None or last_rating is not None:
                    findings.append(
                        f"{cid}: unreviewed card must have null last review fields."
                    )
                if created_dt and due_dt and due_dt != created_dt:
                    findings.append(
                        f"{cid}: unreviewed card dueDate must match createdDate."
                    )
            else:
                if last_reviewed_dt is None or last_rating is None:
                    findings.append(
                        f"{cid}: reviewed card must record lastReviewedDate and lastRating."
                    )
                elif _is_non_neg_int(interval_days) and interval_days >= 1 and due_dt:
                    expected_due = last_reviewed_dt + dt.timedelta(days=interval_days)
                    if due_dt != expected_due:
                        findings.append(
                            f"{cid}: dueDate does not match lastReviewedDate plus intervalDays."
                        )
                else:
                    findings.append(f"{cid}: reviewed card must have intervalDays >= 1.")

        cards_by_id[cid] = card
        if created_dt:
            card_created_dates[cid] = created_dt
        if due_dt:
            card_due_dates[cid] = due_dt

    reviews_by_card: dict[str, list[tuple[dt.date, dict[str, Any]]]] = {
        cid: [] for cid in cards_by_id
    }
    seen_review_pairs: set[tuple[str, str]] = set()

    for idx, rev in enumerate(reviews):
        prefix = f"reviews[{idx}]"
        if not isinstance(rev, dict):
            findings.append(f"{prefix} must be an object.")
            continue
        rkeys = set(rev.keys())
        if rkeys != REVIEW_KEYS:
            extra = sorted(rkeys - REVIEW_KEYS)
            missing = sorted(REVIEW_KEYS - rkeys)
            if extra:
                findings.append(f"{prefix} has unexpected key(s): {', '.join(extra)}.")
            if missing:
                findings.append(f"{prefix} is missing key(s): {', '.join(missing)}.")
            continue

        cid = rev["cardId"]
        if not isinstance(cid, str) or cid not in cards_by_id:
            findings.append(f"{prefix}: cardId does not match an existing card.")
            continue

        rev_date_raw = rev["date"]
        rev_dt: dt.date | None = None
        if not isinstance(rev_date_raw, str):
            findings.append(f"{prefix}: invalid date.")
            continue
        try:
            rev_dt = parse_iso_date(rev_date_raw, f"{prefix}.date")
        except TaskError:
            findings.append(f"{prefix}: malformed date.")
            continue

        if cid in card_created_dates and rev_dt < card_created_dates[cid]:
            findings.append(f"{prefix}: review date precedes card createdDate.")

        pair = (cid, rev_date_raw)
        if pair in seen_review_pairs:
            findings.append(
                f"{prefix}: duplicate review for card {cid} on {rev_date_raw}."
            )
            continue
        seen_review_pairs.add(pair)

        rating = rev["rating"]
        if rating not in VALID_RATINGS:
            findings.append(f"{prefix}: invalid rating.")
            continue

        prev_int = rev["previousIntervalDays"]
        next_int = rev["nextIntervalDays"]
        if not _is_non_neg_int(prev_int) or prev_int > MAX_INTERVAL_DAYS:
            findings.append(f"{prefix}: invalid previousIntervalDays.")
            continue
        if (
            not _is_non_neg_int(next_int)
            or next_int < 1
            or next_int > MAX_INTERVAL_DAYS
        ):
            findings.append(f"{prefix}: invalid nextIntervalDays.")
            continue
        if next_int != compute_next_interval(prev_int, rating):
            findings.append(
                f"{prefix}: nextIntervalDays does not match rating schedule."
            )

        next_due_raw = rev["nextDueDate"]
        if not isinstance(next_due_raw, str):
            findings.append(f"{prefix}: invalid nextDueDate.")
            continue
        try:
            next_due_dt = parse_iso_date(next_due_raw, f"{prefix}.nextDueDate")
        except TaskError:
            findings.append(f"{prefix}: malformed nextDueDate.")
            continue

        expected_next_due = rev_dt + dt.timedelta(days=next_int)
        if next_due_dt != expected_next_due:
            findings.append(
                f"{prefix}: nextDueDate does not match review date plus nextIntervalDays."
            )

        reviews_by_card[cid].append((rev_dt, rev))

    for cid, card in cards_by_id.items():
        entries = sorted(reviews_by_card[cid], key=lambda item: item[0])
        if _is_non_neg_int(card.get("reviewCount")) and card["reviewCount"] != len(
            entries
        ):
            findings.append(
                f"{cid}: reviewCount ({card['reviewCount']}) does not match review history ({len(entries)})."
            )
        if not entries:
            continue
        if entries[0][1]["previousIntervalDays"] != 0:
            findings.append(
                f"{cid}: first review must start from previousIntervalDays 0."
            )
        for i in range(1, len(entries)):
            prev_dt, prev_rev = entries[i - 1]
            curr_dt, curr_rev = entries[i]
            if curr_rev["previousIntervalDays"] != prev_rev["nextIntervalDays"]:
                findings.append(
                    f"{cid}: review history interval chain mismatch on {curr_dt.isoformat()}."
                )
            prev_next_due = parse_iso_date(
                prev_rev["nextDueDate"], f"{cid}.nextDueDate"
            )
            if curr_dt < prev_next_due:
                findings.append(
                    f"{cid}: review on {curr_dt.isoformat()} occurred before due date {prev_next_due.isoformat()}."
                )
        last_dt, last_rev = entries[-1]
        if card["lastReviewedDate"] != last_dt.isoformat():
            findings.append(f"{cid}: lastReviewedDate does not match latest review.")
        if card["lastRating"] != last_rev["rating"]:
            findings.append(f"{cid}: lastRating does not match latest review.")
        if card["intervalDays"] != last_rev["nextIntervalDays"]:
            findings.append(f"{cid}: intervalDays does not match latest review.")
        if card["dueDate"] != last_rev["nextDueDate"]:
            findings.append(f"{cid}: dueDate does not match latest review.")

    return findings


def load_state(data_path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    if not data_path.exists():
        return None, ["State file state/data.json is missing."]
    if not data_path.is_file():
        return None, ["State file state/data.json is not a regular file."]
    try:
        raw = data_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, ["State file state/data.json could not be read as UTF-8."]
    try:
        parsed = parse_json_object(raw, "state/data.json")
    except TaskError as exc:
        return None, [str(exc)]
    findings = validate_state_data(parsed)
    if findings:
        return None, findings
    return parsed, []


def atomic_write_state(state_dir: Path, data_path: Path, data: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    if state_dir.is_symlink() or data_path.is_symlink():
        raise TaskError("Refusing to write through a symlink.")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".data.",
        suffix=".tmp",
        dir=str(state_dir),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, data_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def next_card_id(cards: list[dict[str, Any]]) -> str:
    max_num = 0
    for card in cards:
        cid = card["id"]
        num = int(cid.split("-", 1)[1])
        if num > max_num:
            max_num = num
    candidate = f"c-{max_num + 1:04d}"
    if len(candidate) > MAX_CARD_ID_LEN:
        raise TaskError("Card ID capacity reached.")
    return candidate


def handle_validate(data_path: Path, inputs: dict[str, Any]) -> tuple[dict[str, Any], int]:
    validate_exact_keys(inputs, allowed=set(), required=set())
    data, findings = load_state(data_path)
    if data is None:
        return (
            {
                "valid": False,
                "summary": "State validation failed.",
                "findings": findings,
            },
            1,
        )
    card_count = len(data["cards"])
    review_count = len(data["reviews"])
    if card_count == 0:
        summary = "State is valid and empty (0 cards, 0 reviews)."
    else:
        summary = f"State is valid ({card_count} card(s), {review_count} review(s))."
    return (
        {
            "valid": True,
            "summary": summary,
            "findings": [f"Cards: {card_count}, recorded reviews: {review_count}."],
        },
        0,
    )


def handle_check(data_path: Path, inputs: dict[str, Any]) -> tuple[dict[str, Any], int]:
    validate_exact_keys(inputs, allowed={"date"}, required=set())
    review_date = resolve_optional_date(inputs, "date")
    date_str = review_date.isoformat()

    data, findings = load_state(data_path)
    if data is None:
        return (
            {
                "verdict": "invalid",
                "summary": "Recall queue state is invalid.",
                "findings": findings,
            },
            0,
        )

    cards: list[dict[str, Any]] = data["cards"]
    total_cards = len(cards)
    total_reviews = len(data["reviews"])

    if total_cards == 0:
        return (
            {
                "verdict": "not_yet",
                "summary": "Queue is empty. Add a card before reviewing.",
                "findings": [
                    "Due count: 0 (total cards: 0, recorded reviews: 0).",
                    "Next step: Run add-card with a question and answer to start your queue.",
                ],
            },
            0,
        )

    due_cards = sorted(
        (c for c in cards if c["dueDate"] <= date_str),
        key=lambda c: (c["dueDate"], c["id"]),
    )
    due_count = len(due_cards)

    if due_count == 0:
        next_card = min(cards, key=lambda c: (c["dueDate"], c["id"]))
        return (
            {
                "verdict": "passed",
                "summary": (
                    f"No cards due on {date_str} ({total_cards} card(s) in queue). "
                    f"Next due: {next_card['id']} on {next_card['dueDate']}."
                ),
                "findings": [
                    f"Due count: 0 (total cards: {total_cards}, recorded reviews: {total_reviews}).",
                    f"Next scheduled card: {next_card['id']} on {next_card['dueDate']}.",
                    "Hint: Check again on the next due date or add another card with add-card.",
                ],
            },
            0,
        )

    current = due_cards[0]
    card_id = current["id"]
    out_findings = [
        f"Next due question ({card_id}): {current['question']}",
        f"Due count: {due_count} (total cards: {total_cards}, recorded reviews: {total_reviews}).",
    ]
    if current["hint"]:
        out_findings.append(f"Card hint: {current['hint']}")
    out_findings.append(
        f"Hint: Recall the answer first, run reveal with cardId {card_id} to view it, "
        "then run grade with again, hard, good, or easy."
    )
    return (
        {
            "verdict": "passed",
            "summary": (
                f"{due_count} due of {total_cards} card(s) on {date_str}. "
                f"Next due: {card_id} (answer hidden)."
            ),
            "findings": out_findings,
        },
        0,
    )


def handle_add_card(
    state_dir: Path,
    data_path: Path,
    inputs: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    validate_exact_keys(
        inputs,
        allowed={"question", "answer", "hint", "date"},
        required={"question", "answer"},
    )
    question = validate_text_field(
        inputs, "question", MAX_QUESTION_LEN, required=True, allow_newlines=True
    )
    answer = validate_text_field(
        inputs, "answer", MAX_ANSWER_LEN, required=True, allow_newlines=True
    )
    hint = validate_text_field(
        inputs, "hint", MAX_HINT_LEN, required=False, allow_newlines=False
    )
    created_date = resolve_optional_date(inputs, "date").isoformat()

    data, findings = load_state(data_path)
    if data is None:
        raise TaskError(f"Cannot update invalid state: {findings[0]}")

    norm_q = normalize_question(question)
    for existing in data["cards"]:
        if normalize_question(existing["question"]) == norm_q:
            raise TaskError(
                f"Duplicate card: question already exists as {existing['id']}."
            )

    card_id = next_card_id(data["cards"])
    new_card = {
        "id": card_id,
        "question": question,
        "answer": answer,
        "hint": hint,
        "createdDate": created_date,
        "dueDate": created_date,
        "intervalDays": 0,
        "reviewCount": 0,
        "lastReviewedDate": None,
        "lastRating": None,
    }
    data["cards"].append(new_card)
    atomic_write_state(state_dir, data_path, data)
    total = len(data["cards"])
    return (
        {
            "summary": f"Added card {card_id}, due on {created_date}.",
            "cardId": card_id,
            "dueDate": created_date,
            "totalCards": total,
        },
        0,
    )


def handle_reveal(data_path: Path, inputs: dict[str, Any]) -> tuple[dict[str, Any], int]:
    validate_exact_keys(inputs, allowed={"cardId"}, required={"cardId"})
    card_id = validate_card_id_input(inputs)

    data, findings = load_state(data_path)
    if data is None:
        raise TaskError(f"Cannot read invalid state: {findings[0]}")

    card = next((c for c in data["cards"] if c["id"] == card_id), None)
    if card is None:
        raise TaskError(f"Unknown card ID: {card_id}.")

    out_findings = [
        f"Question: {card['question']}",
        f"Answer: {card['answer']}",
        (
            f"Schedule: due {card['dueDate']} "
            f"(interval: {card['intervalDays']} day(s), reviews: {card['reviewCount']})."
        ),
        f"Next step: Run grade for {card_id} with rating again, hard, good, or easy.",
    ]
    return (
        {
            "cardId": card_id,
            "question": card["question"],
            "answer": card["answer"],
            "dueDate": card["dueDate"],
            "intervalDays": card["intervalDays"],
            "summary": f"Revealed answer for {card_id}.",
            "findings": out_findings,
        },
        0,
    )


def handle_grade(
    state_dir: Path,
    data_path: Path,
    inputs: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    validate_exact_keys(
        inputs,
        allowed={"cardId", "rating", "date"},
        required={"cardId", "rating"},
    )
    card_id = validate_card_id_input(inputs)
    rating = validate_rating_input(inputs)
    review_date = resolve_optional_date(inputs, "date")
    date_str = review_date.isoformat()

    data, findings = load_state(data_path)
    if data is None:
        raise TaskError(f"Cannot update invalid state: {findings[0]}")

    card = next((c for c in data["cards"] if c["id"] == card_id), None)
    if card is None:
        raise TaskError(f"Unknown card ID: {card_id}.")

    if card["lastReviewedDate"] == date_str or any(
        r["cardId"] == card_id and r["date"] == date_str for r in data["reviews"]
    ):
        raise TaskError(f"Card {card_id} was already graded on {date_str}.")

    due_date = parse_iso_date(card["dueDate"], "dueDate")
    if review_date < due_date:
        raise TaskError(
            f"Card {card_id} is not due until {card['dueDate']} (cannot grade on {date_str})."
        )

    previous_interval = card["intervalDays"]
    next_interval = compute_next_interval(previous_interval, rating)
    next_due = (review_date + dt.timedelta(days=next_interval)).isoformat()

    card["intervalDays"] = next_interval
    card["dueDate"] = next_due
    card["reviewCount"] += 1
    card["lastReviewedDate"] = date_str
    card["lastRating"] = rating

    data["reviews"].append(
        {
            "cardId": card_id,
            "date": date_str,
            "rating": rating,
            "previousIntervalDays": previous_interval,
            "nextIntervalDays": next_interval,
            "nextDueDate": next_due,
        }
    )
    atomic_write_state(state_dir, data_path, data)
    day_label = "day" if next_interval == 1 else "days"
    return (
        {
            "summary": (
                f"Graded {card_id} as {rating} on {date_str}. "
                f"Next due on {next_due} ({next_interval} {day_label})."
            ),
            "cardId": card_id,
            "rating": rating,
            "reviewDate": date_str,
            "previousIntervalDays": previous_interval,
            "nextIntervalDays": next_interval,
            "nextDueDate": next_due,
        },
        0,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Recall practice local queue executor.",
        add_help=True,
    )
    parser.add_argument("--root", default=".", help="Application root directory.")
    parser.add_argument("--action", required=True, help="Action name or action ID.")
    parser.add_argument("--inputs", default="{}", help="JSON object of action inputs.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 2
        if code == 0:
            return 0
        return emit(
            {"error": "Invalid command-line arguments.", "summary": "Invalid command-line arguments."},
            2,
        )

    action = ACTION_ALIASES.get(args.action)
    if action is None:
        return emit(
            {"error": "Unknown action.", "summary": "Unknown action requested."},
            2,
        )

    try:
        inputs = parse_json_object(args.inputs, "--inputs")
        _root, state_dir, data_path = resolve_state_paths(args.root)

        if action == "validate":
            payload, code = handle_validate(data_path, inputs)
            return emit(payload, code)
        if action == "check":
            payload, code = handle_check(data_path, inputs)
            return emit(payload, code)
        if action == "add-card":
            payload, code = handle_add_card(state_dir, data_path, inputs)
            return emit(payload, code)
        if action == "reveal":
            payload, code = handle_reveal(data_path, inputs)
            return emit(payload, code)
        if action == "grade":
            payload, code = handle_grade(state_dir, data_path, inputs)
            return emit(payload, code)
        return emit({"error": "Unknown action.", "summary": "Unknown action."}, 2)
    except TaskError as exc:
        message = str(exc)
        if action == "check":
            return emit(
                {"verdict": "invalid", "summary": message, "findings": [message]},
                2,
            )
        if action == "validate":
            return emit(
                {"valid": False, "summary": message, "findings": [message]},
                1,
            )
        return emit({"error": message, "summary": message}, 1)
    except OSError:
        message = "Local file operation failed."
        if action == "check":
            return emit(
                {"verdict": "invalid", "summary": message, "findings": [message]},
                2,
            )
        return emit({"error": message, "summary": message}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
