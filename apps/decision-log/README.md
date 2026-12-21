# Decision log

Record technical, product, or personal decisions in plain files. Keep the context, alternatives considered, chosen option, status, and reversal conditions together. When a decision changes later, link the old entry to its replacement without deleting history.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also run this app directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account, no network access, and no extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Decision log**, choose **Review and install**. Check the version and proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Use **Add decision** to record a choice with its context, alternatives, chosen option, status (`proposed`, `accepted`, `superseded`, or `reverted`), and conditions that would trigger a reversal. Use **Supersede decision** with the old decision ID to record a replacement decision. The old entry stays in the log with its status set to `superseded` and a link to the new ID.

Use **Check decision log** to see status counts and summaries without changing files. Use **Render Markdown log** to generate a readable Markdown log inside JSON.

## Try the same actions in a terminal

Start in a directory where you can create a new folder. Downloading the files requires internet access. If you already have a separate copy of the app, start at the first Python command inside its folder. These commands write directly to `state/data.json` in that copy, without browser review.

```sh
git clone --depth 1 https://github.com/lennertvhoy/StatePort-Catalog.git decision-log-example
cd decision-log-example/apps/decision-log

# Check the current log (returns verdict "not_yet" when empty)
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure (exits nonzero if invalid; empty state is valid)
python3 scripts/task.py --root . --action validate --inputs '{}'

# Add a decision (example data)
python3 scripts/task.py --root . --action add-decision --inputs '{
  "title": "Store local index in SQLite",
  "context": "Need fast prefix search across 5,000 markdown notes without extra services.",
  "alternatives": "Plain JSON scan, embedded full-text library",
  "chosenOption": "SQLite with FTS5",
  "status": "accepted",
  "reversalConditions": "Revisit if write concurrency exceeds one local process.",
  "decidedBy": "project maintainer",
  "decidedOn": "2026-12-21"
}'

# Replace that decision with a new entry (use the ID printed above)
python3 scripts/task.py --root . --action supersede-decision --inputs '{
  "oldDecisionId": "dec-000000000000",
  "title": "Store local index in plain JSON files",
  "context": "The note count stayed small and readers prefer zero binary files.",
  "alternatives": "Keep SQLite FTS5, use CSV",
  "chosenOption": "Plain JSON index file",
  "status": "accepted",
  "reversalConditions": "Switch back to SQLite if search takes over 200 ms.",
  "reason": "Easier to inspect and diff in version control.",
  "decidedBy": "project maintainer",
  "decidedOn": "2026-12-22"
}'

# Render the full decision log as Markdown inside JSON (does not write files)
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable copies of the app.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
