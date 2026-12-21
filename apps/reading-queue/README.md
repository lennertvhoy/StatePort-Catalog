# Reading queue

Track articles, papers, books, and videos you plan to read or watch. Keep a priority, current status, source link, key takeaways, and follow-up action for each item without losing status history.

This app runs locally with Python 3.11 or newer. It uses only the Python standard library, requires no account, and makes no network requests.

## Actions

- **Check reading queue** (`check`): Counts items by status and priority and lists the top unfinished items. Does not change state.
- **Add reading item** (`add-item`): Adds an article, paper, book, or video with priority (`high`, `normal`, or `low`), optional source link, and optional notes. Returns an item ID.
- **Update item status** (`update-status`): Appends a status update (`queued`, `reading`, `finished`, or `dropped`) with optional key takeaways and follow-up action. Prior updates are preserved.
- **Render Markdown reading list** (`brief`): Returns the full reading list as Markdown inside a JSON object without writing extra files.
- **Validate state** (`validate`): Verifies the structure of `state/data.json`. Exits nonzero if invalid; an empty state is valid.

## Try the actions in a terminal

Start inside a separate copy of `apps/reading-queue/`. These commands write directly to `state/data.json` in that copy.

```sh
# Check an empty queue (returns verdict "not_yet")
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure
python3 scripts/task.py --root . --action validate --inputs '{}'

# Add an item (copy the returned "id" for the next command)
python3 scripts/task.py --root . --action add-item --inputs '{
  "title": "Designing Data-Intensive Applications",
  "mediaType": "book",
  "priority": "high",
  "sourceLink": "https://example.org/ddia",
  "notes": "Focus on replication chapters."
}'

# Update status using the item ID returned above
python3 scripts/task.py --root . --action update-status --inputs '{
  "itemId": "item-000000000000",
  "status": "reading",
  "takeaways": "Write-ahead logs simplify recovery.",
  "followUp": "Compare with our current storage format."
}'

# Render a Markdown reading list inside JSON
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From the same folder, run the included unit tests on disposable copies:

```sh
python3 -IB -m unittest discover -s tests
```

Entries are self-reported. The app never opens or verifies source links.
