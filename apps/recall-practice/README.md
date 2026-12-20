# Recall practice

Make study cards and decide which question to review next. Try answering from memory before revealing the answer. Each rating sets a new review date and stays in your local history.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also use this example directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account or extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Recall practice**, choose **Review and install**. Check the version and the proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Choose **Add card** and enter a question and answer. **Check next due card** shows the next question without revealing its answer. Say your answer first, then use **Reveal answer** with the card number, such as `c-0001`. Choose **Grade card** once for that date. Your rating records how the attempt felt. It does not certify mastery.

### When the card comes back

The table uses `d` for the previous interval in days. Intervals stop increasing at 365 days.

| Rating | First review (interval 0) | Later reviews (current interval `d`) |
| :--- | :--- | :--- |
| `again` | 1 day | 1 day |
| `hard` | 2 days | `d + 1` days |
| `good` | 3 days | `max(d + 2, d * 2)` days |
| `easy` | 5 days | `max(d + 3, d * 3)` days |

## Try the same actions in a terminal

Start in a directory where you can create a new folder. Downloading the files requires internet access. Already have a separate copy of the app? Start at the first Python command inside its folder. These commands write directly to `state/data.json` in that copy, without the browser review. Keep your personal copy out of public contributions.

```sh
git clone --branch v1.0.0 --depth 1 https://github.com/lennertvhoy/StatePort-Catalog.git recall-practice-example
cd recall-practice-example/apps/recall-practice
# 1. Validate the initial empty state
python3 scripts/task.py --root . --action validate --inputs '{}'

# 2. Check an empty queue (returns verdict "not_yet")
python3 scripts/task.py --root . --action check --inputs '{"date":"2026-03-01"}'

# 3. Add a card with an optional hint
python3 scripts/task.py --root . --action add-card --inputs '{"question":"Which web status code means a page was not found?","answer":"404","hint":"Three-digit 4xx client error","date":"2026-03-01"}'

# 4. Check the next due card (shows question and hint, never the answer)
python3 scripts/task.py --root . --action check --inputs '{"date":"2026-03-01"}'

# 5. Reveal the answer (read-only)
python3 scripts/task.py --root . --action reveal --inputs '{"cardId":"c-0001"}'

# 6. Grade the card after recalling it
python3 scripts/task.py --root . --action grade --inputs '{"cardId":"c-0001","rating":"good","date":"2026-03-01"}'

# 7. Validate the updated state
python3 scripts/task.py --root . --action validate --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable data.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
