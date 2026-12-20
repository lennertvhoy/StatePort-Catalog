# Audience lab

Explore a customer database with 24 invented people. Find who qualified for an offer on a given date, why others were excluded and what changed since your last selection. The app builds a SQLite database in memory from five tables. It sends no messages.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also use this example directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account or extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Audience lab**, choose **Review and install**. Check the version and the proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Try **Query demo database** with this read-only query in SQL, the language used to ask the database questions.

```sql
SELECT region, COUNT(*) AS people FROM customers GROUP BY region ORDER BY region
```

Then use **Save segment snapshot** twice. Set the name to `email-100`, choose `email`, all regions and 10000 cents. Use March 31 and then June 30, 2026. Compare the added and removed people in the saved results. Keep the name unchanged for the second snapshot.

The calculation uses paid orders and their refunds through the selected date. For each channel, the latest contact choice wins. A higher event number breaks ties on the same day. A missing choice excludes that person. The example uses fictional data and supplies no legal determination about contacting a real person.

**Ask a question in your own words.** In the Linux preview, open **Workspace workers** in Catalog. Its optional analyst uses your signed-in Gemini account to write a query against a fresh copy of the demo. Check the returned query before relying on its answer. The [eight-question benchmark](https://github.com/lennertvhoy/StatePort-Catalog/tree/main/benchmarks/audience) describes how to score a run.

## Database tables (`data/demo.json`)

All dates are `YYYY-MM-DD` in 2026 (through `2026-06-30`) and all money values are integer cents.

- `customers(customer_id, region, joined_on)` — 24 synthetic customers across `north`, `south`, and `west`.
- `orders(order_id, customer_id, ordered_on, status, total_cents)` — `paid`, `cancelled`, and `pending` orders.
- `refunds(order_id, refunded_on, amount_cents)` — full and partial refunds (including multiple refunds on one order).
- `consent(event_id, customer_id, channel, changed_on, allowed)` — `email` and `sms` changes, missing records, opt-outs, re-opt-ins, and same-day ties resolved by highest `event_id`.
- `events(event_id, customer_id, occurred_on, kind)` — activity records such as `view`, `cart`, `purchase`, `support`, and `unsubscribe`.

## Try the same actions in a terminal

Start in a directory where you can create a new folder. Downloading the files requires internet access. Already have a separate copy of the app? Start at the first Python command inside its folder. These commands write directly to `state/data.json` in that copy, without the browser review. Keep your personal copy out of public contributions.

```sh
git clone --branch v1.0.0 --depth 1 https://github.com/lennertvhoy/StatePort-Catalog.git audience-lab-example
cd audience-lab-example/apps/audience-lab
# 1. Inspect synthetic coverage and saved state (read-only)
python3 scripts/task.py --root . --action check --inputs '{}'

# 2. Run a read-only SQL query (net spend for paid orders through 2026-06-30)
python3 scripts/task.py --root . --action query --inputs '{"sql":"WITH r AS (SELECT order_id, SUM(amount_cents) AS amt FROM refunds WHERE refunded_on <= '\''2026-06-30'\'' GROUP BY order_id) SELECT o.customer_id, SUM(o.total_cents - COALESCE(r.amt, 0)) AS net_cents FROM orders o LEFT JOIN r ON r.order_id = o.order_id WHERE o.status = '\''paid'\'' AND o.ordered_on <= '\''2026-06-30'\'' GROUP BY o.customer_id ORDER BY net_cents DESC LIMIT 5"}'

# 3. Inspect same-day consent ties
python3 scripts/task.py --root . --action query --inputs '{"sql":"SELECT customer_id, channel, changed_on, COUNT(*) AS rows_on_day, GROUP_CONCAT(event_id || '\'':'\'' || allowed) AS changes FROM consent GROUP BY customer_id, channel, changed_on HAVING COUNT(*) > 1"}'

# 4. Save an eligible synthetic segment snapshot (writes state/data.json)
python3 scripts/task.py --root . --action save-segment --inputs '{"name":"email-100","asOf":"2026-03-31","channel":"email","region":"all","minimumCents":"10000"}'

# 5. Update the same segment for a later date to record added/removed members
python3 scripts/task.py --root . --action save-segment --inputs '{"name":"email-100","asOf":"2026-06-30","channel":"email","region":"all","minimumCents":"10000"}'

# 6. Validate schema integrity and verify zero snapshot drift
python3 scripts/task.py --root . --action validate --inputs '{}'
```

## Check the app

From that same folder, run the included tests on disposable data.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
