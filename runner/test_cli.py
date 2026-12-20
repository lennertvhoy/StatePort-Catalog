from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import cli  # noqa: E402
import scheduler  # noqa: E402


def _make_mock_executor(fn):
    mod = types.ModuleType("executor")
    mod.execute = fn
    return mod


def _make_mock_bridge(fn):
    mod = types.ModuleType("bridge")
    mod.model = fn
    return mod


def _ok_result(mode: str = "host", stdout: str = "SECRET_STDOUT", stderr: str = "SECRET_STDERR", turns: int = 0) -> dict:
    return {
        "returncode": 0,
        "stdout": stdout,
        "stderr": stderr,
        "elapsedSeconds": 0.01,
        "mode": mode,
        "modelTurns": turns,
    }


class TestStatePortWorkersCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "state"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"STATEPORT_WORKERS_HOME": str(self.home)},
            clear=False,
        )
        self.env_patch.start()
        self.ws1 = self.base / "ws1"
        self.ws2 = self.base / "ws2"
        self.ws3 = self.base / "ws3"
        for ws in (self.ws1, self.ws2, self.ws3):
            ws.mkdir()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _invoke(self, argv: list[str], *, executor_mod=None, bridge_mod=None, scheduler_mod=None):
        modules: dict[str, object] = {}
        if executor_mod is not None:
            modules["executor"] = executor_mod
        if bridge_mod is not None:
            modules["bridge"] = bridge_mod
        if scheduler_mod is not None:
            modules["scheduler"] = scheduler_mod
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with (
            mock.patch.dict(sys.modules, modules, clear=False),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            rc = cli.main(argv)
        return rc, stdout_buf.getvalue(), stderr_buf.getvalue()

    def test_state_dir_precedence(self) -> None:
        with mock.patch.dict(os.environ, {"STATEPORT_WORKERS_HOME": str(self.base / "override"), "XDG_STATE_HOME": str(self.base / "xdg")}, clear=False):
            self.assertEqual(cli._state_dir(), (self.base / "override").resolve())
        with mock.patch.dict(os.environ, {"STATEPORT_WORKERS_HOME": "", "XDG_STATE_HOME": str(self.base / "xdg")}, clear=False):
            self.assertEqual(cli._state_dir(), (self.base / "xdg" / "stateport" / "workers").resolve())
        with mock.patch.dict(os.environ, {"STATEPORT_WORKERS_HOME": "", "XDG_STATE_HOME": "relative/path"}, clear=False):
            self.assertEqual(cli._state_dir(), (Path.home() / ".local" / "state" / "stateport" / "workers").resolve())

    def test_help_output_readable(self) -> None:
        for argv in (["--help"], ["configure", "--help"], ["status", "--help"], ["run", "--help"]):
            rc, out, err = self._invoke(argv)
            self.assertEqual(rc, 0, msg=f"{argv} failed: {err}")
            self.assertIn("usage:", out)
            self.assertEqual(err, "")

    def test_configure_merge_permissions_and_zero_reserve(self) -> None:
        rc, out, err = self._invoke(
            ["configure", "--mode", "container", "--cpu", "1.5", "--memory-mib", "512", "--reserve-mib", "0", "--network", "slirp4netns"]
        )
        self.assertEqual(rc, 0, msg=err)
        payload = json.loads(out)
        self.assertEqual(payload["config"]["mode"], "container")
        self.assertEqual(payload["config"]["cpu"], 1.5)
        self.assertEqual(payload["config"]["memoryMiB"], 512)
        self.assertEqual(payload["config"]["reserveMiB"], 0)
        self.assertEqual(payload["config"]["network"], "slirp4netns")
        self.assertEqual(payload["config"]["image"], cli.DEFAULT_IMAGE)

        cfg_path = self.home / "config.json"
        self.assertEqual(stat.S_IMODE(os.lstat(self.home).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(cfg_path).st_mode), 0o600)

        # Partial merge preserves earlier settings.
        rc2, out2, err2 = self._invoke(["configure", "--cpu", "2"])
        self.assertEqual(rc2, 0, msg=err2)
        cfg2 = json.loads(out2)["config"]
        self.assertEqual(cfg2["mode"], "container")
        self.assertEqual(cfg2["cpu"], 2.0)
        self.assertEqual(cfg2["memoryMiB"], 512)
        self.assertEqual(cfg2["reserveMiB"], 0)
        self.assertEqual(cfg2["network"], "slirp4netns")

    def test_configure_rejects_invalid_values(self) -> None:
        bad_cases = [
            ["configure", "--cpu", "0"],
            ["configure", "--cpu", "-1"],
            ["configure", "--cpu", "nan"],
            ["configure", "--cpu", "inf"],
            ["configure", "--memory-mib", "0"],
            ["configure", "--memory-mib", "-64"],
            ["configure", "--reserve-mib", "-1"],
            ["configure", "--mode", "vm"],
            ["configure", "--network", "host"],
            ["configure", "--image", "--privileged"],
            ["configure", "--image", "bad image;id"],
            ["configure", "--image", "docker.io/library/python@sha256:nothex"],
            ["configure", "--image", ""],
        ]
        for argv in bad_cases:
            rc, _out, err = self._invoke(argv)
            self.assertNotEqual(rc, 0, msg=f"expected failure for {argv}")
            self.assertNotIn("Traceback", err)

    def test_malicious_config_rejected_without_traceback(self) -> None:
        self.home.mkdir(mode=0o700, exist_ok=True)
        cfg_path = self.home / "config.json"
        malicious_texts = [
            '{"mode":"host","command":["id"]}',
            '{"mode":"host","mode":"container"}',
            '{"cpu":NaN}',
            '{"cpu":Infinity}',
            '{"cpu":true}',
            '{"memoryMiB":256.0}',
            '{"memoryMiB":false}',
            '{"reserveMiB":-1}',
            '{"image":"--volume=/:/host"}',
            '{"image":"repo/img@sha256:1234"}',
            '["not","an","object"]',
            "{" + ('"a":1,' * 20000) + '"b":2}',
        ]
        for content in malicious_texts:
            cfg_path.write_text(content, encoding="utf-8")
            rc, _out, err = self._invoke(["status"])
            self.assertNotEqual(rc, 0, msg=f"accepted malicious config: {content[:60]}")
            self.assertNotIn("Traceback", err)

        # Invalid UTF-8
        cfg_path.write_bytes(b"\xff\xfe\xfd")
        rc, _out, err = self._invoke(["status"])
        self.assertNotEqual(rc, 0)
        self.assertNotIn("Traceback", err)

        # Symlink config.json
        target = self.base / "real_config.json"
        target.write_text(json.dumps(cli.DEFAULT_CONFIG), encoding="utf-8")
        cfg_path.unlink()
        cfg_path.symlink_to(target)
        rc, _out, err = self._invoke(["status"])
        self.assertNotEqual(rc, 0)
        self.assertIn("symlink", err.lower())
        self.assertNotIn("Traceback", err)

    def test_status_reports_resources_and_active_runs(self) -> None:
        fake_res = scheduler.Resources(
            cpu_count=4.0,
            memory_free=4 * 1024 * 1024 * 1024,
            memory_total=8 * 1024 * 1024 * 1024,
            cpu_busy=0.0,
            memory_pressure=0.0,
        )
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.observe = lambda: fake_res

        rc, out, err = self._invoke(["status"], scheduler_mod=fake_sched)
        self.assertEqual(rc, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["config"], cli.DEFAULT_CONFIG)
        self.assertEqual(data["resources"]["cpuCount"], 4.0)
        self.assertEqual(data["admissionsEstimate"], 4)
        self.assertEqual(data["activeRuns"], 0)

        # Hold queue.lock externally and verify activeRuns == 1.
        self.home.mkdir(mode=0o700, exist_ok=True)
        lock_path = self.home / "queue.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc2, out2, err2 = self._invoke(["status"], scheduler_mod=fake_sched)
            self.assertEqual(rc2, 0, msg=err2)
            self.assertEqual(json.loads(out2)["activeRuns"], 1)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_workspace_and_broker_validation(self) -> None:
        file_path = self.base / "not_a_dir.txt"
        file_path.write_text("hi", encoding="utf-8")
        sym_ws1 = self.base / "sym_ws1"
        sym_ws1.symlink_to(self.ws1)
        broken_sym = self.base / "broken"
        broken_sym.symlink_to(self.base / "does_not_exist")
        nested = self.ws1 / "sub"
        nested.mkdir()
        prefix_sibling = self.base / "ws10"
        prefix_sibling.mkdir()

        exec_mod = _make_mock_executor(lambda *a, **kw: _ok_result())

        bad_argvs = [
            ["run", "--", "echo", "hi"],
            ["run", "--workspace", str(self.ws1)],
            ["run", "--workspace", str(self.ws1), "--"],
            ["run", "--workspace", str(self.base / "missing"), "--", "echo"],
            ["run", "--workspace", str(broken_sym), "--", "echo"],
            ["run", "--workspace", str(file_path), "--", "echo"],
            ["run", "--workspace", "/", "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--workspace", str(self.ws1), "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--workspace", str(sym_ws1), "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--workspace", str(nested), "--", "echo"],
            ["run", "--workspace", str(nested), "--workspace", str(self.ws1), "--", "echo"],
            ["run", "--workspace", str(sym_ws1), "--workspace", str(nested), "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--broker", "not-json", "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--broker", '{"cmd":"x"}', "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--broker", "[]", "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--broker", '[""]', "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--broker", "[123]", "--", "echo"],
            ["run", "--workspace", str(self.ws1), "--broker", '["cmd","a\\u0000b"]', "--", "echo"],
        ]
        for argv in bad_argvs:
            rc, _out, err = self._invoke(argv, executor_mod=exec_mod)
            self.assertNotEqual(rc, 0, msg=f"expected failure for {argv}")
            self.assertNotIn("Traceback", err)

        # Prefix-sharing sibling (ws1 vs ws10) must be allowed.
        rc, out, err = self._invoke(
            ["run", "--workspace", str(self.ws1), "--workspace", str(prefix_sibling), "--", "echo", "--help"],
            executor_mod=exec_mod,
        )
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(len(json.loads(out)["results"]), 2)

    def test_run_happy_path_events_receipt_privacy_and_no_broker(self) -> None:
        seen_calls: list[dict] = []
        seen_lock = threading.Lock()
        secret_cmd_tok = "SECRET_CMD_TOKEN_XYZ"

        def fake_exec(workspace, command, *, mode, image, cpu, memory, cancel, broker=None, network="none"):
            # Mutating command in worker must not affect siblings.
            cmd_snapshot = list(command)
            command.append("MUTATED")
            with seen_lock:
                seen_calls.append(
                    {
                        "workspace": workspace,
                        "command": cmd_snapshot,
                        "mode": mode,
                        "image": image,
                        "cpu": cpu,
                        "memory": memory,
                        "broker": broker,
                        "network": network,
                        "cancelled": cancel.is_set(),
                    }
                )
            time.sleep(0.03)
            return _ok_result(mode=mode, stdout="SECRET_STDOUT_999", stderr="SECRET_STDERR_888", turns=0)

        bridge_called = False

        def fail_bridge(*_args, **_kwargs):
            nonlocal bridge_called
            bridge_called = True
            raise AssertionError("bridge.model should not be called without --broker")

        fake_res = scheduler.Resources(4.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        rc, out, err = self._invoke(
            [
                "run",
                "--reserve-mib",
                "0",
                "--cpu",
                "1.0",
                "--memory-mib",
                "128",
                "--workspace",
                str(self.ws1),
                "--workspace",
                str(self.ws2),
                "--",
                "python3",
                "-c",
                secret_cmd_tok,
            ],
            executor_mod=_make_mock_executor(fake_exec),
            bridge_mod=_make_mock_bridge(fail_bridge),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 0, msg=err)
        self.assertFalse(bridge_called)
        data = json.loads(out)
        self.assertEqual(data["mode"], "host")
        self.assertTrue(data["allPassed"])
        self.assertFalse(data["cancelled"])
        self.assertEqual(data["status"], "passed")
        self.assertGreaterEqual(data["peakWorkers"], 1)
        self.assertEqual([r["index"] for r in data["results"]], [0, 1])
        self.assertTrue(all(ev["elapsedSeconds"] >= 0.0 for ev in data["events"]))
        self.assertTrue(any(ev["event"] == "start" for ev in data["events"]))
        self.assertTrue(any(ev["event"] == "idle" for ev in data["events"]))

        # Verify command was copied per worker and memory passed in bytes.
        self.assertEqual(len(seen_calls), 2)
        for call in seen_calls:
            self.assertEqual(call["command"], ["python3", "-c", secret_cmd_tok])
            self.assertEqual(call["memory"], 128 * 1024 * 1024)
            self.assertIsNone(call["broker"])
            self.assertFalse(call["cancelled"])

        receipt_path = Path(data["receipt"])
        self.assertTrue(receipt_path.is_absolute())
        self.assertEqual(stat.S_IMODE(os.lstat(receipt_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(receipt_path.parent).st_mode), 0o700)

        receipt_raw = receipt_path.read_text(encoding="utf-8")
        receipt = json.loads(receipt_raw)
        self.assertTrue(receipt["allPassed"])
        self.assertFalse(receipt["brokerUsed"])
        self.assertEqual(receipt["requestedCount"], 2)
        self.assertEqual(receipt["passedCount"], 2)
        self.assertEqual(receipt["missingCount"], 0)
        self.assertEqual(receipt["invalidCount"], 0)
        for forbidden in (str(self.ws1), str(self.ws2), secret_cmd_tok, "SECRET_STDOUT_999", "SECRET_STDERR_888", str(receipt_path)):
            self.assertNotIn(forbidden, receipt_raw)

    def test_run_with_broker_omits_broker_content_from_receipt(self) -> None:
        broker_secret = "SECRET_BROKER_ARG_777"
        broker_calls: list[list[str]] = []

        def fake_bridge(cmd, cancel):
            broker_calls.append(list(cmd))
            self.assertIsInstance(cancel, threading.Event)
            return lambda prompt: f"reply:{prompt}"

        def fake_exec(workspace, command, *, mode, image, cpu, memory, cancel, broker=None, network="none"):
            self.assertIsNotNone(broker)
            _ = broker("SECRET_PROMPT_666")
            return _ok_result(mode=mode, stdout="out", stderr="err", turns=3)

        fake_res = scheduler.Resources(4.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        rc, out, err = self._invoke(
            [
                "run",
                "--reserve-mib",
                "0",
                "--workspace",
                str(self.ws1),
                "--broker",
                json.dumps(["fake-broker", broker_secret]),
                "--",
                "echo",
                "ok",
            ],
            executor_mod=_make_mock_executor(fake_exec),
            bridge_mod=_make_mock_bridge(fake_bridge),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(broker_calls, [["fake-broker", broker_secret]])
        data = json.loads(out)
        receipt_raw = Path(data["receipt"]).read_text(encoding="utf-8")
        receipt = json.loads(receipt_raw)
        self.assertTrue(receipt["brokerUsed"])
        self.assertEqual(receipt["modelTurns"], 3)
        self.assertNotIn("fake-broker", receipt_raw)
        self.assertNotIn(broker_secret, receipt_raw)
        self.assertNotIn("SECRET_PROMPT_666", receipt_raw)

    def test_mixed_results_return_nonzero_and_honest_receipt(self) -> None:
        def fake_exec(workspace, command, **kwargs):
            if workspace == self.ws2.resolve():
                return {"returncode": 2, "stdout": "", "stderr": "boom", "elapsedSeconds": 0.02, "mode": "host", "modelTurns": 0}
            return _ok_result(mode="host")

        fake_res = scheduler.Resources(4.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        rc, out, err = self._invoke(
            ["run", "--reserve-mib", "0", "--workspace", str(self.ws1), "--workspace", str(self.ws2), "--", "cmd"],
            executor_mod=_make_mock_executor(fake_exec),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 1, msg=err)
        data = json.loads(out)
        self.assertFalse(data["allPassed"])
        self.assertEqual(data["status"], "failed")
        self.assertEqual([r["returncode"] for r in data["results"]], [0, 2])
        receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
        self.assertFalse(receipt["allPassed"])
        self.assertEqual(receipt["passedCount"], 1)
        self.assertEqual(receipt["failedCount"], 1)
        self.assertEqual(receipt["missingCount"], 0)

    def test_invalid_executor_result_and_exception_never_claim_passed(self) -> None:
        bad_results = [
            {"returncode": 0},
            {"returncode": True, "stdout": "", "stderr": "", "elapsedSeconds": 0.0, "mode": "host", "modelTurns": 0},
            {"returncode": 0, "stdout": "", "stderr": "", "elapsedSeconds": -1.0, "mode": "host", "modelTurns": 0},
            "not-a-dict",
        ]
        fake_res = scheduler.Resources(4.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )
        for bad in bad_results:
            rc, out, _err = self._invoke(
                ["run", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
                executor_mod=_make_mock_executor(lambda *a, _b=bad, **kw: _b),
                scheduler_mod=fake_sched,
            )
            self.assertEqual(rc, 1)
            data = json.loads(out)
            self.assertFalse(data["allPassed"])
            receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
            self.assertFalse(receipt["allPassed"])
            self.assertEqual(receipt["invalidCount"], 1)

        # Executor raising exception omits exception text (which may contain paths) from receipt.
        def boom_exec(workspace, command, **kwargs):
            raise RuntimeError(f"failed in {workspace} with SECRET_EXC_TEXT")

        rc, out, err = self._invoke(
            ["run", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
            executor_mod=_make_mock_executor(boom_exec),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        data = json.loads(out)
        self.assertFalse(data["allPassed"])
        self.assertEqual(data["status"], "failed")
        receipt_raw = Path(data["receipt"]).read_text(encoding="utf-8")
        receipt = json.loads(receipt_raw)
        self.assertFalse(receipt["allPassed"])
        self.assertEqual(receipt["failedCount"], 1)
        self.assertNotIn("SECRET_EXC_TEXT", receipt_raw)
        self.assertNotIn(str(self.ws1), receipt_raw)

    def test_infeasible_resources_clean_error_with_receipt(self) -> None:
        fake_res = scheduler.Resources(1.0, 128 * 1024**2, 128 * 1024**2, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        rc, out, err = self._invoke(
            ["run", "--cpu", "4", "--memory-mib", "512", "--workspace", str(self.ws1), "--", "cmd"],
            executor_mod=_make_mock_executor(lambda *a, **kw: _ok_result()),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        data = json.loads(out)
        self.assertFalse(data["allPassed"])
        receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["missingCount"], 1)
        self.assertFalse(receipt["allPassed"])

    def test_signal_cancellation_sets_event_and_records_honestly(self) -> None:
        started: list[Path] = []

        def fake_exec(workspace, command, *, cancel, **kwargs):
            started.append(workspace)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
            self.assertTrue(cancel.is_set())
            return _ok_result(mode="host")

        # Limit concurrency to 1 so jobs 2 and 3 remain queued when job 1 cancels.
        fake_res = scheduler.Resources(1.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        rc, out, err = self._invoke(
            [
                "run",
                "--reserve-mib",
                "0",
                "--cpu",
                "1",
                "--workspace",
                str(self.ws1),
                "--workspace",
                str(self.ws2),
                "--workspace",
                str(self.ws3),
                "--",
                "cmd",
            ],
            executor_mod=_make_mock_executor(fake_exec),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 143, msg=err)
        data = json.loads(out)
        self.assertTrue(data["cancelled"])
        self.assertFalse(data["allPassed"])
        self.assertEqual(data["status"], "cancelled")
        self.assertEqual(len(started), 1)
        self.assertEqual(len(data["results"]), 1)
        receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
        self.assertTrue(receipt["cancelled"])
        self.assertFalse(receipt["allPassed"])
        self.assertEqual(receipt["requestedCount"], 3)
        self.assertEqual(receipt["completedCount"], 1)
        self.assertEqual(receipt["missingCount"], 2)

    def test_cross_process_flock_serializes_and_isolated_import_works(self) -> None:
        stage = self.base / "stage"
        stage.mkdir()
        shutil.copy2(_ROOT / "cli.py", stage / "cli.py")
        shutil.copy2(_ROOT / "scheduler.py", stage / "scheduler.py")
        log_file = self.base / "intervals.jsonl"
        (stage / "executor.py").write_text(
            "import json, time\n"
            "def execute(workspace, command, **kwargs):\n"
            "    start = time.monotonic()\n"
            "    time.sleep(0.25)\n"
            "    end = time.monotonic()\n"
            "    with open(command[0], 'a', encoding='utf-8') as f:\n"
            "        f.write(json.dumps({'ws': workspace.name, 'start': start, 'end': end}) + '\\n')\n"
            "    return {'returncode': 0, 'stdout': '', 'stderr': '', 'elapsedSeconds': end - start, 'mode': kwargs['mode'], 'modelTurns': 0}\n",
            encoding="utf-8",
        )
        # Decoy executor in cwd must NOT be imported under python3 -IB.
        decoy_dir = self.base / "decoy"
        decoy_dir.mkdir()
        (decoy_dir / "executor.py").write_text("raise RuntimeError('decoy imported!')\n", encoding="utf-8")

        env = dict(os.environ)
        env["STATEPORT_WORKERS_HOME"] = str(self.home)
        p1 = subprocess.Popen(
            [sys.executable, "-IB", str(stage / "cli.py"), "run", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", str(log_file)],
            cwd=decoy_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-IB", str(stage / "cli.py"), "run", "--reserve-mib", "0", "--workspace", str(self.ws2), "--", str(log_file)],
            cwd=decoy_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        self.assertEqual(p1.returncode, 0, msg=f"p1 stderr={err1} stdout={out1}")
        self.assertEqual(p2.returncode, 0, msg=f"p2 stderr={err2} stdout={out2}")

        intervals = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(intervals), 2)
        intervals.sort(key=lambda r: r["start"])
        self.assertLessEqual(intervals[0]["end"], intervals[1]["start"], msg=f"overlapping queue runs: {intervals}")

    def test_cancel_while_waiting_on_flock(self) -> None:
        self.home.mkdir(mode=0o700, exist_ok=True)
        lock_path = self.home / "queue.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        called = False

        def fake_exec(*args, **kwargs):
            nonlocal called
            called = True
            return _ok_result()

        def send_term_later():
            time.sleep(0.12)
            os.kill(os.getpid(), signal.SIGTERM)

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            t = threading.Thread(target=send_term_later, daemon=True)
            t.start()
            rc, out, err = self._invoke(
                ["run", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
                executor_mod=_make_mock_executor(fake_exec),
            )
            t.join(timeout=2)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        self.assertEqual(rc, 143, msg=err)
        self.assertFalse(called)
        data = json.loads(out)
        self.assertTrue(data["cancelled"])
        self.assertFalse(data["allPassed"])
        receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["missingCount"], 1)
        self.assertTrue(receipt["cancelled"])

    def test_import_sibling_rejects_untrusted_name(self) -> None:
        with self.assertRaises(cli.WorkerCLIError):
            cli._import_sibling("os")

    def test_status_reports_wait_reason_placement_and_cgroup_coverage(self) -> None:
        fake_cov = scheduler.CgroupCoverage(
            cgroup_v2=True,
            dirs_inspected=2,
            cpuset_active=True,
            cpu_quota_active=True,
            cgroup_cpu_stat_active=True,
            memory_max_active=True,
            memory_current_active=True,
            memory_stat_active=False,
            memory_pressure_active=True,
            host_meminfo_active=True,
            host_memory_pressure_active=True,
            host_cpu_source="proc_stat",
        )
        fake_res = scheduler.Resources(
            cpu_count=4.0,
            memory_free=4 * 1024**3,
            memory_total=8 * 1024**3,
            cpu_busy=0.0,
            memory_pressure=0.0,
        )
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.explain_wait = scheduler.explain_wait
        fake_sched.observe = lambda: fake_res
        fake_sched.observe_details = lambda: scheduler.Observation(resources=fake_res, coverage=fake_cov)

        rc, out, err = self._invoke(["status"], scheduler_mod=fake_sched)
        self.assertEqual(rc, 0, msg=err)
        data = json.loads(out)
        self.assertIsNone(data["waitReason"])
        self.assertEqual(
            data["placement"],
            {
                "provider": None,
                "engine": "host",
                "mode": "host",
                "effectiveMode": None,
                "isolation": "unknown",
                "network": "none",
            },
        )
        self.assertTrue(data["cgroupCoverage"]["cgroupV2"])
        self.assertEqual(data["cgroupCoverage"]["dirsInspected"], 2)
        self.assertTrue(data["cgroupCoverage"]["cpuQuotaActive"])
        self.assertFalse(data["cgroupCoverage"]["memoryStatActive"])
        self.assertEqual(data["cgroupCoverage"]["hostCpuSource"], "proc_stat")

        # CPU pause produces structured wait reason.
        cpu_pause_res = scheduler.Resources(4.0, 4 * 1024**3, 8 * 1024**3, 0.97, 0.0)
        fake_sched.observe_details = lambda: scheduler.Observation(resources=cpu_pause_res, coverage=fake_cov)
        rc2, out2, err2 = self._invoke(["status"], scheduler_mod=fake_sched)
        self.assertEqual(rc2, 0, msg=err2)
        data2 = json.loads(out2)
        self.assertEqual(data2["admissionsEstimate"], 0)
        self.assertEqual(data2["waitReason"]["code"], "cpu_busy_pause")
        self.assertEqual(data2["waitReason"]["category"], "cpu")

        # Queue lock held produces queue_lock_held wait reason.
        fake_sched.observe_details = lambda: scheduler.Observation(resources=fake_res, coverage=fake_cov)
        self.home.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.home / "queue.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc3, out3, err3 = self._invoke(["status"], scheduler_mod=fake_sched)
            self.assertEqual(rc3, 0, msg=err3)
            data3 = json.loads(out3)
            self.assertEqual(data3["waitReason"]["code"], "queue_lock_held")
            self.assertEqual(data3["waitReason"]["category"], "queue")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_run_receipt_includes_placement_cgroup_coverage_timing_and_wait_summary(self) -> None:
        fake_cov = scheduler.CgroupCoverage(
            cgroup_v2=True,
            dirs_inspected=3,
            cpuset_active=True,
            cpu_quota_active=False,
            cgroup_cpu_stat_active=False,
            memory_max_active=True,
            memory_current_active=True,
            memory_stat_active=True,
            memory_pressure_active=False,
            host_meminfo_active=True,
            host_memory_pressure_active=True,
            host_cpu_source="proc_stat",
        )
        fake_res = scheduler.Resources(2.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.explain_wait = scheduler.explain_wait
        fake_sched.observe_details = lambda: scheduler.Observation(resources=fake_res, coverage=fake_cov)
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        def fake_exec(workspace, command, *, mode, image, cpu, memory, cancel, broker=None, network="none"):
            time.sleep(0.03)
            return _ok_result(mode=mode, stdout="SECRET_OUT", stderr="SECRET_ERR", turns=0)

        rc, out, err = self._invoke(
            [
                "run",
                "--reserve-mib",
                "0",
                "--cpu",
                "1.0",
                "--workspace",
                str(self.ws1),
                "--workspace",
                str(self.ws2),
                "--workspace",
                str(self.ws3),
                "--",
                "echo",
                "ok",
            ],
            executor_mod=_make_mock_executor(fake_exec),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 0, msg=err)
        data = json.loads(out)
        receipt_raw = Path(data["receipt"]).read_text(encoding="utf-8")
        receipt = json.loads(receipt_raw)

        expected_placement = {
            "provider": None,
            "engine": "host",
            "effectiveEngine": "host",
            "mode": "host",
            "effectiveMode": "host",
            "isolation": "none",
            "network": "none",
            "modeMismatch": False,
        }
        self.assertEqual(data["placement"], expected_placement)
        self.assertEqual(receipt["placement"], expected_placement)
        self.assertTrue(receipt["cgroupCoverage"]["cgroupV2"])
        self.assertEqual(receipt["cgroupCoverage"]["dirsInspected"], 3)
        self.assertTrue(receipt["returnedToIdle"])
        self.assertIsNone(receipt["waitReason"])
        self.assertGreaterEqual(receipt["waitSummary"]["reasons"].get("cpu_slots_exhausted", 0), 1)
        self.assertTrue(any(ev.get("event") == "wait" and ev.get("reason") == "cpu_slots_exhausted" for ev in receipt["events"]))

        for job in receipt["jobs"]:
            self.assertEqual(job["requestedMode"], "host")
            self.assertEqual(job["mode"], "host")
            self.assertEqual(job["engine"], "host")
            self.assertEqual(job["isolation"], "none")
            self.assertFalse(job["modeMismatch"])
            self.assertEqual(job["timingSource"], "executor")
            self.assertGreaterEqual(job["queueWaitSeconds"], 0.0)
            self.assertGreaterEqual(job["actualRunSeconds"], 0.02)
            self.assertGreaterEqual(job["totalSeconds"], job["actualRunSeconds"])

        # Separate provider from engine when broker is used.
        rc_b, out_b, err_b = self._invoke(
            [
                "run",
                "--reserve-mib",
                "0",
                "--workspace",
                str(self.ws1),
                "--broker",
                json.dumps(["fake-broker", "SECRET_B"]),
                "--",
                "echo",
                "ok",
            ],
            executor_mod=_make_mock_executor(fake_exec),
            bridge_mod=_make_mock_bridge(lambda cmd, cancel: (lambda p: "ok")),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc_b, 0, msg=err_b)
        b_raw = Path(json.loads(out_b)["receipt"]).read_text(encoding="utf-8")
        b_receipt = json.loads(b_raw)
        self.assertEqual(b_receipt["placement"]["provider"], "broker")
        self.assertEqual(b_receipt["placement"]["engine"], "host")
        self.assertNotIn("SECRET_B", b_raw)
        self.assertNotIn("fake-broker", b_raw)

    def test_run_rejects_mode_mismatch_and_invalid_mode_no_silent_fallback(self) -> None:
        fake_res = scheduler.Resources(4.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        # Requested container, executor silently returned host -> must FAIL!
        rc, out, _err = self._invoke(
            ["run", "--mode", "container", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
            executor_mod=_make_mock_executor(lambda *a, **kw: _ok_result(mode="host")),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertFalse(data["allPassed"])
        self.assertEqual(data["status"], "failed")
        receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
        self.assertFalse(receipt["allPassed"])
        self.assertEqual(receipt["placement"]["mode"], "container")
        self.assertEqual(receipt["placement"]["engine"], "podman")
        self.assertEqual(receipt["placement"]["effectiveMode"], "host")
        self.assertEqual(receipt["placement"]["effectiveEngine"], "host")
        self.assertEqual(receipt["placement"]["isolation"], "none")
        self.assertTrue(receipt["placement"]["modeMismatch"])
        self.assertTrue(receipt["jobs"][0]["modeMismatch"])
        self.assertEqual(receipt["jobs"][0]["status"], "failed")

        # Mixed modes across 2 workspaces -> effectiveMode="mixed", isolation="unknown", modeMismatch=True
        def mixed_exec(workspace, command, **kwargs):
            return _ok_result(mode="container" if workspace == self.ws1.resolve() else "host")

        rc2, out2, _err2 = self._invoke(
            ["run", "--mode", "container", "--reserve-mib", "0", "--workspace", str(self.ws1), "--workspace", str(self.ws2), "--", "cmd"],
            executor_mod=_make_mock_executor(mixed_exec),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc2, 1)
        r2 = json.loads(Path(json.loads(out2)["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(r2["placement"]["effectiveMode"], "mixed")
        self.assertIsNone(r2["placement"]["effectiveEngine"])
        self.assertEqual(r2["placement"]["isolation"], "unknown")
        self.assertTrue(r2["placement"]["modeMismatch"])

        # Invalid mode string -> effectiveMode=None, isolation="unknown", no secret leak
        rc3, out3, _err3 = self._invoke(
            ["run", "--mode", "container", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
            executor_mod=_make_mock_executor(lambda *a, **kw: _ok_result(mode="SECRET_BOGUS_MODE")),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc3, 1)
        r3_raw = Path(json.loads(out3)["receipt"]).read_text(encoding="utf-8")
        r3 = json.loads(r3_raw)
        self.assertIsNone(r3["placement"]["effectiveMode"])
        self.assertEqual(r3["placement"]["isolation"], "unknown")
        self.assertTrue(r3["placement"]["modeMismatch"])
        self.assertNotIn("SECRET_BOGUS_MODE", r3_raw)

    def test_run_missing_runtime_records_actual_timing_and_unknown_isolation(self) -> None:
        fake_res = scheduler.Resources(2.0, 8 * 1024**3, 8 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        def missing_podman(workspace, command, **kwargs):
            time.sleep(0.03)
            raise FileNotFoundError("podman not installed")

        rc, out, err = self._invoke(
            ["run", "--mode", "container", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
            executor_mod=_make_mock_executor(missing_podman),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        data = json.loads(out)
        receipt = json.loads(Path(data["receipt"]).read_text(encoding="utf-8"))
        self.assertFalse(receipt["allPassed"])
        self.assertEqual(receipt["placement"]["mode"], "container")
        self.assertEqual(receipt["placement"]["engine"], "podman")
        self.assertIsNone(receipt["placement"]["effectiveMode"])
        self.assertEqual(receipt["placement"]["isolation"], "unknown")
        self.assertEqual(receipt["errorType"], "FileNotFoundError")
        job0 = receipt["jobs"][0]
        self.assertEqual(job0["status"], "failed")
        self.assertEqual(job0["requestedMode"], "container")
        self.assertIsNone(job0["mode"])
        self.assertIsNone(job0["engine"])
        self.assertEqual(job0["isolation"], "unknown")
        self.assertEqual(job0["timingSource"], "scheduler")
        self.assertGreaterEqual(job0["actualRunSeconds"], 0.02)
        self.assertEqual(job0["elapsedSeconds"], job0["actualRunSeconds"])
        self.assertGreaterEqual(job0["queueWaitSeconds"], 0.0)
        self.assertGreaterEqual(job0["totalSeconds"], job0["actualRunSeconds"])

    def test_run_infeasible_records_structured_wait_reason(self) -> None:
        fake_res = scheduler.Resources(1.0, 4 * 1024**3, 4 * 1024**3, 0.0, 0.0)
        fake_sched = types.ModuleType("scheduler")
        fake_sched.Demand = scheduler.Demand
        fake_sched.capacity = scheduler.capacity
        fake_sched.explain_wait = scheduler.explain_wait
        fake_sched.observe_details = lambda: scheduler.Observation(
            resources=fake_res,
            coverage=scheduler.CgroupCoverage(
                cgroup_v2=False,
                dirs_inspected=0,
                cpuset_active=False,
                cpu_quota_active=False,
                cgroup_cpu_stat_active=False,
                memory_max_active=False,
                memory_current_active=False,
                memory_stat_active=False,
                memory_pressure_active=False,
                host_meminfo_active=True,
                host_memory_pressure_active=False,
                host_cpu_source="proc_stat",
            ),
        )
        fake_sched.schedule = lambda jobs, fn, demand, *, reserve, on_event=None, cancel=None: scheduler.schedule(
            jobs, fn, demand, reserve=reserve, sample=lambda: fake_res, on_event=on_event, cancel=cancel
        )

        rc, out, _err = self._invoke(
            ["run", "--cpu", "4", "--reserve-mib", "0", "--workspace", str(self.ws1), "--", "cmd"],
            executor_mod=_make_mock_executor(lambda *a, **kw: _ok_result()),
            scheduler_mod=fake_sched,
        )
        self.assertEqual(rc, 1)
        receipt = json.loads(Path(json.loads(out)["receipt"]).read_text(encoding="utf-8"))
        self.assertFalse(receipt["allPassed"])
        self.assertEqual(receipt["waitReason"]["code"], "infeasible_cpu")
        self.assertEqual(receipt["waitReason"]["category"], "infeasible")
        self.assertFalse(receipt["cgroupCoverage"]["cgroupV2"])


if __name__ == "__main__":
    unittest.main()
