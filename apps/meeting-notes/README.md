# Meeting notes

Capture structured meeting notes with date, topic, attendees (names or roles only), key notes, explicit decisions, and dated action items. Keep open follow-ups ordered by due date without digging through chat threads.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also use this app directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account, network access, or extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Meeting notes**, choose **Review and install**. Check the version and proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Start with **Record meeting**. Enter a date, topic, and optional attendees, key notes (one per line), decisions (one per line), and action items (one per line using `task | owner | YYYY-MM-DD`, where owner and due date are optional). Use **Complete action item** with an action item ID when a task is finished.

Use **Check open actions** to list open items ordered by due date. Use **Render Markdown recap** to produce a readable meeting recap without modifying files.

## Try the same actions in a terminal

Start in a folder containing a copy of `apps/meeting-notes`. These commands write directly to `state/data.json` in that copy, without browser review. Keep private meeting notes out of public contributions.

```sh
cd apps/meeting-notes

# Check open action items (returns verdict "not_yet" on an empty state)
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure (exits nonzero if invalid; empty state is valid)
python3 scripts/task.py --root . --action validate --inputs '{}'

# Record a meeting (invented example data)
python3 scripts/task.py --root . --action record-meeting --inputs '{
  "date": "2026-12-01",
  "topic": "Release checklist review",
  "attendees": "Sam (maintainer), Priya (tester)",
  "keyNotes": "Installer smoke test passed on fresh VM.\nRelease notes draft is ready.",
  "decisions": "Ship version 1.0.0 after final docs check.",
  "actionItems": "Verify download checksums | Priya | 2026-12-03\nPublish release notes | Sam | 2026-12-05"
}'

# Mark an action item as done (replace the ID with one returned above)
python3 scripts/task.py --root . --action complete-action --inputs '{
  "actionId": "act-000000000000"
}'

# Render a Markdown recap inside JSON (does not write any file)
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable data.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
