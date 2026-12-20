# Project handoff

Pick up unfinished work with a colleague or another coding agent. Keep the last version you checked, your next action and open decisions together. Export a short project brief without sharing a conversation.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also use this example directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account or extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Project handoff**, choose **Review and install**. Check the version and the proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Start with **Save progress snapshot**. Record a revision you checked and one action someone else can carry out. Include the checks you ran, failures and remaining questions. Use **Log pending decision** when you need someone’s choice. Use the same key with **Record human decision** to preserve the choice and the reason.

**Render Markdown brief** produces text you can read or copy into a new session. Entries are self-reported. The app never inspects your repository or runs your tests. Keep evidence for each check with the project.

## Try the same actions in a terminal

Start in a directory where you can create a new folder. Downloading the files requires internet access. Already have a separate copy of the app? Start at the first Python command inside its folder. These commands write directly to `state/data.json` in that copy, without the browser review. Keep your personal copy out of public contributions.

```sh
git clone --branch v1.0.0 --depth 1 https://github.com/lennertvhoy/StatePort-Catalog.git handoff-book-example
cd handoff-book-example/apps/handoff-book
# Check the current handoff (returns verdict "not_yet" on an empty state)
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure (exits nonzero if invalid; empty state is valid)
python3 scripts/task.py --root . --action validate --inputs '{}'

# Save a progress snapshot (invented example data)
python3 scripts/task.py --root . --action save-progress --inputs '{
  "projectName": "Lantern Notes",
  "projectAim": "Offline markdown note indexer with predictable search ranking.",
  "lastVerifiedRevision": "rev-042",
  "checksRun": "unit tests for tokenizer",
  "checkOutcome": "mixed",
  "failingOrUnknown": "Stemming for hyphenated words is still unverified.",
  "nextAction": "Add a failing test for hyphenated words and fix the splitter."
}'

# Log a pending decision that needs human input
python3 scripts/task.py --root . --action open-decision --inputs '{
  "decisionKey": "index-format",
  "question": "Keep the index in A database or a plain file?",
  "options": "SQLite full-text search or a plain file",
  "impact": "Blocks writing the persistence layer."
}'

# Record the human choice and reason (prior pending entry is preserved)
python3 scripts/task.py --root . --action record-decision --inputs '{
  "decisionKey": "index-format",
  "chosenOption": "SQLite full-text search",
  "reason": "Handles prefix queries without loading the full index into memory.",
  "decidedBy": "lead maintainer"
}'

# Render a Markdown brief inside JSON (does not write any file)
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable data.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
