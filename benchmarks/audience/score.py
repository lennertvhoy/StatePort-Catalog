#!/usr/bin/env python3
"""Independent stdlib-only scorer for the synthetic audience benchmark."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_QUESTIONS_PATH = Path(__file__).resolve().parent / "questions.json"
DEFAULT_ORACLE_PATH = Path(__file__).resolve().parent / "oracle.py"
DEFAULT_APP_ROOT = REPO_ROOT / "apps" / "audience-lab"
DEFAULT_TASK_SCRIPT = DEFAULT_APP_ROOT / "scripts" / "task.py"
DEFAULT_FIXTURE_PATH = DEFAULT_APP_ROOT / "data" / "demo.json"

VALID_MODES = ("host", "container")
VALID_MODE_SET = frozenset(VALID_MODES)
ROOT_KEYS = frozenset({"version", "runs"})
ANSWER_RUN_KEYS = frozenset({"id", "mode", "answer", "sql", "attempts"})
ERROR_RUN_KEYS = frozenset({"id", "mode", "error"})
EXPECTED_QUESTION_COUNT = 8
MAX_RESULTS_BYTES = 10_000_000
MAX_FIXTURE_BYTES = 5_000_000
SUBPROCESS_TIMEOUT_S = 30


class ScoreError(Exception):
    """Malformed benchmark input or invalid scoring prerequisites (exit 2)."""


def _is_exact_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ScoreError(f"Duplicate JSON object key: {key!r}")
        obj[key] = value
    return obj


def _reject_constant(token: str) -> Any:
    raise ScoreError(f"Nonstandard JSON constant not permitted: {token}")


def parse_json_strict(text: str, label: str) -> Any:
    if text.startswith("\ufeff"):
        raise ScoreError(f"Unexpected UTF-8 BOM in {label}")
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except ScoreError as exc:
        raise ScoreError(f"Invalid JSON in {label}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ScoreError(f"Malformed JSON in {label}: {exc.msg} (line {exc.lineno}, col {exc.colno})") from exc


def load_json_strict(path: Path, label: str, max_bytes: int = MAX_RESULTS_BYTES) -> Any:
    if not path.exists() or not path.is_file():
        raise ScoreError(f"Missing file: {label}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ScoreError(f"Cannot stat {label}: {exc}") from exc
    if size > max_bytes:
        raise ScoreError(f"File too large ({size} bytes): {label}")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScoreError(f"Cannot read UTF-8 file {label}: {type(exc).__name__}") from exc
    return parse_json_strict(raw, label)


def load_question_ids(questions_path: Path) -> list[str]:
    doc = load_json_strict(questions_path, "questions.json", MAX_FIXTURE_BYTES)
    if not isinstance(doc, list):
        raise ScoreError("questions.json must be a JSON array")
    ids: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(doc):
        if not isinstance(item, dict):
            raise ScoreError(f"questions.json[{index}] must be an object")
        qid = item.get("id")
        if not isinstance(qid, str) or not qid.strip():
            raise ScoreError(f"questions.json[{index}].id must be a non-empty string")
        if qid in seen:
            raise ScoreError(f"Duplicate question id in questions.json: {qid!r}")
        seen.add(qid)
        ids.append(qid)
    if len(ids) != EXPECTED_QUESTION_COUNT:
        raise ScoreError(f"Expected {EXPECTED_QUESTION_COUNT} questions in questions.json, found {len(ids)}")
    return ids


def _load_oracle_module(oracle_path: Path) -> ModuleType:
    if not oracle_path.exists() or not oracle_path.is_file():
        raise ScoreError(f"Missing oracle script: {oracle_path}")
    spec = importlib.util.spec_from_file_location("audience_benchmark_oracle", str(oracle_path))
    if spec is None or spec.loader is None:
        raise ScoreError(f"Cannot load oracle module from {oracle_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "answers") or not callable(module.answers):
        raise ScoreError("Oracle module does not expose callable answers(data)")
    return module


def _extract_known_ids(fixture_data: Any) -> frozenset[str]:
    if not isinstance(fixture_data, dict):
        raise ScoreError("Fixture data must be a JSON object")
    customers = fixture_data.get("customers")
    if not isinstance(customers, list):
        raise ScoreError("Fixture data missing 'customers' list")
    ids: set[str] = set()
    for index, row in enumerate(customers):
        if not isinstance(row, dict):
            raise ScoreError(f"Fixture customers[{index}] must be an object")
        cid = row.get("customer_id")
        if not isinstance(cid, str) or not cid:
            raise ScoreError(f"Fixture customers[{index}].customer_id must be a non-empty string")
        if cid in ids:
            raise ScoreError(f"Duplicate customer_id in fixture: {cid!r}")
        ids.add(cid)
    return frozenset(ids)


def load_oracle_answers(
    oracle_path: Path,
    fixture_data: dict[str, Any],
    question_ids: list[str],
    known_ids: frozenset[str],
) -> dict[str, list[str]]:
    oracle = _load_oracle_module(oracle_path)
    expected = oracle.answers(fixture_data)
    if not isinstance(expected, dict):
        raise ScoreError("Oracle answers() must return a dict")
    qset = set(question_ids)
    if set(expected.keys()) != qset:
        missing = sorted(qset - set(expected.keys()))
        extra = sorted(set(expected.keys()) - qset)
        raise ScoreError(f"Oracle keys do not match questions.json (missing={missing}, extra={extra})")
    for qid in question_ids:
        ans = expected[qid]
        if (
            not isinstance(ans, list)
            or not all(isinstance(cid, str) for cid in ans)
            or ans != sorted(set(ans))
            or any(cid not in known_ids for cid in ans)
        ):
            raise ScoreError(f"Oracle answer for {qid!r} is not a sorted unique list of known customer IDs")
    return expected


def validate_results_doc(
    doc: Any,
    question_ids: list[str],
) -> tuple[list[str], dict[tuple[str, str], dict[str, Any]]]:
    if not isinstance(doc, dict):
        raise ScoreError("Results document must be a JSON object")
    if set(doc.keys()) != ROOT_KEYS:
        raise ScoreError(f"Results document must have exact keys: {sorted(ROOT_KEYS)}")
    version = doc["version"]
    if not _is_exact_int(version) or version != 1:
        raise ScoreError("Results document 'version' must be integer 1")
    runs = doc["runs"]
    if not isinstance(runs, list) or not runs:
        raise ScoreError("Results document 'runs' must be a non-empty list")

    valid_qids = set(question_ids)
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    present_modes_set: set[str] = set()

    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            raise ScoreError(f"runs[{index}] must be a JSON object")
        qid = run.get("id")
        mode = run.get("mode")
        if not isinstance(qid, str) or qid not in valid_qids:
            raise ScoreError(f"runs[{index}].id is missing or unknown: {qid!r}")
        if not isinstance(mode, str) or mode not in VALID_MODE_SET:
            raise ScoreError(f"runs[{index}].mode must be 'host' or 'container', got {mode!r}")

        keys = set(run.keys())
        if keys == ERROR_RUN_KEYS:
            if run["error"] is not True:
                raise ScoreError(f"runs[{index}].error must be boolean true")
        elif keys == ANSWER_RUN_KEYS:
            answer = run["answer"]
            if not isinstance(answer, list) or not all(isinstance(item, str) for item in answer):
                raise ScoreError(f"runs[{index}].answer must be a list of strings")
            sql = run["sql"]
            if not isinstance(sql, str) or not sql.strip():
                raise ScoreError(f"runs[{index}].sql must be a non-empty string")
            attempts = run["attempts"]
            if not _is_exact_int(attempts) or attempts not in (1, 2):
                raise ScoreError(f"runs[{index}].attempts must be integer 1 or 2")
        else:
            raise ScoreError(
                f"runs[{index}] must have exact keys {sorted(ANSWER_RUN_KEYS)} or {sorted(ERROR_RUN_KEYS)}"
            )

        pair = (mode, qid)
        if pair in seen:
            raise ScoreError(f"Duplicate result for mode={mode!r}, id={qid!r}")
        seen[pair] = run
        present_modes_set.add(mode)

    present_modes = [m for m in VALID_MODES if m in present_modes_set]
    for mode in present_modes:
        missing = [qid for qid in question_ids if (mode, qid) not in seen]
        if missing:
            raise ScoreError(f"Missing question result(s) for mode={mode!r}: {missing}")

    return present_modes, seen


def _parse_replay_payload(
    payload: Any,
    known_ids: frozenset[str],
) -> tuple[bool, list[str] | None, str | None]:
    if not isinstance(payload, dict):
        return False, None, "replay output is not a JSON object"
    if "error" in payload:
        return False, None, f"query rejected: {payload['error']}"
    if payload.get("truncated") is not False:
        return False, None, "query result was truncated or missing boolean 'truncated'"
    columns = payload.get("columns")
    if not isinstance(columns, list) or len(columns) != 1 or columns[0] != "customer_id":
        return False, None, f"expected single column 'customer_id', got {columns!r}"
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return False, None, "query response missing 'rows' list"
    row_count = payload.get("rowCount")
    if not _is_exact_int(row_count) or row_count != len(rows):
        return False, None, "query response rowCount does not match returned rows"

    valid_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 1:
            return False, None, "query returned invalid row shape"
        val = row[0]
        if not isinstance(val, str) or val not in known_ids:
            return False, None, f"query returned unknown or non-string customer_id: {val!r}"
        valid_ids.add(val)

    return True, sorted(valid_ids), None


def replay_sql(
    task_script: Path,
    app_root: Path,
    sql: str,
    known_ids: frozenset[str],
) -> tuple[bool, list[str] | None, str | None]:
    if "\x00" in sql:
        return False, None, "query rejected: SQL contains embedded NUL byte"
    cmd = [
        sys.executable,
        "-IB",
        str(task_script),
        "--root",
        str(app_root),
        "--action",
        "query",
        "--inputs",
        json.dumps({"sql": sql}, ensure_ascii=False, separators=(",", ":")),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(app_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, None, f"query replay timed out after {SUBPROCESS_TIMEOUT_S}s"
    except OSError as exc:
        return False, None, f"failed to execute task.py: {exc}"

    raw_out = proc.stdout.strip()
    if not raw_out:
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        return False, None, f"query replay produced no JSON stdout ({detail})"

    try:
        payload = parse_json_strict(raw_out, "task.py stdout")
    except ScoreError as exc:
        return False, None, str(exc)

    if proc.returncode != 0:
        err = payload.get("error") if isinstance(payload, dict) else None
        summary = payload.get("summary") if isinstance(payload, dict) else None
        detail = err or summary or proc.stderr.strip() or f"exit code {proc.returncode}"
        return False, None, f"query rejected: {detail}"

    return _parse_replay_payload(payload, known_ids)


def _is_valid_reported_answer(answer: list[str], known_ids: frozenset[str]) -> tuple[bool, str | None]:
    if answer != sorted(set(answer)):
        return False, "reported answer is not sorted and unique"
    unknown = [cid for cid in answer if cid not in known_ids]
    if unknown:
        return False, f"reported answer contains unknown customer_id(s): {unknown[:5]}"
    return True, None


def score_results(
    doc: Any,
    *,
    questions_path: Path = DEFAULT_QUESTIONS_PATH,
    oracle_path: Path = DEFAULT_ORACLE_PATH,
    app_root: Path = DEFAULT_APP_ROOT,
    task_script: Path = DEFAULT_TASK_SCRIPT,
    fixture_path: Path = DEFAULT_FIXTURE_PATH,
) -> tuple[int, dict[str, Any]]:
    question_ids = load_question_ids(questions_path)
    present_modes, run_map = validate_results_doc(doc, question_ids)

    if not app_root.exists() or not app_root.is_dir():
        raise ScoreError(f"Missing app root directory: {app_root}")
    if not task_script.exists() or not task_script.is_file():
        raise ScoreError(f"Missing task script: {task_script}")

    fixture_data = load_json_strict(fixture_path, "data/demo.json", MAX_FIXTURE_BYTES)
    known_ids = _extract_known_ids(fixture_data)
    oracle_by_q = load_oracle_answers(oracle_path, fixture_data, question_ids, known_ids)

    by_mode: dict[str, dict[str, int]] = {}
    by_question: list[dict[str, Any]] = []

    for mode in present_modes:
        counts = {
            "correct": 0,
            "total": 0,
            "failed": 0,
            "replayed": 0,
            "firstTryCorrect": 0,
        }
        for qid in question_ids:
            run = run_map[(mode, qid)]
            counts["total"] += 1

            if "error" in run:
                row: dict[str, Any] = {
                    "id": qid,
                    "mode": mode,
                    "error": True,
                    "attempts": None,
                    "reportedValid": False,
                    "replayed": False,
                    "matchesReplay": False,
                    "matchesOracle": False,
                    "correct": False,
                    "firstTryCorrect": False,
                    "reason": "error record",
                }
                counts["failed"] += 1
                by_question.append(row)
                continue

            answer: list[str] = run["answer"]
            sql: str = run["sql"]
            attempts: int = run["attempts"]
            expected = oracle_by_q[qid]

            reported_valid, report_err = _is_valid_reported_answer(answer, known_ids)
            replayed, replayed_answer, replay_err = replay_sql(task_script, app_root, sql, known_ids)
            matches_replay = replayed and reported_valid and replayed_answer == answer
            matches_oracle = reported_valid and answer == expected
            correct = replayed and reported_valid and matches_replay and matches_oracle
            first_try_correct = correct and attempts == 1

            reason: str | None = None
            if not reported_valid:
                reason = report_err
            elif not replayed:
                reason = replay_err
            elif not matches_replay:
                reason = "reported answer does not match SQL replay"
            elif not matches_oracle:
                reason = "answer does not match oracle"

            if replayed:
                counts["replayed"] += 1
            if correct:
                counts["correct"] += 1
            else:
                counts["failed"] += 1
            if first_try_correct:
                counts["firstTryCorrect"] += 1

            row = {
                "id": qid,
                "mode": mode,
                "error": False,
                "attempts": attempts,
                "reportedValid": reported_valid,
                "replayed": replayed,
                "matchesReplay": matches_replay,
                "matchesOracle": matches_oracle,
                "correct": correct,
                "firstTryCorrect": first_try_correct,
            }
            if reason is not None:
                row["reason"] = reason
            by_question.append(row)

        by_mode[mode] = counts

    exit_code = 0 if all(item["correct"] for item in by_question) else 1
    return exit_code, {"byMode": by_mode, "byQuestion": by_question}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("Usage: score.py <results.json>\n")
        return 2
    results_path = Path(args[0])
    try:
        doc = load_json_strict(results_path, str(results_path))
        exit_code, report = score_results(doc)
    except ScoreError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
