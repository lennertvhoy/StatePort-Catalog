# Security Policy

Use [private vulnerability reporting](https://github.com/lennertvhoy/StatePort-Site/security/advisories/new) for suspected security problems or leaks. Use [StatePort-Site issues](https://github.com/lennertvhoy/StatePort-Site/issues) for ordinary bugs only. Leave out personal data, credentials and private workspaces.

## Release boundaries

StatePort is consolidated around a single product and current version across all supported install targets (`0.1.0-alpha.29` published unsigned prerelease). Earlier releases remain immutable historical snapshots:

- **Historical Alpha.26 (2026-10-22)** is an earlier signed WSL2 container release and does not include newer features added later.
- **Historical Layer 9 Preview 1 / 1.1 (2026-12-20)** were earlier unsigned evaluation releases. Their interface design is now the built-in UX standard of StatePort itself rather than a separate edition or parallel download.

Verify downloaded StatePort archives and signatures (where provided) against the checksums published with that exact release on the [StatePort downloads page](https://lennertvhoy.github.io/StatePort-Site/download/).

The catalog starters (`audience-lab.zip`, `handoff-book.zip`, `recall-practice.zip`, `renewal-calendar.zip`) and their Git bundles should likewise be verified against `SHA256SUMS` before use.

## Loopback services

Native StatePort installations run a browser interface on loopback (default `http://127.0.0.1:21780` with two companion loopback service ports, `21790` and `21791`, or your chosen custom port). These ports bind to loopback and are not meant to be exposed to untrusted networks.

## Data-only validation and review boundary

[tools/validate.py](tools/validate.py) and CI workflow [.github/workflows/validate.yml](.github/workflows/validate.yml) treat `catalog.json`, license files, and submitted app descriptors strictly as data. They reject symlinks, setuid or setgid bits, world-writable permissions, unexpected files, duplicate JSON keys, non-standard JSON constants, shell operators in `validationCommand`, non-empty shipped `state/data.json`, enabled network policies, unsupported mutation policies, and missing `credentials` exclusions.

Validation never imports or executes submitted application code. Passing validation does not prove arbitrary Python code under `scripts/` is safe. Always read `scripts/task.py` (and `scripts/analyst.py` if present) before executing an unfamiliar starter directly on your host.

## Starter permissions and state hygiene

- Every registered starter declares `networkPolicy` as `disabled`, `mutationPolicy` as `none` or `propose_only`, and excludes `credentials` in `contextPolicy`.
- Terminal commands run `scripts/task.py` directly against your chosen `--root` directory without the browser review step. Test against a disposable copy.
- `apps/audience-lab/scripts/task.py` executes SQL queries using SQLite `query_only`, an authorizer allowlist, a step limit, and blocks comments, multiple statements, `PRAGMA`, `ATTACH`, mutations, system tables, and recursion.
- Shipped `state/data.json` files must remain empty. Never commit real customer, student, employer, or personal records, and never include credentials or credential examples in issues, pull requests, fixtures, or tests.

## Worker runner trust model

[runner/cli.py](runner/cli.py) and [runner/executor.py](runner/executor.py) support two modes on Linux.

- **Host mode** is the default and runs commands directly inside the workspace with no container isolation. Use it only for commands and code you trust.
- **Container mode** assumes a user-trusted rootless Podman installation. It invokes Podman with `--rm`, `--pull=never`, a read-only root filesystem, a temporary writable `/tmp` (`nosuid,nodev`), `--security-opt=no-new-privileges`, `--cap-drop=ALL`, `--userns=keep-id`, a single writable `/work` bind mount, requested `--cpus` and `--memory` limits, and minimal Podman client environment variables without forwarding the host environment into the container. Worker containers exit when finished. It does not defend against a compromised local Podman binary or host kernel.
- **Network setting** defaults to `none` and optionally permits `slirp4netns` when explicitly configured.
- **Image references** in container mode must be immutable `sha256` digest references or bare `sha256` image IDs.
- **State and receipts** live in a private `0700` directory with `0600` config, lock, and receipt files under `STATEPORT_WORKERS_HOME`, `$XDG_STATE_HOME/stateport/workers`, or `~/.local/state/stateport/workers`.
- **Model bridge** runs a host-side command you explicitly configure via `--broker` in a fresh temporary directory with no task workspace access. Never pass untrusted command strings.

## What to include in a private report

Give the release name, the starter name, the affected operation and the smallest steps to reproduce it with invented data. Describe the effect you observed and which permissions were active.
