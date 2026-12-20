#!/usr/bin/env python3
"""Interactive model-driven read-only SQL analyst (pure Python 3.11+ stdlib)."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

MAX_AGENTS_BYTES = 200_000
MAX_QUESTION_BYTES = 32_000
MAX_RESPONSE_BYTES = 1_000_000
SUBPROCESS_TIMEOUT_S = 30
MAX_ATTEMPTS = 2
VALID_CHECK_VERDICTS = frozenset({"not_yet", "passed"})

FENCE_RE = re.compile(r"```([^\n`]*)\r?\n(.*?)```", re.DOTALL)


class AnalystError(Exception):
    """Fatal error requiring clean stderr output and nonzero exit."""


class AttemptError(Exception):
    """Recoverable SQL extraction, execution, or result validation error."""

    def __init__(self, message: str, sql: str | None = None) -> None:
        super().__init__(message)
        self.sql = sql


class SilentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise AnalystError(f"Invalid command arguments: {message}")


def safe_workspace_file(root: Path, *parts: str) -> Path:
    base = root.resolve()
    cand = base.joinpath(*parts)
    if cand.is_symlink():
        raise AnalystError(f"Refusing symlink path: {'/'.join(parts)}")
    resolved = cand.resolve()
    if not resolved.is_relative_to(base):
        raise AnalystError(f"Path escapes workspace: {'/'.join(parts)}")
    return resolved


def read_text_file(path: Path, label: str, max_bytes: int) -> str:
    if not path.exists() or not path.is_file():
        raise AnalystError(f"Missing required file: {label}")
    size = path.stat().st_size
    if size > max_bytes:
        raise AnalystError(f"File too large ({size} bytes): {label}")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AnalystError(f"Failed reading UTF-8 file {label}: {type(exc).__name__}") from exc


def load_question(root: Path, cli_question: str | None) -> str:
    if cli_question is not None:
        encoded_len = len(cli_question.encode("utf-8"))
        if encoded_len > MAX_QUESTION_BYTES:
            raise AnalystError(f"Question too large ({encoded_len} bytes)")
        question = cli_question.strip()
        if not question:
            raise AnalystError("Question must not be empty")
        return question
    q_path = safe_workspace_file(root, "question.txt")
    question = read_text_file(q_path, "question.txt", MAX_QUESTION_BYTES).strip()
    if not question:
        raise AnalystError("question.txt is empty")
    return question


def run_task(task_script: Path, root: Path, action: str, inputs: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
    cmd = [
        sys.executable,
        "-IB",
        str(task_script),
        "--root",
        str(root),
        "--action",
        action,
        "--inputs",
        json.dumps(inputs, ensure_ascii=False, separators=(",", ":")),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AnalystError(f"task.py action '{action}' timed out after {SUBPROCESS_TIMEOUT_S}s") from exc
    except OSError as exc:
        raise AnalystError(f"Failed to execute task.py: {exc}") from exc

    raw_out = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if not raw_out:
        detail = stderr or f"exit code {proc.returncode}"
        raise AnalystError(f"task.py action '{action}' produced no stdout JSON ({detail})")
    try:
        payload = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        raise AnalystError(f"task.py action '{action}' emitted invalid JSON: line {exc.lineno}") from exc
    if not isinstance(payload, dict):
        raise AnalystError(f"task.py action '{action}' emitted non-object JSON")
    return proc.returncode, payload, stderr


def run_preflight(task_script: Path, root: Path) -> tuple[dict[str, Any], frozenset[str]]:
    rc, check_payload, stderr = run_task(task_script, root, "check", {})
    if rc != 0:
        detail = check_payload.get("error") or check_payload.get("summary") or stderr or f"exit {rc}"
        raise AnalystError(f"Preflight check failed: {detail}")
    verdict = check_payload.get("verdict")
    if verdict not in VALID_CHECK_VERDICTS:
        summary = check_payload.get("summary") or f"verdict={verdict!r}"
        findings = check_payload.get("findings")
        extra = f" ({'; '.join(str(f) for f in findings[:5])})" if isinstance(findings, list) and findings else ""
        raise AnalystError(f"Preflight check rejected state: {summary}{extra}")

    rc, id_payload, stderr = run_task(
        task_script,
        root,
        "query",
        {"sql": "SELECT customer_id FROM customers ORDER BY customer_id"},
    )
    if rc != 0:
        detail = id_payload.get("error") or id_payload.get("summary") or stderr or f"exit {rc}"
        raise AnalystError(f"Failed loading valid customer IDs: {detail}")
    if id_payload.get("truncated") is not False:
        raise AnalystError("Customer ID lookup was truncated; cannot validate membership completely")
    cols = id_payload.get("columns")
    rows = id_payload.get("rows")
    if cols != ["customer_id"] or not isinstance(rows, list):
        raise AnalystError("Unexpected schema from customer ID lookup")
    ids: set[str] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 1 or not isinstance(row[0], str):
            raise AnalystError("Invalid customer_id value in dataset")
        ids.add(row[0])
    return check_payload, frozenset(ids)


def build_initial_prompt(agents_md: str, check_payload: dict[str, Any], question: str) -> str:
    check_summary = str(check_payload.get("summary", ""))
    findings = check_payload.get("findings")
    findings_text = (
        "\n".join(f"- {item}" for item in findings)
        if isinstance(findings, list) and findings
        else "- (none)"
    )
    return (
        "You are a read-only SQLite analyst for this application.\n"
        "Write ONE read-only SQLite SELECT or WITH query that answers the user's audience membership question.\n\n"
        "Requirements:\n"
        "- Return EXACTLY ONE column named `customer_id` (use DISTINCT so IDs are unique).\n"
        "- Keep the result untruncated (at most 500 rows) and return only existing customer IDs.\n"
        "- Single statement only. No SQL comments (`--` or `/* */`), no mutations, no PRAGMA/ATTACH/sqlite_master, no recursive CTEs.\n"
        "- Reply with ONLY raw SQL, a single ```sql fenced code block, or JSON {\"sql\":\"...\"}.\n\n"
        f"## Application Manual (AGENTS.md)\n{agents_md.strip()}\n\n"
        f"## Current Check Output\nSummary: {check_summary}\n{findings_text}\n\n"
        f"## User Question\n{question}\n"
    )


def build_repair_prompt(
    agents_md: str,
    check_payload: dict[str, Any],
    question: str,
    feedback: str,
    previous_sql: str | None,
) -> str:
    prev_block = ""
    if previous_sql is not None:
        clipped = previous_sql if len(previous_sql) <= 2000 else previous_sql[:2000] + "..."
        prev_block = f"Previous SQL:\n{clipped}\n\n"
    check_summary = str(check_payload.get("summary", ""))
    findings = check_payload.get("findings")
    findings_text = (
        "\n".join(f"- {item}" for item in findings)
        if isinstance(findings, list) and findings
        else "- (none)"
    )
    return (
        "Your previous query attempt failed validation. Provide ONE corrected read-only SQLite SELECT or WITH query.\n\n"
        f"Error feedback: {feedback}\n\n"
        f"{prev_block}"
        "Requirements:\n"
        "- Return EXACTLY ONE column named `customer_id` (use DISTINCT so IDs are unique).\n"
        "- Keep the result untruncated (at most 500 rows) and return only existing customer IDs.\n"
        "- Single statement only. No SQL comments (`--` or `/* */`), no mutations, no PRAGMA/ATTACH/sqlite_master, no recursive CTEs.\n"
        "- Reply with ONLY raw SQL, a single ```sql fenced code block, or JSON {\"sql\":\"...\"}.\n\n"
        f"## Application Manual (AGENTS.md)\n{agents_md.strip()}\n\n"
        f"## Current Check Output\nSummary: {check_summary}\n{findings_text}\n\n"
        f"## User Question\n{question}\n"
    )


def send_request_and_read_response(prompt: str) -> str:
    req = json.dumps({"stateport": "request", "prompt": prompt}, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(req + "\n")
    sys.stdout.flush()

    line = sys.stdin.readline(MAX_RESPONSE_BYTES + 1)
    if not line:
        raise AnalystError("Unexpected EOF waiting for broker response on stdin")
    if len(line) > MAX_RESPONSE_BYTES:
        raise AnalystError(f"Broker response line exceeds {MAX_RESPONSE_BYTES} bytes")
    raw = line.strip()
    if not raw:
        raise AnalystError("Received empty line instead of broker response JSON")
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AnalystError(f"Malformed broker response JSON: line {exc.lineno}") from exc
    if not isinstance(msg, dict):
        raise AnalystError("Broker response must be a JSON object")
    if msg.get("stateport") != "response":
        raise AnalystError("Broker response missing valid 'stateport': 'response'")
    text = msg.get("text")
    if not isinstance(text, str):
        raise AnalystError("Broker response field 'text' must be a string")
    return text


def _extract_sql_from_json_object(obj: Any) -> str:
    if not isinstance(obj, dict):
        raise AttemptError("JSON response must be an object with a string 'sql' field")
    sql = obj.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise AttemptError("JSON response must contain a non-empty string 'sql' field")
    return sql.strip()


def extract_sql(response_text: str) -> str:
    text = response_text.strip()
    if not text:
        raise AttemptError("Model response was empty; provide a single SQLite SELECT or WITH query.")

    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AttemptError(f"Malformed JSON in model response: line {exc.lineno}") from exc
        return _extract_sql_from_json_object(obj)

    matches = list(FENCE_RE.finditer(text))
    if len(matches) > 1:
        raise AttemptError("Model response contained multiple fenced code blocks; provide exactly one query.")
    if len(matches) == 1:
        lang = matches[0].group(1).strip().lower()
        body = matches[0].group(2).strip()
        if not body:
            raise AttemptError("Fenced code block was empty; provide a single SQLite SELECT or WITH query.")
        if lang == "json" or (lang == "" and body.startswith("{")):
            try:
                obj = json.loads(body)
            except json.JSONDecodeError as exc:
                raise AttemptError(f"Malformed JSON in fenced block: line {exc.lineno}") from exc
            return _extract_sql_from_json_object(obj)
        if lang not in ("", "sql", "sqlite", "sqlite3"):
            raise AttemptError(f"Unsupported fenced block language '{lang}'; use sql or json.")
        return body

    if "```" in text:
        raise AttemptError("Unclosed code fence in model response; provide raw SQL, a complete ```sql block, or JSON {\"sql\":\"...\"}.")

    return text


def execute_and_validate(
    task_script: Path,
    root: Path,
    sql: str,
    existing_ids: frozenset[str],
) -> list[str]:
    rc, payload, stderr = run_task(task_script, root, "query", {"sql": sql})
    if rc != 0:
        err = payload.get("error") or payload.get("summary") or stderr or f"query failed (exit {rc})"
        raise AttemptError(str(err), sql=sql)

    if "truncated" not in payload or not isinstance(payload["truncated"], bool):
        raise AttemptError("Query response missing boolean 'truncated' field.", sql=sql)
    if payload["truncated"]:
        raise AttemptError("Query result was truncated (exceeded row limit); narrow or deduplicate the query.", sql=sql)

    columns = payload.get("columns")
    if not isinstance(columns, list) or len(columns) != 1 or columns[0] != "customer_id":
        raise AttemptError(
            f"Query must return exactly one column named 'customer_id', got {columns!r}.",
            sql=sql,
        )

    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise AttemptError("Query response missing 'rows' list.", sql=sql)
    row_count = payload.get("rowCount")
    if not isinstance(row_count, int) or isinstance(row_count, bool) or row_count != len(rows):
        raise AttemptError("Query response rowCount does not match returned rows.", sql=sql)

    valid_ids: set[str] = set()
    invalid_samples: list[str] = []
    seen_invalid: set[str] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 1:
            raise AttemptError("Query returned an unexpected row shape; expected one value per row.", sql=sql)
        val = row[0]
        if not isinstance(val, str) or val not in existing_ids:
            rendered = repr(val)
            if rendered not in seen_invalid and len(invalid_samples) < 5:
                seen_invalid.add(rendered)
                invalid_samples.append(rendered)
            continue
        valid_ids.add(val)

    if invalid_samples:
        raise AttemptError(
            f"Query returned unknown or non-string customer_id value(s): {', '.join(invalid_samples)}.",
            sql=sql,
        )
    return sorted(valid_ids)


def main(argv: list[str] | None = None) -> int:
    parser = SilentParser(prog="analyst.py")
    parser.add_argument("--question", default=None, help="Audience membership question (defaults to question.txt)")
    try:
        args = parser.parse_args(argv)
        root = Path.cwd().resolve()
        question = load_question(root, args.question)
        agents_path = safe_workspace_file(root, "AGENTS.md")
        agents_md = read_text_file(agents_path, "AGENTS.md", MAX_AGENTS_BYTES)
        task_script = safe_workspace_file(root, "scripts", "task.py")
        if not task_script.exists() or not task_script.is_file():
            raise AnalystError("Missing required file: scripts/task.py")

        check_payload, existing_ids = run_preflight(task_script, root)

        last_err: AttemptError | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if attempt == 1:
                prompt = build_initial_prompt(agents_md, check_payload, question)
            else:
                assert last_err is not None
                prompt = build_repair_prompt(agents_md, check_payload, question, str(last_err), last_err.sql)

            response_text = send_request_and_read_response(prompt)
            try:
                sql = extract_sql(response_text)
                answer = execute_and_validate(task_script, root, sql, existing_ids)
            except AttemptError as exc:
                last_err = exc
                if attempt < MAX_ATTEMPTS:
                    continue
                raise AnalystError(f"Query failed after {attempt} attempt(s): {exc}") from exc

            final = json.dumps(
                {"answer": answer, "sql": sql, "attempts": attempt},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            sys.stdout.write(final + "\n")
            sys.stdout.flush()
            return 0

        raise AnalystError("Exhausted query attempts")
    except AnalystError as exc:
        sys.stderr.write(f"error: {exc}\n")
        sys.stderr.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
