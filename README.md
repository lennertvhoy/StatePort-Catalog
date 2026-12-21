# StatePort Catalog

Run ten small apps locally, inspect their source and suggest changes. The apps work without an account or a model. Use Python 3.11 or newer and Git on Linux for the terminal examples. To use the browser interface, get [StatePort 0.1.0-alpha.32](https://lennertvhoy.github.io/StatePort-Site/download/) for Linux x86-64 or Windows 11 x64 with Windows Subsystem for Linux 2 (WSL2) and Ubuntu 24.04.

## Downloads

- [Catalog releases](https://github.com/lennertvhoy/StatePort-Catalog/releases) include an individual ZIP and Git bundle for each starter in `v1.0.0` (`audience-lab.zip`, `handoff-book.zip`, `recall-practice.zip`, `renewal-calendar.zip`). Use the included `SHA256SUMS` to check your download. The six newer starters (`decision-log`, `expense-ledger`, `incident-postmortem`, `lesson-prep`, `meeting-notes`, `reading-queue`) live on `main`.
- [StatePort releases](https://github.com/lennertvhoy/StatePort-Site/releases) provide the unified StatePort application across Linux x86-64, Windows 11 x64 with WSL2 Ubuntu 24.04, the source bundle, and the container/Quadlet installer route. Current published unsigned prerelease: `0.1.0-alpha.32` (prebuilt web assets embedded; zero Node.js/npm required; verify exact package status and checksums on the [StatePort downloads page](https://lennertvhoy.github.io/StatePort-Site/download/)). Start with sample data. Hardware minimums have not been established.

Read [how to contribute](CONTRIBUTING.md) and [how to report a security problem](SECURITY.md). Use [StatePort-Site issues](https://github.com/lennertvhoy/StatePort-Site/issues) for ordinary bugs and questions.

## What StatePort 0.1.0-alpha.32 provides with these starters

When used inside StatePort 0.1.0-alpha.32, these starters support read-only checks and reviewed writes before state changes are saved, versioned goals, receipt search with pagination, exact work review and recheck, recovery, and state-only transfer to an independently approved fresh matching starter. Optional background jobs can run on the host or inside rootless Podman containers using requested CPU and memory budgets. Worker containers exit when finished.

When run directly from a terminal with `scripts/task.py`, write actions update `state/data.json` in your working copy immediately without the browser review step. Always run terminal experiments inside a separate copy rather than a checkout you plan to submit back.

## Included starter apps

All ten apps are registered in [catalog.json](catalog.json) at version `1.0.0`, declare `networkPolicy` as `disabled`, restrict `mutationPolicy` to `none` or `propose_only`, and exclude `credentials` in `contextPolicy`. Shipped `state/data.json` files stay empty.

| Starter ID | Name | Category | Actions | What it produces |
| :--- | :--- | :--- | :--- | :--- |
| `audience-lab` | Audience lab | Data | `check`, `query`, `save-segment` | Queries an in-memory SQLite database built from 24 fictional customers, orders, refunds, consent changes, and events in `data/demo.json`. Saves segment snapshots with exclusion reasons and history of added or removed IDs. |
| `decision-log` | Decision log | Projects | `check`, `add-decision`, `supersede-decision`, `brief` | Records choices with context, alternatives, status, and reversal conditions while linking superseded decisions to replacements without deleting history. |
| `expense-ledger` | Expense ledger | Planning | `check`, `add-expense`, `mark-reimbursed`, `brief` | Tracks expenses using integer minor units (no floats), separate totals per currency and category, missing-receipt warnings, and reimbursement state. |
| `handoff-book` | Project handoff | Projects | `check`, `save-progress`, `open-decision`, `record-decision`, `brief` | Records self-reported project status, the last checked revision, pending decisions, recorded human choices with reasons, and a Markdown brief returned inside JSON. |
| `incident-postmortem` | Incident postmortem | Operations | `check`, `set-summary`, `add-event`, `add-action`, `close-action`, `brief` | Documents outages or broken setups with severity, chronological timeline events, root cause, impact, and tracked prevention actions. |
| `lesson-prep` | Lesson prep | Teaching | `check`, `set-lesson`, `add-block`, `record-reflection`, `brief` | Plans one lesson or workshop with objective, timed blocks checked against target duration, materials, demo readiness, and post-class reflection. |
| `meeting-notes` | Meeting notes | Projects | `check`, `record-meeting`, `complete-action`, `brief` | Captures meeting notes with attendees, key points, explicit decisions, and dated action items ordered by due date. |
| `reading-queue` | Reading queue | Learning | `check`, `add-item`, `update-status`, `brief` | Tracks articles, papers, books, and videos with priority, status history, source links, takeaways, and follow-up actions. |
| `recall-practice` | Recall practice | Learning | `check`, `add-card`, `reveal`, `grade` | Manages question-and-answer study cards, shows the next due question without revealing its answer, and schedules the next interval from explicit self-ratings (`again`, `hard`, `good`, `easy`). |
| `renewal-calendar` | Renewal calendar | Planning | `check`, `add-renewal`, `advance`, `cancel` | Tracks subscriptions, cancellation notice deadlines, cycle advances that keep month-end and leap-day anchors where possible, inactive canceled entries, and annual totals grouped by currency. |

Each starter also supports the read-only `validate` action via `scripts/task.py`. No starter connects to a bank, email provider, messaging service, or external database. See each app's `README.md` under `apps/<starter-id>/README.md`.

## Prerequisites

- Git, required to clone the repository and to run deterministic bundle generation in [tools/build.py](tools/build.py).
- Python 3.11 or newer. Zero third-party Python packages are required.
- Optional rootless Podman on Linux, needed only if you select `container` mode in [runner/cli.py](runner/cli.py) with a locally available digest-pinned image.

## Quickstart from a fresh checkout

Clone the repository and enter the directory. To work from a fixed release, add `--branch v1.0.0 --depth 1` after `git clone`.

```sh
git clone https://github.com/lennertvhoy/StatePort-Catalog.git
cd StatePort-Catalog
python3 -IB -c 'import sys; assert sys.version_info >= (3, 11), sys.version'
python3 -IB tools/validate.py
```

Copy a starter out of the checkout before trying write actions, so the repository working tree stays clean.

```sh
WORK_DIR=$(mktemp -d)
cp -R apps/renewal-calendar "$WORK_DIR/renewal-calendar"
cd "$WORK_DIR/renewal-calendar"
python3 -IB scripts/task.py --root . --action validate --inputs '{}'
python3 -IB scripts/task.py --root . --action check --inputs '{"asOf":"2026-01-20"}'
python3 -IB scripts/task.py --root . --action add-renewal --inputs '{"name":"Cloud Backup","cost":"9.99","currency":"EUR","cadence":"monthly","nextBillingDate":"2026-01-31","noticeDays":"7"}'
python3 -IB scripts/task.py --root . --action check --inputs '{"asOf":"2026-01-25"}'
```

## Four terminal workflows

Use a disposable copy of each starter inside `$WORK_DIR` when testing writes. The read-only commands can also run directly inside `apps/<id>`.

### Audience lab (`audience-lab`)

```sh
cp -R apps/audience-lab "$WORK_DIR/audience-lab"
python3 -IB "$WORK_DIR/audience-lab/scripts/task.py" --root "$WORK_DIR/audience-lab" --action check --inputs '{}'
python3 -IB "$WORK_DIR/audience-lab/scripts/task.py" --root "$WORK_DIR/audience-lab" --action query --inputs '{"sql":"SELECT region, COUNT(*) AS people FROM customers GROUP BY region ORDER BY region"}'
python3 -IB "$WORK_DIR/audience-lab/scripts/task.py" --root "$WORK_DIR/audience-lab" --action save-segment --inputs '{"name":"email-100","asOf":"2026-03-31","channel":"email","region":"all","minimumCents":"10000"}'
python3 -IB "$WORK_DIR/audience-lab/scripts/task.py" --root "$WORK_DIR/audience-lab" --action save-segment --inputs '{"name":"email-100","asOf":"2026-06-30","channel":"email","region":"all","minimumCents":"10000"}'
python3 -IB "$WORK_DIR/audience-lab/scripts/task.py" --root "$WORK_DIR/audience-lab" --action validate --inputs '{}'
```

The synthetic fixture represents invented people only and gives no legal advice on contacting real customers. For the optional read-only SQL analyst and its eight-question scoring harness, see [benchmarks/audience/questions.json](benchmarks/audience/questions.json) and `benchmarks/audience/score.py`.

### Project handoff (`handoff-book`)

```sh
cp -R apps/handoff-book "$WORK_DIR/handoff-book"
python3 -IB "$WORK_DIR/handoff-book/scripts/task.py" --root "$WORK_DIR/handoff-book" --action check --inputs '{}'
python3 -IB "$WORK_DIR/handoff-book/scripts/task.py" --root "$WORK_DIR/handoff-book" --action save-progress --inputs '{"projectName":"Lantern Notes","projectAim":"Offline markdown note indexer.","lastVerifiedRevision":"rev-042","checksRun":"unit tests for tokenizer","checkOutcome":"mixed","failingOrUnknown":"Hyphenated words are unverified.","nextAction":"Add a failing test for hyphenated words."}'
python3 -IB "$WORK_DIR/handoff-book/scripts/task.py" --root "$WORK_DIR/handoff-book" --action open-decision --inputs '{"decisionKey":"index-format","question":"Keep the index in SQLite or a plain file?","options":"SQLite full-text search or plain file","impact":"Blocks persistence."}'
python3 -IB "$WORK_DIR/handoff-book/scripts/task.py" --root "$WORK_DIR/handoff-book" --action record-decision --inputs '{"decisionKey":"index-format","chosenOption":"SQLite full-text search","reason":"Supports prefix queries without loading everything.","decidedBy":"maintainer"}'
python3 -IB "$WORK_DIR/handoff-book/scripts/task.py" --root "$WORK_DIR/handoff-book" --action brief --inputs '{}'
```

Entries are self-reported. The app does not inspect your Git repository or run your tests.

### Recall practice (`recall-practice`)

```sh
cp -R apps/recall-practice "$WORK_DIR/recall-practice"
python3 -IB "$WORK_DIR/recall-practice/scripts/task.py" --root "$WORK_DIR/recall-practice" --action add-card --inputs '{"question":"Which HTTP status code means not found?","answer":"404","hint":"Three-digit 4xx client error","date":"2026-03-01"}'
python3 -IB "$WORK_DIR/recall-practice/scripts/task.py" --root "$WORK_DIR/recall-practice" --action check --inputs '{"date":"2026-03-01"}'
python3 -IB "$WORK_DIR/recall-practice/scripts/task.py" --root "$WORK_DIR/recall-practice" --action reveal --inputs '{"cardId":"c-0001"}'
python3 -IB "$WORK_DIR/recall-practice/scripts/task.py" --root "$WORK_DIR/recall-practice" --action grade --inputs '{"cardId":"c-0001","rating":"good","date":"2026-03-01"}'
python3 -IB "$WORK_DIR/recall-practice/scripts/task.py" --root "$WORK_DIR/recall-practice" --action validate --inputs '{}'
```

Ratings record how an attempt felt. They do not certify mastery.

### Renewal calendar (`renewal-calendar`)

Use the commands shown in the quickstart, then run `advance` or `cancel` inside `$WORK_DIR/renewal-calendar`.

```sh
python3 -IB "$WORK_DIR/renewal-calendar/scripts/task.py" --root "$WORK_DIR/renewal-calendar" --action advance --inputs '{"name":"Cloud Backup","expectedBillingDate":"2026-01-31"}'
python3 -IB "$WORK_DIR/renewal-calendar/scripts/task.py" --root "$WORK_DIR/renewal-calendar" --action cancel --inputs '{"name":"Cloud Backup","canceledOn":"2026-02-10"}'
python3 -IB "$WORK_DIR/renewal-calendar/scripts/task.py" --root "$WORK_DIR/renewal-calendar" --action validate --inputs '{}'
```

Canceling marks the entry inactive in your local list only. You still have to cancel with the provider.

## Optional local worker runner

[runner/cli.py](runner/cli.py) schedules a command across one or more distinct workspace directories on Linux, respecting requested CPU cores, memory per worker, and memory kept free for the host.

- **Defaults** are `mode` set to `host`, `cpu` set to `1.0`, `memoryMiB` set to `256`, `reserveMiB` set to `1024`, and `network` set to `none`.
- **Host mode** runs the command directly inside each workspace with no container isolation.
- **Container mode** runs rootless Podman with `--rm`, `--pull=never`, a read-only root filesystem, a temporary writable `/tmp`, dropped Linux capabilities, `no-new-privileges`, `keep-id` user mapping, a single writable `/work` bind mount, and no forwarded host environment variables. You must supply a digest-pinned image already present locally.
- **State and receipts** are stored privately (`0700` directory, `0600` files) under `STATEPORT_WORKERS_HOME`, or `$XDG_STATE_HOME/stateport/workers`, or `~/.local/state/stateport/workers`.
- **Model bridge** accepts `--broker` with a JSON argv array pointing to a local host command that receives one prompt on stdin and writes one reply on stdout. The `--gemini` option works only inside an installed Linux preview that includes the separate connector module.

```sh
python3 -IB runner/cli.py status
python3 -IB runner/cli.py configure --mode host --cpu 1 --memory-mib 256 --reserve-mib 1024
python3 -IB runner/cli.py run --workspace "$WORK_DIR/renewal-calendar" -- python3 scripts/task.py --root . --action check --inputs '{}'
```

## Pinned release versus open contribution

A pinned release fixes each starter to a deterministic Git commit, directory name (`sp-<id>-<8-char-commit>`), `.bundle` file, `.zip` archive, and SHA-256 digest in `SHA256SUMS`. Use pinned releases when you want reproducible starter copies.

Open contributions arrive through pull requests against this repository. See [CONTRIBUTING.md](CONTRIBUTING.md) for contributor checks, and read [SECURITY.md](SECURITY.md) before reporting a vulnerability or running untrusted code.

## Deterministic build and local tests

Run all module tests from the repository root.

```sh
python3 -IB tools/validate.py
python3 -IB -m unittest discover -s tests -v
python3 -IB -m unittest discover -s runner -v
python3 -IB -m unittest discover -s benchmarks/audience -v
for app in audience-lab handoff-book recall-practice renewal-calendar; do
  (cd "apps/$app" && python3 -IB -m unittest discover -s tests -v)
done
```

Build deterministic starter snapshots, bundles, ZIP archives, and checksums into an unused absolute output directory.

```sh
BUILD_PARENT=$(mktemp -d)
python3 -IB tools/build.py --output "$BUILD_PARENT/out"
ls -la "$BUILD_PARENT/out/downloads"
cat "$BUILD_PARENT/out/downloads/SHA256SUMS"
rm -rf "$BUILD_PARENT"
```

The generated `downloads/` directory contains `audience-lab.zip`, `handoff-book.zip`, `recall-practice.zip`, `renewal-calendar.zip`, matching `.bundle` files, and `SHA256SUMS`. The output root also includes `catalog-bundle.json`, `community.json`, and `repos/<id>/`. The build uses fixed author metadata, fixed timestamps, and file mode `0644` so repeated builds match byte for byte.

## Repository layout

- [catalog.json](catalog.json) lists the registered starters and versions.
- [schema/catalog.schema.json](schema/catalog.schema.json) defines the JSON Schema (draft 2020-12) for `catalog.json`.
- `apps/<id>/` holds each starter app.
- `runner/` holds the Linux worker CLI, scheduler, host or Podman executor, and model bridge.
- `benchmarks/audience/` holds the eight synthetic SQL questions, independent oracle, and replay scorer.
- `tools/` holds `validate.py` (metadata checks without executing apps) and `build.py` (deterministic bundle and ZIP builder).
- `tests/` holds unit tests for the validator, builder, and repository docs.
- `.github/` holds CI workflow [validate.yml](.github/workflows/validate.yml), the pull request template, and the new-app issue template.

## Licensing

See [NOTICE](NOTICE). Code, templates, schemas, configuration, and synthetic fixtures are licensed under AGPL-3.0-or-later ([LICENSE](LICENSE)). Human-readable documentation is licensed under CC BY 4.0 ([LICENSES/CC-BY-4.0.txt](LICENSES/CC-BY-4.0.txt)). Never place personal working data, employer data, student records, customer records, or credentials in this repository.
