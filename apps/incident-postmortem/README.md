# Incident postmortem

Document an outage, bug, or broken setup with its severity, summary, chronological timeline, root cause, user impact, and prevention actions. Keep open and completed actions together without deleting earlier records.

This app runs locally with Python 3.11 or newer. It uses only the Python standard library, requires no account, and makes no network requests.

## Actions

- **Check postmortem** (`check`): Flags a missing root cause or open prevention actions without changing state. Returns `passed` once a summary, root cause, and no open actions remain.
- **Set incident summary** (`set-summary`): Records or updates the title, severity (`low`, `medium`, `high`, or `critical`), summary, root cause, and user impact. Existing root cause and impact values stay intact when omitted.
- **Add timeline event** (`add-event`): Appends a timestamped event and optional actor to the timeline. Reports sort events by timestamp.
- **Add prevention action** (`add-action`): Appends an open prevention action identified by `actionKey`.
- **Close prevention action** (`close-action`): Marks an existing prevention action done with a resolution while preserving the original open record.
- **Render Markdown postmortem** (`brief`): Returns the full postmortem report as Markdown inside a JSON object without writing extra files.
- **Validate state** (`validate`): Verifies the structure of `state/data.json`. Exits nonzero if invalid; an empty state is valid.

## Try the actions in a terminal

Start inside a separate copy of `apps/incident-postmortem/`. These commands write directly to `state/data.json` in that copy.

```sh
# Check an empty postmortem (returns verdict "not_yet")
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure
python3 scripts/task.py --root . --action validate --inputs '{}'

# Record the incident summary
python3 scripts/task.py --root . --action set-summary --inputs '{
  "title": "API timeout during peak traffic",
  "severity": "high",
  "summary": "Requests timed out for 18 minutes after a config reload.",
  "rootCause": "Connection pool max size was halved in the reload template.",
  "impact": "Roughly 12 percent of checkout requests failed."
}'

# Add timeline events (sorted by timestamp when rendered)
python3 scripts/task.py --root . --action add-event --inputs '{
  "timestamp": "2026-05-01T14:05Z",
  "description": "Error rate alert fired.",
  "actor": "monitor"
}'

# Add and close a prevention action
python3 scripts/task.py --root . --action add-action --inputs '{
  "actionKey": "pool-alert",
  "description": "Add alert when connection pool wait exceeds 200ms.",
  "owner": "platform"
}'

python3 scripts/task.py --root . --action close-action --inputs '{
  "actionKey": "pool-alert",
  "resolution": "Alert rule deployed and tested in staging.",
  "closedBy": "platform-lead"
}'

# Render the Markdown postmortem report inside JSON
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From the same folder, run the included unit tests on disposable copies:

```sh
python3 -IB -m unittest discover -s tests
```

Entries are self-reported. The app does not inspect live systems or verify timestamps.
