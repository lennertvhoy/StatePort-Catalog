# Renewal calendar

See when to give notice on a subscription and what your recurring bills add up to over a year. The calendar keeps currencies separate. You enter each item yourself and never need to connect a bank account.

Use the [StatePort Linux preview](https://github.com/lennertvhoy/StatePort-Catalog/releases/tag/v1.0.0), a local app that lets you review changes before saving them. It runs on 64-bit x86 Linux. You can also use this example directly in a Linux terminal with Git and Python 3.11 or newer. The local actions need no account or extra Python packages.

## Start in StatePort

Open **Catalog**. Under **Renewal calendar**, choose **Review and install**. Check the version and the proposed access, then approve **Create isolated copy**. Open your copy to use its actions.

Choose **Add renewal** and enter the name, price, currency, billing cycle, next billing date and notice period. Use **Check renewals** to see deadlines. For example, a payment due on January 31 with seven days’ notice has a January 24 deadline.

**Advance renewal** records the expected billing date before moving to the next cycle. An old date cannot advance it twice. The app keeps month-end and leap-day dates when possible. **Cancel renewal** marks the entry inactive in your own list. You still need to cancel with the provider. The app sends no reminders or payments.

## Try the same actions in a terminal

Start in a directory where you can create a new folder. Downloading the files requires internet access. Already have a separate copy of the app? Start at the first Python command inside its folder. These commands write directly to `state/data.json` in that copy, without the browser review. Keep your personal copy out of public contributions.

```sh
git clone --branch v1.0.0 --depth 1 https://github.com/lennertvhoy/StatePort-Catalog.git renewal-calendar-example
cd renewal-calendar-example/apps/renewal-calendar
python3 scripts/task.py --root . --action validate --inputs '{}'
python3 scripts/task.py --root . --action check --inputs '{"asOf":"2026-01-20"}'
python3 scripts/task.py --root . --action add-renewal --inputs '{"name":"Cloud Backup","cost":"9.99","currency":"EUR","cadence":"monthly","nextBillingDate":"2026-01-31","noticeDays":"7"}'
python3 scripts/task.py --root . --action add-renewal --inputs '{"name":"Domain Name","cost":"18.00","currency":"USD","cadence":"yearly","nextBillingDate":"2024-02-29","noticeDays":"30"}'
python3 scripts/task.py --root . --action check --inputs '{"asOf":"2026-01-25"}'
python3 scripts/task.py --root . --action advance --inputs '{"name":"Cloud Backup","expectedBillingDate":"2026-01-31"}'
python3 scripts/task.py --root . --action cancel --inputs '{"name":"Cloud Backup","canceledOn":"2026-02-10"}'
```

## Check the app

From that same folder, run the included tests on disposable data.

```sh
python3 -IB -m unittest discover -s tests
```

The [catalog license notice](https://github.com/lennertvhoy/StatePort-Catalog/blob/main/NOTICE) covers this app. Code and fixtures use the GNU Affero General Public License, version 3 or later. Documentation uses Creative Commons Attribution 4.0.
