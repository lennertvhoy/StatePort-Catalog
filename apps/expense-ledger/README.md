# Expense ledger

Track local expenses and reimbursements in one structured file. Amounts are stored as integer minor units (for example `1250` for `12.50 EUR`) so totals never drift due to floating-point rounding. Different currencies such as `EUR`, `USD`, and `GBP` are totaled separately and never added together.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also use this app directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account, network access, or extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Expense ledger**, choose **Review and install**. Check the version and proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Start with **Add expense**. Enter a date, description, category, positive integer amount in minor units, three-letter currency code, reimbursement status (`personal`, `pending`, or `reimbursed`), and whether you have a receipt attached. Use **Mark reimbursed** with an entry ID when a pending expense is paid back.

Use **Check ledger** to review totals per currency and category, missing receipts, and pending reimbursements. Use **Render Markdown summary** to produce a readable ledger report without modifying files.

## Try the same actions in a terminal

Start in a folder containing a copy of `apps/expense-ledger`. These commands write directly to `state/data.json` in that copy, without browser review. Keep your personal ledger out of public contributions.

```sh
cd apps/expense-ledger

# Check the current ledger (returns verdict "not_yet" on an empty state)
python3 scripts/task.py --root . --action check --inputs '{}'

# Verify state/data.json structure (exits nonzero if invalid; empty state is valid)
python3 scripts/task.py --root . --action validate --inputs '{}'

# Add a pending EUR expense with a receipt attached (1250 minor units = 12.50 EUR)
python3 scripts/task.py --root . --action add-expense --inputs '{
  "date": "2026-12-01",
  "description": "Train ticket to workshop",
  "category": "travel",
  "amountMinor": 1250,
  "currency": "EUR",
  "reimbursementStatus": "pending",
  "receiptAttached": true,
  "note": "Return fare"
}'

# Add a USD expense without a receipt (3900 minor units = 39.00 USD)
python3 scripts/task.py --root . --action add-expense --inputs '{
  "date": "2026-12-02",
  "description": "Cloud sandbox credits",
  "category": "software",
  "amountMinor": 3900,
  "currency": "USD",
  "reimbursementStatus": "personal",
  "receiptAttached": false
}'

# Mark a pending expense as reimbursed (replace the ID with the one returned above)
python3 scripts/task.py --root . --action mark-reimbursed --inputs '{
  "expenseId": "exp-000000000000",
  "note": "Paid in December run"
}'

# Render a Markdown summary inside JSON (does not write any file)
python3 scripts/task.py --root . --action brief --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable data.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
