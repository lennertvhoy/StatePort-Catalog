# Contributing to StatePort Catalog

Open contributions to [StatePort-Catalog](https://github.com/lennertvhoy/StatePort-Catalog) are welcome. Use [.github/ISSUE_TEMPLATE/new-app.yml](.github/ISSUE_TEMPLATE/new-app.yml) to propose a new starter and [.github/pull_request_template.md](.github/pull_request_template.md) when opening a pull request. Questions and repository issues belong in [StatePort-Site issues](https://github.com/lennertvhoy/StatePort-Site/issues). The older `StatePort-Source` repository is archived and read-only.

## What CI checks and what it does not run

GitHub Actions workflow [.github/workflows/validate.yml](.github/workflows/validate.yml) checks Python 3.11 or newer, runs `python3 -IB tools/validate.py`, and runs `python3 -IB -m unittest discover -s tests -p 'test_validate.py' -v`. It uses read-only repository permissions and never imports or executes submitted app code during validation or initial review.

CI does not run `tests/test_build.py`, `tests/test_docs.py`, `runner/` tests, `benchmarks/audience/` tests, or each app's `tests/test_task.py`. Run those checks locally before asking for review.

## Adding or updating a starter app

Follow these rules so both `tools/validate.py` and `tools/build.py` accept your contribution.

### Registry entry

Add or update an object in [catalog.json](catalog.json) matching [schema/catalog.schema.json](schema/catalog.schema.json).

- `version` must be integer `1`.
- `source` must be an HTTPS URL without credentials, query string, or fragment.
- Each entry requires exact keys `id`, `name`, `summary`, `category`, `outcome`, and `version`.
- `id` must be unique lowercase ASCII kebab-case, 2 to 48 characters, matching `apps/<id>/`.
- `version` must be three-part semantic versioning such as `1.0.0`. Do not add generated keys such as `commit` or `directory`.

### Required and allowed files

Every directory under `apps/<id>/` may contain only regular UTF-8 files from the allowlist below, with no symlinks, no setuid or setgid bits, no world-writable mode, no NUL bytes, and no empty extra directories.

Required files are `application.yaml`, `actions.yaml`, `state/data.json`, `scripts/task.py`, `README.md`, and `tests/test_task.py`.

Optional allowed files are `AGENTS.md`, `data/demo.json`, `scripts/analyst.py`, and `tests/test_analyst.py`.

### JSON-formatted YAML descriptors

Both `application.yaml` and `actions.yaml` are parsed as strict JSON (no duplicate keys, no `NaN` or `Infinity`). Keep them valid JSON documents so standard-library tooling needs no external YAML parser.

The `application.yaml` descriptor must meet these requirements.

- `formatVersion` must be `stateport.application/v1`.
- `applicationId`, `displayName`, and `version` must match `catalog.json`.
- `actionsPath` must be `actions.yaml`.
- `executorCommand` must point to a Python file under `scripts/`.
- `stateLayout.ownership` must map `state/` to `instance`.
- `stateLayout.protectedPaths` must include `scripts/`, cover `executorCommand`, and never include `state/`.
- `validationCommand` must match the shell-free form `python3 <executorCommand> --root . --action validate --inputs '{}'` with no shell operators, expansions, escapes, or glob characters.
- `evaluatorAction` must reference an action in `actions.yaml` whose `mutationPolicy` is `none` and `networkPolicy` is `disabled`.

The `actions.yaml` manifest must meet these requirements.

- `formatVersion` must be `<id>.actions/v1`.
- Each action uses `formatVersion` set to `<id>.action/v1` and `id` formatted as `<id>.<kebab-name>/v1`.
- `mutationPolicy` must be `none` or `propose_only`.
- `networkPolicy` must be `disabled`.
- `inputSchema.type` must be `object` with `additionalProperties` set to `false`, and only `string`, `integer`, `number`, or `boolean` property schemas.
- `contextPolicy.id` must be `<id>.context/v1`. `excludeCategories` must include `credentials`. `includeCategories` must never include `credentials` or `secrets` or overlap `excludeCategories`.
- `requiredCapabilities` may use only `structuredEvents` and `nonInteractiveExecution`.
- `timeoutSeconds` must be 1 to 60. `budgetDefaults.costMinor` must be `0`, `token` must be 1 to 10000, `steps` must be 1 to 10, and `timeSeconds` must not exceed `timeoutSeconds`.

### Empty initial state and data hygiene

Shipped `state/data.json` must have `formatVersion` set to `<id>.state/v1`, and every other value must be an empty string, an empty list, or an object containing only empty values. Never commit working copies, logs, caches, real customer records, student records, employer data, personal data, or credentials. Do not put realistic secret strings or credential examples in tests or docs.

Use synthetic fixtures only (like `apps/audience-lab/data/demo.json`), and write unit tests in `tests/test_task.py` using disposable temporary directories so the shipped `state/data.json` never changes.

## Local verification commands

Run these from the repository root with Python 3.11 or newer and Git installed.

```sh
python3 -IB tools/validate.py
python3 -IB -m unittest discover -s tests -v
python3 -IB -m unittest discover -s runner -v
python3 -IB -m unittest discover -s benchmarks/audience -v
for app in audience-lab handoff-book recall-practice renewal-calendar; do
  (cd "apps/$app" && python3 -IB -m unittest discover -s tests -v)
done
```

Verify deterministic packaging into an unused absolute output directory, then delete the temporary directory.

```sh
BUILD_PARENT=$(mktemp -d)
python3 -IB tools/build.py --output "$BUILD_PARENT/out"
cat "$BUILD_PARENT/out/downloads/SHA256SUMS"
rm -rf "$BUILD_PARENT"
```

## Pinned releases versus open contributions

Merging a pull request updates the repository source. It does not modify previously published release artifacts or immutable historical snapshots (such as Alpha.26). New starter snapshots are created deterministically by [tools/build.py](tools/build.py) using fixed author metadata, fixed timestamps (`2026-01-01T00:00:00Z`), and `0644` file modes, generating `<id>.zip`, `<id>.bundle`, `SHA256SUMS`, `catalog-bundle.json`, and `community.json`.

## Licensing for contributions

By submitting a contribution, confirm both rights declarations from [.github/pull_request_template.md](.github/pull_request_template.md).

- Code, templates, schemas, configuration, and synthetic fixtures are contributed under `AGPL-3.0-or-later` ([LICENSE](LICENSE)).
- Human-readable documentation is contributed under `CC BY 4.0` ([LICENSES/CC-BY-4.0.txt](LICENSES/CC-BY-4.0.txt)).

See [NOTICE](NOTICE) for the repository notice. Keep prose plain and concise, explain prerequisites and boundaries upfront, and avoid unsupported claims.
