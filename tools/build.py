#!/usr/bin/env python3
"""Build deterministic StatePort Catalog snapshots, bundles, and downloads."""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

AUTHOR_NAME = "StatePort Catalog"
AUTHOR_EMAIL = "catalog@stateport.invalid"
COMMIT_TIMESTAMP = "2026-01-01T00:00:00+00:00"
ZIP_DATE_TIME = (2026, 1, 1, 0, 0, 0)
BUNDLE_FORMAT_VERSION = "stateport.catalog.bundle/v1"

ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SEMVER_RE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
HEX40_RE = re.compile(r"[0-9a-f]{40}")

LICENSE_FILES = (
    "LICENSE",
    "LICENSES/CC-BY-4.0.txt",
    "NOTICE",
)

REQUIRED_APP_FILES = (
    "application.yaml",
    "actions.yaml",
    "state/data.json",
    "scripts/task.py",
    "README.md",
    "tests/test_task.py",
)

OPTIONAL_APP_FILES = (
    "AGENTS.md",
    "data/demo.json",
    "scripts/analyst.py",
    "tests/test_analyst.py",
)

ALLOWED_APP_FILES = frozenset(REQUIRED_APP_FILES) | frozenset(OPTIONAL_APP_FILES)
REQUIRED_APP_META_KEYS = ("id", "name", "version")
OPTIONAL_MATCH_META_KEYS = ("summary", "category", "outcome")


class BuildError(Exception):
    """Raised when catalog validation or artifact generation fails."""


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BuildError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> object:
    raise BuildError(f"Invalid JSON constant: {token!r}")


def _read_regular_utf8(path: Path, label: str, *, allow_empty: bool = False) -> tuple[bytes, str]:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise BuildError(f"Missing required file: {label}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise BuildError(f"Symlink not allowed: {label}")
    if not stat.S_ISREG(st.st_mode):
        raise BuildError(f"Not a regular file: {label}")
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise BuildError(f"NUL byte not allowed in UTF-8 file: {label}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BuildError(f"Invalid UTF-8 in {label}: {exc}") from exc
    if not allow_empty and not text.strip():
        raise BuildError(f"Empty file not allowed: {label}")
    return raw, text


def _parse_json(text: str, label: str) -> object:
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except BuildError as exc:
        raise BuildError(f"{label}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BuildError(f"Invalid JSON in {label}: {exc}") from exc


def _require_dir_not_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise BuildError(f"Missing required directory: {label}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise BuildError(f"Symlink not allowed: {label}")
    if not stat.S_ISDIR(st.st_mode):
        raise BuildError(f"Not a directory: {label}")


def _is_valid_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 2 <= len(value) <= 48
        and ID_RE.fullmatch(value) is not None
    )


def _is_valid_semver(value: object) -> bool:
    return isinstance(value, str) and SEMVER_RE.fullmatch(value) is not None


def _validate_catalog(root: Path) -> dict[str, object]:
    _, text = _read_regular_utf8(root / "catalog.json", "catalog.json")
    data = _parse_json(text, "catalog.json")
    if not isinstance(data, dict):
        raise BuildError("catalog.json must be a JSON object")

    version = data.get("version")
    if type(version) is not int or version != 1:
        raise BuildError("catalog.json version must be integer 1")

    source = data.get("source")
    if not isinstance(source, str) or not source.strip():
        raise BuildError("catalog.json source must be a non-empty string")

    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise BuildError("catalog.json entries must be a non-empty list")

    seen_ids: set[str] = set()
    for idx, entry in enumerate(entries):
        label = f"catalog.json entries[{idx}]"
        if not isinstance(entry, dict):
            raise BuildError(f"{label} must be an object")

        slug = entry.get("id")
        if not _is_valid_id(slug):
            raise BuildError(f"{label}.id must be ASCII lowercase kebab-case (2-48 chars)")
        if slug in seen_ids:
            raise BuildError(f"Duplicate catalog entry id: {slug}")
        seen_ids.add(slug)

        for key in ("name", "summary", "category", "outcome"):
            val = entry.get(key)
            if not isinstance(val, str) or not val.strip():
                raise BuildError(f"{label}.{key} must be a non-empty string")

        app_version = entry.get("version")
        if not _is_valid_semver(app_version):
            raise BuildError(f"{label}.version must be semver with three integers (e.g. 1.0.0)")

        for reserved in ("commit", "directory"):
            if reserved in entry:
                raise BuildError(f"{label} must not already contain generated key {reserved!r}")

    return data


def _load_licenses(root: Path) -> dict[str, bytes]:
    _require_dir_not_symlink(root / "LICENSES", "LICENSES")
    licenses: dict[str, bytes] = {}
    for rel in LICENSE_FILES:
        raw, _ = _read_regular_utf8(root / rel, rel)
        licenses[rel] = raw
    return licenses


def _collect_app_files(app_dir: Path, slug: str) -> dict[str, bytes]:
    app_root_resolved = app_dir.resolve()
    files: dict[str, bytes] = {}
    seen_dirs: set[Path] = set()

    def walk(current: Path) -> None:
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
        for item in entries:
            name = item.name
            if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
                raise BuildError(f"Invalid path component in apps/{slug}: {name!r}")
            item_path = Path(item.path)
            rel = item_path.relative_to(app_dir).as_posix()
            st = os.lstat(item_path)
            if stat.S_ISLNK(st.st_mode):
                raise BuildError(f"Symlink not allowed: apps/{slug}/{rel}")
            if stat.S_ISDIR(st.st_mode):
                if name == "__pycache__":
                    continue
                if not item_path.resolve().is_relative_to(app_root_resolved):
                    raise BuildError(f"Path escapes app root: apps/{slug}/{rel}")
                seen_dirs.add(item_path)
                walk(item_path)
                continue
            if not stat.S_ISREG(st.st_mode):
                raise BuildError(f"Unsupported file type: apps/{slug}/{rel}")
            if not item_path.resolve().is_relative_to(app_root_resolved):
                raise BuildError(f"Path escapes app root: apps/{slug}/{rel}")
            if rel not in ALLOWED_APP_FILES:
                raise BuildError(f"Unexpected or untracked file: apps/{slug}/{rel}")
            raw, _ = _read_regular_utf8(item_path, f"apps/{slug}/{rel}")
            files[rel] = raw

    walk(app_dir)

    if not files:
        raise BuildError(f"Empty app directory: apps/{slug}")

    for req in REQUIRED_APP_FILES:
        if req not in files:
            raise BuildError(f"Missing required app file: apps/{slug}/{req}")

    allowed_dirs = {
        app_dir / parent
        for rel in files
        for parent in Path(rel).parents
        if str(parent) != "."
    }
    extra_dirs = seen_dirs - allowed_dirs
    if extra_dirs:
        rel_extra = sorted(d.relative_to(app_dir).as_posix() for d in extra_dirs)[0]
        raise BuildError(f"Unexpected or empty directory: apps/{slug}/{rel_extra}")

    return files


def _validate_app_metadata(slug: str, entry: dict[str, object], files: dict[str, bytes]) -> None:
    app_meta = _parse_json(files["application.yaml"].decode("utf-8"), f"apps/{slug}/application.yaml")
    if not isinstance(app_meta, dict):
        raise BuildError(f"apps/{slug}/application.yaml must be a JSON object")

    for key in REQUIRED_APP_META_KEYS:
        source_key = {"name": "displayName", "id": "applicationId"}.get(key, key)
        if source_key not in app_meta:
            raise BuildError(f"apps/{slug}/application.yaml missing required key {source_key!r}")
        if app_meta[source_key] != entry[key]:
            raise BuildError(
                f"Metadata mismatch in apps/{slug}/application.yaml for {source_key!r}: "
                f"expected {entry[key]!r}, got {app_meta[source_key]!r}"
            )

    for key in OPTIONAL_MATCH_META_KEYS:
        if key in app_meta and app_meta[key] != entry[key]:
            raise BuildError(
                f"Metadata mismatch in apps/{slug}/application.yaml for {key!r}: "
                f"expected {entry[key]!r}, got {app_meta[key]!r}"
            )

    actions_meta = _parse_json(files["actions.yaml"].decode("utf-8"), f"apps/{slug}/actions.yaml")
    if not isinstance(actions_meta, (dict, list)):
        raise BuildError(f"apps/{slug}/actions.yaml must be a JSON object or array")
    if isinstance(actions_meta, dict):
        if "id" in actions_meta and actions_meta["id"] != entry["id"]:
            raise BuildError(
                f"Metadata mismatch in apps/{slug}/actions.yaml for 'id': "
                f"expected {entry['id']!r}, got {actions_meta['id']!r}"
            )
        if "version" in actions_meta and isinstance(actions_meta["version"], str):
            if actions_meta["version"] != entry["version"]:
                raise BuildError(
                    f"Metadata mismatch in apps/{slug}/actions.yaml for 'version': "
                    f"expected {entry['version']!r}, got {actions_meta['version']!r}"
                )

    state_data = _parse_json(files["state/data.json"].decode("utf-8"), f"apps/{slug}/state/data.json")
    if not isinstance(state_data, (dict, list)):
        raise BuildError(f"apps/{slug}/state/data.json must be a JSON object or array")

    if "data/demo.json" in files:
        demo_data = _parse_json(files["data/demo.json"].decode("utf-8"), f"apps/{slug}/data/demo.json")
        if not isinstance(demo_data, (dict, list)):
            raise BuildError(f"apps/{slug}/data/demo.json must be a JSON object or array")


def _load_apps(root: Path, catalog: dict[str, object]) -> list[tuple[dict[str, object], dict[str, bytes]]]:
    apps_dir = root / "apps"
    _require_dir_not_symlink(apps_dir, "apps")

    entries = catalog["entries"]
    assert isinstance(entries, list)
    expected_ids = {entry["id"] for entry in entries}

    actual_ids: set[str] = set()
    with os.scandir(apps_dir) as it:
        for item in sorted(it, key=lambda e: e.name):
            st = os.lstat(item.path)
            if stat.S_ISLNK(st.st_mode):
                raise BuildError(f"Symlink not allowed: apps/{item.name}")
            if item.name == "__pycache__" and stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISDIR(st.st_mode):
                raise BuildError(f"Unexpected entry in apps/: {item.name}")
            actual_ids.add(item.name)

    missing = sorted(expected_ids - actual_ids)
    if missing:
        raise BuildError(f"Missing app directories for catalog entries: {', '.join(missing)}")
    extra = sorted(actual_ids - expected_ids)
    if extra:
        raise BuildError(f"App directories missing from catalog.json: {', '.join(extra)}")

    loaded: list[tuple[dict[str, object], dict[str, bytes]]] = []
    for entry in entries:
        slug = entry["id"]
        app_dir = apps_dir / slug
        files = _collect_app_files(app_dir, slug)
        _validate_app_metadata(slug, entry, files)
        loaded.append((entry, files))
    return loaded


def _git_env(isolated_home: Path, ceiling_dir: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(isolated_home),
        "XDG_CONFIG_HOME": str(isolated_home / "xdg"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_TEMPLATE_DIR": "",
        "GIT_CEILING_DIRECTORIES": str(ceiling_dir),
        "GIT_AUTHOR_NAME": AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
        "GIT_AUTHOR_DATE": COMMIT_TIMESTAMP,
        "GIT_COMMITTER_NAME": AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
        "GIT_COMMITTER_DATE": COMMIT_TIMESTAMP,
        "LC_ALL": "C",
        "LANG": "C",
        "TZ": "UTC",
    }


def _run_git(args: list[str], cwd: Path, env: dict[str, str]) -> str:
    cmd = [
        "git",
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.autocrlf=false",
        "-c", "core.fileMode=true",
        "-c", "core.excludesFile=" + os.devnull,
        "-c", "core.attributesFile=" + os.devnull,
        "-c", "commit.gpgSign=false",
        "-c", "tag.gpgSign=false",
        "-c", "init.defaultBranch=main",
        "-c", "pack.threads=1",
        *args,
    ]
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise BuildError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def _verify_bundle_v2(bundle_path: Path, expected_commit: str) -> bytes:
    raw = bundle_path.read_bytes()
    sep = raw.find(b"\n\n")
    if sep == -1:
        raise BuildError(f"Invalid git bundle header: {bundle_path}")
    header_lines = raw[:sep].split(b"\n")
    if not header_lines or header_lines[0] != b"# v2 git bundle":
        raise BuildError(f"Bundle is not exact v2 format: {bundle_path}")
    ref_lines = header_lines[1:]
    expected_ref = f"{expected_commit} refs/heads/main".encode("ascii")
    if ref_lines != [expected_ref]:
        raise BuildError(f"Bundle refs mismatch in {bundle_path}: {ref_lines!r}")
    return raw


def _write_deterministic_zip(zip_path: Path, slug: str, snapshot_files: dict[str, bytes]) -> bytes:
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(snapshot_files):
            info = zipfile.ZipInfo(f"{slug}/{rel}", date_time=ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, snapshot_files[rel], compress_type=zipfile.ZIP_DEFLATED)
    return zip_path.read_bytes()


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def _build_app_repo_and_bundle(
    slug: str,
    version: str,
    snapshot_files: dict[str, bytes],
    repo_dir: Path,
    bundle_path: Path,
    isolated_home: Path,
) -> tuple[str, bytes]:
    repo_dir.mkdir(parents=True, exist_ok=False)
    for rel in sorted(snapshot_files):
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(snapshot_files[rel])
        os.chmod(dst, 0o644)

    env = _git_env(isolated_home, repo_dir.parent)
    _run_git(["init", "--quiet", "--initial-branch=main", "--template="], repo_dir, env)
    _run_git(["add", "--", *sorted(snapshot_files)], repo_dir, env)

    staged = _run_git(["ls-files", "-s"], repo_dir, env).splitlines()
    for line in staged:
        mode = line.split(" ", 1)[0]
        if mode != "100644":
            raise BuildError(f"Expected file mode 100644 in {slug}, got {mode}: {line}")

    commit_msg = f"Catalog snapshot: {slug} {version}"
    _run_git(["commit", "--quiet", "--no-verify", "--no-gpg-sign", "-m", commit_msg], repo_dir, env)

    commit = _run_git(["rev-parse", "refs/heads/main"], repo_dir, env).strip()
    if HEX40_RE.fullmatch(commit) is None:
        raise BuildError(f"Invalid commit hash for {slug}: {commit!r}")

    _run_git(["bundle", "create", "--quiet", "--version=2", str(bundle_path), "refs/heads/main"], repo_dir, env)
    _run_git(["bundle", "verify", "--quiet", str(bundle_path)], repo_dir, env)
    bundle_bytes = _verify_bundle_v2(bundle_path, commit)
    return commit, bundle_bytes


def build(root: Path, output: Path) -> None:
    if not output.is_absolute():
        raise BuildError(f"--output must be an absolute path: {output}")
    if output.is_symlink() or output.exists():
        raise BuildError(f"--output must be an unused path: {output}")

    catalog = _validate_catalog(root)
    licenses = _load_licenses(root)
    apps = _load_apps(root, catalog)

    repos_dir = output / "repos"
    downloads_dir = output / "downloads"
    created_output = False
    try:
        output.mkdir(parents=True, exist_ok=False)
        created_output = True
        repos_dir.mkdir(parents=False, exist_ok=False)
        downloads_dir.mkdir(parents=False, exist_ok=False)

        community = copy.deepcopy(catalog)
        community_entries = community["entries"]
        assert isinstance(community_entries, list)

        bundle_entries: list[dict[str, str]] = []
        checksum_rows: list[tuple[str, str]] = []

        with tempfile.TemporaryDirectory(prefix="stateport-git-home-") as tmp_home:
            isolated_home = Path(tmp_home)
            for idx, (entry, app_files) in enumerate(apps):
                slug = str(entry["id"])
                version = str(entry["version"])
                snapshot_files = dict(app_files)
                snapshot_files.update(licenses)

                repo_dir = repos_dir / slug
                bundle_filename = f"{slug}.bundle"
                zip_filename = f"{slug}.zip"
                bundle_path = downloads_dir / bundle_filename
                zip_path = downloads_dir / zip_filename

                commit, bundle_bytes = _build_app_repo_and_bundle(
                    slug=slug,
                    version=version,
                    snapshot_files=snapshot_files,
                    repo_dir=repo_dir,
                    bundle_path=bundle_path,
                    isolated_home=isolated_home,
                )
                zip_bytes = _write_deterministic_zip(zip_path, slug, snapshot_files)

                directory = f"sp-{slug}-{commit[:8]}"
                bundle_sha256 = hashlib.sha256(bundle_bytes).hexdigest()
                zip_sha256 = hashlib.sha256(zip_bytes).hexdigest()

                bundle_entries.append(
                    {
                        "id": slug,
                        "directory": directory,
                        "commit": commit,
                        "sha256": bundle_sha256,
                        "bundle": base64.b64encode(bundle_bytes).decode("ascii"),
                    }
                )
                community_entries[idx]["commit"] = commit
                community_entries[idx]["directory"] = directory

                checksum_rows.append((bundle_filename, bundle_sha256))
                checksum_rows.append((zip_filename, zip_sha256))

        catalog_bundle = {
            "formatVersion": BUNDLE_FORMAT_VERSION,
            "entries": bundle_entries,
        }
        _write_json(output / "catalog-bundle.json", catalog_bundle)
        _write_json(output / "community.json", community)

        checksums = "".join(
            f"{digest}  {name}\n" for name, digest in sorted(checksum_rows, key=lambda row: row[0])
        )
        (downloads_dir / "SHA256SUMS").write_text(checksums, encoding="utf-8", newline="\n")
    except Exception:
        if created_output and output.exists():
            shutil.rmtree(output, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build StatePort Catalog bundles and downloads.")
    parser.add_argument("--output", required=True, help="Absolute path to an unused output directory.")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent.parent
    try:
        build(root, Path(args.output))
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
