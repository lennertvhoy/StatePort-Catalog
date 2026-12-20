"""Tests for tools/build.py using synthetic temporary fixtures only."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

BUILD_SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "build.py"

EXPECTED_AUTHOR = "StatePort Catalog"
EXPECTED_EMAIL = "catalog@stateport.invalid"
EXPECTED_ISO_TIME = "2026-01-01T00:00:00Z"
EXPECTED_UNIX_TIME = 1767225600


def _write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    os.chmod(path, mode)


def _create_fixture_repo(root: Path, *, include_pycache: bool = True) -> dict[str, object]:
    """Create a synthetic StatePort-Catalog repository under root."""
    shutil.copy2(BUILD_SCRIPT, _ensure_parent(root / "tools" / "build.py"))

    _write(root / "LICENSE", "MIT License\nSynthetic fixture license.\n")
    _write(root / "LICENSES" / "CC-BY-4.0.txt", "CC BY 4.0\nSynthetic documentation license.\n")
    _write(root / "NOTICE", "StatePort Catalog synthetic notice.\n")

    catalog: dict[str, object] = {
        "version": 1,
        "source": "https://github.com/example/synthetic-catalog",
        "entries": [
            {
                "id": "handoff-book",
                "name": "Project handoff",
                "summary": "Track project handoff notes.",
                "category": "Projects",
                "outcome": "A structured handoff record.",
                "version": "1.0.0",
            },
            {
                "id": "tiny-note",
                "name": "Tiny note",
                "summary": "Capture short notes.",
                "category": "Notes",
                "outcome": "A searchable note list.",
                "version": "0.2.3",
            },
        ],
    }
    _write(root / "catalog.json", json.dumps(catalog, indent=2) + "\n")

    # App 1: includes optional AGENTS.md and data/demo.json, plus executable task.py
    app1 = root / "apps" / "handoff-book"
    _write(
        app1 / "application.yaml",
        json.dumps(
            {
                "applicationId": "handoff-book",
                "displayName": "Project handoff",
                "summary": "Track project handoff notes.",
                "category": "Projects",
                "outcome": "A structured handoff record.",
                "version": "1.0.0",
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        app1 / "actions.yaml",
        json.dumps({"id": "handoff-book", "actions": [{"name": "list"}]}, indent=2) + "\n",
    )
    _write(app1 / "state" / "data.json", json.dumps({"items": []}, indent=2) + "\n")
    _write(app1 / "data" / "demo.json", json.dumps({"items": [{"id": "demo-1"}]}, indent=2) + "\n")
    _write(
        app1 / "scripts" / "task.py",
        "raise SystemExit('application script must never be executed')\n",
        mode=0o755,
    )
    _write(app1 / "README.md", "# Project handoff\n\nSynthetic fixture app.\n")
    _write(app1 / "AGENTS.md", "# Agent instructions\n\nSynthetic fixture.\n")
    _write(
        app1 / "tests" / "test_task.py",
        "raise SystemExit('application test must never be executed')\n",
    )

    # App 2: required files only
    app2 = root / "apps" / "tiny-note"
    _write(
        app2 / "application.yaml",
        json.dumps({"applicationId": "tiny-note", "displayName": "Tiny note", "version": "0.2.3"}, indent=2) + "\n",
    )
    _write(app2 / "actions.yaml", json.dumps({"actions": []}, indent=2) + "\n")
    _write(app2 / "state" / "data.json", json.dumps([], indent=2) + "\n")
    _write(app2 / "scripts" / "task.py", "raise RuntimeError('never run')\n")
    _write(app2 / "README.md", "# Tiny note\n")
    _write(app2 / "tests" / "test_task.py", "raise RuntimeError('never run')\n")

    if include_pycache:
        _write(app1 / "__pycache__" / "junk.cpython-311.pyc", "ignored")
        _write(app1 / "scripts" / "__pycache__" / "task.cpython-311.pyc", "ignored")
        _write(app2 / "tests" / "__pycache__" / "test_task.cpython-311.pyc", "ignored")

    return catalog


def _ensure_parent(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _run_build(
    repo_root: Path,
    output_dir: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-IB", str(repo_root / "tools" / "build.py"), "--output", str(output_dir)],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestBuild(unittest.TestCase):
    def test_deterministic_build_from_two_paths_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sp-build-test-") as tmp:
            base = Path(tmp)
            repo_a = base / "repo alpha one"
            repo_b = base / "second repo with spaces"
            out_a = base / "out alpha"
            out_b = base / "out beta"

            catalog = _create_fixture_repo(repo_a)
            _create_fixture_repo(repo_b)

            # Inject hostile personal git config and hooks to prove isolation.
            fake_home = base / "fake home"
            hooks_dir = fake_home / "hooks"
            hooks_dir.mkdir(parents=True)
            _write(hooks_dir / "pre-commit", "#!/bin/sh\nexit 1\n", mode=0o755)
            _write(
                fake_home / ".gitconfig",
                (
                    "[user]\n"
                    "  name = Wrong Personal Name\n"
                    "  email = wrong@example.invalid\n"
                    "[core]\n"
                    f"  hooksPath = {hooks_dir}\n"
                    "  autocrlf = true\n"
                ),
            )
            hostile_env = {
                "HOME": str(fake_home),
                "GIT_AUTHOR_NAME": "Leak Author",
                "GIT_AUTHOR_EMAIL": "leak@example.invalid",
                "GIT_COMMITTER_NAME": "Leak Committer",
                "GIT_COMMITTER_EMAIL": "leak@example.invalid",
                "GIT_CONFIG_GLOBAL": str(fake_home / ".gitconfig"),
            }

            res_a = _run_build(repo_a, out_a, hostile_env)
            self.assertEqual(res_a.returncode, 0, msg=res_a.stderr)
            res_b = _run_build(repo_b, out_b)
            self.assertEqual(res_b.returncode, 0, msg=res_b.stderr)

            # Byte-for-byte determinism across outputs.
            for rel in (
                "catalog-bundle.json",
                "community.json",
                "downloads/SHA256SUMS",
                "downloads/handoff-book.bundle",
                "downloads/handoff-book.zip",
                "downloads/tiny-note.bundle",
                "downloads/tiny-note.zip",
            ):
                self.assertEqual(
                    (out_a / rel).read_bytes(),
                    (out_b / rel).read_bytes(),
                    msg=f"Mismatch in deterministic artifact: {rel}",
                )

            # Verify catalog-bundle.json exact shape and bundle contents.
            bundle_doc = json.loads((out_a / "catalog-bundle.json").read_text(encoding="utf-8"))
            self.assertEqual(set(bundle_doc.keys()), {"formatVersion", "entries"})
            self.assertEqual(bundle_doc["formatVersion"], "stateport.catalog.bundle/v1")
            self.assertEqual(len(bundle_doc["entries"]), 2)

            # Verify community.json matches original catalog.json plus commit & directory.
            community_doc = json.loads((out_a / "community.json").read_text(encoding="utf-8"))
            self.assertEqual(community_doc["version"], catalog["version"])
            self.assertEqual(community_doc["source"], catalog["source"])
            self.assertEqual(set(community_doc.keys()), set(catalog.keys()))

            expected_checksums: list[tuple[str, str]] = []
            orig_entries = catalog["entries"]
            assert isinstance(orig_entries, list)

            for orig_entry, b_entry, c_entry in zip(
                orig_entries, bundle_doc["entries"], community_doc["entries"], strict=True
            ):
                slug = orig_entry["id"]
                self.assertEqual(set(b_entry.keys()), {"id", "directory", "commit", "sha256", "bundle"})
                commit = b_entry["commit"]
                self.assertRegex(commit, r"^[0-9a-f]{40}$")
                self.assertEqual(b_entry["id"], slug)
                self.assertEqual(b_entry["directory"], f"sp-{slug}-{commit[:8]}")

                expected_c = dict(orig_entry)
                expected_c["commit"] = commit
                expected_c["directory"] = b_entry["directory"]
                self.assertEqual(c_entry, expected_c)

                decoded = base64.b64decode(b_entry["bundle"], validate=True)
                self.assertEqual(b_entry["bundle"], base64.b64encode(decoded).decode("ascii"))
                digest = hashlib.sha256(decoded).hexdigest()
                self.assertEqual(b_entry["sha256"], digest)

                bundle_file = out_a / "downloads" / f"{slug}.bundle"
                self.assertEqual(decoded, bundle_file.read_bytes())

                # Verify exact Git bundle v2 header with only refs/heads/main.
                sep = decoded.find(b"\n\n")
                self.assertGreater(sep, 0)
                header_lines = decoded[:sep].decode("ascii").split("\n")
                self.assertEqual(
                    header_lines,
                    ["# v2 git bundle", f"{commit} refs/heads/main"],
                )

                # Verify bundle imports cleanly via fetch into a fresh bare repo (no HEAD required).
                import_dir = base / f"import-{slug}.git"
                subprocess.run(
                    ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(import_dir)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                fetch_res = subprocess.run(
                    ["git", "-C", str(import_dir), "fetch", "--quiet", str(bundle_file), "refs/heads/main:refs/heads/main"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(fetch_res.returncode, 0, msg=fetch_res.stderr)
                imported_head = subprocess.run(
                    ["git", "-C", str(import_dir), "rev-parse", "refs/heads/main"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(imported_head, commit)

                # Verify snapshot repo identity, orphan commit, clean tree, modes, no remotes.
                repo_dir = out_a / "repos" / slug
                sym_head = subprocess.run(
                    ["git", "-C", str(repo_dir), "symbolic-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(sym_head, "refs/heads/main")

                remotes = subprocess.run(
                    ["git", "-C", str(repo_dir), "remote"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(remotes, "")

                parents = subprocess.run(
                    ["git", "-C", str(repo_dir), "rev-list", "--parents", "-n", "1", "refs/heads/main"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip().split()
                self.assertEqual(parents, [commit])

                fmt = "%an%x00%ae%x00%at%x00%cn%x00%ce%x00%ct"
                ident = subprocess.run(
                    ["git", "-C", str(repo_dir), "log", "-1", f"--format={fmt}", "refs/heads/main"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(
                    ident,
                    f"{EXPECTED_AUTHOR}\x00{EXPECTED_EMAIL}\x00{EXPECTED_UNIX_TIME}\x00"
                    f"{EXPECTED_AUTHOR}\x00{EXPECTED_EMAIL}\x00{EXPECTED_UNIX_TIME}",
                )

                author_iso = subprocess.run(
                    ["git", "-C", str(repo_dir), "log", "-1", "--format=%aI", "refs/heads/main"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(author_iso, EXPECTED_ISO_TIME)

                ls_files = subprocess.run(
                    ["git", "-C", str(repo_dir), "ls-files", "-s"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.splitlines()
                tracked_paths = []
                for line in ls_files:
                    meta, rel = line.split("\t", 1)
                    self.assertTrue(meta.startswith("100644 "), msg=line)
                    tracked_paths.append(rel)
                self.assertIn("LICENSE", tracked_paths)
                self.assertIn("LICENSES/CC-BY-4.0.txt", tracked_paths)
                self.assertIn("NOTICE", tracked_paths)
                self.assertFalse(any("__pycache__" in p for p in tracked_paths))

                status = subprocess.run(
                    ["git", "-C", str(repo_dir), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                self.assertEqual(status, "")

                local_cfg = subprocess.run(
                    ["git", "-C", str(repo_dir), "config", "--list", "--local"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                self.assertNotIn("Wrong Personal Name", local_cfg)
                self.assertNotIn("Leak", local_cfg)
                self.assertNotIn("remote.", local_cfg)

                # Verify zip contents, prefix, timestamps, and mode 0644.
                zip_path = out_a / "downloads" / f"{slug}.zip"
                with zipfile.ZipFile(zip_path) as zf:
                    names = zf.namelist()
                    self.assertEqual(names, sorted(f"{slug}/{p}" for p in tracked_paths))
                    for info in zf.infolist():
                        self.assertEqual(info.date_time, (2026, 1, 1, 0, 0, 0))
                        self.assertEqual(info.external_attr >> 16, 0o100644)
                        self.assertNotIn("/.git/", info.filename)

                expected_checksums.append((f"{slug}.bundle", digest))
                expected_checksums.append(
                    (f"{slug}.zip", hashlib.sha256(zip_path.read_bytes()).hexdigest())
                )

            sums_text = (out_a / "downloads" / "SHA256SUMS").read_text(encoding="utf-8")
            expected_sums = "".join(
                f"{digest}  {name}\n" for name, digest in sorted(expected_checksums)
            )
            self.assertEqual(sums_text, expected_sums)

            # Confirm optional files included only where present.
            self.assertTrue((out_a / "repos" / "handoff-book" / "AGENTS.md").is_file())
            self.assertTrue((out_a / "repos" / "handoff-book" / "data" / "demo.json").is_file())
            self.assertFalse((out_a / "repos" / "tiny-note" / "AGENTS.md").exists())
            self.assertFalse((out_a / "repos" / "tiny-note" / "data").exists())

    def test_rejects_symlink_in_app(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sp-build-sym-") as tmp:
            base = Path(tmp)
            repo = base / "repo"
            out = base / "out"
            _create_fixture_repo(repo)
            secret = base / "outside.txt"
            _write(secret, "outside")
            os.symlink(secret, repo / "apps" / "tiny-note" / "AGENTS.md")

            res = _run_build(repo, out)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("symlink", res.stderr.lower())
            self.assertFalse(out.exists())

    def test_rejects_symlinked_pycache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sp-build-symcache-") as tmp:
            base = Path(tmp)
            repo = base / "repo"
            out = base / "out"
            _create_fixture_repo(repo, include_pycache=False)
            target = base / "cache-target"
            target.mkdir()
            os.symlink(target, repo / "apps" / "tiny-note" / "__pycache__")

            res = _run_build(repo, out)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("symlink", res.stderr.lower())
            self.assertFalse(out.exists())

    def test_rejects_metadata_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sp-build-meta-") as tmp:
            base = Path(tmp)
            repo = base / "repo"
            out = base / "out"
            _create_fixture_repo(repo)
            app_yaml = repo / "apps" / "handoff-book" / "application.yaml"
            meta = json.loads(app_yaml.read_text(encoding="utf-8"))
            meta["version"] = "9.9.9"
            _write(app_yaml, json.dumps(meta, indent=2) + "\n")

            res = _run_build(repo, out)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("mismatch", res.stderr.lower())
            self.assertFalse(out.exists())

    def test_rejects_untracked_runtime_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sp-build-runtime-") as tmp:
            base = Path(tmp)
            repo = base / "repo"
            out = base / "out"
            _create_fixture_repo(repo)
            _write(repo / "apps" / "tiny-note" / "state" / "runtime.log", "noise\n")

            res = _run_build(repo, out)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unexpected", res.stderr.lower())
            self.assertFalse(out.exists())

    def test_rejects_empty_app_and_invalid_id_and_semver(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sp-build-invalid-") as tmp:
            base = Path(tmp)

            # Empty app
            repo1 = base / "repo1"
            out1 = base / "out1"
            _create_fixture_repo(repo1)
            shutil.rmtree(repo1 / "apps" / "tiny-note")
            (repo1 / "apps" / "tiny-note").mkdir()
            res1 = _run_build(repo1, out1)
            self.assertNotEqual(res1.returncode, 0)
            self.assertIn("empty", res1.stderr.lower())

            # Invalid id
            repo2 = base / "repo2"
            out2 = base / "out2"
            _create_fixture_repo(repo2)
            cat_path = repo2 / "catalog.json"
            cat = json.loads(cat_path.read_text(encoding="utf-8"))
            cat["entries"][1]["id"] = "Tiny_Note"
            _write(cat_path, json.dumps(cat, indent=2) + "\n")
            res2 = _run_build(repo2, out2)
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("kebab-case", res2.stderr.lower())

            # Invalid semver
            repo3 = base / "repo3"
            out3 = base / "out3"
            _create_fixture_repo(repo3)
            cat_path3 = repo3 / "catalog.json"
            cat3 = json.loads(cat_path3.read_text(encoding="utf-8"))
            cat3["entries"][1]["version"] = "01.2.3"
            _write(cat_path3, json.dumps(cat3, indent=2) + "\n")
            res3 = _run_build(repo3, out3)
            self.assertNotEqual(res3.returncode, 0)
            self.assertIn("semver", res3.stderr.lower())

            # Existing output directory rejected
            out_existing = base / "exists"
            out_existing.mkdir()
            repo4 = base / "repo4"
            _create_fixture_repo(repo4)
            res4 = _run_build(repo4, out_existing)
            self.assertNotEqual(res4.returncode, 0)
            self.assertIn("unused", res4.stderr.lower())


if __name__ == "__main__":
    unittest.main()
