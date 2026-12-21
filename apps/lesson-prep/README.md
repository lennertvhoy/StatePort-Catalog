# Lesson prep

Plan one lesson or workshop in plain files. Keep the learning objective, target duration, ordered timed blocks, required materials, demo check status, and post-class reflection together.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also run this app directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account, no network access, and no extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Lesson prep**, choose **Review and install**. Check the version and proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Start with **Set lesson details** to enter the title, learning objective, target duration in minutes, materials list, materials readiness (`not_ready` or `ready`), and demo status (`not_checked`, `verified`, or `not_needed`). Add timed segments with **Add timed block**. Run **Check lesson readiness** to confirm the blocks fit the target duration and that materials and demos are ready. After teaching, capture what worked and what to adjust with **Record post-class reflection**.

Use **Render Markdown lesson sheet** to produce a readable lesson sheet inside JSON without modifying files.

## Try the same actions in a terminal

Start in a directory where you can create a new folder. Downloading the files requires internet access. If you already have a separate copy of the app, start at the first Python command inside its folder. These commands write directly to `state/data.json` in that copy, without browser review.

```sh
git clone --depth 1 https://github.com/lennertvhoy/StatePort-Catalog.git lesson-prep-example
cd lesson-prep-example/apps/lesson-prep

# Check lesson readiness (returns verdict "not_yet" when empty)
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure (exits nonzero if invalid; empty state is valid)
python3 scripts/task.py --root . --action validate --inputs '{}'

# Set lesson details (example data)
python3 scripts/task.py --root . --action set-lesson --inputs '{
  "title": "Introduction to version control",
  "objective": "Participants can stage, commit, and inspect changes in a local repository.",
  "targetMinutes": 60,
  "materials": "Slides PDF, starter exercise folder",
  "materialsStatus": "ready",
  "demoStatus": "verified"
}'

# Add ordered timed blocks
python3 scripts/task.py --root . --action add-block --inputs '{
  "title": "Welcome and goals",
  "minutes": 10,
  "activity": "Short overview and check-in",
  "order": 1
}'
python3 scripts/task.py --root . --action add-block --inputs '{
  "title": "Hands-on commit lab",
  "minutes": 40,
  "activity": "Guided exercise in pairs",
  "notes": "Keep backup repository ready for participants who fall behind.",
  "order": 2
}'
python3 scripts/task.py --root . --action add-block --inputs '{
  "title": "Wrap-up and questions",
  "minutes": 10,
  "order": 3
}'

# Record a post-class reflection
python3 scripts/task.py --root . --action record-reflection --inputs '{
  "summary": "Group finished the first commit exercise five minutes early.",
  "whatWorked": "Pair work kept everyone moving during setup.",
  "whatToChange": "Add one short diff reading prompt for fast pairs.",
  "actualMinutes": 58,
  "recordedOn": "2026-12-21"
}'

# Render the lesson sheet as Markdown inside JSON (does not write files)
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable copies of the app.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
